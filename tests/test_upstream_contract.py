"""Offline fail-closed inspection of attributed, immutable upstream sources."""
import ast
import importlib.util

import pytest

from upstream_fixture import extract_function, tree, verify_hashes


def contract():
    assert importlib.util.find_spec('patch.upstream_contract'), 'shared source selector is missing'
    from patch import upstream_contract
    return upstream_contract


@pytest.mark.parametrize('name,provider,nested,layout', [
    ('2410', 'dict', 'dict-async', 'legacy'),
    ('2504', 'dict', 'dict-async', 'legacy'),
    ('25', 'dict', 'dict-async', 'legacy'),
    ('27rc', 'dict', 'dict-sync', 'legacy'),
    ('27', 'dict', 'dict-sync', 'legacy'),
    ('master', 'typed', 'typed-sync', 'typed'),
])
def test_pinned_trees_select_exact_profiles(name, provider, nested, layout):
    verify_hashes()
    selected = contract().select_contract(tree(name).get)
    assert selected.problems == []
    assert (selected.provider_profile, selected.nested_profile, selected.layout.id) == (provider, nested, layout)


def test_pep695_inspection_preserves_bodies():
    c = contract()
    sources = tree('master')
    for path in ('plugins/cloud/crud.py', 'plugins/cloud/rclone/base.py', 'plugins/cloud/path.py', 'service/context.py'):
        text = sources[path]
        parsed = c.parse_contract_source(text, path)
        assert parsed.inspection_source.count('\n') == text.count('\n')
        assert list(parsed.source_positions) == list(range(len(text) + 1))
        for node in ast.walk(parsed):
            if isinstance(node, ast.Attribute) and node.attr == 'middleware':
                assert text.splitlines()[node.lineno - 1][node.col_offset:].startswith(ast.unparse(node))
        if path.endswith('crud.py'):
            cls = next(n for n in parsed.body if isinstance(n, ast.ClassDef) and n.name == 'CloudTaskServiceMixin')
            assert cls.lineno == text[:text.index('class CloudTaskServiceMixin')].count('\n') + 1
            assert ast.unparse(cls.bases[0]) == 'SharingTaskServicePart[EntryT]'
            assert '\\\n' in parsed.inspection_source
    text = 'class C[\n    T: dict[str, int], # parameter\n](Base[T]):\n    text = "[keep]" # [comment]\n    value = a[0]\n'
    parsed = c.parse_contract_source(text, 'multiline.py')
    assert parsed.inspection_source.splitlines()[3:] == text.splitlines()[3:]
    assert 'a[0]' in ast.unparse(parsed)
    helper = extract_function(sources['plugins/cloud/path.py'], 'get_remote_path', {})
    assert helper(type('Remote', (), {'buckets': True})(), {'bucket': 'bucket', 'folder': '/dir/'}) == 'bucket/dir'


@pytest.mark.parametrize('text', ['class C[T(B):\n pass\n', 'type Alias[T] = list[T]\n', 'def f[T](:\n pass\n'])
def test_uncertain_syntax_is_unreadable(text):
    c = contract()
    with pytest.raises(c.Unreadable):
        c.parse_contract_source(text, 'unknown.py')


@pytest.mark.parametrize('path,old,new,module,ident', [
    ('plugins/cloud_backup/sync.py', 'middleware = context.middleware', 'middleware = context.other', 'nested', 'sync-context'),
    ('plugins/cloud_backup/sync.py', 'entry.id', 'entry.other_id', 'nested', 'sync-entry'),
    ('plugins/cloud_backup/restic.py', 'entry.password.get_secret_value()', 'str(entry.password)', 'providers', 'config-flow'),
    ('plugins/cloud/path.py', "remote_path.lstrip('/')", 'remote_path', 'providers', 'remote-path'),
    ('plugins/cloud/snapshot.py', 'return snapshot["name"], os.path.normpath(snapshot_path)', 'return snapshot["name"]', 'nested', 'snapshot-tuple'),
    ('plugins/cloud_backup/restic.py', 'env: dict[str, str]', 'environment: dict[str, str]', 'providers', 'config-dataclass'),
    ('plugins/pool_/snapshot.py', "recursive=options['recursive']", 'recursive=False', 'nested', 'delete-recursive'),
    ('service/context.py', 'self.middleware = middleware', 'self.middleware = None', 'nested', 'service-context'),
    ('plugins/cloud/rclone/base.py', 'self.middleware = middleware', 'self.middleware = None', 'providers', 'base-binding'),
    ('plugins/cloud_backup/init.py', 'restic_config.env', '{}', 'providers', 'config-consumer'),
    ('plugins/cloud_backup/restic.py', 'remote.get_restic_config(attributes, credentials.provider)', 'remote.get_restic_config(credentials.provider, attributes)', 'providers', 'config-flow'),
    ('plugins/cloud_backup/restic.py', 'return ResticConfig(cmd, env)', 'return ResticConfig([], {})', 'providers', 'config-flow'),
    ('plugins/cloud/rclone/base.py', '    def get_restic_config(', '    @staticmethod\n    def get_restic_config(', 'providers', 'base-binding'),
    ('api/v28_0_0/cloud_sync_providers.py', 'account: Secret[NonEmptyString]', 'account: str', 'providers', 'b2-secrets'),
    ('plugins/pool_/snapshot.py', "namespace = 'pool.snapshot'", "namespace = 'other.snapshot'", 'nested', 'delete-recursive'),
])
def test_selection_refuses_body_mutations(path, old, new, module, ident):
    files = tree('master')
    assert old in files[path]
    files[path] = files[path].replace(old, new)
    selected = contract().select_contract(files.get)
    assert getattr(selected, 'provider_profile' if module == 'providers' else 'nested_profile') is None
    assert any(p['id'] == ident and p['module'] == module and p['state'] == 'unknown' for p in selected.problems)
    assert getattr(selected, 'nested_profile' if module == 'providers' else 'provider_profile') is not None


@pytest.mark.parametrize('name', ['2410', '2504', '25', '27rc', '27', 'master'])
def test_config_flow_requires_returned_config_not_discarded_constructor(name):
    files = tree(name)
    path = 'plugins/cloud_backup/restic.py'
    assert 'return ResticConfig(cmd, env)' in files[path]
    files[path] = files[path].replace(
        'return ResticConfig(cmd, env)', 'ResticConfig(cmd, env)\n    return None', 1)
    selected = contract().select_contract(files.get)
    assert selected.provider_profile is None
    assert selected.nested_profile is not None
    assert any(p['module'] == 'providers' and p['id'] == 'config-flow' and
               p['state'] == 'unknown' for p in selected.problems)


@pytest.mark.parametrize('name', ['2410', '2504', '25', '27rc', '27', 'master'])
@pytest.mark.parametrize('boundary', ['registry', 'path', 'provider', 'password', 'overwrite'])
def test_config_flow_rejects_discarded_assignment_values(name, boundary):
    files = tree(name)
    path = 'plugins/cloud_backup/restic.py'
    parsed = ast.parse(files[path])
    config = next(n for n in parsed.body if isinstance(n, ast.FunctionDef) and n.name == 'get_restic_config')
    target = {'registry': 'remote', 'path': 'remote_path', 'provider': '(url, env)',
              'password': "env['RESTIC_PASSWORD']"}.get(boundary)
    if boundary == 'overwrite':
        old = '    return ResticConfig(cmd, env)'
        new = '    env["RESTIC_PASSWORD"] = "wrong"\n' + old
    else:
        assignment = next(n for n in config.body if isinstance(n, ast.Assign) and
                          ast.unparse(n.targets[0]) == target)
        old = files[path].splitlines()[assignment.lineno - 1]
        wrong = '("wrong", {})' if boundary == 'provider' else 'None'
        new = f'    {ast.unparse(assignment.value)}\n    {target} = {wrong}'
    assert old in files[path]
    files[path] = files[path].replace(old, new, 1)
    selected = contract().select_contract(files.get)
    assert selected.provider_profile is None
    assert selected.nested_profile is not None
    assert any(p['module'] == 'providers' and p['id'] == 'config-flow' and
               p['state'] == 'unknown' for p in selected.problems)


@pytest.mark.parametrize('replacement', [
    'validate_task_attributes(remote, entry.attributes.model_dump())\n    attributes = None',
    'entry.attributes.model_dump()\n    attributes = validate_task_attributes(remote, {})',
    'attributes = validate_task_attributes(remote, entry.attributes.model_dump())\n    attributes = None',
])
def test_typed_config_flow_requires_connected_validated_attributes(replacement):
    files = tree('master')
    path = 'plugins/cloud_backup/restic.py'
    old = 'attributes = validate_task_attributes(remote, entry.attributes.model_dump())'
    assert old in files[path]
    files[path] = files[path].replace(old, replacement, 1)
    selected = contract().select_contract(files.get)
    assert selected.provider_profile is None
    assert selected.nested_profile == 'typed-sync'
    assert any(p['id'] == 'config-flow' and p['state'] == 'unknown' for p in selected.problems)


@pytest.mark.parametrize('name,path,declaration,ident', [
    ('master', 'plugins/cloud_backup/restic.py', 'def get_restic_config(', 'restic-config-fn'),
    ('25', 'plugins/cloud_backup/restic.py', 'def get_restic_config(', 'restic-config-fn'),
    ('master', 'plugins/cloud/rclone/base.py', 'def get_restic_config(', 'base-binding'),
    ('master', 'plugins/cloud/rclone/base.py', 'def __init__(', 'base-binding'),
    ('master', 'plugins/cloud/path.py', 'def get_remote_path[', 'remote-path'),
])
def test_sync_provider_boundaries_reject_async(name, path, declaration, ident):
    files = tree(name)
    assert declaration in files[path]
    files[path] = files[path].replace(declaration, 'async ' + declaration, 1)
    selected = contract().select_contract(files.get)
    assert selected.provider_profile is None
    assert selected.nested_profile is not None
    assert any(p['id'] == ident and p['state'] == 'broken' for p in selected.problems)


@pytest.mark.parametrize('mutation', ['unused-join', 'dynamic-segment', 'wrong-loader', 'wrong-classes', 'wrong-list'])
def test_registry_requires_connected_loading_chain(mutation):
    files = tree('master')
    path = 'plugins/cloud/remotes.py'
    source = files[path]
    join = 'os.path.join(get_middlewared_dir(), "plugins", "cloud", "rclone", "remote")'
    if mutation == 'unused-join':
        source = source.replace(join, '"/other/providers"') + '\nunused = ' + join + '\n'
    elif mutation == 'dynamic-segment':
        source = source.replace('"plugins", "cloud"', '"plugins", dynamic, "cloud"')
    elif mutation == 'wrong-loader':
        source = source.replace('in load_modules(', 'in other_loader(')
    elif mutation == 'wrong-classes':
        source = source.replace('load_classes(module,', 'load_classes(other,')
    else:
        source = source.replace('for cls in remote_classes:', 'for cls in other_classes:')
    files[path] = source
    selected = contract().select_contract(files.get)
    assert selected.layout is None and selected.provider_profile is None
    assert any(p['id'] == 'provider-layout' for p in selected.problems)
    assert selected.nested_profile == 'typed-sync'


@pytest.mark.parametrize('mutation', ['overwrite', 'conditional-overwrite', 'dead-assignment'])
def test_backup_command_requires_connected_assignment(mutation):
    files = tree('master')
    path = 'plugins/cloud_backup/sync.py'
    assignment = '        cmd = restic_config.cmd + ["--verbose", "backup"] + cmd'
    if mutation == 'dead-assignment':
        replacement = '        if False:\n    ' + assignment
    elif mutation == 'conditional-overwrite':
        replacement = assignment + '\n        if dry_run:\n            cmd = ["wrong"]'
    else:
        replacement = assignment + '\n        cmd = ["wrong"]'
    assert assignment in files[path]
    files[path] = files[path].replace(assignment, replacement, 1)
    selected = contract().select_contract(files.get)
    assert selected.provider_profile is None
    assert selected.nested_profile == 'typed-sync'
    assert any(p['id'] == 'config-consumer' and p['state'] == 'unknown' for p in selected.problems)


def test_registry_requires_known_base_import_binding():
    files = tree('master')
    path = 'plugins/cloud/remotes.py'
    original = 'from middlewared.plugins.cloud.rclone.base import BaseRcloneRemote'
    assert original in files[path]
    files[path] = files[path].replace(original, 'from other.base import BaseRcloneRemote', 1)
    selected = contract().select_contract(files.get)
    assert selected.layout is None and selected.provider_profile is None
    assert selected.nested_profile == 'typed-sync'
    assert any(p['id'] == 'provider-layout' and p['state'] == 'unknown' for p in selected.problems)


@pytest.mark.parametrize('filename,count', [('sync', 2), ('init', 3), ('restore', 1), ('snapshot', 3)])
@pytest.mark.parametrize('field,replacement', [('cmd', '[]'), ('env', '{}')])
def test_each_consumer_call_must_forward_config(filename, count, field, replacement):
    path = f'plugins/cloud_backup/{filename}.py'
    original = tree('master')[path]
    needle = f'restic_config.{field}'
    assert original.count(needle) == count
    for occurrence in range(count):
        files = tree('master')
        pieces = original.split(needle)
        files[path] = needle.join(pieces[:occurrence + 1]) + replacement + needle.join(pieces[occurrence + 1:])
        selected = contract().select_contract(files.get)
        assert selected.provider_profile is None, (filename, field, occurrence)
        assert selected.nested_profile is not None
        assert any(p['id'] == 'config-consumer' for p in selected.problems)


@pytest.mark.parametrize('name,old,new,state', [
    ('master', 'def do_delete(self, id_, options):', 'def do_delete(self, options, id_):', 'broken'),
    ('master', 'path=id_,', 'path="wrong",', 'unknown'),
    ('master', "recursive=options['recursive']", 'recursive=False', 'unknown'),
    ('27', "recursive=options['recursive'],", 'recursive=False,', 'unknown'),
    ('25', "call_sync('zfs.snapshot.delete', id_, options)", "call_sync('zfs.snapshot.delete', id_, {})", 'unknown'),
    ('2504', "recursive=options['recursive']", 'recursive=False', 'unknown'),
    ('2504', "defer=options['defer']", 'defer=False', 'unknown'),
    ('2504', 'snap = zfs.get_snapshot(id_)', 'snap = zfs.get_snapshot("x")', 'unknown'),
    ('2410', "recursive=options['recursive']", 'recursive=False', 'unknown'),
    ('2410', 'snap.delete(', 'other.delete(', 'unknown'),
])
def test_delete_validates_actual_destroy_call(name, old, new, state):
    files = tree(name)
    path = 'plugins/zfs_/snapshot.py' if name in ('2410', '2504') else 'plugins/pool_/snapshot.py'
    assert old in files[path]
    prefix, declaration, body = files[path].partition('def do_delete(')
    delete_source = declaration + body
    assert old in delete_source
    files[path] = prefix + delete_source.replace(old, new, 1)
    selected = contract().select_contract(files.get)
    assert selected.nested_profile is None
    assert selected.provider_profile is not None
    assert any(p['id'] == 'delete-recursive' and p['state'] == state for p in selected.problems)


@pytest.mark.parametrize('preferred', ['mutated', 'unreadable', 'bad-signature', 'missing-method'])
def test_preferred_delete_cannot_be_masked_by_healthy_fallback(preferred):
    c = contract()
    files = tree('master')
    path = 'plugins/pool_/snapshot.py'
    files['plugins/zfs_/snapshot.py'] = '''class ZFSSnapshot(CRUDService):
    class Config:
        namespace = 'zfs.snapshot'

    def do_delete(self, id_, options):
        with libzfs.ZFS() as zfs:
            snapshot = zfs.get_snapshot(id_)
            snapshot.delete(defer=options['defer'], recursive=options['recursive'])
'''
    if preferred == 'mutated':
        files[path] = files[path].replace("recursive=options['recursive']", 'recursive=False')
    elif preferred == 'bad-signature':
        files[path] = files[path].replace('def do_delete(self, id_, options):', 'def do_delete(self, options, id_):')
    elif preferred == 'missing-method':
        files[path] = '''class PoolSnapshotService(CRUDService):
    class Config:
        namespace = 'pool.snapshot'
'''

    def load(relpath):
        if preferred == 'unreadable' and relpath == path:
            raise c.Unreadable('inspection unavailable')
        return files.get(relpath)

    selected = c.select_contract(load)
    if preferred == 'missing-method':
        assert selected.nested_profile == 'typed-sync', selected.problems
    else:
        assert selected.nested_profile is None
        state = 'broken' if preferred == 'bad-signature' else 'unknown'
        assert any(p['id'] == 'delete-recursive' and p['state'] == state for p in selected.problems)
    assert selected.provider_profile == 'typed'


def test_selection_refuses_hybrid_and_ambiguous_layouts():
    c = contract()
    files = tree('master')
    files['plugins/cloud_backup/restic.py'] = tree('27')['plugins/cloud_backup/restic.py']
    assert c.select_contract(files.get).provider_profile is None
    files = tree('master')
    files['rclone/remote/b2.py'] = tree('27')['rclone/remote/b2.py']
    assert c.select_contract(files.get).layout.id == 'typed'
    del files['plugins/cloud/remotes.py']
    selected = c.select_contract(files.get)
    assert selected.provider_profile is None and selected.layout is None
    assert any(p['id'] == 'provider-layout' for p in selected.problems)
    def unreadable(path):
        if path == 'plugins/cloud/remotes.py':
            raise c.Unreadable('denied')
        return files.get(path)
    assert c.select_contract(unreadable).provider_profile is None


def test_signature_absence_is_broken_and_markers_are_ignored():
    c = contract()
    files = tree('master')
    files['plugins/cloud_backup/restic.py'] += '\n# TRUECLOUD_PATCH\nthis is not python\n'
    assert c.select_contract(files.get).provider_profile == 'typed'
    files['plugins/cloud_backup/sync.py'] = files['plugins/cloud_backup/sync.py'].replace('    context: ServiceContext,', '    wrong: ServiceContext,', 1)
    selected = c.select_contract(files.get)
    assert any(p['id'] == 'restic-backup' and p['state'] == 'broken' for p in selected.problems)


@pytest.mark.parametrize('name', ['2410', '2504', '25', '27rc', '27', 'master'])
def test_compat_uses_selection_additively(name):
    from tools import compat
    result = compat.check(tree(name).get)
    for module in ('providers', 'nested'):
        assert result[module]['ok'] and not result[module]['unknown'], result[module]
        selected = contract().select_contract(tree(name).get)
        assert result[module]['profile'] == (selected.provider_profile if module == 'providers' else selected.nested_profile)
        assert result[module]['layout'] == selected.layout.id
    assert compat.Unreadable is contract().Unreadable


DICT_SIGNATURES = {
    'plugins/cloud_backup/sync.py': 'restic_backup(middleware, job, cloud_backup',
    'plugins/cloud/crud.py': '_validate(self, app, verrors, name, data)',
    'plugins/cloud_backup/restic.py': 'get_restic_config(cloud_backup)',
}
SIGNATURE_MUTATIONS = {
    # Trailing extras are forwarded by the wrapper's *args/**kwargs, so only the
    # three positions it names are pinned.
    'plugins/cloud_backup/sync.py': [
        ('restic_backup(middleware, job, cloud_backup', 'restic_backup(job, middleware, cloud_backup'),
        ('restic_backup(middleware, job, cloud_backup', 'restic_backup(middleware, job, *, cloud_backup'),
        ('restic_backup(middleware, job, cloud_backup', 'restic_backup(middleware, extra, job, cloud_backup'),
    ],
    'plugins/cloud/crud.py': [
        ('self, app, verrors, name, data', 'self, verrors, app, name, data'),
        ('self, app, verrors, name, data', 'self, app, verrors, name, data, extra'),
    ],
    'plugins/cloud_backup/restic.py': [
        ('get_restic_config(cloud_backup)', 'get_restic_config(cloud_backup, extra)'),
        ('get_restic_config(cloud_backup)', 'get_restic_config(*, cloud_backup)'),
    ],
}


@pytest.mark.parametrize('name', ['2410', '25', '27'])
@pytest.mark.parametrize('path,old,new', [
    (path, old, new) for path, cases in SIGNATURE_MUTATIONS.items() for old, new in cases])
def test_dict_signature_changes_refuse_the_dependent_module(name, path, old, new):
    """Reordered, keyword-only or extra required parameters break the wrapper call shape."""
    files = tree(name)
    assert DICT_SIGNATURES[path] in files[path]
    files[path] = files[path].replace(old, new, 1)
    selected = contract().select_contract(files.get)
    if path.endswith('restic.py'):
        assert selected.provider_profile is None
    else:
        assert selected.nested_profile is None
    assert selected.problems
