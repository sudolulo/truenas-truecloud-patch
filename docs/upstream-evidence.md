# Upstream compatibility evidence after the typed adapter (2026-11-30)

Static evidence only. Nothing here was run on TrueNAS hardware; the hardware record is
[docs/verification.md](verification.md) and is unchanged by this work.

## What was checked

`tools/compat.py --matrix --json` against `https://github.com/truenas/middleware`,
2026-11-30. Each ref is resolved once to a commit (`resolve_ref`, peeled tags preferred)
and every file of that row is fetched at that commit, so a moving branch cannot mix
two revisions into one verdict. Exit code 0 (no broken, no unknown).

| ref discovered | commit | providers | nested |
| --- | --- | --- | --- |
| TS-24.10.2.4 | dee0b599f18b9d158bd0eef9ca8276b954bf941f | ok (dict, legacy) | ok (dict-async) |
| TS-25.04.2.6 | 244b717370fe35fb9eefc3096acfbc25f12b57b6 | ok (dict, legacy) | ok (dict-async) |
| TS-25.10.8 | 29ed02b8082f38494b0d2896bada8151f0d59716 | ok (dict, legacy) | ok (dict-async) |
| release/24.10.2.5 | 508dfb68aba441e7d25f9a19c6def4933efe8c84 | ok (dict, legacy) | ok (dict-async) |
| release/25.10.9 | 29ed02b8082f38494b0d2896bada8151f0d59716 | ok (dict, legacy) | ok (dict-async) |
| release/26.0.0-RC.1 | 6036ce021939150399a50e8e64088dd760d45e96 | ok (dict, legacy) | ok (dict-sync) |
| release/27.0.0 | c18dec796f241fbb5de707ec4aa6b97db3fcd57d | ok (dict, legacy) | ok (dict-sync) |
| master (28-dev) | e9b1e54827798c9f858c6c945e473c7e897a2ba2 | ok (typed, typed) | ok (typed-sync) |

Also checked with `--ref`: `TS-27.0.0-RC.1` (d83c3bf89aa4226c8fd1ef25dd273bdf447eb777)
and `stable/27` (4b1df9920eb679952c18c044bf8c44735f9deb7e), both ok/ok. 26 never had a
GA tag; 27 has `release/27.0.0` branched but not yet tagged `TS-27.0.0`.

## Pinned offline fixtures

`tests/fixtures/upstream/` holds the exact upstream files the contract reads, at the
commits in `manifest.json` (LGPL notice alongside): `2410` dee0b599, `2504` 244b7173,
`25` 29ed02b8, `27rc` d83c3bf8, `27` c18dec79, `master` 19d65714. The fixture master is
older than the live master above; both select `typed`/`typed-sync`. Tests execute the
injected blocks against these real sources rather than hand-written stand-ins.

## Contract changes made in this pass, and why

| change | evidence |
| --- | --- |
| Nested wrappers are chosen from the verified `nested_profile`, not from `async def` detection. Unknown/broken profile: no wrappers, nested files restored. | On master the dict `CRUD_SYNC` wrapper called `_validate(self, app, verrors, name, data)` against upstream `_validate(self, verrors, name, entry)`: `TypeError` on every cloud task validation, while the old flavour probe said "sync". |
| New `CRUD_TYPED` (scoped by `schema_prefix == "cloud_backup"`) and `SYNC_TYPED` (`restic_backup(context, job, entry, ...)`, cleanup via `context.middleware`/`context.logger`, runs after stock's own `finally`). | master `plugins/cloud/crud.py`, `plugins/cloud_backup/crud.py` (`schema_prefix`), `plugins/cloud_backup/sync.py`. |
| Provider registry accepts `async def setup` as well as `def setup`. | 25.10 `plugins/cloud/remotes.py` is async; without this TS-25.10.8 was reported unknown and the provider module would have been refused there. |
| `get_restic_config` contract accepts the exact 24.10 (provider is a string) and 25.04 (no cache option, literal `--no-cache`) bodies. | Live matrix had reported 24.10/25.04 unknown; the RESTIC wrapper only rewrites the `-r` URL, so these bodies carry the same flow. |
| `zfs.snapshot` delete contract accepts the bound name `snap` as well as `snapshot`. | 24.10/25.04 `plugins/zfs_/snapshot.py` `do_delete`. |
| Verdict order BROKEN > unknown > native > ok; CLI exits 1 broken / 2 unknown; publisher refuses to touch the issue on incomplete release evidence; README generation refuses unknown. | Previously an unknown module could render `[ok]` and exit 0. |
| Matrix discovery includes the plain GA branch of an unshipped line once that line has a BETA/RC branch (`release/27.0.0` supersedes `-RC.1`). | `release/27.0.0` existed untagged and was not checked. |

## Remaining limits

* Static analysis proves the patch's assumptions match the source; it does not prove a
  backup or restore works. 24.10, 25.04, 25.10, 27 and master have no hardware run.
* master changes daily; an `ok` here is for e9b1e548 only. The daily CI job re-checks.
* Equivalent-but-different upstream rewrites are reported unknown and refused by design,
  so a cosmetic refactor upstream disables a module until the contract is extended.
* The contract checks only the functions the patch hooks; behaviour changes inside
  unchanged signatures (for example how stock decides `recursive`) still need a run.
* 26 is checked live only (release/26.0.0-RC.1, 6036ce02); there is no pinned 26
  fixture, so offline tests cover 26's dict-sync shape through the 27 fixtures.
* The typed provider check reads `api/v28_0_0/cloud_sync_providers.py` by name. When
  master moves to a new API version directory, providers reads unknown/broken on master
  until the path is updated; this is a false alarm for master, never a false ok.
* The zfs/pool snapshot delete check is exact on statement text but not flow-sensitive:
  a matching delete call inside dead code would still be accepted.
* The provider registry check pins the loading loop, not every other statement in
  `remotes.py`; harmless for the wrappers, which are appended into `b2.py` itself.
* `.github/workflows/compat.yml` keeps the output name `shipped_broken` though it now
  carries 0, 1 or 2, and an unknown row makes `--update-readme` fail before the publish
  step, so the job is red but files no report for an unknown-only run.
