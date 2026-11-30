"""Actual discovery-to-restart shell flow against offline pinned source trees."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from upstream_fixture import tree

ROOT = Path(__file__).resolve().parents[1]


def fixture(tmp_path, layout):
    repo = tmp_path / 'repo'
    for directory in ('patch', 'tools'):
        shutil.copytree(ROOT / directory, repo / directory, ignore=shutil.ignore_patterns('__pycache__'))
    (repo / 'patch/__init__.py').touch()
    (repo / 'patch/patch_ui.py').write_text(
        'from pathlib import Path\nPath(__file__).with_name("ui-called").touch()\n')
    mw = tmp_path / 'site/middlewared'
    for rel, contents in tree(layout).items():
        path = mw / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
    (mw / '__init__.py').touch()
    (mw / 'alert/source').mkdir(parents=True)
    bundle = repo / 'main.js'
    bundle.write_text('patched UI')
    (repo / 'main.js.pre-truecloud-patch').write_text('stock UI')
    return repo, mw, bundle


def run_apply(repo, mw, *, fail_second=False, reapply=False, boot=True):
    # sitecustomize runs in the actual Python backend, failing only publication of
    # the patched second provider file. All other writes, including rollback, work.
    sitecustomize = mw.parent / 'sitecustomize.py'
    sitecustomize.write_text(
        'import os\n'
        '_replace = os.replace\n'
        'def replace(src, dst):\n'
        '    if os.environ.get("FAIL_SECOND") == "1" and str(dst).endswith("restic.py"):\n'
        '        with open(src, encoding="utf-8") as f: data = f.read()\n'
        '        if "# TRUECLOUD_PATCH" in data: raise OSError("second publication injected")\n'
        '    return _replace(src, dst)\n'
        'os.replace = replace\n')
    shell = (ROOT / 'patch/apply.sh').read_text()
    # Include the original discovery and all subsequent preflight/caller logic.
    body = shell[shell.index('_tc_info=$('):]
    prefix = '''PATCH_DIR="$1"
PYTHON="$2"
_ensure_writable() { return 0; }
find() { [ ! -f "$PATCH_DIR/main.js.pre-truecloud-patch" ] || printf '%s\\0' "$PATCH_DIR/main.js.pre-truecloud-patch"; }
mount() { echo FORBIDDEN_MOUNT >&2; return 91; }
umount() { echo FORBIDDEN_UMOUNT >&2; return 91; }
systemctl() { echo SYSTEMCTL_INTERCEPTED; }
systemd-run() { echo RESTART_INTERCEPTED; }
grep() { if [ "$1" = -aq ]; then [ "$BOOT" = 1 ]; else command grep "$@"; fi; }
'''
    return subprocess.run(['bash', '-c', prefix + body, 'fixture', str(repo), sys.executable],
                          env={**os.environ, 'PYTHONPATH': str(mw.parent),
                               'FAIL_SECOND': str(int(fail_second)),
                               'TRUECLOUD_REAPPLY': str(int(reapply)), 'BOOT': str(int(boot)),
                               'PYTHONDONTWRITEBYTECODE': '1'},
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize('body', ['return None', 'raise RuntimeError("unsupported")',
                                  'return "native", {}'])
@pytest.mark.parametrize('verified', [True, False])
def test_unknown_b2_override_never_retires(tmp_path, body, verified):
    repo, mw, _ = fixture(tmp_path, '25')
    # Discovery imports the actual fixture B2 module in its isolated subprocess;
    # replace only its dependency with an inert temporary stub, not upstream code.
    (mw / 'rclone/base.py').write_text('class BaseRcloneRemote:\n    pass\n')
    b2 = mw / 'rclone/remote/b2.py'
    b2.write_text(b2.read_text() + f'\n    def get_restic_config(self, cloud_backup):\n        {body}\n')
    # Prove this fixture class really imports in the shell's Python environment.
    # Do not confuse a swallowed ImportError with conservative native detection,
    # and never execute a provider method to test retirement.
    control = subprocess.run(
        [sys.executable, '-c',
         'from middlewared.rclone.remote.b2 import B2RcloneRemote; '
         'assert "get_restic_config" in B2RcloneRemote.__dict__; print("B2_IMPORTED")'],
        env={**os.environ, 'PYTHONPATH': str(mw.parent), 'PYTHONDONTWRITEBYTECODE': '1'},
        capture_output=True, text=True, timeout=10)
    assert control.returncode == 0, control.stdout + control.stderr
    assert control.stdout.strip() == 'B2_IMPORTED'
    if not verified:
        restic = mw / 'plugins/cloud_backup/restic.py'
        source = restic.read_text()
        assert 'env["RESTIC_PASSWORD"] = cloud_backup["password"]' in source
        restic.write_text(source.replace('env["RESTIC_PASSWORD"] = cloud_backup["password"]',
                                         'env["OTHER_PASSWORD"] = cloud_backup["password"]'))
    result = run_apply(repo, mw)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (repo / 'disabled').exists(), result.stdout + result.stderr


@pytest.mark.parametrize('layout,b2', [('2410', 'rclone/remote/b2.py'),
                                      ('2504', 'rclone/remote/b2.py'),
                                      ('25', 'rclone/remote/b2.py'),
                                      ('master', 'plugins/cloud/rclone/remote/b2.py')])
def test_actual_discovery_and_unknown_reapply(tmp_path, layout, b2):
    repo, mw, bundle = fixture(tmp_path, layout)
    result = run_apply(repo, mw)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / '.mw_dir').read_text().strip() == str(mw)
    assert '# TRUECLOUD_PATCH' in (mw / b2).read_text()
    assert '# TRUECLOUD_PATCH' in (mw / 'plugins/cloud_backup/restic.py').read_text()
    assert (repo / 'patch/ui-called').exists()
    assert 'RESTART_INTERCEPTED' in result.stdout
    # Simulate a changed upstream registry and an old block at the other path.
    other = mw / ('rclone/remote/b2.py' if layout == 'master' else 'plugins/cloud/rclone/remote/b2.py')
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text('stock = True\n# TRUECLOUD_PATCH\nstale = True\n')
    (mw / 'plugins/cloud/remotes.py').write_text('unknown = True\n')
    (repo / 'patch/ui-called').unlink()
    result = run_apply(repo, mw, reapply=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'unverified' in result.stdout
    assert all('# TRUECLOUD_PATCH' not in p.read_text() for p in
               (mw / b2, other, mw / 'plugins/cloud_backup/restic.py'))
    assert bundle.read_text() == 'stock UI'
    assert not (repo / 'disabled').exists()
    assert not (repo / 'patch/ui-called').exists()
    assert 'RESTART_INTERCEPTED' not in result.stdout
    assert 'that unit owns the restart' in result.stdout


@pytest.mark.parametrize('layout,b2', [('25', 'rclone/remote/b2.py'),
                                      ('master', 'plugins/cloud/rclone/remote/b2.py')])
@pytest.mark.parametrize('boot', [True, False])
def test_second_publication_failure_withdraws_ui_and_gates_restart(tmp_path, layout, b2, boot):
    repo, mw, bundle = fixture(tmp_path, layout)
    result = run_apply(repo, mw, fail_second=True, boot=boot)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'second publication injected' in result.stdout
    assert 'safe disk state requires a reload' in result.stdout
    assert '# TRUECLOUD_PATCH' not in (mw / b2).read_text()
    assert '# TRUECLOUD_PATCH' not in (mw / 'plugins/cloud_backup/restic.py').read_text()
    assert bundle.read_text() == 'stock UI'
    assert not (repo / 'patch/ui-called').exists()
    assert ('RESTART_INTERCEPTED' in result.stdout) == boot
    if not boot:
        assert 'old wrappers may still be active' in result.stdout
