# M3 increment A — persistent identities and schema 4 (Issue #13)

Patch base: **39ab59d9a4a6481217492a5ae59e755a916d52da**. Prerequisites:
completed M1 and M2 increments through Issue #10, all included in this commit.
Use the full SHA, not an assumed `main` tip. Current GitHub refs could not be
verified during preparation because GitHub DNS was unavailable.

This increment provides the storage foundation only. It appends migration 4,
adds stable identity allocation, a verified observation-read contract, retained
event/history structures and schema-aware backup verification. It does not
automatically create calendar events, reconcile observations, count absences,
fetch timetables, serialize ICS or deploy anything. Those belong to B–G.

## Clone and create the branch

The planned directory is `~/Downloads/otter-m3`, not a directory at filesystem
root. An independent clone preserves the original M1/M2 working directories and
keeps this clone's environment and Git hooks independent. The target was empty
at inspection; stop if it now contains files. Do not delete or overwrite them.

```sh
git clone https://github.com/JJandke/otter.git "$HOME/Downloads/otter-m3"
cd "$HOME/Downloads/otter-m3"
git switch -c milestone/m3-event-sync 39ab59d9a4a6481217492a5ae59e755a916d52da
uv sync --locked --no-build
.venv/bin/python --version
git status --short --branch
git rev-parse HEAD
```

Expect Python 3.12.14, the named branch, a clean working tree and the exact base
above. Stop on any failed command. `git switch -c` creates the new branch; it
does not commit or push. Do not replace an already existing branch with `-C`.
If a remote clone cannot obtain the base commit, fetch the existing M2 branch
and inspect it; do not substitute another revision or partially apply a patch.

Ubuntu can use the same clone/branch/environment commands with its own isolated
`$HOME/Downloads/otter-m3` directory (create the Downloads parent if absent).
No existing Ubuntu service directory, profile or database is needed. Existing
Python 3.12/uv prerequisites remain as in the environment guide; this patch
adds no dependency. Do not run `scripts/setup` merely for these offline tests:
it also installs Chromium and configures Git hooks.

## Inspect and apply

Save the delivered patch as `~/Downloads/OTTER_M3_Issue_13_Foundation.patch`.
Run from the clean M3 clone at the exact base above. Review the diff and stop
if the check fails; never use `--reject`, force checkout or a hard reset.

```sh
cd "$HOME/Downloads/otter-m3"
patch_file="$HOME/Downloads/OTTER_M3_Issue_13_Foundation.patch"
git status --short --branch
git rev-parse HEAD
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git status --short
git diff --check
```

The patch updates source/tests/docs only. Applying it does not migrate a
database. Newly added files initially appear as untracked; review them too.

## Storage and repository contracts

Schema 4 creates `calendar_event`, `event_lifecycle`, `event_signature`,
`sync_observation`, `event_observation`, `event_change` and `sync_state`.
The singleton cursor starts at generation 0 with no processed observation.
All M2 rows, accepted pointers, stream/observation UUIDs, content and old
migration checksums survive. Migration never seeds events or imports history.

`allocate_event_identity(stream_uuid, observation_uuid, canonical_ordinal)` in
`otter.event_models` uses UUIDv5 with the versioned name
`otter-event-v1:<observation_uuid>:<ordinal>`, then a persisted
`<event_id>@otter.invalid` UID. The first-seen ordinal is never a matching key.
The helper is for confirmed new identities; later synchronization must persist
it once and read existing IDs thereafter. The schema guards identity/first-seen
fields and stream namespace, retains tombstones/history and explicitly rejects
`INSERT OR REPLACE` attempts that could otherwise bypass ordinary delete guards.

`Store.eligible_observations(after_attempt_no=0, through_attempt_no=None,
limit=100)` returns a tuple of frozen `EligibleObservation` records in attempt
order. Each contains its own UUID, original receipt time, content ID, reviewed
flag and verified normalized candidate in canonical row order. Equal content
under distinct UUIDs stays distinct; no digest or raw personal API fields leave
this contract. A read does not mutate the database or advance a cursor.

Only accepted live observations with a capture receipt qualify. Reviewed live
observations qualify once after M2 approval; imports, reviewed imports,
quarantine, failure/interruption and legacy receipt-less rows do not qualify.
Captured digest/count/version/receipt disagreement, corrupt content or a receipt
time regression causes a fixed error rather than silently skipping evidence.
The later synchronization transaction must reread the observations it applies.

Fast transaction checks validate the cursor/ledger and event-state relationship;
full `check`/backup verification additionally validates permanent ID derivation,
source-row/signature provenance, lifecycle boundaries and allowlisted change
projections. New backup summaries include M3 row counts and sync generation.
Supported schema 1–3 backups still verify and restore before explicit migration.

## Run tests on macOS and Ubuntu

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_m3*.py' -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Preparation results on macOS: **24 new tests pass; full discovery 413 tests,
405 passed, eight intentional Chromium skips**. Python 3.12.14 / SQLite 3.53.1.
The tests use synthetic observations, private temporary files and subprocesses;
they need neither a real browser nor university credentials. Existing M1/M2
tests remain included. Two M2 test expectations were extended for the new schema
tables; no assertions were removed or tests disabled.

New tests cover populated v1/v2/v3 migrations and old backup restoration,
unchanged M2 rows/checksums, failed migration/backup rollback, corrupt old data,
immutable IDs/history, replacement attempts, identity restart/backup round trips,
state/count constraints, inconsistent cursor/partial event rollback, independent
full integrity checks and private-field rejection. Observation tests cover
identical content with separate UUIDs, review/late eligibility, original receipt
times, imports/legacy/failures, bounded reads, replay and corrupt/time-regressed
receipts. SQL event fixtures test storage; they are not a substitute sync engine.

No Ubuntu, Chromium fixture or live portal check was run by preparation. Run
the offline commands on both hosts and report results before Issue B. Live
authentication is unchanged and need not be repeated for this increment.

PyCharm: open the M3 clone, choose `.venv/bin/python`, set the project root as
working directory, select Unittests targeting `tests`, and set `PYTHONPATH=src`
and `OTTER_BROWSER_TESTS=0`. For focused checks target `test_m3_foundation` and
`test_m3_observations` with the tests directory on the test runner's path, or use
the exact discovery commands in PyCharm's terminal.

Optional fresh-store smoke check, without touching an existing M2 store:

```sh
umask 077
m3_probe_root="$(.venv/bin/python -c 'import tempfile; from pathlib import Path; print(Path(tempfile.mkdtemp(prefix="otter-m3-a-")).resolve())')"
./scripts/otter init --directory "$m3_probe_root/data"
./scripts/otter status --directory "$m3_probe_root/data"
./scripts/otter check --directory "$m3_probe_root/data"
```

Expect schema 4, zero observations/events and sync generation 0 in `check`.
No login occurs. Use the migration tests for populated schema-3 upgrades;
do not migrate your only working M2 database just to try this increment.

## Review and commit locally

After local checks pass, stage only the patch's files and inspect the complete
staged diff. The publication guard then checks all indexed contents, including
the new files. These commands are for the owner; preparation creates no commit.

```sh
git add -- README.md docs/m3-foundation.md src/otter/__main__.py \
  src/otter/backups.py src/otter/migrations.py src/otter/storage.py \
  src/otter/event_models.py src/otter/event_integrity.py \
  tests/test_m2_migrations.py tests/test_m2_storage.py \
  tests/test_m3_foundation.py tests/test_m3_observations.py
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(sync): add persistent event identities and schema migration" -m "Refs #13"
```

`Refs #13` links the implementation without closing the Issue prematurely.
Do not push/merge/deploy until separately approved. Share the committed SHA and
macOS/Ubuntu results; the next patch will be based on that confirmed commit.

## Reverse source changes and recover data safely

Before committing, if already staged, unstage only the twelve paths listed in
the `git add` command above with `git restore --staged -- <those paths>`. That
preserves the files. When no overlapping edits exist, reverse the patch:

```sh
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
```

Preparation verifies forward and reverse application against the exact base
and checks that reversal restores that tree. After committing, use a reviewed
`git revert <commit>` instead of a hard reset; do not discard unrelated work.

**Source reversal is not a database downgrade.** M2 binaries reject schema 4.
For a copied store upgraded with `./scripts/otter migrate`, preserve the upgraded
store and its verified `backups/pre-migration-v3-*.sqlite3` file. Restore that
backup into a new, empty marked store using the existing restore command and
run `check`. The older schema-3 copy can be used by the original M2 code. It
does not contain changes made after the backup. Never overwrite a live SQLite
file or delete the upgraded history as rollback.

No automatic event population or `sync` command exists yet. Issue B adds the
pure matching planner only after this increment's host results/approval.
