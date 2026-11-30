"""Offline immutable upstream source fixtures; never imports upstream modules."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).parent / 'fixtures' / 'upstream'


def manifest():
    return json.loads((ROOT / 'manifest.json').read_text())


def tree(name):
    return {item['path']: (ROOT / name / item['path']).read_text()
            for item in manifest()['files'] if item['tree'] == name}


def verify_hashes():
    for item in manifest()['files']:
        data = (ROOT / item['tree'] / item['path']).read_bytes()
        assert hashlib.sha256(data).hexdigest() == item['sha256']
        assert item['sha256'] == item['full_source_sha256']
        assert item['sha'] == manifest()['shas'][item['tree']]


def extract_function(text, symbol, bindings):
    """Execute only one parsed function with explicit external boundary bindings.

    Decorators are intentionally not executed. Postponed annotations allow the
    pinned PEP695 helper's erased type parameter to remain in annotations.
    """
    from patch.upstream_contract import parse_contract_source
    module = parse_contract_source(text, '<fixture>')
    nodes = module.body
    for part in symbol.split('.'):
        node = next(n for n in nodes if isinstance(n, (ast.ClassDef, ast.FunctionDef,
                                                      ast.AsyncFunctionDef)) and n.name == part)
        nodes = node.body
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise ValueError('only individual functions may execute')
    node.decorator_list = []
    program = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), node], type_ignores=[])
    ast.fix_missing_locations(program)
    namespace = dict(bindings)
    exec(compile(program, '<pinned-function>', 'exec'), namespace)
    return namespace[node.name]
