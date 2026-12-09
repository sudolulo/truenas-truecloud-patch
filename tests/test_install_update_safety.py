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


@pytest.mark.parametrize('existing', [False, True])
def test_installer_serializes_exact_script_path(tmp_path, existing):
    repo = tmp_path / 'patch"copy\\backslash'
    (repo / 'patch').mkdir(parents=True)
    (repo / 'install.sh').write_text((ROOT / 'install.sh').read_text())
    (repo / 'patch/apply.sh').write_text('exit 0\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    executable(bin_dir / 'id', '#!/bin/sh\necho 0\n')
    executable(bin_dir / 'systemctl', '#!/bin/sh\nexit 0\n')
    executable(bin_dir / 'midclt', f'''#!{PYTHON}
import json, sys
from pathlib import Path
method = sys.argv[2]
if method == 'system.version': print('TrueNAS-25.10.4')
elif method == 'initshutdownscript.query':
    print(json.dumps([{{'id': 7, 'comment': 'TrueCloud provider patch (S3/B2)'}}] if {existing!r} else []))
elif method in ('initshutdownscript.create', 'initshutdownscript.update'):
    payload = json.loads(sys.argv[-1])
    Path('registered.json').write_text(json.dumps(payload))
''')
    env = dict(os.environ, PATH=f'{bin_dir}:{os.environ["PATH"]}')
    result = run(['bash', 'install.sh'], repo, env)
    assert result.returncode == 0, result.stderr
    payload = json.loads((repo / 'registered.json').read_text())
    assert payload['script'] == str(repo / 'patch/apply.sh')
    assert payload['enabled'] is True
    assert payload['timeout'] == 120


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
