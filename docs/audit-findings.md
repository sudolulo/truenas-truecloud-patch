# Audit ledger

Units: `patch`, `install.sh`, `update.sh`. Dimensions: correctness, security.
Update `status` (open, fixed, wontfix) as findings are handled; ids are stable.

## Installer/updater verification (2026-11-28)

A001/A004/A005 are fixed in the working tree. Real entry-point regressions in
`tests/test_install_update_safety.py` first produced **11 failed, 1 passed**:
rollback check changed HEAD, both JSON requests failed parsing, hierarchical
blockers lost history, ignored blockers were overwritten, checkout failure lost
history, and history-publication failures incorrectly continued installation.
The repaired scripts provide rollback dry-run output, JSON serialization,
NUL-safe hierarchical/ignored blocker checks, and atomic history publication only
after checkout. Partial-write and replace faults preserve previous history,
prevent installation, and report the actual pre-checkout SHA and recovery commands.

Final scoped verification:
- `.venv/bin/python -m pytest tests/test_install_update_safety.py tests/test_apply_failure_exit.py -q`: **19 passed in 5.06s**.
- `.venv/bin/ruff check tests/test_install_update_safety.py`: **All checks passed!**
- `shellcheck -S warning -e SC1091 install.sh update.sh recover.sh release.sh uninstall.sh patch/apply.sh patch/wait_restart.sh`: passed.
- Individual `bash -n` checks on all seven scripts above: passed.
- `git diff --check`: passed.

Full-suite and independent whole-change review remain the parent's handoff checks;
these fixtures do not claim verification on TrueNAS hardware.

| id | severity | verdict | unit | dimension | where | finding | status |
|---|---|---|---|---|---|---|---|
| A001 | high | CONFIRMED | update.sh | correctness | update.sh:162 | **Combining --check with --rollback performs a real rollback and runs the installer.** With a valid .update_previous file, `bash update.sh --rollback --check` reaches the rollback branch, checks out the recorded revision, and executes install.sh at lines 176–179. The --check guard is only reached at line 256, after this branch has already exited, so an explicitly requested dry run instead changes the deployment. | fixed |
| A002 | medium | CONFIRMED | patch | correctness | patch/truecloud_nested.py:1082 | **A transient snapshot-enumeration failure can discard the ownership record while child snapshots still exist.** Suppose stock cleanup has already deleted the parent snapshot, leaving its recursive child snapshots. The recursive delete fails because the parent is absent; if the first enumeration also fails transiently, line 1053 sets names to only the absent parent. When enumeration recovers, still_there filters the live child snapshots against that parent-only list and returns empty, so delete_snapshot_tree reports success at lines 1100–1102 and cleanup_task removes the sidecar at line 1415 despite the surviving children. | fixed |
| A003 | medium | CONFIRMED | patch | security | patch/truecloud_nested.py:775 | **Snapshot staging can bypass restrictive ancestor-directory permissions and expose backup data to local users.** The staging base and task directory are created with default permissions (lines 438 and 775), and the snapshot is bind-mounted beneath /run/truecloud-nested without establishing a private ancestor directory (line 781). With a normal 022 umask, a dataset whose root permits traversal but whose live path is protected by a restrictive ancestor (for example, /mnt/private with mode 0700) becomes reachable through the publicly traversable staging path during the backup; local users can then read snapshot files that the original ancestor permissions prevented them from accessing. Create and enforce a root-only staging base before exposing any bind mounts. | fixed |
| A004 | medium | CONFIRMED | install.sh | correctness | install.sh:178 | **Install paths containing quotes or backslashes are not escaped before JSON serialization.** For a checkout at the valid path /mnt/tank/patch"copy, interpolating PATCH_DIR into the create request produces an unescaped quote inside the JSON script value, so midclt rejects the request and installation aborts. The update request at line 169 has the same defect; backslashes can likewise invalidate JSON or decode into a different registered script path. Construct these payloads using a JSON serializer rather than string interpolation. | fixed |
| A005 | medium | CONFIRMED | update.sh | correctness | update.sh:63 | **The untracked-blocker check misses file-versus-directory conflicts and allows rollback history to be overwritten before checkout fails.** If the target tracks `patch/new.sh` but the current checkout contains an untracked regular file named `patch`, the exact-path intersection compares `patch` with `patch/new.sh` and reports no blocker. The updater then overwrites .update_previous at line 276 before Git rejects the checkout at line 279 because the untracked file obstructs the target directory; a failed update consequently replaces the previous rollback destination with the current revision. | fixed |
