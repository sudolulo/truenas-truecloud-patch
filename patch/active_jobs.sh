#!/bin/bash
# active_jobs.sh — is it safe to restart middlewared right now?
#
# A restart kills every job middlewared is running. Exits 1 and names them if a
# backup, sync, replication, app or update job is running or queued, or if
# middlewared cannot say; 0 otherwise.
# Set TRUECLOUD_FORCE=1 (install.sh/update.sh/uninstall.sh --force) to skip.

[ "${TRUECLOUD_FORCE:-0}" = "1" ] && exit 0

if ! _jobs=$(midclt call core.get_jobs '[["state","in",["RUNNING","WAITING"]]]' 2>/dev/null |
    python3 -c '
import json, sys
busy = ("cloud_backup.", "cloudsync.", "rsynctask.", "replication.", "app.",
        "docker.", "update.")
for job in json.load(sys.stdin):
    if job["method"].startswith(busy):
        print("  {} (job {}, {})".format(job["method"], job["id"], job["state"]))
' 2>/dev/null); then
    echo "ERROR: could not ask middlewared whether a backup is running." >&2
    echo "  Try again in a minute, or add --force to restart it anyway." >&2
    exit 1
fi

[ -z "$_jobs" ] && exit 0

echo "ERROR: these jobs would be killed by the middlewared restart:" >&2
printf '%s\n' "$_jobs" >&2
echo "  Wait for them to finish and run this again," >&2
echo "  or add --force to restart anyway." >&2
exit 1
