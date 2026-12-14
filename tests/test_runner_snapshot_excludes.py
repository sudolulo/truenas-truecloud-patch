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
