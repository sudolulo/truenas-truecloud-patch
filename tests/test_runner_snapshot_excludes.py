"""Task-local zvol exclusions execute the real upstream snapshot consumers."""
import asyncio
import json
import os
from datetime import datetime, UTC
from types import SimpleNamespace

import pytest

from upstream_fixture import extract_function, tree
from test_apply_blocks import extract_blocks
from patch import truecloud_nested as tn

ZVOLS = ('Tap/depot-vm/root', 'Tap/depot-vm/scratch')


class Model(SimpleNamespace):
    def model_copy(self, *, update):
        return Model(**(vars(self) | update))


@pytest.mark.parametrize('layout', ['2410', '2504', '25', '27rc', '27', 'master'])
def test_only_the_configured_task_excludes_its_zvols(layout, monkeypatch):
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
    monkeypatch.setattr(tn, 'snapshot_excludes',
                        lambda name: ZVOLS if name == 'cloud_backup-5' else ())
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
    def stage(mw, path, name, snapshot, snap_path, excludes):
        assert calls, 'staging inventory must run after snapshot creation'
        assert excludes == (ZVOLS if name == 'cloud_backup-5' else ())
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
    assert calls[-1]['exclude'] == list(ZVOLS)
    for name, path in [('cloud_backup-50', '/mnt/Tap'), ('cloud_sync-5', '/mnt/Tap')]:
        run(name, path)
        assert 'exclude' not in calls[-1]


def test_exclusions_require_exact_volumes_and_keep_missing_filesystem_guard(monkeypatch):
    volumes = [[ZVOLS[0]]]                      # the other one is a filesystem
    monkeypatch.setattr(tn, '_zfs_lines', lambda args, **k: (
        volumes if args[-1] == 'volume' else [['Tap'], ['Tap/data'], *([z] for z in ZVOLS)]))
    with pytest.raises(tn.StagingError, match='must be existing zvols: Tap/depot-vm/scratch'):
        tn.validate_excludes(ZVOLS)
    volumes.append([ZVOLS[1]])
    monkeypatch.setattr(tn, 'list_snapshot_names', lambda *a: ['Tap@snap', 'Tap/data@snap'])
    tn.verify_excluded_snapshot('Tap@snap', ZVOLS)
    monkeypatch.setattr(tn, 'list_snapshot_names', lambda *a: ['Tap@snap'])
    with pytest.raises(tn.StagingError, match='inventory'):
        tn.verify_excluded_snapshot('Tap@snap', ZVOLS)
    datasets = [{'name': 'Tap/depot-vm/root', 'properties': {
        'mountpoint': {'value': '/mnt/Tap/depot-vm/root'}}}]
    with pytest.raises(tn.StagingError, match='incomplete tree'):
        tn.plan_staging('/mnt/Tap', 'Tap', '/mnt/Tap', 'snap', datasets,
                        '/stage', probe=lambda p: 'missing')


class LegacySnapshotMiddleware:
    async def call(self, method, data):
        assert method == 'zfs.snapshot.create'
        data.setdefault('vmware_sync', False)
        for key in ('vmware_sync', 'properties'):
            if data[key]:
                raise ValueError('unsupported with exclusions')
        return data['properties']


def test_legacy_snapshot_defaults_and_rejects_nonempty_properties():
    adapter = tn.ExcludingMiddleware(LegacySnapshotMiddleware(), ZVOLS)
    request = {'dataset': 'Tap', 'recursive': True}
    assert asyncio.run(adapter.call('zfs.snapshot.create', request)) == {}
    assert request == {'dataset': 'Tap', 'recursive': True}
    request['properties'] = {'user:label': 'retain'}
    with pytest.raises(ValueError, match='unsupported with exclusions'):
        asyncio.run(adapter.call('zfs.snapshot.create', request))
    assert request['properties'] == {'user:label': 'retain'}
    assert 'exclude' not in request and 'vmware_sync' not in request


def test_typed_snapshot_preserves_properties_and_original_model():
    properties = {'user:label': 'retain'}
    request = Model(dataset='Tap', recursive=True, properties=properties)
    result = tn.ExcludingMiddleware(None, ZVOLS)._data(request)
    assert result is not request and result.properties == properties
    assert result.exclude == list(ZVOLS)
    assert vars(request) == {'dataset': 'Tap', 'recursive': True, 'properties': properties}


def test_exclusions_outside_the_tasks_snapshot_are_refused():
    adapter = tn.ExcludingMiddleware(None, ZVOLS)
    for request in ({'dataset': 'Tank', 'recursive': True}, {'dataset': 'Tap', 'recursive': False}):
        with pytest.raises(tn.StagingError, match='recursive snapshot containing them'):
            adapter._data(request)


def test_excludes_file(tmp_path, monkeypatch):
    monkeypatch.setattr(tn, 'PATCH_DIR', str(tmp_path))
    monkeypatch.setattr(tn, '_zfs_lines', lambda *a, **k: [[z] for z in ZVOLS])
    assert tn.snapshot_excludes('cloud_backup-5') == ()
    config = tmp_path / tn.EXCLUDES_FILE
    config.write_text(json.dumps({'5': list(ZVOLS)}))
    assert tn.snapshot_excludes('cloud_backup-5') == ZVOLS
    assert tn.snapshot_excludes('cloud_backup-50') == ()
    for bad in ('{', '[]', '{"5": "Tap/depot-vm/root"}', '{"5": ["Tap/data"]}'):
        config.write_text(bad)
        with pytest.raises(tn.StagingError):
            tn.snapshot_excludes('cloud_backup-5')
