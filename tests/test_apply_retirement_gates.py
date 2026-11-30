"""Real apply shell control flow, with host operations confined to fixtures."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_apply(tmp_path, *, native=False, missing='', unwritable='', restore_fails=False):
    repo = tmp_path / 'repo'
    (repo / 'patch').mkdir(parents=True, exist_ok=True)
    (repo / 'tools').mkdir(exist_ok=True)
    for name in ('mw_patch.py', 'upstream_contract.py'):
        shutil.copyfile(ROOT / 'patch' / name, repo / 'patch' / name)
    (repo / 'tools/compat.py').write_text(
        'def check_tree(path):\n'
        '    return {m: {"ok": True, "unknown": False, "problems": []}\n'
        '            for m in ("providers", "nested")}\n')
    (repo / 'patch/patch_ui.py').write_text(
        'from pathlib import Path\n'
        'Path(__file__).with_name("ui-activated").touch()\n')
    mw = tmp_path / 'middlewared'
    mw.mkdir(exist_ok=True)
    shell = (ROOT / 'patch/apply.sh').read_text()
    # Include the real kill switch on every invocation, so the second retirement
    # proves the persistent marker cannot strand the previously patched bundle.
    kill_switch = shell[shell.index('# Kill switch:'):shell.index('# Mounts a writable')]
    section = shell[shell.index('# ── compatibility preflight'):]
    script = '''PATCH_DIR="$1"
_MW_DIR="$2"
SITE_PKG="$2"
PYTHON="$3"
_NESTED_ENABLED=1
_tc_native_b2="$NATIVE"
_tc_native_nested="$NATIVE"
[ "$MISSING" = mw ] && _MW_DIR=""
[ "$MISSING" = site ] && SITE_PKG=""
_ensure_writable() { [ "$2" != "$UNWRITABLE" ]; }
mount() { return 0; }
umount() { echo UNMOUNT; }
systemctl() { echo SYSTEMCTL; }
systemd-run() { echo RESTART_SCHEDULED; }
find() {
    if [ -f "$PATCH_DIR/main.js.pre-truecloud-patch" ]; then
        printf '%s\\0' "$PATCH_DIR/main.js.pre-truecloud-patch"
    fi
}
''' + ('mv() { return 1; }\n' if restore_fails else '') + kill_switch + section
    return subprocess.run(
        ['bash', '-c', script, 'fixture', str(repo), str(mw), sys.executable],
        env={**os.environ, 'NATIVE': 'yes' if native else 'no',
             'MISSING': missing, 'UNWRITABLE': unwritable},
        capture_output=True, text=True,
    )


def seed_ui(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    bundle = repo / 'main.js'
    backup = repo / 'main.js.pre-truecloud-patch'
    bundle.write_text('old provider dropdown')
    backup.write_text('stock dropdown')
    return repo, bundle, backup


def test_repeated_retirement_restores_ui_before_persistent_kill_switch(tmp_path):
    # Missing retirement UI cleanup must fail even though backend cleanup succeeds.
    repo, bundle, backup = seed_ui(tmp_path)
    for attempt in range(2):
        result = run_apply(tmp_path, native=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert bundle.read_text() == 'stock dropdown'
        assert not backup.exists()
        assert (repo / 'disabled').exists()
        assert not (repo / 'patch/ui-activated').exists()
        assert ('RESTART_SCHEDULED' in result.stdout) == (attempt == 0)


@pytest.mark.parametrize('failure', ['write', 'move'])
def test_retirement_ui_restore_failure_retains_backup_and_refuses_retirement(tmp_path, failure):
    repo, bundle, backup = seed_ui(tmp_path)
    result = run_apply(tmp_path, native=True, unwritable='ui' if failure == 'write' else '',
                       restore_fails=failure == 'move')
    assert result.returncode != 0
    assert 'manual recovery' in result.stdout
    assert bundle.read_text() == 'old provider dropdown'
    assert backup.read_text() == 'stock dropdown'
    assert not (repo / 'disabled').exists()
    assert 'RESTART_SCHEDULED' not in result.stdout
    assert 'UNMOUNT' not in result.stdout


@pytest.mark.parametrize('failure', ['mw', 'site', 'overlay'])
def test_backend_unavailable_refuses_ui_activation_and_restart(tmp_path, failure):
    # Warning-and-continue previously either activated the UI or returned success
    # with no known backend state. Neither is a successful safe apply.
    result = run_apply(tmp_path, missing=failure if failure != 'overlay' else '',
                       unwritable='mw' if failure == 'overlay' else '')
    assert result.returncode != 0, result.stdout + result.stderr
    assert 'manual recovery' in result.stdout
    assert not (tmp_path / 'repo/patch/ui-activated').exists()
    assert not (tmp_path / 'repo/disabled').exists()
    assert 'RESTART_SCHEDULED' not in result.stdout
    assert '=== done ===' not in result.stdout
