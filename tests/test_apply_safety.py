"""Execute the shipped backend/preflight with isolated files and fault injection."""
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from test_apply_blocks import APPLY_SH, heredoc_source, run_preflight, _mod

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'patch'))
import mw_patch


@pytest.mark.parametrize('bad', [None, {}, {'ok': True}, _mod(unknown=['syntax']), 'bad',
                                  {'ok': True, 'unknown': '', 'problems': []},
                                  {'ok': True, 'unknown': False, 'problems': None}])
def test_uncertain_contract_is_not_ok(bad, tmp_path):
    assert run_preflight({'providers': bad, 'nested': _mod()}, tmp_path)[:2] == ['unknown', 'ok']


def backend(tmp_path, monkeypatch, failure=None, repeated=False, providers=True, nested=True,
            rollback_failure=False):
    mw = tmp_path / 'middlewared'
    from upstream_fixture import tree
    for rel, source_text in tree('25').items():
        path = mw / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source_text)
    # Keep the safety fixture's public ordering: B2, restic, then nested files.
    paths = [mw.joinpath(*p) for p in
             [mw_patch.PROVIDER_RELPATHS[0], mw_patch.PROVIDER_RELPATHS[-1]] + mw_patch.NESTED_RELPATHS]
    helper = mw.joinpath(*mw_patch.NESTED_MODULE)
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        if repeated:
            p.write_text(p.read_text() + '\n# TRUECLOUD_PATCH\nold = True\n')
    helper.write_text('old = True\n') if repeated else None
    source = tmp_path / 'patch' / 'truecloud_nested.py'
    source.parent.mkdir()
    source.write_text('new = True\n')
    monkeypatch.setattr(sys, 'argv', ['apply', str(paths[0]), str(paths[1]), str(tmp_path / 'status.json'),
                                    str(helper.parent), str(paths[3]), str(source),
                                    str(int(providers)), str(int(nested)), '1', 'no'])
    monkeypatch.setitem(sys.modules, 'compat', types.SimpleNamespace(async_flavour_tree=lambda _: True))
    if rollback_failure:
        def fail_unpatch(path):
            raise OSError('injected rollback failure')
        monkeypatch.setattr(mw_patch, 'unpatch_file', fail_unpatch)
    original = os.replace
    hit = []

    def fail_once(src, dst):
        if Path(dst).name == failure and not hit:
            hit.append(dst)
            raise OSError('injected publication failure')
        return original(src, dst)

    monkeypatch.setattr(os, 'replace', fail_once)
    with pytest.raises(SystemExit) as exit_info:
        exec(compile(heredoc_source(), 'apply.sh:backend', 'exec'), {})
    return paths, helper, exit_info.value.code, hit


@pytest.mark.parametrize('repeated', [False, True])
@pytest.mark.parametrize('failure', ['b2.py', 'restic.py'])
def test_provider_failure_rolls_back_whole_feature(tmp_path, monkeypatch, repeated, failure):
    paths, helper, code, hit = backend(tmp_path, monkeypatch, failure, repeated)
    assert hit
    assert code != 0
    assert all('TRUECLOUD_PATCH' not in p.read_text() for p in paths[:2])
    assert helper.exists()  # independent nested feature succeeds


@pytest.mark.parametrize('repeated', [False, True])
@pytest.mark.parametrize('restore_fails', [False, True])
def test_provider_rollback_prevents_ui_activation(tmp_path, monkeypatch, repeated, restore_fails):
    _, _, code, hit = backend(tmp_path, monkeypatch, 'b2.py', repeated)
    assert hit
    bundle = tmp_path / 'main.js'
    backup = tmp_path / 'main.js.pre-truecloud-patch'
    bundle.write_text('patched' if repeated else 'stock')
    if repeated:
        backup.write_text('stock')
    shell = Path(APPLY_SH).read_text()
    restore_ui = shell[shell.index('_tc_restore_provider_ui()'):shell.index('_tc_unmount_overlays()')]
    section = restore_ui + shell[shell.index('# ── Step 1: backend'):shell.index('# ── Step 3:')]
    script = '''SITE_PKG="$1"
_MW_DIR="$1"
PATCH_DIR="$1"
PYTHON=fixture_python
_providers_needed=1
_nested_needed=1
_NESTED_ENABLED=1
_tc_native_nested=no
_tc_native_b2=no
_ensure_writable() { return 0; }
fixture_python() {
    if [ "$1" = "-" ]; then return "$FIXTURE_RC"; fi
    echo UNEXPECTED_UI_ACTIVATION
}
find() { if [ -f "$PATCH_DIR/main.js.pre-truecloud-patch" ]; then
    printf '%s\\0' "$PATCH_DIR/main.js.pre-truecloud-patch"; fi; }
''' + ('mv() { return 1; }\n' if restore_fails else '') + section
    result = subprocess.run(['bash', '-c', script, 'fixture', str(tmp_path)],
                            env={**os.environ, 'FIXTURE_RC': str(code)},
                            capture_output=True, text=True)
    assert 'UNEXPECTED_UI_ACTIVATION' not in result.stdout
    if repeated and restore_fails:
        assert result.returncode != 0
        assert 'manual recovery' in result.stdout
        assert backup.read_text() == 'stock'
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert bundle.read_text() == 'stock'


@pytest.mark.parametrize('repeated', [False, True])
@pytest.mark.parametrize('failure', ['_truecloud_nested.py', 'snapshot.py', 'sync.py', 'crud.py'])
def test_nested_failure_disables_helper_and_restores_guard(tmp_path, monkeypatch, repeated, failure):
    paths, helper, code, hit = backend(tmp_path, monkeypatch, failure, repeated)
    assert hit
    assert code != 0
    assert not helper.exists()
    assert all('TRUECLOUD_PATCH' not in p.read_text() for p in paths[2:])
    assert all('TRUECLOUD_PATCH' in p.read_text() for p in paths[:2])


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize(('failure', 'providers', 'nested'), [
    ('b2.py', True, False), ('crud.py', False, True), (None, False, False),
])
def test_repeated_cleanup_reaches_shell_restart_path(
    tmp_path, monkeypatch, failure, providers, nested, manual
):
    paths, helper, code, hit = backend(
        tmp_path, monkeypatch, failure, repeated=True, providers=providers, nested=nested
    )
    assert bool(hit) == (failure is not None)
    assert all('TRUECLOUD_PATCH' not in p.read_text() for p in paths)
    assert not helper.exists()
    shell = Path(APPLY_SH).read_text()
    backend_section = shell[shell.index('# ── Step 1: backend'):shell.index('# ── Step 2:')]
    restart_section = shell[shell.index('echo "--- deferred restart ---"'):]
    script = '''SITE_PKG="$1"
_MW_DIR="$1"
PATCH_DIR="$1"
PYTHON=fixture_backend
_providers_needed=1
_nested_needed=1
_NESTED_ENABLED=1
_tc_native_nested=no
_fixture_rc="$2"
_ensure_writable() { return 0; }
fixture_backend() { return "$_fixture_rc"; }
grep() { return "$3"; }
systemctl() { echo UNEXPECTED_SYSTEMCTL; }
systemd-run() { echo RESTART_SCHEDULED; }
'''.replace('return "$3"', f'return {int(manual)}') + backend_section + restart_section
    result = subprocess.run(['bash', '-c', script, 'fixture', str(tmp_path), str(code)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    if manual:
        assert 'RESTART_SCHEDULED' not in result.stdout
        assert 'UNEXPECTED_SYSTEMCTL' not in result.stdout
        assert 'systemctl restart middlewared' in result.stdout
        assert 'old wrappers may still be active' in result.stdout
    else:
        assert 'RESTART_SCHEDULED' in result.stdout


def test_skips_remove_prior_features(tmp_path, monkeypatch):
    paths, helper, code, _ = backend(tmp_path, monkeypatch, repeated=True, providers=False, nested=False)
    assert code == 0
    assert not helper.exists()
    assert all('TRUECLOUD_PATCH' not in p.read_text() for p in paths)


@pytest.mark.parametrize('failure', ['b2.py', 'crud.py'])
def test_rollback_failure_reports_manual_recovery(tmp_path, monkeypatch, capsys, failure):
    _, _, code, _ = backend(tmp_path, monkeypatch, failure, True, rollback_failure=True)
    assert code == 3
    assert 'rollback failed; manual recovery required' in capsys.readouterr().out


@pytest.mark.parametrize('operation', ['patch', 'unpatch'])
def test_failed_flush_retains_bytes_mode_and_cleans_temp(tmp_path, monkeypatch, operation):
    p = tmp_path / 'module.py'
    original = b'stock = True\n\n# TRUECLOUD_PATCH\nold = True\n'
    p.write_bytes(original)
    p.chmod(0o640)

    def fail_sync(fd):
        raise OSError('disk full')

    monkeypatch.setattr(os, 'fsync', fail_sync)
    with pytest.raises(OSError, match='disk full'):
        if operation == 'patch':
            mw_patch.patch_file(p, '\n# TRUECLOUD_PATCH\nnew = True\n')
        else:
            mw_patch.unpatch_file(p)
    assert p.read_bytes() == original
    assert p.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [p]


@pytest.mark.parametrize('checker', ['raise RuntimeError("checker crashed")',
                                    'return None',
                                    'return {"providers": {"ok": True, "unknown": ["syntax"]}}'])
def test_real_shell_uncertainty_removes_stale_without_retirement(tmp_path, checker):
    import shutil
    repo = tmp_path / 'repo'
    (repo / 'tools').mkdir(parents=True)
    (repo / 'patch').mkdir()
    shutil.copyfile(mw_patch.__file__, repo / 'patch' / 'mw_patch.py')
    shutil.copyfile(Path(mw_patch.__file__).with_name('upstream_contract.py'),
                    repo / 'patch' / 'upstream_contract.py')
    (repo / 'tools' / 'compat.py').write_text('def check_tree(path):\n    ' + checker + '\n')
    mw = tmp_path / 'middlewared'
    paths = [mw.joinpath(*p) for p in mw_patch.PROVIDER_RELPATHS + mw_patch.NESTED_RELPATHS]
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('stock = True\n\n# TRUECLOUD_PATCH\nold = True\n')
    helper = mw.joinpath(*mw_patch.NESTED_MODULE)
    helper.write_text('old = True\n')
    shell = Path(APPLY_SH).read_text()
    section = shell[shell.index('# ── compatibility preflight'):shell.index('# ── Step 1:')]
    script = '''PATCH_DIR="$1"
_MW_DIR="$2"
SITE_PKG="$2"
PYTHON="$3"
_NESTED_ENABLED=1
_tc_native_b2=no
_tc_native_nested=no
_ensure_writable() { return 0; }
mount() { return 0; }
umount() { return 0; }
''' + section + '\necho REACHED_BACKEND_AND_RESTART_PATH\n'
    result = subprocess.run(['bash', '-c', script, 'fixture', str(repo), str(mw), sys.executable],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'REACHED_BACKEND_AND_RESTART_PATH' in result.stdout
    if 'checker crashed' in checker:
        import json
        evidence = json.loads((repo / 'incompatible.json').read_text())
        assert 'checker crashed' in str(evidence)
    assert 'unverified' in result.stdout
    assert not (repo / 'disabled').exists()
    assert not helper.exists()
    assert all('TRUECLOUD_PATCH' not in p.read_text() for p in paths)


def test_native_retirement_reloads_after_removing_stale_wrappers(tmp_path):
    import shutil
    repo = tmp_path / 'repo'
    (repo / 'patch').mkdir(parents=True)
    shutil.copyfile(mw_patch.__file__, repo / 'patch' / 'mw_patch.py')
    shutil.copyfile(Path(mw_patch.__file__).with_name('upstream_contract.py'),
                    repo / 'patch' / 'upstream_contract.py')
    mw = tmp_path / 'middlewared'
    paths = [mw.joinpath(*p) for p in mw_patch.PROVIDER_RELPATHS + mw_patch.NESTED_RELPATHS]
    for p in paths:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('stock = True\n\n# TRUECLOUD_PATCH\nold = True\n')
    helper = mw.joinpath(*mw_patch.NESTED_MODULE)
    helper.write_text('old = True\n')
    shell = Path(APPLY_SH).read_text()
    section = shell[shell.index('# ── compatibility preflight'):shell.index('# ── Step 1:')]
    script = '''PATCH_DIR="$1"
_MW_DIR="$2"
SITE_PKG="$2"
PYTHON="$3"
_NESTED_ENABLED=1
_tc_native_b2=yes
_tc_native_nested=yes
_ensure_writable() { return 0; }
mount() { return 0; }
umount() { return 0; }
systemctl() { return 0; }
systemd-run() { echo RESTART_SCHEDULED; }
find() { return 0; }  # No host UI files belong to this isolated fixture.
''' + section
    result = subprocess.run(['bash', '-c', script, 'fixture', str(repo), str(mw), sys.executable],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not helper.exists()
    assert all('TRUECLOUD_PATCH' not in p.read_text() for p in paths)
    assert (repo / 'disabled').exists()
    assert 'RESTART_SCHEDULED' in result.stdout


def test_native_source_uncertainty_is_not_positive_evidence(tmp_path):
    mw = tmp_path / 'middlewared'
    for rel in ['', 'rclone', 'rclone/remote', 'plugins', 'plugins/cloud']:
        package = mw / rel
        package.mkdir(parents=True, exist_ok=True)
        (package / '__init__.py').write_text('')
    (mw / 'rclone/remote/b2.py').write_text(
        'class B2RcloneRemote:\n    get_restic_config = staticmethod(len)\n')
    (mw / 'plugins/cloud/crud.py').write_text('"""Reworded validation, not native traversal."""\n')
    shell = Path(APPLY_SH).read_text()
    section = shell[shell.index('_tc_info=$('):shell.index('# Record the resolved middlewared')]
    result = subprocess.run(['bash', '-c', 'PYTHON="$1"\n' + section +
                             '\nprintf "%s\\n" "$_tc_native_b2" "$_tc_native_nested"',
                             'fixture', sys.executable], env={**os.environ, 'PYTHONPATH': str(tmp_path)},
                            capture_output=True, text=True)
    assert result.returncode == 0
    assert result.stdout.splitlines() == ['no', 'unknown']


def test_unpatch_read_failure_is_not_success(tmp_path, monkeypatch):
    p = tmp_path / 'module.py'
    p.mkdir()
    with pytest.raises(OSError):
        mw_patch.unpatch_file(p)


def test_revert_reports_helper_removal_failure(tmp_path, monkeypatch):
    helper = tmp_path.joinpath(*mw_patch.NESTED_MODULE)
    helper.mkdir(parents=True)
    with pytest.raises(OSError):
        mw_patch.revert_nested(tmp_path)
