#!/bin/bash
# patch/apply.sh — registered as a TrueNAS PREINIT initshutdownscript.
#
# PREINIT scripts are executed BY middlewared itself (ix-preinit.service runs
# `midclt call initshutdownscript.execute_init_tasks PREINIT`, ordered after
# ix-zfs.service pool import). So when this script runs at boot, middlewared
# is already up and has already imported the stock modules — the on-disk
# patch alone cannot reach the running process.
#
# TrueNAS updates replace /usr/ entirely; this script re-applies three patches:
#
#   1. Backend — b2.py and restic.py are patched directly in the overlay.
#      On a boot run, a single detached middlewared restart is scheduled
#      (Step 3) so the patched modules actually get loaded.
#
#   2. Nested-dataset snapshots — installs _truecloud_nested.py and patches
#      plugins/cloud/{snapshot,crud}.py + plugins/cloud_backup/sync.py so the
#      "Take Snapshot" option works on a dataset that has child datasets.
#      Stock middleware refuses that config, because it points the backup tool
#      at the PARENT's .zfs/snapshot/ where children are invisible — it would
#      silently back up a near-empty tree. We stage a complete tree of
#      per-dataset bind mounts and only then relax the guard.
#
#   3. Angular JS bundle — Widens the TrueCloud Backup credential dropdown
#                          from Storj-only to include S3 and B2. Served from
#                          disk per request, so no restart is needed for it.
#
# Design principle: every step is independently fail-safe.
# A failed patch logs a warning and continues; middlewared always starts.
# Never use `set -e` in a PREINIT script.

# Derive PATCH_DIR from this script's location (parent of the patch/ directory).
PATCH_DIR="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$PATCH_DIR/apply.log"
VERSION="0.10.0"

# Rotate log at 512 KB to avoid unbounded growth on a system volume.
# Keep two prior generations (.1 and .2) so the last three boots are always available.
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 524288 ]; then
    [ -f "${LOG}.1" ] && mv "${LOG}.1" "${LOG}.2"
    mv "$LOG" "${LOG}.1"
fi

exec >> "$LOG" 2>&1
echo "=== $(date -Iseconds) [v${VERSION}] ==="

# Kill switch: if this file exists, skip all patching and exit cleanly.
# Recovery: touch "$PATCH_DIR/disabled" (then reboot or restart middlewared).
if [ -f "$PATCH_DIR/disabled" ]; then
    echo "Kill switch active ($PATCH_DIR/disabled exists) — patch not applied."
    echo "To re-enable: rm $PATCH_DIR/disabled"
    echo "=== done ==="
    exit 0
fi

# Mounts a writable overlayfs on $1 using /run (tmpfs) for the upper/work dirs
# when the directory is read-only.  The overlay is volatile per boot; this
# PREINIT script recreates it on every boot.
# Returns 0 if the directory is now writable, 1 if it could not be made so.
_ensure_writable() {
    local dir="$1" tag="$2"
    # Already writable?
    if touch "$dir/.truecloud-probe" 2>/dev/null; then
        rm -f "$dir/.truecloud-probe"
        return 0
    fi
    # Not writable, so any overlay of ours listed on this directory is a
    # SHADOWED leftover rather than a working mount: something remounted the
    # hierarchy above it -- a systemd-sysext merge/refresh over /usr, or
    # middlewared's own docker.configure_nvidia -- and buried it. A live
    # overlay of ours is always writable, so this must never be treated as
    # "already done"; doing so is what let a buried overlay pass for a healthy
    # one and left the backend patch on disk but never loaded.
    if mount | grep -qF "truecloud-${tag} on ${dir} "; then
        echo "NOTICE: a previous truecloud-${tag} overlay on $dir is shadowed --"
        echo "NOTICE: the hierarchy above it was remounted. Detaching and re-mounting."
        umount -l "$dir" 2>/dev/null
    fi
    # Keep the SAME upperdir across re-mounts: it holds everything patched
    # earlier this boot, so re-mounting restores those files intact instead of
    # re-deriving them. The workdir is scratch and must be empty, so it is
    # recreated -- a stale one left behind by a detached mount fails the mount.
    local upper="/run/truecloud-${tag}-upper" work="/run/truecloud-${tag}-work"
    mkdir -p "$upper"
    rm -rf "$work" 2>/dev/null
    mkdir -p "$work"
    if mount -t overlay "truecloud-${tag}" \
           -o "lowerdir=$dir,upperdir=$upper,workdir=$work" "$dir" 2>/dev/null; then
        echo "OK: Mounted writable overlay on $dir"
        return 0
    fi
    # A lazily-detached overlay releases its workdir only once its last user is
    # gone, and overlayfs refuses a workdir that is still in use. That would turn
    # the re-mount this function exists to perform into a hard failure, so retry
    # once on a private workdir. It is scratch in /run (tmpfs) and goes away at
    # the next boot; the upperdir, which holds the patched files, is unchanged.
    work="/run/truecloud-${tag}-work.$$"
    rm -rf "$work" 2>/dev/null
    mkdir -p "$work"
    if mount -t overlay "truecloud-${tag}" \
           -o "lowerdir=$dir,upperdir=$upper,workdir=$work" "$dir" 2>/dev/null; then
        echo "OK: Mounted writable overlay on $dir (fresh workdir)"
        return 0
    fi
    rmdir "$work" 2>/dev/null
    echo "WARNING: overlay mount failed on $dir — backend patch will be skipped."
    return 1
}

# Find the Python interpreter that middlewared actually uses.
# On TrueNAS SCALE, /usr/bin/middlewared is usually a Python entry-point script
# with a shebang pointing at the right interpreter (system or venv).
# The shebang is read with dd (no Python startup cost); import verification is
# deferred to the combined subprocess below which handles failure gracefully.
find_mw_python() {
    local py="python3"
    local shebang=""

    if [ -x /usr/bin/middlewared ]; then
        # Read the first line safely (max 256 bytes) — avoids reading a binary ELF
        shebang=$(dd if=/usr/bin/middlewared bs=256 count=1 2>/dev/null | head -1 || true)

        if [[ "$shebang" =~ ^'#!'(/[^[:space:]]+python[^[:space:]]*) ]]; then
            py="${BASH_REMATCH[1]}"
        elif [[ "$shebang" =~ ^'#!/usr/bin/env '(python[^[:space:]]*) ]]; then
            py=$(command -v "${BASH_REMATCH[1]}" 2>/dev/null || echo "python3")
        fi
    fi

    echo "$py"
}

PYTHON=$(find_mw_python)
echo "Using Python: $PYTHON"

# ── Discover paths + native support check (single Python subprocess) ──────────
# Combines what were previously four separate Python invocations into one to
# avoid repeated interpreter startup overhead under the PREINIT timeout budget.

# The patch has two independent modules, and each retires on its own:
#
#   providers  — B2/S3 credentials for TrueCloud Backup (b2.py, restic.py, UI)
#   nested     — snapshots on datasets that have child datasets (cloud/*.py)
#
# TrueNAS may well ship one natively long before the other, so a single
# all-or-nothing kill switch would silently take a still-needed module down with
# the superseded one. Each module is detected separately and skipped on its own;
# the global kill switch fires only once BOTH are native.

_tc_info=$("$PYTHON" -c "
import os

result = {'native_b2': 'no', 'native_nested': 'no', 'site_pkg': '', 'mw_dir': ''}

try:
    import middlewared
    mw_file = os.path.abspath(middlewared.__file__)
    result['mw_dir']   = os.path.dirname(mw_file)
    result['site_pkg'] = os.path.dirname(os.path.dirname(mw_file))
except ImportError:
    try:
        import site
        result['site_pkg'] = site.getsitepackages()[0]
    except Exception:
        pass

# No supported native B2 implementation exists in the audited pinned sources.
# An override (even returning a string/dict pair) proves neither credential flow
# nor usable repository construction, and cannot justify permanent retirement.
# As in compat.check(), leave native_b2=no until an actual upstream implementation
# supplies a reviewed positive contract. Do not import/execute provider code to
# guess capability. The independent compatibility preflight below still selects
# the layout/profile and refuses unsafe injection; no-native does not mean safe.

# nested: stock gates nested datasets with a validation in plugins/cloud/crud.py.
# A missing guard is uncertainty, not evidence of native traversal. No known
# positive native nested contract is recognized yet; compatibility decides injection.
#
# Only look at the STOCK part of the file. Our own CRUD_BLOCK quotes the guard
# message (it filters on it), so scanning the whole file would find the string in
# our own patch and conclude the guard is still there. That happens to be
# harmless today because detection runs before patching, but it makes the probe
# silently order-dependent -- so cut our block off explicitly.
#
# If the file cannot be read we assume 'no' and keep patching: worst case the
# patch declines to apply and the option simply stays unavailable.
try:
    crud = os.path.join(result['mw_dir'], 'plugins', 'cloud', 'crud.py')
    with open(crud, encoding='utf-8', errors='replace') as fh:
        stock_src = fh.read().split('\n# TRUECLOUD_PATCH', 1)[0]
    # The guard message is SPLIT across adjacent string literals in the source:
    #
    #     verrors.add(..., 'This option is only available for datasets that have no further '
    #                      'nesting')
    #
    # Python concatenates those at runtime, so the errmsg is contiguous -- but the
    # SOURCE never contains the whole phrase. A raw search finds nothing, concludes
    # iX removed the guard, and silently skips this module FOREVER. (Caught only by
    # running the probe against real middlewared.)
    #
    # Strip whitespace and quote characters, then match the compacted phrase. That
    # is robust to any wrapping or concatenation style iX may use.
    _drop = str.maketrans('', '', ' \\t\\n\\r' + chr(34) + chr(39))
    if 'nofurthernesting' not in stock_src.translate(_drop):
        result['native_nested'] = 'unknown'  # absence is not proof of traversal
except Exception:
    pass

print(result['native_b2'])
print(result['native_nested'])
print(result['site_pkg'])
print(result['mw_dir'])
" 2>/dev/null || printf 'no\nno\n\n\n')

_tc_native_b2=$(printf '%s' "$_tc_info"     | sed -n '1p')
_tc_native_nested=$(printf '%s' "$_tc_info" | sed -n '2p')
SITE_PKG=$(printf '%s' "$_tc_info"          | sed -n '3p')
_MW_DIR=$(printf '%s' "$_tc_info"           | sed -n '4p')

# Record the resolved middlewared directory so patch/wait_restart.sh can check,
# without re-deriving any of this, whether the patched modules are still on the
# live filesystem path at the moment it restarts middlewared.
if [ -n "$_MW_DIR" ]; then
    printf '%s\n' "$_MW_DIR" > "$PATCH_DIR/.mw_dir" 2>/dev/null
fi

# Nested support is opt-in; if it was never enabled, it cannot be the reason to
# keep the patch alive.
if [ -f "$PATCH_DIR/nested_snapshots_enabled" ]; then
    _NESTED_ENABLED=1
else
    _NESTED_ENABLED=0
fi

# ── compatibility preflight ──────────────────────────────────────────────────
#
# The native probes above ask "has iX made this module unnecessary?". This asks the
# other question, the dangerous one: "has iX changed middleware so that this module
# no longer WORKS?"
#
# middlewared is internal API with no stability contract, and TrueNAS 26 rewrites
# the entire cloud_backup path from async to synchronous. Every block the nested
# module injects is an `async def` wrapping an `await`ed original; on 26 that hands
# sync.py a coroutine where it unpacks a tuple. The backup does not fail cleanly --
# it fails at the point where you needed it.
#
# tools/compat.py records what each module assumes and checks it against the
# middlewared ACTUALLY INSTALLED HERE. A module whose assumptions no longer hold is
# not applied. Stock TrueNAS without a feature beats TrueNAS with a broken one.
#
# Fail closed per feature: only a positively verified contract permits injection.
# Unknown/malformed results or checker failure remove stale blocks for this run;
# they never create a persistent retirement marker.
_TC_COMPAT_JSON="$PATCH_DIR/incompatible.json"
rm -f "$_TC_COMPAT_JSON"

_tc_incompatible=0
_tc_compat=unknown

# No middlewared directory means the checker has nothing to read -- every module
# would look "broken" because every file is missing, which is the strongest possible
# evidence derived from the weakest possible input. Skip the preflight entirely and
# let the existing "Cannot determine middlewared directory" path handle it.
if [ -z "$_MW_DIR" ]; then
    echo "NOTICE: middlewared directory unknown; skipping the compatibility preflight."
    _tc_compat=$(printf 'unknown\nunknown\n')
else
_tc_compat=$("$PYTHON" - "$PATCH_DIR" "$_MW_DIR" "$_TC_COMPAT_JSON" 2>/dev/null <<'PYEOF' || printf 'unknown\nunknown\n'
import json, os, sys

patch_dir, mw_dir, out_path = sys.argv[1], sys.argv[2], sys.argv[3]

# APPEND, never insert(0) -- see the note by the mw_patch import below. Shadowing
# the stdlib for this interpreter is a much worse failure than not finding compat.
sys.path.append(os.path.join(patch_dir, 'tools'))
try:
    import compat
    result = compat.check_tree(mw_dir)
except Exception as exc:
    result = {m: {'ok': False, 'unknown': True,
                  'problems': [f'Compatibility checker failed: {type(exc).__name__}: {exc}']}
              for m in ('providers', 'nested')}

def verdict(r):
    # Deliberately NOT exempting 'native' here, unlike the CI matrix.
    #
    # 'native' answers "do we still NEED this module?"; 'ok' answers "is it still
    # SAFE to inject?". They are different questions, and letting native mask a
    # broken assumption conflates them: a future TrueNAS that both reworded the
    # nesting guard (-> native) AND changed the signatures (-> broken) would read
    # as safe, and we would patch it anyway.
    #
    # Refusing to apply is the correct action for BOTH answers -- a native module
    # is unnecessary and a broken one is dangerous -- so the apply path only has to
    # ask whether the assumptions hold. Whether the feature went native is decided
    # separately, by the probes above, and only affects the wording of the notice.
    if not isinstance(r, dict) or type(r.get('ok')) is not bool:
        return 'unknown'
    # Same precedence as compat._verdict: a definite break outranks an unknown.
    if r['ok'] is False:
        return 'broken'
    if r.get('unknown') is not False or not isinstance(r.get('problems'), list) or r['problems']:
        return 'unknown'
    return 'ok'

if not isinstance(result, dict):
    result = {}
result = {m: result.get(m) for m in ('providers', 'nested')}
broken = {m: r for m, r in result.items() if verdict(r) != 'ok'}
if broken:
    # The alert source reads this. Written before we print, so a box that is
    # incompatible always has the evidence on disk even if apply.sh dies later.
    try:
        with open(out_path, 'w', encoding='utf-8') as fh:
            json.dump(broken, fh, indent=2)
    except OSError:
        pass

print(verdict(result['providers']))
print(verdict(result['nested']))
PYEOF
)
fi

_tc_compat_providers=$(printf '%s' "$_tc_compat" | sed -n '1p')
_tc_compat_nested=$(printf '%s' "$_tc_compat"    | sed -n '2p')

# Is either module still doing something useful -- and can it still be applied?
_providers_needed=1
[ "$_tc_native_b2" = "yes" ] && _providers_needed=0

_nested_needed=0
if [ "$_NESTED_ENABLED" = "1" ] && [ "$_tc_native_nested" != "yes" ]; then
    _nested_needed=1
fi

# The native checks above have already zeroed _*_needed for anything TrueNAS now
# does itself, and printed the (good) news. Only complain about a module that is
# still NEEDED and no longer fits -- otherwise a version that took a feature native
# AND reshaped the module would be announced as "NOT COMPATIBLE", which is alarming
# and false.
if [ "$_tc_compat_providers" != "ok" ] && [ "$_providers_needed" = "1" ]; then
    echo "WARNING: truecloud-patch providers are incompatible or unverified ($_tc_compat_providers)."
    echo "WARNING:   The B2/S3 providers module will NOT be applied. TrueCloud is"
    echo "WARNING:   left stock, so B2/S3 tasks will not run until this is fixed."
    echo "WARNING:   Details: $_TC_COMPAT_JSON"
    _providers_needed=0
    _tc_incompatible=1
fi

if [ "$_tc_compat_nested" != "ok" ] && [ "$_nested_needed" = "1" ]; then
    echo "WARNING: truecloud-patch's nested-snapshot module is incompatible or unverified ($_tc_compat_nested) on"
    echo "WARNING:   this TrueNAS version and will NOT be applied. Tasks that need it"
    echo "WARNING:   still report success but MISS child datasets. Disable them."
    echo "WARNING:   Details: $_TC_COMPAT_JSON"
    _nested_needed=0
    _tc_incompatible=1
fi

# Shared by native retirement and provider skips/rollback. Do not persist the
# kill switch or reload middleware until the previous UI affordance is removed.
_tc_restore_provider_ui() {
    while IFS= read -r -d '' _ui_backup; do
        if ! _ensure_writable "$(dirname "$_ui_backup")" "ui" ||
           ! mv -f -- "$_ui_backup" "${_ui_backup%.pre-truecloud-patch}"; then
            echo "ERROR: Provider UI rollback failed; manual recovery required: $_ui_backup"
            return 3
        fi
    done < <(find /usr/share/truenas/webui /usr/share/truenas-ui /var/www/truenas \
                  -name '*.js.pre-truecloud-patch' -print0 2>/dev/null)
}

_tc_unmount_overlays() {
    for _tag in mw ui; do
        if mount | grep -qF "truecloud-${_tag} on "; then
            _mnt=$(mount | grep "truecloud-${_tag} on " | awk '{print $3}' | head -1)
            if umount "$_mnt" 2>/dev/null; then
                echo "NOTICE: Unmounted overlay on $_mnt"
            fi
        fi
    done
}

# Remove stale features before ANY early exit, including repeated apply after an
# uncertain preflight. Failure is not stock restoration and must stop this run.
if [ -n "$_MW_DIR" ] && { [ "$_providers_needed" = "0" ] || [ "$_nested_needed" = "0" ]; }; then
    if ! _ensure_writable "$SITE_PKG" "mw"; then
        echo "ERROR: Cannot remove stale patches; manual recovery required."
        exit 1
    fi
    if ! "$PYTHON" - "$PATCH_DIR/patch" "$_MW_DIR" "$_providers_needed" "$_nested_needed" <<'PYEOF'
import sys
sys.path.append(sys.argv[1])
from mw_patch import revert_nested, revert_providers
errors = []
for needed, revert in ((sys.argv[3], revert_providers), (sys.argv[4], revert_nested)):
    if needed == '0':
        try:
            revert(sys.argv[2])
        except Exception as exc:
            errors.append(str(exc))
if errors:
    print('ERROR: Rollback incomplete; manual recovery required: ' + '; '.join(errors))
    sys.exit(1)
PYEOF
    then
        exit 1
    fi
fi

# INCOMPATIBLE is not the same as RETIRED, and must never take the same exit.
#
# The kill switch below is permanent -- apply.sh checks for it and returns early on
# every future boot -- and only install.sh removes it, NOT update.sh. That is right
# for retirement ("TrueNAS does this natively now; stop forever"), and catastrophic
# for incompatibility: on TrueNAS 26 the providers module fails its assumptions and
# nested is opt-out by default, so BOTH would be zero, the kill switch would fire,
# and the very release that fixes 26 could never re-enable itself. The user would
# run `bash update.sh` -- exactly what the update alert tells them to do -- and the
# patch would stay dead, silently, with their B2 backups off.
#
# So: incompatible means "apply nothing THIS boot, and try again next boot". The
# fix ships, update.sh checks it out, the next boot re-runs the preflight, the
# assumptions hold, and the patch comes back by itself.
if [ "$_tc_incompatible" = "1" ] && [ "$_providers_needed" = "0" ] && [ "$_nested_needed" = "0" ]; then
    echo "NOTICE: No new features can be applied — continuing to load the safe rollback state."
    echo "NOTICE: The kill switch is deliberately NOT set: this is an incompatibility,"
    echo "NOTICE: not a retirement. Install a release that supports this TrueNAS"
    echo "NOTICE:   bash $PATCH_DIR/update.sh"
    echo "NOTICE: and the patch will re-apply itself on the next boot."
    # Keep the restored files visible and reach restart scheduling: an already
    # running middlewared may still hold wrappers removed from disk above.
fi

if [ "$_tc_incompatible" = "0" ] && [ "$_providers_needed" = "0" ] && [ "$_nested_needed" = "0" ]; then
    echo "NOTICE: Nothing left for truecloud-patch to do:"
    [ "$_tc_native_b2" = "yes" ] && echo "NOTICE:   - TrueNAS now provides native B2 restic support."
    if [ "$_tc_native_nested" = "yes" ]; then
        echo "NOTICE:   - TrueNAS now handles snapshots on nested datasets natively."
    elif [ "$_NESTED_ENABLED" = "0" ]; then
        echo "NOTICE:   - Nested-dataset snapshots are not enabled (opt-in)."
    fi
    _tc_restore_provider_ui || exit 3
    echo "NOTICE: Setting kill switch; patching will be skipped on all future boots."
    echo "NOTICE: Run the following to fully remove the patch:"
    echo "NOTICE:   bash $PATCH_DIR/uninstall.sh"
    touch "$PATCH_DIR/disabled"
    _tc_unmount_overlays
    # Removed wrappers may still be loaded, including on a manual repeated apply.
    # Defer rather than restarting the middlewared job runner synchronously.
    if [ "${TRUECLOUD_REAPPLY:-0}" = "1" ]; then
        echo "Re-apply pass from wait_restart.sh — that unit owns the restart."
    else
        systemctl reset-failed truecloud-mw-restart.service 2>/dev/null
        if systemd-run --no-block --collect --unit=truecloud-mw-restart \
               /bin/bash "$PATCH_DIR/patch/wait_restart.sh"; then
            echo "OK: Scheduled deferred middlewared restart after retirement."
        else
            echo "WARNING: Could not schedule restart; stale wrappers may remain loaded."
            echo "  Restart manually after the system settles: systemctl restart middlewared"
        fi
    fi
    echo "=== done ==="
    exit 0
fi

if [ "$_providers_needed" = "0" ] && [ "$_tc_native_b2" = "yes" ]; then
    echo "NOTICE: TrueNAS now provides native B2 restic support — the providers module"
    echo "NOTICE: is superseded and will be skipped. The nested-snapshot module is still"
    echo "NOTICE: active, so the patch stays installed."
fi
if [ "$_NESTED_ENABLED" = "1" ] && [ "$_tc_native_nested" = "yes" ]; then
    echo "NOTICE: TrueNAS now handles nested-dataset snapshots natively — that module is"
    echo "NOTICE: superseded and will be skipped. You can drop --enable-nested-snapshots."
fi

# ── Step 1: backend patch ─────────────────────────────────────────────────────

echo "--- backend patch ---"

_backend_ok=0

if [ -z "$SITE_PKG" ]; then
    echo "ERROR: Cannot determine site-packages directory; refusing activation; manual recovery required."
    echo "  Run: $PYTHON -c \"import site; print(site.getsitepackages())\""
    exit 1
elif [ -z "$_MW_DIR" ]; then
    echo "ERROR: Cannot determine middlewared directory; refusing activation; manual recovery required."
    exit 1
elif ! _ensure_writable "$SITE_PKG" "mw"; then
    echo "ERROR: Cannot make site-packages writable; refusing activation; manual recovery required."
    exit 1
else
    _B2_PY="$_MW_DIR/rclone/remote/b2.py"
    _RESTIC_PY="$_MW_DIR/plugins/cloud_backup/restic.py"
    _CLOUD_DIR="$_MW_DIR/plugins/cloud"
    _SYNC_PY="$_MW_DIR/plugins/cloud_backup/sync.py"
    _NESTED_SRC="$PATCH_DIR/patch/truecloud_nested.py"

    # Each module is applied only if it is still needed. _providers_needed and
    # _nested_needed were computed above (native-support detection + the opt-in
    # marker), so one module going native never disables the other.
        # ── patch b2.py + restic.py + nested-snapshot + hook_status.json ────────
        # (single subprocess: PREINIT has a tight timeout budget)
        if "$PYTHON" - "$_B2_PY" "$_RESTIC_PY" "$PATCH_DIR/hook_status.json" \
                      "$_CLOUD_DIR" "$_SYNC_PY" "$_NESTED_SRC" \
                      "$_providers_needed" "$_nested_needed" "$_NESTED_ENABLED" \
                      "$_tc_native_nested" << 'PYEOF'
import json, os, sys, time

b2_path, restic_path, status_path = sys.argv[1], sys.argv[2], sys.argv[3]
cloud_dir, sync_path, nested_src = sys.argv[4], sys.argv[5], sys.argv[6]
providers_needed = sys.argv[7] == "1"
nested_needed = sys.argv[8] == "1"
nested_enabled = sys.argv[9] == "1"
nested_native = sys.argv[10] == "yes"

B2_BLOCK = """
# TRUECLOUD_PATCH — added by truenas-truecloud-patch/patch/apply.sh
def _tc_get_restic_config(task):
    p = task["credentials"]["provider"]
    if not isinstance(p, dict):
        # TrueNAS <= 24.10: provider is the type string ("B2") and the
        # account/key live in the credential's attributes dict. 25.04+
        # moved them into a provider dict.
        p = task["credentials"]["attributes"]
    return "", {"B2_ACCOUNT_ID": p["account"], "B2_ACCOUNT_KEY": p["key"]}

_tc_get_restic_config._truecloud_patched = True
B2RcloneRemote.get_restic_config = staticmethod(_tc_get_restic_config)
B2RcloneRemote.restic = True
"""

B2_TYPED = """
# TRUECLOUD_PATCH — added by truenas-truecloud-patch/patch/apply.sh
def _tc_get_restic_config(self, attributes, credentials) -> tuple[str, dict[str, str]]:
    return "", {"B2_ACCOUNT_ID": credentials.account.get_secret_value(),
                "B2_ACCOUNT_KEY": credentials.key.get_secret_value()}

_tc_get_restic_config._truecloud_patched = True
B2RcloneRemote.get_restic_config = _tc_get_restic_config
B2RcloneRemote.restic = True
"""

RESTIC_BLOCK = """
# TRUECLOUD_PATCH — added by truenas-truecloud-patch/patch/apply.sh
try:
    _tc_orig_get_restic_config = get_restic_config
except NameError:
    pass  # get_restic_config not in this module; TrueNAS restructured restic.py
else:
    def get_restic_config(cloud_backup):
        import dataclasses as _dc
        result = _tc_orig_get_restic_config(cloud_backup)
        cmd = list(result.cmd)
        for i, part in enumerate(cmd):
            if part.startswith("--repo=") or part.startswith("--repository="):
                pfx, _, url = part.partition("=")
                pfx += "="
            elif i and cmd[i - 1] in ("-r", "--repo", "--repository"):
                pfx = None
                url = part
            else:
                continue
            scheme, sep, rest = url.partition(":")
            if not sep:
                break
            changed = False
            if rest.startswith("/") and not rest.startswith("//"):
                rest = rest[1:]
                changed = True
            if scheme == "b2" and "/" in rest:
                rest = rest.replace("/", ":", 1)
                changed = True
            if changed:
                new_url = scheme + ":" + rest
                cmd[i] = pfx + new_url if pfx is not None else new_url
                try:
                    return _dc.replace(result, cmd=cmd)
                except TypeError:
                    return result._replace(cmd=cmd)
            break
        return result

    get_restic_config._truecloud_patched = True
"""

# Same repo-only transformation; only the upstream calling convention differs.
RESTIC_TYPED = RESTIC_BLOCK.replace(
    'def get_restic_config(cloud_backup):',
    'def get_restic_config(entry, credentials):',
).replace('_tc_orig_get_restic_config(cloud_backup)',
          '_tc_orig_get_restic_config(entry, credentials)')
assert 'def get_restic_config(entry, credentials):' in RESTIC_TYPED
assert '_tc_orig_get_restic_config(entry, credentials)' in RESTIC_TYPED

# ── nested-dataset snapshot support ───────────────────────────────────────────
# Stock middleware refuses `snapshot=true` on a path containing child datasets,
# because it points the backup tool at the PARENT dataset's .zfs/snapshot/,
# where child datasets are INVISIBLE -- it would silently back up a near-empty
# tree. That guard is correct. We implement the missing traversal (a staging
# tree of per-dataset bind mounts) and only then relax the guard.
#
# Fail-safe direction: if any of these three blocks fails to apply, the stock
# guard remains and the option simply stays unavailable. We never end up with
# the guard removed but the traversal missing -- that would be a silently empty
# backup, the worst possible outcome.

# ── nested blocks: one core, two wrappers ─────────────────────────────────────
#
# TrueNAS <= 25.10 has an ASYNC cloud_backup path; TrueNAS 26 rewrote it SYNCHRONOUS
# (`middleware.call_sync` throughout, no awaits). An `async def` wrapper on 26 hands
# sync.py a coroutine where it unpacks a tuple, and a `def` wrapper on 25.10 blocks
# the event loop. So each block is assembled from:
#
#   * a CORE, written once, synchronous, using middleware.call_sync -- which is safe
#     from a worker thread and deadlocks on the event loop; and
#   * a WRAPPER matching the stock function's own flavour, chosen at apply time by
#     reading whether the installed middlewared declares it `async def`.
#
# On <= 25.10 the async wrapper hops to a thread via `await middleware.run_in_thread`
# -- exactly the thread call_sync needs. On 26 the stock function is already running
# in middlewared's thread pool (its own code calls call_sync), so the sync wrapper
# calls the core directly.
#
# The logic that matters -- snapshots, bind mounts, failure modes -- exists once.
# An async twin would mean every future fix had to land twice, and the one that got
# missed would be the one that eats a backup.

_NESTED_IMPORT = """
# TRUECLOUD_PATCH — added by truenas-truecloud-patch/patch/apply.sh
try:
    from middlewared.plugins.cloud import _truecloud_nested as _tc_nested
except ImportError:
    _tc_nested = None
"""

SNAPSHOT_CORE = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_create_snapshot = create_snapshot

    def _tc_stage(middleware, path, name, snapshot, snap_path, excludes=()):
        # Synchronous, and always called from a worker thread (see above).
        #
        # ONLY cloud_backup. Bail out before touching anything otherwise.
        #
        # create_snapshot is module-global in plugins/cloud/snapshot.py and is
        # imported by cloud_sync.py as well as cloud_backup/sync.py -- so this
        # wrapper sits in the path of every rclone/Storj CloudSync task with
        # snapshot=true, not just ours. Two consequences, and the second is worse:
        #
        #   * everything below is a NEW failure mode for tasks that worked before we
        #     were installed. A `zfs list` that errors would break a CloudSync job
        #     we have no business touching.
        #   * if a CloudSync task ever were staged, nothing would ever tear it down:
        #     the teardown is wired into cloud_backup's restic_backup finally, and
        #     CRUD_BLOCK deliberately leaves CloudSync's nesting guard intact. The
        #     bind mounts would pin the snapshot forever.
        #
        # cloud_backup names its snapshot "cloud_backup-<id>"; cloud_sync names it
        # "cloud_sync-<id>"; the stock default is "cloud_task-onetime". Anything that
        # is not ours gets stock behaviour, untouched, with no extra middleware call.
        if not name.startswith("cloud_backup"):
            return snapshot, snap_path

        _logger = getattr(middleware, "logger", None)
        try:
            if excludes:
                _tc_nested.verify_excluded_snapshot(snapshot, excludes, logger=_logger)
            # Enumerate datasets AFTER the snapshot, never before. The snapshot is
            # the point-in-time truth; a list read beforehand could miss a dataset
            # created in the gap, which the recursive snapshot WOULD capture but
            # our staging plan would not -- silently omitting it from the backup.
            # Read afterwards, an unsnapshotted dataset instead trips the isdir()
            # check in plan_staging and fails the run loudly. Loud beats silent.
            # query_filesystems() reads ZFS directly. It deliberately does NOT use
            # pool.dataset.query: that applies a visibility policy and hides
            # TrueNAS-internal datasets (ix-apps/*, .system/*, .ix-virt/*) -- 84 of
            # 270 on a real pool, including live app data. Staging from the filtered
            # view omits them silently, which is the one thing this must never do.
            datasets = _tc_nested.query_filesystems(middleware)
            # OUR copy of get_dataset_recursive, not the host module's: TrueNAS 26
            # deleted that helper (create_snapshot uses filesystem.statfs now), so
            # calling it out of the module namespace is a NameError there.
            dataset, nested = _tc_nested.get_dataset_recursive(datasets, path)

            if not nested:
                # Nothing to STAGE -- but we still own the SWEEP, and that is not a
                # formality. Stock decides `recursive` by its own rule, and on 26 that
                # rule is no longer ours: it snapshots recursively whenever the backup
                # path IS the dataset's mountpoint (filesystem.statfs), while
                # get_dataset_recursive() sees nothing to stage when the only
                # descendants are ZVOLs or legacy/none-mountpoint datasets. Stock then
                # deletes the PARENT ONLY. Without this, one snapshot per descendant is
                # orphaned on every run, forever, with no sidecar and no GC to find it --
                # and the backup still reports success.
                _tc_nested.own_snapshot(middleware, name, snapshot, logger=_logger)
                return snapshot, snap_path

            staging_root = _tc_nested.stage_nested(
                middleware, path, snapshot,
                dataset["name"], dataset["properties"]["mountpoint"]["value"],
                name, datasets, logger=_logger,
            )
        except Exception:
            # The snapshot exists, but this exception means sync.py never completes
            # `snapshot, local_path = create_snapshot(...)`, so its local `snapshot`
            # stays None and its `finally` deletes NOTHING. Sweep the tree ourselves
            # or leak the parent plus one snapshot per descendant dataset (160+ here)
            # on every failed run.
            #
            # The sweep is itself wrapped: a cleanup that raises would REPLACE the
            # original exception with its own, hiding why the backup actually failed.
            # An error handler must not be able to lose the error.
            try:
                _tc_survivors = _tc_nested.delete_snapshot_tree(
                    middleware, snapshot, logger=_logger,
                )
            except Exception as _tc_sweep_err:
                _tc_survivors = [snapshot]
                if _logger:
                    _logger.error("truecloud-patch: sweep confirmation failed: %r", _tc_sweep_err)
            if _tc_survivors and _logger:
                _logger.error(
                    "truecloud-patch: BACKUP FAILED; current recursive tree %s; "
                    "surviving/unconfirmed snapshots: %s. Custody recording may have "
                    "failed. Manual recovery: inspect zfs list -t snapshot -r %s, "
                    "unmount users, then zfs destroy -r '%s' for this exact tree.",
                    snapshot, ", ".join(_tc_survivors), snapshot.partition("@")[0], snapshot,
                )
            raise

        return snapshot, staging_root
"""

SNAPSHOT_ASYNC = SNAPSHOT_CORE + """
    async def create_snapshot(middleware, path, name="cloud_task-onetime"):
        _tc_middleware, _tc_excludes = middleware, ()
        if name.startswith("cloud_backup-"):
            _tc_excludes = await middleware.run_in_thread(_tc_nested.snapshot_excludes, name)
        if _tc_excludes:
            _tc_middleware = _tc_nested.ExcludingMiddleware(middleware, _tc_excludes)
        snapshot, snap_path = await _tc_orig_create_snapshot(_tc_middleware, path, name)
        return await middleware.run_in_thread(
            _tc_stage, middleware, path, name, snapshot, snap_path, _tc_excludes,
        )

    create_snapshot._truecloud_patched = True
"""

SNAPSHOT_SYNC = SNAPSHOT_CORE + """
    def create_snapshot(middleware, path, name="cloud_task-onetime"):
        _tc_middleware, _tc_excludes = middleware, ()
        if name.startswith("cloud_backup-"):
            _tc_excludes = _tc_nested.snapshot_excludes(name)
        if _tc_excludes:
            _tc_middleware = _tc_nested.ExcludingMiddleware(middleware, _tc_excludes)
        snapshot, snap_path = _tc_orig_create_snapshot(_tc_middleware, path, name)
        return _tc_stage(middleware, path, name, snapshot, snap_path, _tc_excludes)

    create_snapshot._truecloud_patched = True
"""

_CRUD_FILTER = """
        # Only cloud_backup: staging teardown is wired into cloud_backup.sync's
        # finally. cloudsync would leak bind mounts, so leave its guard intact.
        if getattr(getattr(self, "_config", None), "namespace", "") != "cloud_backup":
            return

        # Drop ONLY the nested-dataset guard. If iX ever rewords the message the
        # filter stops matching, the guard survives, and the option merely stays
        # unavailable -- the safe direction to fail.
        verrors.errors = [
            e for e in verrors.errors
            if not (
                getattr(e, "attribute", "") == f"{name}.snapshot"
                and "no further nesting" in getattr(e, "errmsg", "")
            )
        ]

    CloudTaskServiceMixin._validate = _tc_validate
    CloudTaskServiceMixin._validate._truecloud_patched = True
"""

CRUD_ASYNC = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_validate = CloudTaskServiceMixin._validate

    async def _tc_validate(self, app, verrors, name, data):
        await _tc_orig_validate(self, app, verrors, name, data)
""" + _CRUD_FILTER

CRUD_SYNC = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_validate = CloudTaskServiceMixin._validate

    def _tc_validate(self, app, verrors, name, data):
        _tc_orig_validate(self, app, verrors, name, data)
""" + _CRUD_FILTER

# TrueNAS master (28 development, verified nested_profile 'typed-sync'): service
# parts validate a typed entry with `_validate(self, verrors, name, entry)` and
# carry no `_config`; the service is identified by its `schema_prefix` class
# attribute ('cloud_backup' on CloudBackupServicePart). The dict wrappers above
# would raise TypeError on every cloud task validation there.
CRUD_TYPED = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_validate = CloudTaskServiceMixin._validate

    def _tc_validate(self, verrors, name, entry):
        _tc_orig_validate(self, verrors, name, entry)
""" + _CRUD_FILTER.replace(
    'getattr(getattr(self, "_config", None), "namespace", "") != "cloud_backup"',
    'getattr(self, "schema_prefix", "") != "cloud_backup"',
)
assert 'schema_prefix' in CRUD_TYPED

# *args/**kwargs, not the stock signature spelled out.
#
# 24.10 and 25.04 have `restic_backup(middleware, job, cloud_backup, dry_run)`;
# 25.10 added `rate_limit`. Naming them and forwarding all five raised
# `TypeError: takes 4 positional arguments but 5 were given` on every nested backup
# on the two older releases. Forwarding whatever we were handed makes this wrapper
# indifferent to iX adding or dropping a trailing parameter -- which they have now
# done twice.
#
# Our bind mounts pin the ZFS snapshot, so stock's `finally` cannot destroy it
# (EBUSY) and logs one benign warning. We unmount here and then delete it for real.
SYNC_ASYNC = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_restic_backup = restic_backup

    async def restic_backup(middleware, job, cloud_backup, *args, **kwargs):
        _tc_backup_failed = False
        try:
            return await _tc_orig_restic_backup(middleware, job, cloud_backup, *args, **kwargs)
        except BaseException:
            _tc_backup_failed = True
            raise
        finally:
            try:
                # logger= must be passed here too, exactly as the sync variant does.
                # run_in_thread forwards **kwargs (functools.partial), and without it
                # cleanup_task gets logger=None -- so every teardown warning ("could
                # not unmount X") is silently swallowed on <= 25.10, which is most
                # boxes. The two wrappers must differ ONLY in how they reach the core.
                await middleware.run_in_thread(
                    _tc_nested.cleanup_task,
                    middleware,
                    f"cloud_backup-{cloud_backup.get('id', 'onetime')}",
                    logger=getattr(middleware, "logger", None),
                )
            except BaseException as e:
                middleware.logger.warning("truecloud-patch: staging cleanup failed: %r", e)
                if not _tc_backup_failed:
                    raise

    restic_backup._truecloud_patched = True
"""

SYNC_SYNC = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_restic_backup = restic_backup

    def restic_backup(middleware, job, cloud_backup, *args, **kwargs):
        _tc_backup_failed = False
        try:
            return _tc_orig_restic_backup(middleware, job, cloud_backup, *args, **kwargs)
        except BaseException:
            _tc_backup_failed = True
            raise
        finally:
            try:
                _tc_nested.cleanup_task(
                    middleware,
                    f"cloud_backup-{cloud_backup.get('id', 'onetime')}",
                    logger=getattr(middleware, "logger", None),
                )
            except BaseException as e:
                middleware.logger.warning("truecloud-patch: staging cleanup failed: %r", e)
                if not _tc_backup_failed:
                    raise

    restic_backup._truecloud_patched = True
"""

# TrueNAS master: `restic_backup(context, job, entry, credentials, ...)` takes a
# ServiceContext and a typed entry (attribute access, no .get). The staging name
# must match upstream's own `f"cloud_backup-{entry.id}"` exactly.
SYNC_TYPED = _NESTED_IMPORT + """
if _tc_nested is not None:
    _tc_orig_restic_backup = restic_backup

    def restic_backup(context, job, entry, *args, **kwargs):
        _tc_backup_failed = False
        try:
            return _tc_orig_restic_backup(context, job, entry, *args, **kwargs)
        except BaseException:
            _tc_backup_failed = True
            raise
        finally:
            _tc_logger = getattr(context, "logger", None)
            try:
                _tc_nested.cleanup_task(
                    context.middleware,
                    f"cloud_backup-{getattr(entry, 'id', 'onetime')}",
                    logger=_tc_logger,
                )
            except BaseException as e:
                if _tc_logger is not None:
                    _tc_logger.warning("truecloud-patch: staging cleanup failed: %r", e)
                if not _tc_backup_failed:
                    raise

    restic_backup._truecloud_patched = True
"""


# Single implementation of the block apply/revert logic (patch/mw_patch.py), so
# uninstall.sh and apply.sh cannot drift apart. Fail-safe: if it cannot be
# imported, skip the backend patch entirely -- middlewared then starts stock,
# which is the whole design principle of this script.
# APPEND, never insert(0): this dir would otherwise take precedence over the
# stdlib for this interpreter, so a future patch/json.py (say) would shadow the
# real json module and break the boot. Appending fails safe -- worst case our
# import misses and the backend patch is skipped.
sys.path.append(os.path.dirname(nested_src))
try:
    from mw_patch import patch_file, revert_nested, revert_providers, _atomic_write
except ImportError as _e:
    print(f'WARNING: cannot import patch/mw_patch.py ({_e}) — skipping backend patch.')
    print('WARNING: middlewared will start with stock (unpatched) modules.')
    sys.exit(1)

# .../middlewared/plugins/cloud -> .../middlewared
mw_dir = os.path.dirname(os.path.dirname(cloud_dir))

# Re-verify stock sources at publication time; never choose by path existence.
from upstream_contract import Unreadable, select_contract

def _tc_read_source(relpath):
    try:
        with open(os.path.join(mw_dir, relpath), encoding='utf-8') as fh:
            return fh.read()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        # Any other read failure leaves the contract undecidable: refuse, do not crash.
        raise Unreadable('%s: %r' % (relpath, e))

_selection = select_contract(_tc_read_source)
_provider_rejected = False
if providers_needed:
    if _selection.provider_profile and _selection.layout:
        b2_path = os.path.join(mw_dir, _selection.layout.b2_relpath)
        if _selection.provider_profile == 'typed':
            B2_BLOCK, RESTIC_BLOCK = B2_TYPED, RESTIC_TYPED
    else:
        providers_needed = False
        _provider_rejected = True
        print('WARNING: Provider contract unverified at publication; removing stale blocks.')

b2_ok = restic_ok = False
nested_ok = False
_rolled_back = False

# ── module: providers (B2/S3) ─────────────────────────────────────────────────
# Skipped entirely once TrueNAS ships native B2 restic support. That must not
# take the nested module down with it, so the two are gated independently.
providers_detail = ''
if not providers_needed:
    providers_detail = 'skipped: native, incompatible or unverified; previous blocks removed'
    revert_providers(mw_dir)
    print('INFO: Providers module skipped; previous provider blocks removed.')
else:
    if os.path.exists(b2_path):
        try:
            patch_file(b2_path, B2_BLOCK)
            b2_ok = True
            print(f"OK: Patched b2.py → {b2_path}")
        except Exception as e:
            print(f"WARNING: Failed to patch b2.py: {e}")
    else:
        print(f"WARNING: b2.py not found at {b2_path}")

    if os.path.exists(restic_path):
        try:
            patch_file(restic_path, RESTIC_BLOCK)
            restic_ok = True
            print(f"OK: Patched restic.py → {restic_path}")
        except Exception as e:
            print(f"WARNING: Failed to patch restic.py: {e}")
    else:
        print(f"WARNING: restic.py not found at {restic_path}")
    if not (b2_ok and restic_ok):
        b2_ok = restic_ok = False
        try:
            revert_providers(mw_dir)
            _rolled_back = True
        except Exception as e:
            print(f'ERROR: Provider rollback failed; manual recovery required: {e}')
            sys.exit(3)
    providers_detail = (
        'patched on disk in overlay at boot' if (b2_ok and restic_ok)
        else 'b2.py/restic.py not found or write failed'
    )

# ── module: nested-dataset snapshots ──────────────────────────────────────────
# Order matters: install the traversal machinery FIRST, relax the validation
# guard LAST. If anything fails partway, the guard is still in place and the
# option stays unavailable -- we never expose "guard removed, traversal missing".
nested_detail = ''
if not nested_needed:
    # Not just "skip": actively revert. The overlay lives for the whole boot, so a
    # previously-applied patch is still sitting there and middlewared would
    # re-import it on restart. See revert_nested().
    if not nested_enabled:
        nested_detail = 'disabled (opt-in; enable with: install.sh --enable-nested-snapshots)'
        print('INFO: Nested-dataset snapshot support is disabled (opt-in feature).')
    elif nested_native:
        nested_detail = 'superseded: TrueNAS handles nested-dataset snapshots natively'
        print('INFO: Nested module skipped — TrueNAS now handles nesting natively.')
    else:
        nested_detail = 'not needed'
        print('INFO: Nested module skipped.')

    reverted = revert_nested(mw_dir)
    if reverted:
        print('OK: Reverted a previously-applied nested patch (' + ', '.join(reverted) + ').')
        print('    The stock nesting guard is restored once middlewared restarts.')
        nested_detail += ' — previous patch reverted'

    if not nested_enabled:
        print('INFO: Enable with: bash install.sh --enable-nested-snapshots')
else:
    try:
        snapshot_py = os.path.join(cloud_dir, 'snapshot.py')
        crud_py = os.path.join(cloud_dir, 'crud.py')
        nested_dst = os.path.join(cloud_dir, '_truecloud_nested.py')

        missing = [p for p in (snapshot_py, crud_py, sync_path, nested_src) if not os.path.exists(p)]
        if missing:
            raise FileNotFoundError('missing: ' + ', '.join(missing))

        # Which family of cloud_backup is installed? <= 25.10 is async; 26/27 are
        # synchronous with dict entries; master (28 development) is synchronous
        # with typed entries and a ServiceContext. Inject only the wrappers whose
        # family upstream_contract VERIFIED from the stock sources: an `async def`
        # on 26 hands sync.py a coroutine where it unpacks a tuple, a plain `def`
        # on 25.10 blocks the event loop, and a dict wrapper on master raises
        # TypeError on every cloud task validation.
        #
        # No verified profile means the sources are mixed, unreadable or changed.
        # Refuse rather than guess -- guessing wrong costs a backup, not a feature.
        _nested_blocks = {
            'dict-async': (SNAPSHOT_ASYNC, SYNC_ASYNC, CRUD_ASYNC),
            'dict-sync': (SNAPSHOT_SYNC, SYNC_SYNC, CRUD_SYNC),
            'typed-sync': (SNAPSHOT_SYNC, SYNC_TYPED, CRUD_TYPED),
        }.get(_selection.nested_profile)
        if _nested_blocks is None:
            _why = '; '.join(p['detail'] for p in _selection.problems
                             if p['module'] == 'nested') or 'no verified profile'
            raise RuntimeError('nested-dataset contract unverified for this TrueNAS '
                               'cloud_backup path (%s)' % _why)
        _snapshot_block, _sync_block, _crud_block = _nested_blocks

        with open(nested_src, encoding='utf-8') as fh:
            # 1. traversal implementation; repr() keeps any path a valid literal
            _atomic_write(nested_dst, fh.read().replace(
                '"@PATCH_DIR@"', repr(os.path.dirname(os.path.dirname(nested_src)))))
        patch_file(snapshot_py, _snapshot_block)  # 2. build the staging tree
        patch_file(sync_path, _sync_block)        # 3. tear it down afterwards
        patch_file(crud_py, _crud_block)          # 4. ONLY NOW allow nested tasks

        print('OK: cloud_backup contract is %s; injected the matching wrappers.'
              % _selection.nested_profile)

        nested_ok = True
        nested_detail = 'nested-dataset snapshots enabled (staging tree)'
        print(f'OK: Installed nested-snapshot support → {nested_dst}')
        print(f'OK: Patched snapshot.py, sync.py, crud.py → {cloud_dir}')
    except Exception as e:
        nested_detail = f'not applied: {e}'
        print(f'WARNING: Failed to apply nested-snapshot patch: {e}')
        try:
            revert_nested(mw_dir)
            _rolled_back = True
        except Exception as rollback_error:
            print(f'ERROR: Nested rollback failed; manual recovery required: {rollback_error}')
            sys.exit(3)
        print('WARNING: Nested helper disabled and blocks reverted; stock guard restored on restart.')

# One entry per MODULE, not per file. `ok` means "nothing is wrong", so a module
# that is inactive (superseded, or opt-in and off) is ok -- reporting a disabled
# opt-in feature as FAIL would make `create_task.py verify` fail on a default
# install. `active` says whether the module is doing anything.
# ── update-available alert ────────────────────────────────────────────────────
# Dropped into middlewared/alert/source/, where middlewared discovers and polls it
# natively — no cron, no timer. It only raises an alert for releases that actually
# changed something: a docs-only release is ignored (see tools/release_notes.py).
alert_ok = False
alert_detail = ''
_patch_dir = os.path.dirname(os.path.dirname(nested_src))
alert_src = os.path.join(os.path.dirname(nested_src), 'alert_source.py')
alert_dst = os.path.join(mw_dir, 'alert', 'source', 'truecloud_patch_update.py')

if os.path.exists(os.path.join(_patch_dir, 'update_alerts_disabled')):
    alert_detail = 'disabled (update_alerts_disabled)'
    try:
        os.unlink(alert_dst)
        print('OK: Removed update alert (disabled).')
    except OSError:
        pass
elif not os.path.exists(alert_src):
    alert_detail = 'alert_source.py not found'
    print(f'WARNING: {alert_src} missing — no update alert.')
else:
    try:
        with open(alert_src, encoding='utf-8') as fh:
            _body = fh.read()

        # repr() so ANY path becomes a valid Python literal -- a directory
        # containing a quote or backslash would otherwise produce a syntax error.
        _body = _body.replace('"@PATCH_DIR@"', repr(_patch_dir))

        # COMPILE BEFORE WRITING. middlewared's alert.load() imports every file in
        # alert/source/ with NO try/except, and it runs at startup -- a module that
        # raises on import takes middlewared's setup down with it. An uninstalled
        # alert is a missing convenience; a broken one is a broken box.
        compile(_body, alert_dst, 'exec')

        with open(alert_dst, 'w', encoding='utf-8') as fh:
            fh.write(_body)
        alert_ok = True
        alert_detail = 'update alert installed'
        print(f'OK: Installed update alert → {alert_dst}')
    except Exception as e:
        alert_detail = f'not applied: {e}'
        print(f'WARNING: could not install update alert: {e}')
        print('WARNING: no update alert; everything else is unaffected.')

patches = {
    'providers': {
        'ok': (not providers_needed) or bool(b2_ok and restic_ok),
        'active': providers_needed,
        'layout': _selection.layout.id if _selection.layout else None,
        'detail': providers_detail,
    },
    'nested_snapshots': {
        'ok': (not nested_needed) or nested_ok,
        'active': nested_needed,
        'detail': nested_detail,
    },
    'update_alert': {
        'ok': True,          # never a failure: it is a convenience, not a patch
        'active': alert_ok,
        'detail': alert_detail,
    },
}
payload = {'patched_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'patches': patches}
tmp = status_path + '.tmp'
try:
    with open(tmp, 'w') as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, status_path)
    print('OK: Wrote hook_status.json')
except OSError as e:
    print(f'WARNING: Could not write hook_status.json: {e}')

# Exit code tells the caller whether a middlewared restart is still worth doing:
#
#   0  every module that was needed applied cleanly
#   2  a module failed but rollback succeeded, or another module landed;
#      restart is needed to load changes and discard any old in-memory wrappers
#   1  nothing landed; a restart would accomplish nothing
#   3  rollback incomplete; refuse restart and require manual recovery
#   4  providers rolled back safely; also revert UI before allowing a restart
#
# Collapsing 2 into 1 would mean a failing providers patch suppresses the restart
# that a freshly-applied nested patch needs, leaving it on disk and never loaded.
_providers_done = (not providers_needed) or bool(b2_ok and restic_ok)
_nested_done = (not nested_needed) or nested_ok
_landed = (providers_needed and b2_ok and restic_ok) or (nested_needed and nested_ok)

if _provider_rejected:
    sys.exit(4)  # caller must also withdraw provider UI and reload stale classes
if _providers_done and _nested_done:
    sys.exit(0)
if providers_needed and not (b2_ok and restic_ok) and _rolled_back:
    sys.exit(4)
sys.exit(2 if _landed or _rolled_back else 1)
PYEOF
        then
            _backend_ok=1
        else
            _rc=$?
            if [ "$_rc" = "2" ] || [ "$_rc" = "4" ]; then
                # Successful rollback also needs a reload to discard old wrappers.
                # A provider rollback must also withdraw its UI affordance.
                if [ "$_rc" = "4" ]; then
                    _providers_needed=0
                fi
                _backend_ok=1
                echo "WARNING: a module failed to apply; safe disk state requires a reload."
            else
                echo "ERROR: Backend apply failed (status $_rc); refusing further activation; manual recovery required."
                exit "$_rc"
            fi
        fi
fi

# ── Step 2: Angular bundle ────────────────────────────────────────────────────
# Belongs to the providers module (it widens the credential dropdown), so it is
# skipped along with it once TrueNAS supports B2 natively.

echo "--- UI patch ---"

if [ "$_providers_needed" = "0" ]; then
    _tc_restore_provider_ui || exit 3
    if [ "$_tc_native_b2" = "yes" ]; then
        echo "Skipped — providers module superseded by native B2 support."
    else
        echo "Skipped — providers module incompatible or unverified."
    fi
else
    # Ensure the webui directory is writable before patch_ui.py tries to create a
    # backup and write the patched bundle.  On immutable OS we mount an overlay.
    _webui_dir=""
    for _d in /usr/share/truenas/webui /usr/share/truenas-ui /var/www/truenas; do
        if [ -d "$_d" ]; then
            _webui_dir="$_d"
            break
        fi
    done
    if [ -n "$_webui_dir" ]; then
        _ensure_writable "$_webui_dir" "ui" || true   # non-fatal; patch_ui.py reports the error
    fi

    "$PYTHON" "$PATCH_DIR/patch/patch_ui.py" || echo "WARNING: patch_ui.py exited non-zero; UI dropdown may still show Storj only."
fi

# ── Step 3: deferred middlewared restart (boot runs only) ─────────────────────
# At boot this script is spawned by middlewared, which already imported the
# stock modules — the backend patch is on disk but not in the process. Schedule
# ONE detached restart for after boot settles. Never restart synchronously
# here: this script is a child of middlewared's own job runner, and the later
# ix-* boot units still need midclt to answer.
# Boot context is detected by the parent process being middlewared; manual
# runs (install.sh, recovery) never trigger a restart.
#
# The unit runs wait_restart.sh, which blocks until boot has actually
# settled (systemd job queue drained, docker/apps state terminal), then
# RE-APPLIES this script before restarting. The re-apply is not belt-and-
# braces: our overlay lives inside /usr, and a systemd-sysext merge or
# middlewared's docker.configure_nvidia remounts /usr *after* PREINIT and
# detaches it, so what we patch here can be gone by restart time (seen
# 2026-08-19). wait_restart.sh re-mounts and re-verifies at the moment it
# matters. systemd ordering alone (After=multi-user.target, ≤ v0.0.4)
# fired while ix-reporting and the docker/apps startup were still in flight
# and killed both — apps and dashboard stats stayed down until the next
# boot. No Type=oneshot: a oneshot's start job would hold the boot queue
# open against the `is-system-running --wait` inside the script.

echo "--- deferred restart ---"

# Restart when ANY still-needed backend module landed (_backend_ok, incl. the
# partial case). Keying this off the providers module alone would skip the restart
# on a box where B2 has gone native but the nested module was freshly patched —
# leaving it on disk and never loaded.
#
# With both features incompatible, reach here after restoring stock files so a
# running middlewared can drop stale wrappers. Only confirmed retirement exits
# through the kill-switch branch above.
if [ "${TRUECLOUD_REAPPLY:-0}" = "1" ]; then
    # Invoked by patch/wait_restart.sh as its pre-restart re-apply pass. That
    # unit already exists to do the restart and verifies the result, so
    # scheduling another one here would be a loop.
    echo "Re-apply pass from wait_restart.sh — that unit owns the restart."
elif ! grep -aq middlewared "/proc/$PPID/cmdline" 2>/dev/null; then
    echo "Manual run (parent is not middlewared) — no restart scheduled."
    if [ "$_backend_ok" = "1" ]; then
        echo "WARNING: Backend disk state requires a middlewared restart; old wrappers may still be active."
        echo "  Before running backups, reload the safe disk state: systemctl restart middlewared"
    fi
elif [ "$_backend_ok" != "1" ]; then
    echo "Nothing landed on disk — no restart scheduled (nothing new to load)."
else
    # A failed unit from an earlier attempt this boot would block systemd-run.
    systemctl reset-failed truecloud-mw-restart.service 2>/dev/null
    if systemd-run --no-block --collect --unit=truecloud-mw-restart \
           /bin/bash "$PATCH_DIR/patch/wait_restart.sh"; then
        echo "OK: Scheduled deferred middlewared restart (unit: truecloud-mw-restart)."
        echo "    It waits for boot to fully settle (apps started, reporting up),"
        echo "    then restarts middlewared so the backend patch actually loads."
    else
        echo "WARNING: Could not schedule deferred restart — backend patch is on disk but NOT loaded."
        echo "  Activate manually: systemctl restart middlewared"
    fi
fi

# ── Done ──────────────────────────────────────────────────────────────────────

echo "=== done ==="
