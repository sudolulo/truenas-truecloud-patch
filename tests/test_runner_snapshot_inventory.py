"""Inventory verification must fail before any staging and still sweep the tree."""
from types import SimpleNamespace

import pytest

from patch import truecloud_nested as tn
from test_apply_blocks import extract_blocks


def test_runner_inventory_failure_is_swept_before_upload(monkeypatch):
    calls = []
    def fail(*args, **kwargs):
        raise tn.StagingError('inventory mismatch')
    monkeypatch.setattr(tn, 'verify_excluded_snapshot', fail)
    monkeypatch.setattr(tn, 'delete_snapshot_tree',
                        lambda mw, snapshot, **kw: calls.append(snapshot) or [])
    def no_stage(*args):
        pytest.fail('must not stage an incomplete tree')
    monkeypatch.setattr(tn, 'query_filesystems', no_stage)
    block = extract_blocks()['SNAPSHOT_SYNC']
    ns = {'_tc_nested': tn, 'create_snapshot': lambda *a: None}
    exec(block[block.index('if _tc_nested is not None:'):], ns)
    with pytest.raises(tn.StagingError, match='inventory mismatch'):
        ns['_tc_stage'](SimpleNamespace(), '/mnt/Tap', 'cloud_backup-5',
                        'Tap@cloud_backup-5-current', '/snapshot', ('Tap/vm',))
    assert calls == ['Tap@cloud_backup-5-current']
