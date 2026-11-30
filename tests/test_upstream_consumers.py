"""Executable pinned provider source, with no middleware or process imports."""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from upstream_fixture import extract_function, tree
from test_apply_blocks import extract_blocks


class Secret:
    def __init__(self, value):
        self.value = value

    def get_secret_value(self):
        return self.value

    def __str__(self):
        raise AssertionError('secret stringification')

    __repr__ = __str__


class Attributes:
    def __init__(self, bucket='bucket', folder='prefix', region=''):
        self.bucket, self.folder, self.region = bucket, folder, region

    def model_dump(self):
        return {'bucket': self.bucket, 'folder': self.folder}


def b2_remote():
    sources = tree('master')
    base_source = sources['plugins/cloud/rclone/base.py']
    base = type('Base', (), {'__init__': extract_function(base_source, 'BaseRcloneRemote.__init__', {})})
    # Execute only the pinned class's methods and literal attributes, never imports.
    from patch.upstream_contract import parse_contract_source
    import ast
    node = parse_contract_source(sources['plugins/cloud/rclone/remote/b2.py'], 'b2.py').body[-1]
    members = {'__init__': base.__init__}
    for item in node.body:
        if isinstance(item, ast.Assign) and isinstance(item.value, ast.Constant):
            members[item.targets[0].id] = item.value.value
        elif isinstance(item, ast.FunctionDef):
            members[item.name] = extract_function(sources['plugins/cloud/rclone/remote/b2.py'],
                                                 'B2RcloneRemote.' + item.name, {})
    cls = type('B2RcloneRemote', (base,), members)
    exec(extract_blocks()['B2_TYPED'], {'B2RcloneRemote': cls})
    middleware = object()
    remote = cls(middleware)
    assert remote.middleware is middleware
    return remote


@dataclass
class Config:
    cmd: list
    env: dict
    extra: str = 'preserved'


def config_namespace(remote, provider_type='B2'):
    sources = tree('master')
    path = extract_function(sources['plugins/cloud/path.py'], 'get_remote_path', {})

    def validate(actual_remote, values):
        assert actual_remote is remote
        assert set(values) == {'bucket', 'folder'}
        return Attributes(**values)

    original = extract_function(sources['plugins/cloud_backup/restic.py'], 'get_restic_config', {
        'REMOTES': {provider_type: remote}, 'validate_task_attributes': validate,
        'get_remote_path': path, 'ResticConfig': Config,
    })
    results = []

    def counted(entry, credentials):
        result = original(entry, credentials)
        results.append(result)
        return result

    ns = {'get_restic_config': counted}
    exec(extract_blocks()['RESTIC_TYPED'], ns)
    return ns, results


@pytest.mark.parametrize('layout', ['master', '25'])
@pytest.mark.parametrize('fail_publication', [False, True])
def test_layout_shared_apply_revert_and_health(tmp_path, layout, fail_publication):
    import os
    import subprocess
    import sys
    from pathlib import Path
    from test_apply_blocks import heredoc_source
    from patch.upstream_contract import PROVIDER_LAYOUTS
    mw = tmp_path / 'middlewared'
    for rel, source in tree(layout).items():
        path = mw / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    (mw / 'alert/source').mkdir(parents=True)
    patch = Path(__file__).resolve().parents[1] / 'patch'
    args = [sys.executable, '-', str(mw / 'rclone/remote/b2.py'),
            str(mw / 'plugins/cloud_backup/restic.py'), str(tmp_path / 'status.json'),
            str(mw / 'plugins/cloud'), str(mw / 'plugins/cloud_backup/sync.py'),
            str(patch / 'truecloud_nested.py'), '1', '0', '0', 'no']
    source = heredoc_source()
    if fail_publication:
        source = (f'import sys; sys.path.append({str(patch)!r})\n'
                  'import mw_patch\n'
                  '_real_write = mw_patch._atomic_write\n'
                  'def fail_second(path, content):\n'
                  '    if path.endswith("restic.py") and "TRUECLOUD_PATCH" in content:\n'
                  '        raise OSError("injected second publication failure")\n'
                  '    return _real_write(path, content)\n'
                  'mw_patch._atomic_write = fail_second\n') + source
    result = subprocess.run(args, input=source, text=True, capture_output=True,
                            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    if fail_publication:
        assert result.returncode == 4, result.stdout + result.stderr
        assert 'injected second publication failure' in result.stdout
        assert all('# TRUECLOUD_PATCH' not in (mw / item.b2_relpath).read_text()
                   for item in PROVIDER_LAYOUTS if (mw / item.b2_relpath).exists())
        assert '# TRUECLOUD_PATCH' not in (mw / 'plugins/cloud_backup/restic.py').read_text()
        return
    assert result.returncode == 0, result.stdout + result.stderr
    selected = PROVIDER_LAYOUTS[layout == 'master']
    assert '# TRUECLOUD_PATCH' in (mw / selected.b2_relpath).read_text()
    if layout == 'master':
        assert 'credentials.account.get_secret_value()' in (mw / selected.b2_relpath).read_text()
    # Unknown registry/profile must remove old blocks in both locations.
    other = PROVIDER_LAYOUTS[layout != 'master']
    stale = mw / other.b2_relpath
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text('stock = True\n# TRUECLOUD_PATCH\nstale = True\n')
    (mw / 'plugins/cloud/remotes.py').write_text('unknown = True\n')
    result = subprocess.run(args, input=heredoc_source(), text=True, capture_output=True)
    assert result.returncode == 4, result.stdout + result.stderr
    assert '# TRUECLOUD_PATCH' not in (mw / selected.b2_relpath).read_text()
    assert '# TRUECLOUD_PATCH' not in stale.read_text()


def test_typed_b2_uses_bound_method_and_secret_values():
    remote = b2_remote()
    attributes = Attributes()
    credentials = SimpleNamespace(account=Secret('fixture-account'), key=Secret('fixture-key'))
    assert remote.get_restic_config(attributes, credentials) == ('', {
        'B2_ACCOUNT_ID': 'fixture-account', 'B2_ACCOUNT_KEY': 'fixture-key'})
    assert remote.restic is True


@pytest.mark.parametrize('block', ['RESTIC_BLOCK', 'RESTIC_TYPED'])
@pytest.mark.parametrize('flag', ['-r', '--repo', '--repository', '--repo=', '--repository='])
def test_repo_argument_spelling_preserves_everything_else(block, flag):
    args = [flag + 'b2:/bucket/prefix'] if flag.endswith('=') else [flag, 'b2:/bucket/prefix']
    upstream = Config(['restic', '--json'] + args + ['--other'], {'password': 'fixture'})
    calls = []
    def original(*objects):
        calls.append(objects)
        return upstream
    ns = {'get_restic_config': original}
    exec(extract_blocks()[block], ns)
    objects = (object(), object()) if block == 'RESTIC_TYPED' else (object(),)
    result = ns['get_restic_config'](*objects)
    assert calls == [objects]
    assert result.cmd[-1] == '--other'
    assert result.cmd[-2] == ('b2:bucket:prefix' if not flag.endswith('=') else flag + 'b2:bucket:prefix')
    assert upstream.cmd[-2] != result.cmd[-2]
    assert result.env is upstream.env
    assert result.extra == upstream.extra


@pytest.mark.parametrize('kind,endpoint,region,expected', [
    ('s3', 'https://endpoint:9443/path/', '', 's3:https://endpoint:9443/path/bucket/prefix'),
    ('s3', '', 'eu-west-1', 's3:s3.eu-west-1.amazonaws.com/bucket/prefix'),
    ('storjix', 'https://gateway.storjshare.io:443/path', '', 's3:gateway.storjshare.io/bucket/prefix'),
])
def test_typed_other_remotes_preserve_upstream_config(kind, endpoint, region, expected):
    from urllib.parse import urlparse
    sources = tree('master')
    symbol = 'S3RcloneRemote' if kind == 's3' else 'StorjIxRcloneRemote'
    method = extract_function(sources[f'plugins/cloud/rclone/remote/{kind}.py'],
                              symbol + '.get_restic_config', {'urlparse': urlparse})
    remote = type(symbol, (), {'get_restic_config': method, 'rclone_type': 's3', 'buckets': True})()
    ns, results = config_namespace(remote, kind)
    entry = SimpleNamespace(attributes=Attributes(), cache_path='', password=Secret('password'))
    credentials = SimpleNamespace(provider=SimpleNamespace(type=kind, endpoint=endpoint,
        region=Secret(region), access_key_id=Secret('id'), secret_access_key=Secret('secret')))
    result = ns['get_restic_config'](entry, credentials)
    assert result.cmd[-1] == expected
    assert len(results) == 1
    assert result is results[0]  # no spurious rewrite of already-normalized URLs
    assert result.env == {'AWS_ACCESS_KEY_ID': 'id', 'AWS_SECRET_ACCESS_KEY': 'secret', 'RESTIC_PASSWORD': 'password'}


@pytest.mark.parametrize('keyword', [False, True])
@pytest.mark.parametrize('folder,expected', [('', 'b2:bucket:'), ('prefix/', 'b2:bucket:prefix')])
@pytest.mark.parametrize('cache', ['', '/cache'])
def test_typed_restic_rewrites_repo_only(keyword, folder, expected, cache):
    remote = b2_remote()
    ns, results = config_namespace(remote)
    entry = SimpleNamespace(attributes=Attributes(folder=folder), cache_path=cache, password=Secret('password'))
    credentials = SimpleNamespace(provider=SimpleNamespace(type='B2', account=Secret('account'), key=Secret('key')))
    result = ns['get_restic_config'](entry=entry, credentials=credentials) if keyword else ns['get_restic_config'](entry, credentials)
    assert len(results) == 1
    original = results[0]
    assert result.cmd[-1] == expected
    assert original.cmd[-1].startswith('b2:/bucket')
    assert result.cmd[:-1] == original.cmd[:-1]
    assert result.extra == 'preserved'
    assert result.env is original.env
    assert result.env == {'B2_ACCOUNT_ID': 'account', 'B2_ACCOUNT_KEY': 'key', 'RESTIC_PASSWORD': 'password'}
    assert result.cmd[1:3] == (['--cache-dir', '/cache'] if cache else ['--no-cache', '--json'])


# -- typed (TrueNAS master / 28 development) nested wrappers ------------------
#
# master replaced the dict/app CRUD and middleware-first sync signatures with
# typed service parts and a ServiceContext. The dict wrappers raise TypeError on
# every cloud task validation there, so these run the shipped typed wrappers
# over the pinned upstream function bodies.

class VErrors:
    def __init__(self):
        self.errors = []

    def add(self, attribute, errmsg):
        self.errors.append(SimpleNamespace(attribute=attribute, errmsg=errmsg))

    def __bool__(self):
        return bool(self.errors)


NESTING = 'This option is only available for datasets that have no further nesting'


def typed_service_part(schema_prefix, basic_errors=()):
    """The pinned master CloudTaskServiceMixin._validate on a service part double.

    Service parts carry `schema_prefix` and no `_config`; everything the real
    body reaches outside itself is an explicit, recorded boundary.
    """
    remote_calls = []
    sources = tree('master')
    validate = extract_function(sources['plugins/cloud/crud.py'], 'CloudTaskServiceMixin._validate', {
        'REMOTES': {'B2': SimpleNamespace(
            validate_task_full=lambda attrs, provider, verrors: remote_calls.append(attrs))},
        'ZFSResourceQuery': lambda **kw: kw,
        'zvol_path_to_name': lambda p: p.removeprefix('/dev/zvol/'),
        'has_internal_path': lambda n: False,
        'CallError': RuntimeError,
    })

    def validate_path_field(self, data, name, verrors, split_path):
        data['dataset'], data['relative_path'] = 'tank/data', ''

    members = {
        '_validate': validate,
        'allow_zvol': False,
        'path_field': 'path',
        '_basic_validate': lambda self, verrors, name, entry: [verrors.add(*e) for e in basic_errors],
        '_credential_id': lambda self, entry: entry.credentials,
        '_get_credentials': lambda self, cid: SimpleNamespace(provider=SimpleNamespace(type='B2')),
        'get_path_field': lambda self, entry: entry.path,
        'validate_path_field': validate_path_field,
        'call_sync2': lambda self, method, query: [
            {'name': 'tank/data', 'type': 'FILESYSTEM'},
            {'name': 'tank/data/child', 'type': 'FILESYSTEM'}],
        'middleware': SimpleNamespace(run_coroutine=lambda value: value),
        's': SimpleNamespace(zfs=SimpleNamespace(resource=SimpleNamespace(list_impl='list_impl'))),
    }
    if schema_prefix is not None:
        members['schema_prefix'] = schema_prefix
    mixin = type('CloudTaskServiceMixin', (), members)
    ns = {'CloudTaskServiceMixin': mixin, '_tc_nested': object()}
    block = extract_blocks()['CRUD_TYPED']
    exec(block[block.index('if _tc_nested is not None:'):], ns)  # noqa: S102 - shipped block
    return mixin, remote_calls


def typed_entry(**kw):
    values = dict(path='/mnt/tank/data', snapshot=True, enabled=True, credentials=1,
                  attributes={'bucket': 'b'}, dataset=None, relative_path=None)
    values.update(kw)
    return SimpleNamespace(**values)


@pytest.mark.parametrize('prefix,removed', [
    ('cloud_backup', True), ('cloudsync', False), ('cloud_sync', False), (None, False)])
def test_typed_crud_filters_only_cloud_backup_nesting(prefix, removed):
    mixin, remote_calls = typed_service_part(prefix, basic_errors=[
        ('cloud_backup_create.snapshot', 'some other snapshot problem')])
    assert getattr(mixin._validate, '_truecloud_patched', False)
    verrors, entry = VErrors(), typed_entry()
    # Discrimination is by the service's schema_prefix, never by the name passed in.
    mixin()._validate(verrors, 'cloud_backup_create', entry)
    messages = [e.errmsg for e in verrors.errors]
    assert 'some other snapshot problem' in messages
    assert (NESTING in messages) is (not removed)
    # The original body really ran: path split mutations survive the wrapper.
    assert (entry.dataset, entry.relative_path) == ('tank/data', '')


def test_typed_crud_without_errors_runs_remote_validation_and_propagates():
    mixin, remote_calls = typed_service_part('cloud_backup')
    verrors = VErrors()
    mixin()._validate(verrors, 'cloud_backup_update', typed_entry())
    assert verrors.errors == []          # only the nesting guard was raised, and dropped
    assert remote_calls == [{'bucket': 'b'}]
    boom = typed_entry()
    del boom.snapshot
    with pytest.raises(AttributeError):
        mixin()._validate(VErrors(), 'cloud_backup_update', boom)


def typed_sync(events, *, cleanup_error=None, restic_error=None):
    """Pinned master restic_backup, wrapped by the shipped SYNC_TYPED block."""
    sources = tree('master')

    def run_restic(job, cmd, env, cwd=None, stdin=None, track_progress=False):
        events.append(('run_restic', cwd, cmd))
        if restic_error is not None:
            raise restic_error

    original = extract_function(sources['plugins/cloud_backup/sync.py'], 'restic_backup', {
        'check_local_path': lambda mw, path: events.append(('check', path)),
        'create_snapshot': lambda mw, path, name: (events.append(('snapshot', mw, name))
                                                   or (f'tank/data@{name}-1', '/staging/root')),
        'TRANSFER_SETTING_ARGS': {'DEFAULT': []},
        'get_restic_config': lambda entry, credentials: SimpleNamespace(cmd=['restic'], env={}),
        'env_mapping': lambda prefix, values: {},
        'run_script': lambda *a: None,
        'run_restic': run_restic,
        'ZFSResourceSnapshotDestroyArgsData': lambda path: path,
    })

    def cleanup_task(middleware, name, logger=None):
        events.append(('cleanup', middleware, name, logger))
        if cleanup_error is not None:
            raise cleanup_error

    ns = {'_tc_nested': SimpleNamespace(cleanup_task=cleanup_task), 'restic_backup': original}
    block = extract_blocks()['SYNC_TYPED']
    exec(block[block.index('if _tc_nested is not None:'):], ns)  # noqa: S102
    return ns['restic_backup']


def typed_context(events):
    import logging
    middleware = SimpleNamespace(call_sync=lambda *a: None)
    return SimpleNamespace(
        middleware=middleware, logger=logging.getLogger('typed-sync-test'), s=SimpleNamespace(
            zfs=SimpleNamespace(resource=SimpleNamespace(snapshot=SimpleNamespace(destroy_impl='destroy')))),
        call_sync2=lambda method, arg: events.append(('stock-destroy', arg)))


def backup_entry():
    return SimpleNamespace(id=7, path='/mnt/tank/data', snapshot=True, absolute_paths=False,
                           transfer_setting='DEFAULT', rate_limit=None, exclude=[], description='',
                           cache_path=None, pre_script='', post_script='', keep_last=1,
                           password=SimpleNamespace(get_secret_value=lambda: 'pw'),
                           attributes=SimpleNamespace(model_dump=lambda: {}))


def test_typed_sync_forwards_and_tears_down_after_stock_finally():
    events = []
    wrapped = typed_sync(events)
    context = typed_context(events)
    credentials = SimpleNamespace(provider=SimpleNamespace(model_dump=lambda **kw: {}))
    assert getattr(wrapped, '_truecloud_patched', False)
    assert wrapped(context, 'job', backup_entry(), credentials, dry_run=True, rate_limit=5) is None
    kinds = [e[0] for e in events]
    assert kinds == ['check', 'snapshot', 'run_restic', 'stock-destroy', 'cleanup']
    assert events[1][1] is context.middleware
    run = events[2]
    assert run[1] == '/staging/root' and '-n' in run[2] and '--limit-upload=5' in run[2]
    assert events[4] == ('cleanup', context.middleware, 'cloud_backup-7', context.logger)


@pytest.mark.parametrize('backup_type', [None, RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize('cleanup_type', [None, RuntimeError])
def test_typed_sync_failure_outcomes(backup_type, cleanup_type, caplog):
    backup_error = backup_type('backup failed') if backup_type else None
    cleanup_error = cleanup_type('cleanup still mounted') if cleanup_type else None
    events = []
    wrapped = typed_sync(events, cleanup_error=cleanup_error, restic_error=backup_error)
    credentials = SimpleNamespace(provider=SimpleNamespace(model_dump=lambda **kw: {}))
    expected = backup_error or cleanup_error
    if expected is None:
        wrapped(typed_context(events), None, backup_entry(), credentials)
    else:
        with pytest.raises(type(expected)) as caught:
            wrapped(typed_context(events), None, backup_entry(), credentials)
        assert caught.value is expected
    assert [e[0] for e in events][-2:] == ['stock-destroy', 'cleanup']
    if cleanup_error:
        assert 'cleanup still mounted' in caplog.text


NESTED_PROFILE_MARKERS = {
    'typed-sync': ['\n    def create_snapshot(middleware, path',
                   '\n    def _tc_validate(self, verrors, name, entry',
                   '\n    def restic_backup(context, job, entry'],
    'dict-sync': ['\n    def create_snapshot(middleware, path',
                  '\n    def _tc_validate(self, app, verrors, name, data)',
                  '\n    def restic_backup(middleware, job, cloud_backup'],
    'dict-async': ['async def create_snapshot(middleware, path',
                   'async def _tc_validate(self, app, verrors, name, data)',
                   'async def restic_backup(middleware, job, cloud_backup'],
}
NESTED_PROFILE_FORBIDDEN = {
    'typed-sync': ['async def', 'self, app, verrors', 'middleware, job, cloud_backup'],
    'dict-sync': ['async def', 'self, verrors, name, entry', 'context, job, entry'],
    'dict-async': ['\n    def create_snapshot', '\n    def _tc_validate', '\n    def restic_backup',
                   'self, verrors, name, entry'],
}


@pytest.mark.parametrize('layout,profile', [
    ('master', 'typed-sync'), ('27', 'dict-sync'), ('27rc', 'dict-sync'),
    ('25', 'dict-async'), ('2504', 'dict-async'), ('2410', 'dict-async'),
])
def test_apply_selects_nested_wrappers_from_verified_profile(tmp_path, layout, profile):
    import os
    import subprocess
    import sys
    from pathlib import Path
    from test_apply_blocks import heredoc_source
    mw = tmp_path / 'middlewared'
    for rel, source in tree(layout).items():
        path = mw / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    (mw / 'alert/source').mkdir(parents=True)
    patch = Path(__file__).resolve().parents[1] / 'patch'
    args = [sys.executable, '-', str(mw / 'rclone/remote/b2.py'),
            str(mw / 'plugins/cloud_backup/restic.py'), str(tmp_path / 'status.json'),
            str(mw / 'plugins/cloud'), str(mw / 'plugins/cloud_backup/sync.py'),
            str(patch / 'truecloud_nested.py'), '0', '1', '1', 'no']
    result = subprocess.run(args, input=heredoc_source(), text=True, capture_output=True,
                            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    assert result.returncode == 0, result.stdout + result.stderr
    assert f'cloud_backup contract is {profile}' in result.stdout + result.stderr
    stock = tree(layout)
    injected = ''.join(
        (mw / rel).read_text()[len(stock[rel]):]
        for rel in ('plugins/cloud/snapshot.py', 'plugins/cloud/crud.py', 'plugins/cloud_backup/sync.py'))
    for marker in NESTED_PROFILE_MARKERS[profile]:
        assert marker in injected, marker
    for wrong in NESTED_PROFILE_FORBIDDEN[profile]:
        assert wrong not in injected, wrong
    # Unverified nested contract: refuse and leave every target stock.
    (mw / 'service').mkdir(exist_ok=True)
    for rel in ('plugins/cloud/crud.py', 'plugins/cloud_backup/sync.py', 'plugins/cloud/snapshot.py'):
        (mw / rel).write_text(tree(layout)[rel])
    (mw / 'utils/plugins.py').unlink()
    result = subprocess.run(args, input=heredoc_source(), text=True, capture_output=True)
    assert 'nested-dataset contract unverified' in result.stdout + result.stderr
    assert 'TRUECLOUD_PATCH' not in (mw / 'plugins/cloud/crud.py').read_text()
    assert 'TRUECLOUD_PATCH' not in (mw / 'plugins/cloud_backup/sync.py').read_text()
    assert 'TRUECLOUD_PATCH' not in (mw / 'plugins/cloud/snapshot.py').read_text()
    assert not (mw / 'plugins/cloud/_truecloud_nested.py').exists()


def test_apply_refuses_cleanly_when_a_contract_file_cannot_be_decoded(tmp_path):
    """A non-UTF-8 source must read as an unknown contract, never crash the heredoc."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    from test_apply_blocks import heredoc_source
    mw = tmp_path / 'middlewared'
    for rel, source in tree('25').items():
        path = mw / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    (mw / 'alert/source').mkdir(parents=True)
    (mw / 'utils/plugins.py').write_bytes(b'\xff\xfe not utf-8\n')
    patch = Path(__file__).resolve().parents[1] / 'patch'
    args = [sys.executable, '-', str(mw / 'rclone/remote/b2.py'),
            str(mw / 'plugins/cloud_backup/restic.py'), str(tmp_path / 'status.json'),
            str(mw / 'plugins/cloud'), str(mw / 'plugins/cloud_backup/sync.py'),
            str(patch / 'truecloud_nested.py'), '0', '1', '1', 'no']
    result = subprocess.run(args, input=heredoc_source(), text=True, capture_output=True,
                            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    output = result.stdout + result.stderr
    assert 'Traceback' not in output, output
    assert 'nested-dataset contract unverified' in output
    for rel in ('plugins/cloud/crud.py', 'plugins/cloud_backup/sync.py', 'plugins/cloud/snapshot.py'):
        assert (mw / rel).read_text() == tree('25')[rel]
