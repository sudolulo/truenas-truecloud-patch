"""Shell failure propagation, with all service commands intercepted."""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('code', [1, 3])
def test_deferred_restart_refuses_failed_reapply(tmp_path, code):
    patch = tmp_path / 'patch'
    patch.mkdir()
    (patch / 'apply.sh').write_text(f'exit {code}\n')
    source = (ROOT / 'patch/wait_restart.sh').read_text()
    section = source[source.index('TRUECLOUD_REAPPLY=1'):source.index('# 6. Record')]
    script = '''PATCH_DIR="$1"
_log() { echo "$*"; }
_patch_visible() { return 0; }
systemctl() { echo UNEXPECTED_RESTART; }
''' + section
    result = subprocess.run(['bash', '-c', script, 'fixture', str(tmp_path)],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert 'UNEXPECTED_RESTART' not in result.stdout
    assert 'manual recovery' in result.stdout


def test_backend_rollback_failure_stops_outer_shell(tmp_path):
    source = (ROOT / 'patch/apply.sh').read_text()
    section = source[source.index('# ── Step 1: backend'):source.index('# ── Step 2:')]
    script = '''SITE_PKG="$1"
_MW_DIR="$1"
PATCH_DIR="$1"
PYTHON=failed_backend
_providers_needed=1
_nested_needed=1
_NESTED_ENABLED=1
_tc_native_nested=no
_ensure_writable() { return 0; }
failed_backend() { return 3; }
''' + section + '\necho UNEXPECTED_CONTINUATION\n'
    result = subprocess.run(['bash', '-c', script, 'fixture', str(tmp_path)],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert 'UNEXPECTED_CONTINUATION' not in result.stdout
    assert 'manual recovery' in result.stdout


@pytest.mark.parametrize('code', [1, 3])
def test_installer_stops_before_restart_on_apply_failure(tmp_path, code):
    patch = tmp_path / 'patch'
    patch.mkdir()
    (patch / 'apply.sh').write_text(f'exit {code}\n')
    source = (ROOT / 'install.sh').read_text()
    section = source[source.index('# ── Apply now'):]
    result = subprocess.run(['bash', '-c', 'PATCH_DIR="$1"\n'
                             'systemctl() { echo UNEXPECTED_RESTART; }\n' + section,
                             'fixture', str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == code
    assert 'UNEXPECTED_RESTART' not in result.stdout
    assert 'manual recovery' in result.stdout + result.stderr


def test_ui_skip_does_not_claim_uncertainty_is_native():
    source = (ROOT / 'patch/apply.sh').read_text()
    restore_ui = source[source.index('_tc_restore_provider_ui()'):source.index('_tc_unmount_overlays()')]
    section = restore_ui + source[source.index('# ── Step 2:'):source.index('# ── Step 3:')]
    result = subprocess.run(['bash', '-c', '_providers_needed=0\n_tc_native_b2=no\n'
                             'find() { return 0; }\n' + section],
                            capture_output=True, text=True)
    assert result.returncode == 0
    assert 'superseded' not in result.stdout
    assert 'unverified' in result.stdout
