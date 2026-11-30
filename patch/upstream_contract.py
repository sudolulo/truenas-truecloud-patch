"""Bounded, pure source contracts. Never imports or executes middlewared.

PEP695 erasure is inspection-only. It preserves every physical position outside
parameter headers; consumers may extract individual fixture functions, not deploy
or execute reconstructed modules. Equivalent unrecognised bodies are unknown.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
import io
import tokenize
from collections.abc import Callable


class Unreadable(Exception):
    """Source could not be read or inspected reliably (not proven absent)."""


@dataclass(frozen=True)
class ProviderLayout:
    id: str
    b2_relpath: str
    base_relpath: str
    b2_module: str
    base_module: str


PROVIDER_LAYOUTS = (
    ProviderLayout('legacy', 'rclone/remote/b2.py', 'rclone/base.py',
                   'middlewared.rclone.remote.b2', 'middlewared.rclone.base'),
    ProviderLayout('typed', 'plugins/cloud/rclone/remote/b2.py', 'plugins/cloud/rclone/base.py',
                   'middlewared.plugins.cloud.rclone.remote.b2', 'middlewared.plugins.cloud.rclone.base'),
)


@dataclass
class ContractSelection:
    provider_profile: str | None = None
    nested_profile: str | None = None
    layout: ProviderLayout | None = None
    problems: list[dict] = field(default_factory=list)


def stock(text: str) -> str:
    return text.split('\n# TRUECLOUD_PATCH', 1)[0]


def parse_contract_source(text: str, path: str) -> ast.Module:
    """Erase only balanced class/def type-parameter declarations, token-wise.

    Replacing each removed newline's preceding character with a backslash keeps
    multiline declarations logically joined on Python 3.11. All other characters
    retain their original offsets; source_positions maps reconstructed offsets to
    original offsets, including the (inspection-only) erased region.
    """
    text = stock(text)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        lines = text.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        def offset(pos):
            return offsets[pos[0] - 1] + pos[1]
        chars = list(text)
        significant = [t for t in tokens if t.type not in (
            tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT,
            tokenize.DEDENT, tokenize.ENDMARKER)]
        for i, tok in enumerate(significant):
            # Reject aliases even on Python versions that understand them.
            if (tok.string == 'type' and i + 2 < len(significant) and
                    significant[i + 1].type == tokenize.NAME and significant[i + 2].string in ('[', '=')):
                raise ValueError('type aliases are outside the inspection contract')
            if tok.string not in ('class', 'def'):
                continue
            if i + 2 >= len(significant) or significant[i + 1].type != tokenize.NAME:
                raise ValueError('uncertain declaration')
            opening = significant[i + 2]
            if opening.string != '[':
                continue
            stack = []
            end = None
            for j in range(i + 2, len(significant)):
                part = significant[j]
                if part.string in ('[', '(', '{'):
                    stack.append(part.string)
                elif part.string in (']', ')', '}'):
                    if not stack or stack.pop() != {']': '[', ')': '(', '}': '{'}[part.string]:
                        raise ValueError('unbalanced type parameters')
                    if not stack:
                        end = part
                        break
            if end is None:
                raise ValueError('unbalanced type parameters')
            # PEP695 permits ParamSpec before ordinary parameters, unlike a
            # function signature: validate top-level parameters independently.
            groups, group, depth = [], [], 0
            for part in significant[i + 3:j]:
                if part.string == ',' and depth == 0:
                    groups.append(group)
                    group = []
                    continue
                group.append(part)
                if part.string in ('[', '(', '{'):
                    depth += 1
                elif part.string in (']', ')', '}'):
                    depth -= 1
            if group:
                groups.append(group)
            names = set()
            for group in groups:
                if not group:
                    raise ValueError('empty type parameter')
                if group[0].string in ('*', '**'):
                    group = group[1:]
                    if len(group) != 1:
                        raise ValueError('unsupported variadic bound')
                probe = 'def _parameter(' + tokenize.untokenize([(t.type, t.string) for t in group]) + '): pass\n'
                params = ast.parse(probe).body[0].args
                if params.defaults or params.vararg or params.kwarg or params.kwonlyargs or len(params.args) != 1:
                    raise ValueError('unsupported type parameter declaration')
                if params.args[0].arg in names:
                    raise ValueError('duplicate type parameter')
                names.add(params.args[0].arg)
            if not names:
                raise ValueError('empty type parameters')
            start, stop = offset(opening.start), offset(end.end)
            for k in range(start, stop):
                if chars[k] not in '\r\n':
                    chars[k] = ' '
            for k in range(start, stop):
                if chars[k] == '\n':
                    previous = k - 2 if k and chars[k - 1] == '\r' else k - 1
                    if previous < start or chars[previous] != ' ':
                        raise ValueError('cannot preserve logical continuation')
                    chars[previous] = '\\'
        inspection = ''.join(chars)
        parsed = ast.parse(inspection, filename=path)
        parsed.inspection_source = inspection
        parsed.source_positions = range(len(text) + 1)
        return parsed
    except (SyntaxError, ValueError, tokenize.TokenError, IndentationError, IndexError) as exc:
        raise Unreadable(f'{path}: cannot inspect source: {exc}') from exc


def find(tree, symbol):
    """Direct named definitions only; no accidental nested/local matches."""
    if tree is None:
        return None
    nodes = tree.body
    result = None
    for name in symbol.split('.'):
        result = next((n for n in nodes if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                       and n.name == name), None)
        if result is None:
            return None
        nodes = result.body
    return result


def _dump(node):
    # Access vs assignment context does not alter the field being inspected.
    return ast.dump(node, include_attributes=False).replace('ctx=Store()', 'ctx=Load()')


def _has(node, expression):
    wanted = _dump(ast.parse(expression, mode='eval').body)
    return node is not None and any(_dump(n) == wanted for n in ast.walk(node))


def _statement(node, statement):
    wanted = _dump(ast.parse(statement).body[0])
    return node is not None and any(_dump(n) == wanted for n in ast.walk(node))


def _registry_layout(registry):
    """Recognize the connected directory -> modules -> classes -> setup chain."""
    setup = find(registry, 'setup')
    # 25.10 declares `async def setup`; 26+ made it synchronous. Either is the
    # same loading chain, so the flavour is not part of the layout evidence.
    if not isinstance(setup, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _statement(registry, 'remote_classes = []'):
        return None
    expected_setup = ast.parse('''for cls in remote_classes:
    remote = cls(middleware)
    REMOTES[remote.name] = remote
''').body[0]
    if not any(_dump(n) == _dump(expected_setup) for n in setup.body):
        return None
    loops = [n for n in registry.body if isinstance(n, ast.For)]
    if len(loops) != 1:
        return None
    for layout in PROVIDER_LAYOUTS:
        segments = layout.b2_relpath.removesuffix('/b2.py').split('/')
        directory = 'os.path.join(get_middlewared_dir(), ' + ', '.join(map(repr, segments)) + ')'
        expected = ast.parse(f'''for module in load_modules({directory}):
    for cls in load_classes(module, BaseRcloneRemote, []):
        remote_classes.append(cls)
''').body[0]
        imports = [(n, alias) for n in registry.body if isinstance(n, ast.ImportFrom)
                   for alias in n.names if (alias.asname or alias.name) == 'BaseRcloneRemote']
        if len(imports) != 1:
            continue
        binding, alias = imports[0]
        if (binding.level != 0 or binding.module != layout.base_module or
                alias.name != 'BaseRcloneRemote' or binding.lineno > loops[0].lineno):
            continue
        if any(isinstance(n, ast.Name) and n.id == 'BaseRcloneRemote' and
               isinstance(n.ctx, (ast.Store, ast.Del)) for n in ast.walk(registry)):
            continue
        if _dump(loops[0]) == _dump(expected):
            return layout
    return None


def _consumer_contract(tree, filename):
    """Check each observed external restic boundary, not module-wide fields."""
    functions = {
        'sync': [('restic_backup', 'run_restic'), ('_sync', 'run_restic')],
        'init': [('ensure_initialized', 'subprocess.run'), ('is_initialized', 'subprocess.run'),
                 ('init', 'subprocess.run')],
        'restore': [('do_restore', 'run_restic')],
        'snapshot': [('list_snapshots', 'subprocess.run'), ('list_snapshot_directory', 'subprocess.run'),
                     ('delete_snapshot', 'subprocess.run')],
    }
    def config_command(node):
        # All observed commands concatenate the config prefix on the left.
        while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            node = node.left
        return _dump(node) == _dump(ast.parse('restic_config.cmd', mode='eval').body)
    for symbol, callee in functions[filename]:
        function = find(tree, symbol)
        if not isinstance(function, ast.FunctionDef):
            return False
        calls = [n for n in ast.walk(function) if isinstance(n, ast.Call) and ast.unparse(n.func) == callee]
        if len(calls) != 1:
            return False
        call = calls[0]
        if callee == 'run_restic':
            if len(call.args) < 3:
                return False
            command, env = call.args[1:3]
        else:
            if not call.args:
                return False
            command = call.args[0]
            env = next((k.value for k in call.keywords if k.arg == 'env'), None)
        if env is None or _dump(env) != _dump(ast.parse('restic_config.env', mode='eval').body):
            return False
        if filename == 'sync' and symbol == 'restic_backup':
            if not isinstance(command, ast.Name) or command.id != 'cmd':
                return False
            # Require a dominating assignment in the call's own statement list.
            # A qualifying assignment in a dead/conditional branch is not proof
            # of flow. Any intervening write (including a conditional overwrite)
            # invalidates it; observed append/extend operations retain the prefix.
            connected = False
            for parent in ast.walk(function):
                for _, statements in ast.iter_fields(parent):
                    if not isinstance(statements, list):
                        continue
                    for index, statement in enumerate(statements):
                        if not isinstance(statement, ast.Expr) or statement.value is not call:
                            continue
                        for previous in reversed(statements[:index]):
                            writes = [n for n in ast.walk(previous) if isinstance(n, ast.Name) and
                                      n.id == 'cmd' and isinstance(n.ctx, (ast.Store, ast.Del))]
                            if not writes:
                                continue
                            connected = (isinstance(previous, ast.Assign) and
                                         len(previous.targets) == 1 and
                                         isinstance(previous.targets[0], ast.Name) and
                                         previous.targets[0].id == 'cmd' and config_command(previous.value))
                            break
            if not connected:
                return False
        elif not config_command(command):
            return False
    return True


def _config_flow(node, typed):
    """Match the bounded observed assignment chain, not expression presence.

    Compare the ordered body so discarded values, conditional assignments and
    later overwrites cannot masquerade as connected registry/provider/secret
    flow. Equivalent but unrecognised bodies deliberately remain unknown.
    """
    body = [_dump(n) for n in node.body]
    if typed:
        prefix = '''remote = REMOTES[credentials.provider.type]
attributes = validate_task_attributes(remote, entry.attributes.model_dump())
remote_path = get_remote_path(remote, attributes.model_dump())
url, env = remote.get_restic_config(attributes, credentials.provider)
'''
        cache_path = 'entry.cache_path'
        password = 'entry.password.get_secret_value()'
    else:
        prefix = '''remote = REMOTES[cloud_backup["credentials"]["provider"]["type"]]
remote_path = get_remote_path(remote, cloud_backup["attributes"])
url, env = remote.get_restic_config(cloud_backup)
'''
        cache_path = 'cloud_backup["cache_path"]'
        password = 'cloud_backup["password"]'
        # 24.10 (provider is the type string) and 25.04 (provider mapping)
        # predate the cache option and build a literal --no-cache command.
        # The wrapper only rewrites the -r repository URL, so these exact
        # bodies carry the same connected flow.
        legacy = '''remote_path = get_remote_path(remote, cloud_backup["attributes"])
url, env = remote.get_restic_config(cloud_backup)
cmd = ["restic", "--no-cache", "--json", "-r", f"{remote.rclone_type}:{url}/{remote_path}"]
env["RESTIC_PASSWORD"] = cloud_backup["password"]
return ResticConfig(cmd, env)
'''
        for provider in ('cloud_backup["credentials"]["provider"]',
                         'cloud_backup["credentials"]["provider"]["type"]'):
            variant = f'remote = REMOTES[{provider}]\n' + legacy
            if body == [_dump(n) for n in ast.parse(variant).body]:
                return True
    expected = prefix + f'''if {cache_path}:
    cache = ["--cache-dir", {cache_path}]
else:
    cache = ["--no-cache"]
cmd = ["restic"] + cache + ["--json", "-r", f"{{remote.rclone_type}}:{{url}}/{{remote_path}}"]
env["RESTIC_PASSWORD"] = {password}
return ResticConfig(cmd, env)
'''
    return body == [_dump(n) for n in ast.parse(expected).body]


def _delete_flow(node, namespace):
    if namespace == 'pool.snapshot':
        # Released delegation passes the *whole* options mapping to ZFS.
        if _has(node, "self.middleware.call_sync('zfs.snapshot.delete', id_, options)"):
            return True
        for model in ('ZFSResourceSnapshotDestroyQuery', 'ZFSResourceSnapshotDestroyArgsData'):
            if _has(node, f'''self.call_sync2(self.s.zfs.resource.snapshot.destroy, {model}(
                    path=id_, recursive=options['recursive'], defer=options['defer']))'''):
                return True
        return False
    # Historical public zfs.snapshot CRUD directly forwards options to libzfs.
    # 25.10 binds `snapshot`, 24.10/25.04 bind `snap`; either way the same
    # bound object must receive the forwarded options.
    return any(_statement(node, f'{name} = zfs.get_snapshot(id_)') and
               _has(node, f"{name}.delete(defer=options['defer'], recursive=options['recursive'])")
               for name in ('snapshot', 'snap'))


def select_contract(loader: Callable[[str], str | None]) -> ContractSelection:
    """Select independently verified provider and nested profiles from source.

    Loader is the sole IO boundary. A missing definition/signature is broken;
    unreadable, ambiguous and unrecognised structure is unknown. Profiles are
    withheld on either kind of problem, independently per module.
    """
    result = ContractSelection()
    cache = {}
    def problem(module, ident, state, detail):
        result.problems.append(dict(module=module, id=ident, state=state,
                                    detail=detail, why='required patch-facing source boundary'))
    def load(path, module, ident, required=True):
        if path not in cache:
            try:
                text = loader(path)
                cache[path] = None if text is None else parse_contract_source(text, path)
            except Unreadable as exc:
                cache[path] = exc
        value = cache[path]
        if isinstance(value, Unreadable):
            problem(module, ident, 'unknown', str(value))
            return None
        if value is None and required:
            problem(module, ident, 'broken', f'{path} does not exist')
        return value
    def signature(module, ident, parsed, symbol, params, forwards=False, synchronous=False):
        if parsed is None:
            return None
        node = find(parsed, symbol)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            problem(module, ident, 'broken', f'{symbol} no longer defines a function')
            return None
        if synchronous and not isinstance(node, ast.FunctionDef):
            problem(module, ident, 'broken', f'{symbol} must remain synchronous')
            return None
        args = node.args
        have = [a.arg for a in (*args.posonlyargs, *args.args)]
        required = len(have) - len(args.defaults)
        if have[:len(params)] != params or (not forwards and (
                required > len(params) or any(d is None for d in args.kw_defaults))):
            problem(module, ident, 'broken', f'{symbol} positional signature changed: {have}')
            return None
        return node
    def require(module, ident, condition, detail):
        if not condition:
            problem(module, ident, 'unknown', detail)

    # Inspect both paths even when one looks healthy: unreadable potential active
    # code cannot be silently ignored. Registry evidence disambiguates stale files.
    b2s = [load(layout.b2_relpath, 'providers', 'provider-layout', False) for layout in PROVIDER_LAYOUTS]
    registry = load('plugins/cloud/remotes.py', 'providers', 'provider-layout', False)
    chosen = None
    if registry is not None:
        chosen = _registry_layout(registry)
        if chosen is None:
            problem('providers', 'provider-layout', 'unknown', 'registry does not uniquely select a known provider directory')
    elif b2s[0] is not None and b2s[1] is None and not any(p['id'] == 'provider-layout' for p in result.problems):
        # Released seven-file inventories predate relocation. Typed layout always
        # requires explicit registry evidence, even when it is the sole path.
        chosen = PROVIDER_LAYOUTS[0]
    else:
        problem('providers', 'provider-layout', 'unknown' if any(b2s) else 'broken',
                'no unique active provider layout')
    result.layout = chosen
    typed = chosen is not None and chosen.id == 'typed'
    if chosen:
        b2 = b2s[PROVIDER_LAYOUTS.index(chosen)]
        cls = find(b2, 'B2RcloneRemote')
        if not isinstance(cls, ast.ClassDef):
            problem('providers', 'b2-remote-class', 'broken', 'B2RcloneRemote is absent')
        elif typed:
            require('providers', 'b2-binding', _has(cls, 'BaseRcloneRemote[B2CredentialsModel]'),
                    'unrecognised typed B2 base binding')
            base = load(chosen.base_relpath, 'providers', 'base-binding')
            init = signature('providers', 'base-binding', base, 'BaseRcloneRemote.__init__', ['self', 'middleware'], synchronous=True)
            require('providers', 'base-binding', _statement(init, 'self.middleware = middleware'), 'base must retain middleware')
            method = signature('providers', 'base-binding', base, 'BaseRcloneRemote.get_restic_config', ['self', 'attributes', 'credentials'], synchronous=True)
            require('providers', 'base-binding', method is not None and not method.decorator_list,
                    'typed provider config must be an undecorated instance method')
            secrets = load('api/v28_0_0/cloud_sync_providers.py', 'providers', 'b2-secrets')
            credentials_cls = find(secrets, 'B2CredentialsModel')
            fields = {n.target.id: n.annotation for n in credentials_cls.body
                      if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)} if credentials_cls else {}
            require('providers', 'b2-secrets', all(name in fields and _has(fields[name], 'Secret[NonEmptyString]')
                    for name in ('account', 'key')), 'B2 credentials must retain explicit secret fields')
            setup = find(registry, 'setup')
            require('providers', 'provider-registry', _has(setup, 'cls(middleware)') and
                    _statement(setup, 'REMOTES[remote.name] = remote'), 'registry must instantiate remotes with middleware')

    restic = load('plugins/cloud_backup/restic.py', 'providers', 'restic-config-fn')
    config = signature('providers', 'restic-config-fn', restic, 'get_restic_config',
                       ['entry', 'credentials'] if typed else ['cloud_backup'], synchronous=True)
    dataclass = find(restic, 'ResticConfig')
    require('providers', 'config-dataclass', isinstance(dataclass, ast.ClassDef) and
            any(isinstance(d, ast.Name) and d.id == 'dataclass' for d in dataclass.decorator_list) and
            {'cmd', 'env'} <= {n.target.id for n in dataclass.body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)},
            'ResticConfig must be a cmd/env dataclass')
    if config:
        require('providers', 'config-flow', _config_flow(config, typed),
                'unrecognised provider, attributes, secret or config return flow')
    if typed:
        path = load('plugins/cloud/path.py', 'providers', 'remote-path')
        helper = signature('providers', 'remote-path', path, 'get_remote_path', ['provider', 'attributes'], synchronous=True)
        expected = '''def get_remote_path(provider, attributes):
    remote_path: str = attributes["folder"].rstrip("/")
    if not remote_path:
        remote_path = "/"
    if provider.buckets:
        remote_path = f"{attributes['bucket']}/{remote_path.lstrip('/')}"
    return remote_path
'''
        require('providers', 'remote-path', helper is not None and
                [_dump(n) for n in helper.body] == [_dump(n) for n in ast.parse(expected).body[0].body],
                'bucket/folder joining semantics are unrecognised')

    if typed:
        for consumer_path in ('plugins/cloud_backup/sync.py', 'plugins/cloud_backup/init.py',
                              'plugins/cloud_backup/restore.py', 'plugins/cloud_backup/snapshot.py'):
            consumer = load(consumer_path, 'providers', 'config-consumer')
            require('providers', 'config-consumer',
                    _consumer_contract(consumer, consumer_path.rsplit('/', 1)[1].removesuffix('.py')),
                    f'{consumer_path} must forward config cmd/env at every supported restic call')

    # Nested selection is independent of provider eligibility and uses its own
    # observed entry/context vs dictionary signatures, not version names.
    sync_tree = load('plugins/cloud_backup/sync.py', 'nested', 'restic-backup')
    sync_node = find(sync_tree, 'restic_backup')
    nested_typed = isinstance(sync_node, ast.FunctionDef) and [a.arg for a in sync_node.args.args][:1] == ['context']
    sync = signature('nested', 'restic-backup', sync_tree, 'restic_backup',
                     ['context', 'job', 'entry', 'credentials'] if nested_typed else ['middleware', 'job', 'cloud_backup'], True)
    crud_tree = load('plugins/cloud/crud.py', 'nested', 'crud-mixin-validate')
    crud = signature('nested', 'crud-mixin-validate', crud_tree, 'CloudTaskServiceMixin._validate',
                     ['self', 'verrors', 'name', 'entry'] if nested_typed else ['self', 'app', 'verrors', 'name', 'data'])
    snapshot_tree = load('plugins/cloud/snapshot.py', 'nested', 'create-snapshot')
    snapshot = signature('nested', 'create-snapshot', snapshot_tree, 'create_snapshot', ['middleware', 'path', 'name'])
    if snapshot:
        returns = [n for n in ast.walk(snapshot) if isinstance(n, ast.Return)]
        require('nested', 'snapshot-tuple', bool(returns) and all(isinstance(n.value, ast.Tuple) and len(n.value.elts) == 2 for n in returns),
                'snapshot must return a pair')
    if nested_typed:
        context_tree = load('service/context.py', 'nested', 'service-context')
        context_init = signature('nested', 'service-context', context_tree, 'ServiceContext.__init__', ['self', 'middleware', 'logger'])
        require('nested', 'service-context', _statement(context_init, 'self.middleware = middleware') and
                _statement(context_init, 'self.logger = logger'), 'context must retain middleware and logger')
        require('nested', 'sync-context', _statement(sync, 'middleware = context.middleware'), 'sync middleware must come from context')
        require('nested', 'sync-entry', _has(sync, 'entry.id') and _has(sync, 'entry.path') and _has(sync, 'entry.snapshot'),
                'sync must use typed task identity/path/snapshot')
        cls = find(crud_tree, 'CloudTaskServiceMixin')
        require('nested', 'crud-service-part', cls is not None and _has(cls, 'SharingTaskServicePart[EntryT]') and
                any(isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == 'schema_prefix' for n in cls.body),
                'typed service part requires schema_prefix discriminator')
        require('nested', 'crud-flow', _has(crud, 'entry.snapshot') and _has(crud, 'entry.path') and
                _has(crud, 'entry.dataset') and _has(crud, 'entry.relative_path'), 'unrecognised typed validation flow')
    flavours = {isinstance(n, ast.AsyncFunctionDef) for n in (sync, crud, snapshot) if n is not None}
    require('nested', 'nested-family', len(flavours) == 1 and (not nested_typed or flavours == {False}),
            'mixed or unknown async/context family')
    plugins = load('utils/plugins.py', 'nested', 'get-service')
    signature('nested', 'get-service', plugins, 'LoadPluginsMixin.get_service', ['self', 'name'])
    # The runtime selects the first namespace defining deletion, not the first
    # implementation whose body we can verify. Uncertainty about a preferred
    # candidate must therefore stop inspection, not be erased by a fallback.
    start = len(result.problems)
    verified_delete = False
    for path, cls_name, namespace in (
            ('plugins/pool_/snapshot.py', 'PoolSnapshotService', 'pool.snapshot'),
            ('plugins/zfs_/snapshot.py', 'ZFSSnapshot', 'zfs.snapshot')):
        delete_tree = load(path, 'nested', 'delete-recursive', False)
        if delete_tree is None:
            if len(result.problems) != start:
                break  # unreadable preferred implementation may be active
            continue
        cls = find(delete_tree, cls_name)
        if not _statement(cls, f'namespace = {namespace!r}'):
            problem('nested', 'delete-recursive', 'unknown', f'{namespace} namespace changed')
            break
        if not any(find(delete_tree, cls_name + '.' + method) is not None
                   for method in ('do_delete', 'delete')):
            continue  # runtime also skips a namespace without deletion
        symbol = cls_name + ('.do_delete' if find(delete_tree, cls_name + '.do_delete') else '.delete')
        delete = signature('nested', 'delete-recursive', delete_tree, symbol, ['self', 'id_', 'options'])
        if delete is not None:
            if _delete_flow(delete, namespace):
                verified_delete = True
                break
            problem('nested', 'delete-recursive', 'unknown', f'{namespace} deletion must forward id and recursive options')
        break  # this candidate is runtime-preferred, even when incompatible
    if not verified_delete and len(result.problems) == start:
        problem('nested', 'delete-recursive', 'broken', 'pool.snapshot.delete and zfs.snapshot.delete absent')
    if chosen and not any(p['module'] == 'providers' for p in result.problems):
        result.provider_profile = 'typed' if typed else 'dict'
    if not any(p['module'] == 'nested' for p in result.problems):
        result.nested_profile = 'typed-sync' if nested_typed else ('dict-async' if flavours == {True} else 'dict-sync')
    return result
