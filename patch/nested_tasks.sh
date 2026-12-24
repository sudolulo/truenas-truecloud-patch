#!/bin/bash
# nested_tasks.sh — is it safe to remove nested-snapshot support?
#
# Exits 1 and names the tasks that would keep reporting success while no longer
# backing up child datasets. TRUECLOUD_FORCE=1 (--force) skips the check.

[ "${TRUECLOUD_FORCE:-0}" = "1" ] && exit 0
set -o pipefail

if ! _tasks=$(midclt call cloud_backup.query 2>/dev/null |
    python3 "$(dirname "$0")/truecloud_nested.py" nested-tasks); then
    echo "ERROR: could not check which backup tasks need nested snapshots." >&2
    echo "  Nothing was changed. Try again in a minute, or add --force to skip this." >&2
    exit 1
fi
[ -z "$_tasks" ] && exit 0

echo "ERROR: these TrueCloud tasks need nested-dataset snapshots:" >&2
printf '%s\n' "$_tasks" >&2
echo "  Without them TrueNAS still reports success, but leaves out every child" >&2
echo "  dataset, and old complete backups expire. Nothing was changed." >&2
echo "  Turn off \"Take Snapshot\" on those tasks, or delete them, then run this" >&2
echo "  again. --force skips this check." >&2
exit 1
