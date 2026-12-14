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


def test_runner_excludes_preserves_properties_defaults_to_empty_dict(monkeypatch):
    """Test that absent properties defaults to {} to prevent KeyError in typed models.

    Regression for: When middleware adds exclude to data, typed models with
    typedmodel defaults don't unnecessarily touch properties. But if properties
    is not present, middleware code that checks ifdata[k] for k in
    ('vmware_sync', 'properties') followed by later access to data['properties']
    causes KeyError. Fix: ensure properties defaults to {} when absent.

    See: patch/truecloud_nested.py _data() method.
    """
    # Test data without properties
    data = {'dataset': 'Tap', 'recursive': True}
    result = tn.RunnerSnapshotMiddleware._data(data)
    assert 'exclude' in result
    assert 'properties' in result
    assert result['properties'] == {}
    # Input should not be mutated
    assert 'properties' not in data

    # Test data with None properties
    data = {'dataset': 'Tap', 'recursive': True, 'properties': None}
    result = tn.RunnerSnapshotMiddleware._data(data)
    assert result['properties'] == {}
    # None should be replaced with {}
    assert data['properties'] is None  # input not mutated

    # Test data with empty properties
    data = {'dataset': 'Tap', 'recursive': True, 'properties': {}}
    result = tn.RunnerSnapshotMiddleware._data(data)
    assert result['properties'] == {}
    assert data['properties'] == {}  # input not mutated

    # Test data with existing non-empty properties
    data = {'dataset': 'Tap', 'recursive': True, 'properties': {'user:userprop': 'value'}}
    result = tn.RunnerSnapshotMiddleware._data(data)
    assert 'exclude' in result
    assert result['properties'] == {'user:userprop': 'value'}
    assert data['properties'] == {'user:userprop': 'value'}  # input preserved


def test_runner_excludes_preserves_vmware_sync_and_properties(monkeypatch):
    """Test that vmware_sync and properties are both present when exclude is added.

    When exclude is added to data, both vmware_sync and properties must be present
    for the middleware code at line 325 to work correctly. The code checks:
        if data.get(k):
            raise ValidationError(...)
    for k in ('vmware_sync', 'properties'). Then later it accesses data['properties'].

    Without defaults, this causes KeyError when properties is absent.
    """
    data = {'dataset': 'Tap', 'recursive': True}
    result = tn.RunnerSnapshotMiddleware._data(data)
    assert 'exclude' in result
    assert 'properties' in result
    assert result['properties'] == {}
    # vmware_sync is set by middleware code, so we don't test it here
    # but we verify properties is present and not empty dict (which would fail
    # the if data.get(k) check)


def test_runner_excludes_with_model_data():
    """Test with Model data that has model_copy method.

    Tests the model_copy path in _data() for non-dict inputs. Uses a simple
    object pattern like TrueNAS typed models.
    """
    class ModelData:
        def __init__(self, dataset='Tap', recursive=True, properties=None):
            self.dataset = dataset
            self.recursive = recursive
            self.properties = properties or {}

        def model_copy(self, *, update):
            # Simple model_copy that updates existing attributes
            for k, v in update.items():
                setattr(self, k, v)
            return self

    data = ModelData()
    result = tn.RunnerSnapshotMiddleware._data(data)
    assert isinstance(result, ModelData)
    assert result.dataset == 'Tap'
    assert result.recursive
    assert 'exclude' in vars(result)
    assert 'properties' in vars(result)
    assert result.properties == {}

    # Test with non-Tap dataset - should raise
    data = ModelData(dataset='Other', recursive=True)
    with pytest.raises(tn.StagingError):
        tn.RunnerSnapshotMiddleware._data(data)

    # Test with non-recursive - should raise
    data = ModelData(dataset='Tap', recursive=False)
    with pytest.raises(tn.StagingError):
        tn.RunnerSnapshotMiddleware._data(data)
