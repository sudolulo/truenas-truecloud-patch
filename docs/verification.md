# What has actually been run

The support matrix in the README is **static analysis**: it proves the patch's
assumptions about middlewared still hold. That is a strictly weaker claim than "a
backup ran and a restore came back". This file is the stronger claim, and it is
maintained by hand, because the only way to fill it in is to do it.

If you are deciding whether to trust this with your backups, read this file, not the
matrix.

---

## v0.10.0 — TrueNAS 25.10.7 (production hardware)

Task 5 (`/mnt/Tap`, Backblaze B2, `snapshot = true`, two VM zvols left out with
`snapshot_excludes.json`) ran on both final candidates. v0.10.0 is the same commit as rc3.

| Candidate | Run | Staged | Result | Snapshots left behind |
| --- | --- | --- | --- | --- |
| rc2 | started by hand, 93 min | 259 datasets | SUCCESS | 2, recorded for the next run |
| rc3 | scheduled, 32 min | 259 datasets | SUCCESS | 0, and the 2 from rc2 were removed |

The two rc2 leftovers were still busy after four delete attempts, the case described in
[Snapshot lifecycle](nested-snapshots.md#snapshot-lifecycle). No staging mounts were left
after the rc3 run. The rc2 run was slower in both the upload (51 against 19 minutes) and
restic's prune (39 against 12); the cause was not established.

**The restore.** The child dataset `apps/singbox` (12 files, 9 MB) was restored from the
rc2 backup and compared with the ZFS snapshot it was taken from: identical.

**Upgrade path.** `update.sh` moved the box from rc2 to rc3. Its first attempt refused
because an app was being stopped; it changed nothing, and a retry succeeded.

The box was not rebooted on this version.

## v0.7.0 — TrueNAS 25.10.4 (production hardware)

Six live TrueCloud tasks, all `snapshot = true`, backing up to Backblaze B2. Three were
exercised end to end, chosen to cover the three shapes the code handles differently:

| Task | Path | Shape | Result |
| --- | --- | --- | --- |
| 5 | `/mnt/Tap` | 191 nested datasets staged, 282-snapshot recursive tree | SUCCESS |
| 7 | `/mnt/Tank/backups` | 215 filesystems **+ 2 zvols** | SUCCESS |
| 9 | `/mnt/Tank/flan` | **no** nested filesystem children | SUCCESS |

After every run: **0 orphaned snapshots, 0 leaked bind mounts, 0 stale sidecars.**

**The restore.** `apps/vaultwarden/data/config.json` — a file inside a *child* dataset,
which is exactly what stock TrueNAS cannot capture — was restored from B2 and compared
against the live file:

    live      f809df6ba231986b1ba824044228a03a   1808 bytes
    restored  f809df6ba231986b1ba824044228a03a   1808 bytes
    => byte-identical

**The collector earned its keep on real data.** The pool was already carrying an orphan:
`Tap/apps/prometheus@cloud_backup-5-20260713202355`, left behind by an earlier run when
ZFS's automount held the snapshot busy past all four retries. The first v0.7.0 run found
it by name, reclaimed it, and the pool's snapshot count went 2148 → 2147. That is the
garbage collector doing the job it was written for, against a leak that was already
there and that nothing else would ever have found.

**Boot path.** `apply.sh` is registered as a PREINIT `initshutdownscript`; it was
re-run against the live middleware and left exactly one `TRUECLOUD_PATCH` marker in
each patched module (a second copy stacked into a live middlewared module would break
the box at boot). It correctly detected the box as **async** (`cloud_backup is async
(TrueNAS <= 25.10)`) and injected the matching wrappers.

**Upgrade path.** `update.sh` was used to move the box from the release candidate to
the stable tag, in detached HEAD at `v0.7.0`, which is how a user's box actually
upgrades.

## v0.7.0 — TrueNAS 26.0.0-BETA.1 (VM)

A throwaway VM whose pool reproduces the production pool's *shape* — 292 datasets, 26
`legacy` mountpoints, nesting five deep — because every bug found on the real box came
from the shape of the pool, not the bytes in it. MinIO was not used; `rclone serve s3`
(already on the box) provided the S3 target, so no real B2 credential ever entered the
VM.

* 274-snapshot recursive backup of the 292-dataset pool. 0 orphans, 0 leaked mounts.
* Restored `ix-apps/app_mounts/vaultwarden/pgData` — **four levels deep, and a dataset
  that middleware's own `pool.dataset.query` hides from itself** — byte-identical.
* The zvol-orphan case was **reproduced with the fix disabled** (one orphan per zvol,
  every run, backup green), then **closed with it enabled**. See the CHANGELOG entry
  for why TrueNAS 26 decides `recursive` by a different rule than this patch decides
  `nested`.

## What is NOT covered

* **24.10 and 25.04** are `ok` in the matrix — the assumptions hold, checked against
  iX's source — but nobody has run a backup on them. The matrix says so.
* **27 and master (28-dev)** are `ok` in the matrix since the typed-contract adapter
  (2026-11-30, upstream commits in
  [the evidence](upstream-evidence.md)), but nobody
  has run a backup on either. master is not a shipped release and can change daily.
* A **reboot** of the production box has not been done on v0.7.0. `apply.sh` was
  re-executed by hand against the live middleware, which exercises the same code path,
  but the PREINIT ordering itself has only been proven on earlier versions.
