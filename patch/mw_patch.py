#!/usr/bin/env python3
"""Apply and revert truecloud-patch's blocks in middlewared's modules.

Every patch this project makes to a middlewared module is an appended block that
begins with the MARKER line. That makes patching idempotent (truncate at the
marker, re-append) and reverting exact (truncate at the marker, stop).

This is the single implementation of that. It used to live in two places --
apply.sh's heredoc and an inline heredoc in uninstall.sh -- and the uninstall copy
was the untested one.

    python3 mw_patch.py revert-all       # remove every block + the nested module
    python3 mw_patch.py revert-nested    # remove only the nested module's blocks
"""

from __future__ import annotations

import os
import sys
import tempfile

from upstream_contract import PROVIDER_LAYOUTS

MARKER = "\n# TRUECLOUD_PATCH"


def provider_relpaths() -> tuple[tuple[str, ...], ...]:
    """Sweep every known provider location, including stale inactive overlays."""
    return tuple(tuple(layout.b2_relpath.split('/')) for layout in PROVIDER_LAYOUTS) + (
        ('plugins', 'cloud_backup', 'restic.py'),)


#: Keep the public list interface used by existing callers.
PROVIDER_RELPATHS = list(provider_relpaths())

#: Modules the nested-snapshot module patches. Order matters on revert -- see
#: revert(): the loadable module goes first.
NESTED_RELPATHS = [
    ("plugins", "cloud", "crud.py"),
    ("plugins", "cloud_backup", "sync.py"),
    ("plugins", "cloud", "snapshot.py"),
]

#: The importable module the nested blocks depend on.
NESTED_MODULE = ("plugins", "cloud", "_truecloud_nested.py")

#: The update-available alert source. Not a "patch" (it appends nothing to a stock
#: file), but it is a file we install into middlewared and must therefore remove.
ALERT_MODULE = ("alert", "source", "truecloud_patch_update.py")


def _atomic_write(path, content):
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o644
    fd, temporary = tempfile.mkstemp(prefix=".truecloud-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def patch_file(path, block):
    """Append `block`, replacing any block we appended before. Idempotent."""
    with open(path, encoding="utf-8") as fh:
        content = fh.read()
    idx = content.find(MARKER)
    base = content[:idx] if idx != -1 else content
    _atomic_write(path, base.rstrip("\n") + "\n" + block)


def unpatch_file(path):
    """Strip our appended block, restoring the stock file. True if it was patched."""
    try:
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
    except FileNotFoundError:
        return False
    idx = content.find(MARKER)
    if idx == -1:
        return False
    _atomic_write(path, content[:idx].rstrip("\n") + "\n")
    return True


def revert(mw_dir, relpaths, module_relpath=None):
    """Remove our blocks from `relpaths`, and the module at `module_relpath`.

    The module is deleted FIRST. Every injected block is guarded by
    `if _tc_nested is not None`, so once the module is gone the blocks all no-op
    even if a later unpatch fails -- the stock guard comes back regardless.

    Returns the names of what was actually reverted.
    """
    reverted = []
    errors = []

    if module_relpath:
        try:
            os.unlink(os.path.join(mw_dir, *module_relpath))
            reverted.append(module_relpath[-1])
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(str(exc))

    for rel in relpaths:
        try:
            if unpatch_file(os.path.join(mw_dir, *rel)):
                reverted.append(rel[-1])
        except OSError as exc:
            errors.append(str(exc))

    if errors:
        raise OSError('Rollback incomplete: ' + '; '.join(errors))
    return reverted


def revert_providers(mw_dir):
    """Undo both provider blocks without disturbing nested support."""
    return revert(mw_dir, PROVIDER_RELPATHS)


def revert_nested(mw_dir):
    """Undo the nested-snapshot patch only. Leaves the providers patch alone.

    restic.py also carries a block, but it belongs to the providers module --
    reverting it would silently break B2 backups.
    """
    return revert(mw_dir, NESTED_RELPATHS, NESTED_MODULE)


def revert_all(mw_dir):
    """Undo every patch this project applies, and remove every file it installs."""
    reverted = revert(mw_dir, NESTED_RELPATHS + PROVIDER_RELPATHS, NESTED_MODULE)
    try:
        os.unlink(os.path.join(mw_dir, *ALERT_MODULE))
        reverted.append(ALERT_MODULE[-1])
    except OSError:
        pass
    return reverted


def find_middlewared_dir():
    """Directory of the installed `middlewared` package, or None."""
    try:
        import middlewared
    except ImportError:
        return None
    return os.path.dirname(os.path.abspath(middlewared.__file__))


def main(argv):
    if len(argv) < 2 or argv[1] not in ("revert-all", "revert-nested"):
        print(__doc__, file=sys.stderr)
        return 2

    mw_dir = find_middlewared_dir()
    if mw_dir is None:
        print("  middlewared not importable — nothing to revert.")
        return 0

    fn = revert_all if argv[1] == "revert-all" else revert_nested
    reverted = fn(mw_dir)
    if reverted:
        print("  Reverted: " + ", ".join(reverted))
    else:
        print("  Nothing to revert (overlay already removed, or never patched).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
