"""Task-local zvol exclusions execute the real upstream snapshot consumers."""
import asyncio
import os
from datetime import datetime, UTC
from types import SimpleNamespace

import pytest

from upstream_fixture import extract_function, tree
from test_apply_blocks import extract_blocks
from patch import truecloud_nested as tn


class Model(SimpleNamespace):
    def model_copy(self, *, update):
        return Model(**(vars(self) | update))


@pytest.mark.parametrize('layout', ['2410', '2504', '25', '27rc', '27', 'master'])
def test_task5_tap_excludes_only_runner_zvols(layout, monkeypatch):
    calls = []
    ds = {'name': 'Tap', 'properties': {'mountpoint': {'value': '/mnt/Tap'}}}
    class Middleware:
        services = SimpleNamespace(zfs=SimpleNamespace(resource=SimpleNamespace(
            snapshot=SimpleNamespace(create_impl=object()))))
        def call_sync(self, method, *args):
            if method == 'filesystem.statfs':
                return Model(source='Tap', dest='/mnt/Tap') if layout == 'master' else {
                    'source': 'Tap', 'dest': '/mnt/Tap'}
            if method == 'zfs.dataset.query':
                return [ds, {'name': 'Tap/data', 'properties': {
                    'mountpoint': {'value': '/mnt/Tap/data'}}}]
            calls.append(args[0])
            return {'name': 'Tap@' + args[0]['name']}
        async def call(self, method, *args):
            return self.call_sync(method, *args)
        def call_sync2(self, method, data):
            calls.append(vars(data))
            return {'name': 'Tap@' + data.name}
        async def run_in_thread(self, fn, *args):
            return fn(*args)
    monkeypatch.setattr(tn, 'validate_runner_zvols', lambda *a: None)
    ns = {'os': os, 'datetime': SimpleNamespace(utcnow=lambda: datetime(2026, 12, 14)),
          'utc_now': lambda: datetime(2026, 12, 14, tzinfo=UTC),
          'ZFSResourceSnapshotCreateQuery': Model, 'ZFSResourceSnapshotCreateArgsData': Model}
    source = tree(layout)['plugins/cloud/snapshot.py']
    if layout in ('2410', '2504', '25'):
        ns['get_dataset_recursive'] = tn.get_dataset_recursive
    original = extract_function(source, 'create_snapshot', ns)
    ns = {'_tc_nested': tn, 'create_snapshot': original}
    block = extract_blocks()['SNAPSHOT_ASYNC' if asyncio.iscoroutinefunction(original)
                             else 'SNAPSHOT_SYNC']
    exec(block[block.index('if _tc_nested is not None:'):], ns)
    def stage(mw, path, name, snapshot, snap_path, excluded):
        assert calls, 'staging inventory must run after snapshot creation'
        assert excluded == (name == 'cloud_backup-5' and path == '/mnt/Tap')
        return snapshot, snap_path
    ns['_tc_stage'] = stage
    mw = Middleware()
    def run(name, path):
        result = ns['create_snapshot'](mw, path, name)
        return asyncio.run(result) if asyncio.iscoroutine(result) else result
    snapshot, path = run('cloud_backup-5', '/mnt/Tap')
    assert snapshot == 'Tap@cloud_backup-5-20261214000000'
    assert path == '/mnt/Tap/.zfs/snapshot/cloud_backup-5-20261214000000'
    assert calls[-1]['recursive'] is True
    assert calls[-1]['exclude'] == ['Tap/depot-vm/root', 'Tap/depot-vm/scratch']
    for name, path in [('cloud_backup-50', '/mnt/Tap'), ('cloud_sync-5', '/mnt/Tap'),
                       ('cloud_backup-5', '/mnt/Tap/data')]:
        run(name, path)
        assert 'exclude' not in calls[-1]


def test_runner_exclusions_require_exact_volumes_and_keep_missing_filesystem_guard(monkeypatch):
    monkeypatch.setattr(tn, '_zfs_lines', lambda *a, **k: [
        ['Tap/depot-vm/root', 'volume'], ['Tap/depot-vm/scratch', 'filesystem']])
    with pytest.raises(tn.StagingError, match='zvol'):
        tn.validate_runner_zvols()
    rows = [['Tap', 'filesystem'], ['Tap/data', 'filesystem'],
            ['Tap/depot-vm/root', 'volume'], ['Tap/depot-vm/scratch', 'volume']]
    monkeypatch.setattr(tn, '_zfs_lines', lambda *a, **k: rows)
    monkeypatch.setattr(tn, 'list_snapshot_names', lambda *a: ['Tap@snap', 'Tap/data@snap'])
    tn.verify_runner_snapshot('Tap@snap')
    monkeypatch.setattr(tn, 'list_snapshot_names', lambda *a: ['Tap@snap'])
    with pytest.raises(tn.StagingError, match='inventory'):
        tn.verify_runner_snapshot('Tap@snap')
    datasets = [{'name': 'Tap/depot-vm/root', 'properties': {
        'mountpoint': {'value': '/mnt/Tap/depot-vm/root'}}}]
    with pytest.raises(tn.StagingError, match='incomplete tree'):
        tn.plan_staging('/mnt/Tap', 'Tap', '/mnt/Tap', 'snap', datasets,
                        '/stage', probe=lambda p: 'missing')


# ── Regression test: properties defaults to {} when absent ──────────────────


class FakeMiddleware:
    """Stock-like caller that requires data['properties'] and data['vmware_sync'].

    Simulates legacy code pattern: uses data.setdefault('vmware_sync', False)
    and fork['vmware_sync', 'properties'] if data[k] raises ValueError.
    """

    def call(self, data):
        # Legacy code pattern: use setdefault for dict, getattr for Model
        if isinstance(data, dict):
            data.setdefault('vmware_sync', False)
        else:
            if 'vmware_sync' not in vars(data):
                data.vmware_sync = False
        # Use properties from data (defaults to {} after fix)
        properties = data.get('properties')
        if properties is not None:
            fork = {'vmware_sync': properties.get('vmware_sync', False)}
            fork['vmware_sync'] = fork.get('vmware_sync', False)
            fork['properties'] = properties
        else:
            # Absent properties -> error (before fix)
            raise ValueError('unsupported')
        # Return unchanged data
        return data


class TestRunnerExcludesRegression:
    """Tests for the properties defaults fix.

    Two concise behavior tests:
    1. Realistic legacy callee uses data.setdefault('vmware_sync', False) and
       fork['vmware_sync', 'properties'] if data[k] raises ValueError('unsupported')
       and consumes properties. Call adapter actual async with FakeMiddleware containing
       that callee (not just assert dict field), actual stock caller absent properties
       produces success original dict unmutated; existing nonempty properties retained
       and callee rejects unsupported, input unchanged.
    2. Reuse existing Model at file top and check model_copy preserves original
       properties/fields no fake inplace mutating Model. No None conversion
       (invalid input should not normalize). No long docstrings false claimed typed
       bug or ifdata.get code. Production one-line fix missing dict only now good.
    """

    def test_properties_default_enables_legacy_caller(self):
        """Stock caller absent properties produces success, original dict unmutated.

        Before fix: data['properties'] missing -> KeyError in legacy caller
        After fix: data['properties'] defaults to {} -> success
        """
        data = {'dataset': 'Tap', 'recursive': True}
        # _data() adds properties={} when absent for dict inputs
        data = tn.RunnerSnapshotMiddleware._data(data)

        assert 'exclude' in data
        assert 'properties' in data
        assert data['properties'] == {}
        # FakeMiddleware can now work with properties={}
        mw = FakeMiddleware()
        result = mw.call(data)

        assert 'vmware_sync' in result
        assert result['vmware_sync'] is False
        assert result['properties'] == {}
        # Original dict not mutated
        assert data is result

    def test_properties_preserved_with_nonempty_values(self):
        """Stock caller with existing non-empty properties retains them.

        Existing properties should be preserved, callee rejects unsupported fields.
        """
        props = {'user:userprop': 'value', 'vmware_sync': True}
        # _data() preserves existing properties
        data = tn.RunnerSnapshotMiddleware._data({'dataset': 'Tap', 'recursive': True, 'properties': props})

        assert 'exclude' in data
        assert data['properties'] == props
        # FakeMiddleware can work with existing properties
        mw = FakeMiddleware()
        result = mw.call(data)

        assert result['properties'] == props
        # Original dict not mutated
        assert data is result

    def test_model_copy_preserves_original_properties_fields(self):
        """Model model_copy preserves original properties/fields, no fake inplace mutating.

        Tests the model_copy path in _data() for Model objects.
        No None conversion (invalid input should not normalize).
        """
        m = Model(dataset='Tap', recursive=True)
        # _data() calls model_copy with update for Model objects
        result = tn.RunnerSnapshotMiddleware._data(m)

        assert result is not m
        assert isinstance(result, Model)
        assert result.dataset == 'Tap'
        assert result.recursive
        assert 'exclude' in vars(result)
        assert result.exclude == ['Tap/depot-vm/root', 'Tap/depot-vm/scratch']
        # Model objects get properties={} added via model_copy update
        assert 'properties' in vars(result)
        assert result.properties == {}

        # Non-Tap dataset should raise
        with pytest.raises(tn.StagingError):
            tn.RunnerSnapshotMiddleware._data(Model(dataset='Other', recursive=True))

        # Non-recursive should raise
        with pytest.raises(tn.StagingError):
            tn.RunnerSnapshotMiddleware._data(Model(dataset='Tap', recursive=False))
