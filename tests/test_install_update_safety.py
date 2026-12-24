"""Execute shipped entry points in isolated git trees; never contact services.

Regressions catch checkout/install on dry runs, interpolated JSON, incomplete
path conflict detection, and destructive rollback-history publication.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which('git')
PYTHON = shutil.which('python3')


def run(args, cwd, env=None):
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)


def git(repo, *args):
    result = run([GIT, *args], repo)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def executable(path, source):
    path.write_text(source)
    path.chmod(0o755)


@pytest.fixture
def deployment(tmp_path):
    repo = tmp_path / 'deployment'
    repo.mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable(bin_dir / 'id', '#!/bin/sh\necho 0\n')
    executable(bin_dir / 'chown', '#!/bin/sh\nexit 0\n')
    env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}')
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    git(repo, 'config', 'user.name', 'Fixture')
    (repo / 'update.sh').write_text((ROOT / 'update.sh').read_text())
    (repo / 'install.sh').write_text('echo installed >> installed.log\n')
    (repo / '.gitignore').write_text('.update_previous\ninstalled.log\nignored*\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'fixture base')
    prior = git(repo, 'rev-parse', 'HEAD')
    (repo / 'revision').write_text('new\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'fixture target')
    target = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'checkout', '-q', '--detach', prior)
    git(repo, 'remote', 'add', 'origin', str(repo))
    (repo / '.update_previous').write_bytes(b'older rollback history\n')
    return repo, bin_dir, env, prior, target


def update(deployment, *args):
    repo, _, env, _, _ = deployment
    return run(['bash', 'update.sh', *args], repo, env)


def test_rollback_check_does_not_checkout_install_or_change_history(deployment):
    repo, _, _, prior, target = deployment
    history = (target + '\n').encode()
    (repo / '.update_previous').write_bytes(history)
    result = update(deployment, '--rollback', '--check')
    assert result.returncode == 0, result.stderr
    assert git(repo, 'rev-parse', 'HEAD') == prior
    assert not (repo / 'installed.log').exists()
    assert (repo / '.update_previous').read_bytes() == history
    assert target in result.stdout


@pytest.fixture
def nas(tmp_path):
    """PATH with a fake TrueNAS: /mnt-like pools, midclt, findmnt and systemctl."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    state = {'hooks': [], 'jobs': [], 'pools': [], 'boot': 'boot-pool'}
    executable(bin_dir / 'id', '#!/bin/sh\necho 0\n')
    executable(bin_dir / 'systemctl', f'#!/bin/sh\necho "$@" >> "{tmp_path}/systemctl.log"\n')
    executable(bin_dir / 'findmnt', '#!/bin/sh\n[ "$2" = SOURCE ] && echo "${FAKE_SOURCE:-tank/apps}" || echo zfs\n')
    executable(bin_dir / 'midclt', f'''#!{PYTHON}
import json, sys
from pathlib import Path
state = json.loads(Path({str(tmp_path / 'state.json')!r}).read_text())
method = sys.argv[2]
if method == 'system.version': print('TrueNAS-25.10.4')
elif method == 'boot.pool_name': print(state['boot'])
elif method == 'pool.query': print(json.dumps(state['pools']))
elif method == 'core.get_jobs': print(json.dumps(state['jobs']))
elif method == 'initshutdownscript.query': print(json.dumps(state['hooks']))
elif method in ('initshutdownscript.create', 'initshutdownscript.update'):
    Path({str(tmp_path / 'registered.json')!r}).write_text(json.dumps(json.loads(sys.argv[-1])))
''')

    def install(repo, *args, stdin=None, **env):
        (tmp_path / 'state.json').write_text(json.dumps(state))
        command = ['bash', '-s', '--', *args] if stdin else ['bash', 'install.sh', *args]
        return subprocess.run(command, cwd=repo, input=stdin, capture_output=True, text=True,
                              env=dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', **env))
    return state, install


def checkout(path):
    (path / 'patch').mkdir(parents=True)
    shutil.copy(ROOT / 'install.sh', path / 'install.sh')
    shutil.copy(ROOT / 'patch/active_jobs.sh', path / 'patch/active_jobs.sh')
    (path / 'patch/apply.sh').write_text('exit 0\n')
    return path


@pytest.mark.parametrize('existing', [False, True])
def test_installer_serializes_exact_script_path(tmp_path, nas, existing):
    state, install = nas
    repo = checkout(tmp_path / 'patch"copy\\backslash')
    if existing:
        state['hooks'] = [{'id': 7, 'comment': 'TrueCloud provider patch (S3/B2)'}]
    result = install(repo)
    assert result.returncode == 0, result.stderr
    payload = json.loads((tmp_path / 'registered.json').read_text())
    assert payload['script'] == str(repo / 'patch/apply.sh')
    assert payload['enabled'] is True
    assert payload['timeout'] == 120


def test_installer_refuses_the_boot_pool(tmp_path, nas):
    _, install = nas
    result = install(checkout(tmp_path / 'repo'), FAKE_SOURCE='boot-pool/ROOT/25.10.7/home')
    assert result.returncode != 0
    assert 'not on a data pool' in result.stderr
    assert not (tmp_path / 'registered.json').exists()


def test_installer_refuses_to_kill_a_running_backup_unless_forced(tmp_path, nas):
    state, install = nas
    repo = checkout(tmp_path / 'repo')
    state['jobs'] = [{'id': 9, 'method': 'cloud_backup.sync', 'state': 'RUNNING'}]
    result = install(repo)
    assert result.returncode != 0
    assert 'cloud_backup.sync (job 9' in result.stderr
    assert not (tmp_path / 'registered.json').exists()
    assert not (tmp_path / 'systemctl.log').exists()
    assert install(repo, '--force').returncode == 0
    state['jobs'] = [{'id': 10, 'method': 'pool.scrub.scrub', 'state': 'RUNNING'}]
    assert install(repo).returncode == 0


def test_piped_installer_puts_the_newest_release_on_the_pool(tmp_path, nas):
    state, install = nas
    source = checkout(tmp_path / 'source')
    git(source, 'init', '-q')
    git(source, 'config', 'user.email', 'fixture@example.invalid')
    git(source, 'config', 'user.name', 'Fixture')
    (source / 'install.sh').write_text('echo "installed from $(dirname "$0") with $*"\n')
    git(source, 'add', '.')
    git(source, 'commit', '-qm', 'release')
    for tag in ('v0.9.0', 'v0.10.0', 'v0.11.0-rc1'):
        git(source, 'tag', tag)
    for name in ('tank', 'tap'):
        (tmp_path / name).mkdir()
        state['pools'].append({'name': name, 'path': str(tmp_path / name)})
    script = (ROOT / 'install.sh').read_text()
    target = tmp_path / 'tap/truenas-truecloud-patch'

    def pipe(*args):
        return install(tmp_path, *args, stdin=script, TRUECLOUD_REPO=str(source))

    assert 'no mounted pool' in pipe('--pool', 'nope').stderr
    result = pipe('--pool', 'tap', '--enable-nested-snapshots')
    assert result.returncode == 0, result.stderr
    assert 'Installing v0.10.0' in result.stdout
    assert f'installed from {target} with --enable-nested-snapshots' in result.stdout

    state['hooks'] = [{'id': 7, 'comment': 'TrueCloud provider patch (S3/B2)',
                       'script': f'{target}/patch/apply.sh'}]
    result = pipe()
    assert result.returncode != 0
    assert f'bash {target}/update.sh' in result.stderr


def test_update_refuses_before_checkout_while_a_backup_runs(deployment):
    repo, bin_dir, _, prior, target = deployment
    (repo / 'patch').mkdir()
    shutil.copy(ROOT / 'patch/active_jobs.sh', repo / 'patch/active_jobs.sh')
    executable(bin_dir / 'midclt',
               '#!/bin/sh\necho \'[{"id": 9, "method": "cloud_backup.sync", "state": "RUNNING"}]\'\n')
    result = update(deployment, '--to', target, '--yes')
    assert result.returncode != 0
    assert 'cloud_backup.sync' in result.stderr
    assert git(repo, 'rev-parse', 'HEAD') == prior
    assert update(deployment, '--to', target, '--yes', '--force').returncode == 0
    assert git(repo, 'rev-parse', 'HEAD') == target


def test_update_follows_a_tag_that_moved_upstream(deployment, tmp_path):
    repo, _, _, prior, target = deployment
    upstream = tmp_path / 'upstream'
    git(tmp_path, 'clone', '-q', str(repo), str(upstream))
    git(upstream, 'tag', 'v0.1.0', target)
    git(repo, 'tag', 'v0.1.0', prior)
    git(repo, 'remote', 'set-url', 'origin', str(upstream))
    result = update(deployment, '--yes')
    assert result.returncode == 0, result.stderr
    assert git(repo, 'rev-parse', 'HEAD') == target


def test_update_reports_a_failed_fetch(deployment, tmp_path):
    repo, _, _, prior, _ = deployment
    git(repo, 'remote', 'set-url', 'origin', str(tmp_path / 'missing'))
    result = update(deployment, '--yes')
    assert result.returncode != 0
    assert 'Nothing was changed' in result.stderr
    assert git(repo, 'rev-parse', 'HEAD') == prior


def test_update_works_on_a_checkout_owned_by_another_user(deployment):
    repo, _, env, _, target = deployment
    # git's own test hook for "someone else owns this repository". --rollback does not
    # fetch: this fixture's remote is a local path, which git checks separately.
    (repo / '.update_previous').write_text(target + '\n')
    result = run(['bash', 'update.sh', '--rollback', '--check'], repo,
                 dict(env, GIT_TEST_ASSUME_DIFFERENT_OWNER='1'))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('shape', ['exact', 'ancestor', 'descendant', 'ignored', 'ignored-ancestor', 'ignored-descendant'])
def test_update_refuses_hierarchical_and_ignored_blockers(deployment, shape):
    repo, bin_dir, _, prior, _ = deployment
    name = 'ignored' if shape.startswith('ignored') else 'collision'
    tracked = name + '/new.sh' if shape.endswith('ancestor') else name
    path = repo / tracked
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('tracked target\n')
    git(repo, 'add', '-f', tracked)
    git(repo, 'commit', '-qm', 'target collision')
    target = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'checkout', '-q', '--detach', prior)
    blocker = repo / (name + '/local' if shape.endswith('descendant') else name)
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text('local data\n')
    history = (repo / '.update_previous').read_bytes()
    checkout_log = repo.parent / 'checkout-attempts'
    executable(bin_dir / 'git', f'''#!/bin/bash
if [ "$1" = checkout ]; then echo attempted >> '{checkout_log}'; fi
exec {GIT} "$@"
''')
    result = update(deployment, '--to', target, '--yes')
    assert result.returncode != 0
    assert 'untracked' in result.stderr
    assert not checkout_log.exists()
    assert git(repo, 'rev-parse', 'HEAD') == prior
    assert blocker.read_text() == 'local data\n'
    assert (repo / '.update_previous').read_bytes() == history
    assert not (repo / 'installed.log').exists()


def test_checkout_failure_keeps_history(deployment):
    repo, bin_dir, _, prior, target = deployment
    executable(bin_dir / 'git', f'''#!/bin/bash
if [ "$1" = checkout ]; then echo 'injected checkout failure' >&2; exit 1; fi
exec {GIT} "$@"
''')
    history = (repo / '.update_previous').read_bytes()
    result = update(deployment, '--to', target, '--yes')
    assert result.returncode != 0
    assert git(repo, 'rev-parse', 'HEAD') == prior
    assert (repo / '.update_previous').read_bytes() == history
    assert not (repo / 'installed.log').exists()


@pytest.mark.parametrize('fault', ['write', 'replace'])
def test_history_publication_failure_reports_moved_checkout(deployment, fault):
    repo, bin_dir, _, prior, target = deployment
    # Inject at Python's actual file publication boundary, not a production flag.
    hooks = repo.parent / 'hooks'
    hooks.mkdir()
    (hooks / 'sitecustomize.py').write_text(f'''
import os
import tempfile
if {fault!r} == 'write':
    original = tempfile.NamedTemporaryFile
    class FailingWrite:
        def __init__(self, stream): self.stream = stream
        def __getattr__(self, name): return getattr(self.stream, name)
        def __enter__(self): return self
        def __exit__(self, *args): return self.stream.__exit__(*args)
        def write(self, data):
            self.stream.write(data[:4])
            raise OSError('injected disk full after partial write')
    def fail(*args, **kwargs): return FailingWrite(original(*args, **kwargs))
    tempfile.NamedTemporaryFile = fail
else:
    def fail(*args, **kwargs): raise OSError('injected replace failure')
    os.replace = fail
''')
    executable(bin_dir / 'python3', f'#!/bin/sh\nPYTHONPATH="{hooks}" exec {PYTHON} "$@"\n')
    history = (repo / '.update_previous').read_bytes()
    result = update(deployment, '--to', target, '--yes')
    assert result.returncode != 0
    assert git(repo, 'rev-parse', 'HEAD') == target
    assert (repo / '.update_previous').read_bytes() == history
    assert not (repo / 'installed.log').exists()
    assert prior in result.stderr
    assert 'checkout' in result.stderr and '--detach' in result.stderr
    assert 'install.sh' in result.stderr
    assert not list(repo.glob('.update_previous.*'))


def test_normal_update_and_rollback_preserve_unrelated_files(deployment):
    repo, _, _, prior, target = deployment
    (repo / 'unrelated').write_text('keep me')
    result = update(deployment, '--to', target, '--yes')
    assert result.returncode == 0, result.stderr
    assert git(repo, 'rev-parse', 'HEAD') == target
    assert (repo / '.update_previous').read_text() == prior + '\n'
    assert (repo / 'installed.log').read_text() == 'installed\n'
    result = update(deployment, '--rollback')
    assert result.returncode == 0, result.stderr
    assert git(repo, 'rev-parse', 'HEAD') == prior
    assert (repo / 'installed.log').read_text() == 'installed\ninstalled\n'
    assert (repo / 'unrelated').read_text() == 'keep me'


class TestInstallDoesNotDirtyTheCheckout:
    """install.sh chmod +x's scripts. If git records them as 100644, that chmod is a
    TRACKED MODIFICATION -- and update.sh refuses to run over a dirty tree.

    So installing once permanently blocked updating, for every user, with a message
    telling them to `git checkout -- .` (which would just undo the exec bit and let
    the next install re-dirty it). Found on a real box that had been stuck on an old
    version for exactly this reason.

    Every script install.sh makes executable must already be executable in git.
    """

    def test_every_chmodded_script_is_already_executable_in_git(self):
        import re

        with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as fh:
            m = re.search(r"^for _exe in (.+?); do", fh.read(), re.M)
        assert m, "could not find install.sh's chmod loop"
        scripts = m.group(1).split()

        out = subprocess.run(
            ["git", "ls-files", "-s", *scripts],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout

        not_exec = [
            line.split("\t")[-1] for line in out.strip().splitlines()
            if not line.startswith("100755")
        ]
        assert not not_exec, (
            "install.sh chmod +x's these, but git records them as non-executable — "
            "so installing dirties the checkout and update.sh then refuses to run:\n  "
            + "\n  ".join(not_exec)
        )


@pytest.fixture
def installed(tmp_path):
    """A whole checkout with stubbed system commands; `log` records what ran."""
    repo, bin_dir, log = tmp_path / 'repo', tmp_path / 'bin', tmp_path / 'log'
    (repo / 'patch').mkdir(parents=True)
    bin_dir.mkdir()
    for name in ('uninstall.sh', 'recover.sh', 'patch/active_jobs.sh', 'patch/nested_tasks.sh'):
        shutil.copy(ROOT / name, repo / name)
    (repo / 'patch/truecloud_nested.py').write_text(
        'import sys\nif sys.argv[1] == "nested-tasks": print("  task 5: /mnt/tank")\n')
    (repo / 'patch/mw_patch.py').write_text('import os, sys; sys.exit(int(os.environ.get("REVERT_RC", 0)))\n')
    (repo / 'nested_snapshots_enabled').touch()
    for name, body in {
        'id': 'echo 0', 'mount': 'true', 'find': 'true',
        'systemctl': f'echo "systemctl $@" >> {log}',
        'midclt': f'echo "midclt $@" >> {log}\n'
                  'case "$2" in *.delete) exit 1;; initshutdownscript.query)\n'
                  """echo '[{"id": 7, "comment": "TrueCloud provider patch (S3/B2)"}]';;\n"""
                  "*) echo '[]';; esac",
    }.items():
        executable(bin_dir / name, f'#!/bin/sh\n{body}\n')

    def script(name, *args, **env):
        log.write_text('')
        result = run(['bash', name, *args], repo,
                     dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}', **env))
        return result, log.read_text()
    return repo, script


def test_uninstall_refuses_while_a_task_needs_nested_snapshots(installed):
    _, script = installed
    result, log = script('uninstall.sh')
    assert result.returncode == 1
    assert 'task 5: /mnt/tank' in result.stderr
    assert 'delete' not in log and 'restart' not in log


def test_uninstall_reports_and_disables_a_boot_hook_it_cannot_remove(installed):
    repo, script = installed
    result, log = script('uninstall.sh', '--force')
    assert result.returncode == 1
    assert 'boot hook may still be registered' in result.stderr
    assert (repo / 'disabled').exists()
    assert 'restart middlewared' in log


def test_recover_does_not_restart_onto_files_it_could_not_unpatch(installed):
    _, script = installed
    result, log = script('recover.sh', REVERT_RC='1')
    assert result.returncode == 1
    assert 'restart middlewared' not in log
    result, log = script('recover.sh')
    assert result.returncode == 0
    assert 'restart middlewared' in log and 'task 5: /mnt/tank' in result.stdout


def test_update_finishes_an_interrupted_install(deployment):
    repo, _, _, prior, _ = deployment
    assert update(deployment, '--to', prior, '--yes').returncode == 0
    assert (repo / 'installed.log').read_text() == 'installed\n'
    (repo / '.installed_revision').write_text(prior + '\n')
    assert update(deployment, '--to', prior, '--yes').returncode == 0
    assert (repo / 'installed.log').read_text() == 'installed\n'
