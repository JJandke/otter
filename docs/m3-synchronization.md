# M3 increment E — transactional synchronization and recovery (Issue #17)

Exact base: **6dc2f7f1d20134415778ed3f3e2fdff1734b2cb3**.
Prerequisites: accepted A–D, including B #13, C #14 and D #16, already included
in this base. The owner accepted D after reporting all tests passed.
Schema remains **4**; migrations/checksums and dependencies are unchanged.

This increment ships actual offline reconciliation: permanent identities,
source/lifecycle updates, retained signatures, history, observation links and
cursor commits. It adds `event_repository.py`, `synchronization.py` and an
explicit `sync` CLI. Store startup checks now use one read transaction so a
concurrent commit cannot mix generations during validation. Fetch/auth/review
semantics remain unchanged. No ICS, publishing, scheduling or deployment occurs.
The stable read-only M4 interface and final acceptance remain F/G.

## Operator contract

```sh
./scripts/otter sync --directory /path/to/existing/private/store
./scripts/otter sync --directory /path/to/existing/private/store --max-observations 100
```

These commands **write event state** in the selected existing store. They never
fetch, read credentials/profiles, initialize a missing store, migrate implicitly,
recover a pending M2 fetch, relabel imports or create observations. Fetch/review
still records M2 evidence only; run sync explicitly afterward when desired.

Only accepted live receipts with capture provenance qualify. Each is reread and
fully verified inside its reconciliation transaction. Reviewed live observations
qualify once using original receipt time; imports, legacy receipt-less records,
failed/invalid/interrupted/started attempts and quarantine do not count.
Identical content under distinct UUIDs remains separate evidence.

An empty M3 cursor processes all retained eligible history, not just the latest
snapshot. Later runs select only attempts after the last reconciled eligible
attempt. Repeated caught-up sync is a no-op: no new observation, identity,
history, revision or counter. There is no reset/rebuild/force-live option.

The last eligible cursor is intentionally separate from both M2's accepted
baseline and per-event last-applied references. Scanning a held latest attempt
does not move it, so later review cannot be lost. M2's latest-attempt-only review
rule makes older held attempts ineligible for promotion after newer evidence
has passed the cursor; changing that rule would require a new queue design.

### Atomicity and concurrency

The service holds the existing nonblocking store file lock for the command and
captures an initial attempt watermark. Each eligible observation then has its
own `BEGIN IMMEDIATE` transaction:

1. Verify current cursor/ledger/policy and load all retained identities/signatures.
2. Read the next eligible receipt and normalized content inside the transaction.
3. Run the accepted B/C/D planners; allocate A's ID/UID only for safe new rows.
4. Persist the processing receipt, current source/lifecycle, signatures, source
   links and relevant history. Ambiguous groups retain their entire event state.
5. Advance generation/cursor, verify full M3 invariants and commit atomically.

No upsert, ignore, deletion, event-ID regeneration or implicit commit is used.
Accepted payload hashes referenced by retained state are verified and cached
only for this locked command; source receipts are checked separately even when
they share content. Reopened/restored stores load the existing IDs and state.

A failure rolls back the current observation. Earlier observation commits in
the same command remain durable. SIGKILL before commit leaves no partial event,
history or cursor; kill after commit before JSON output is safe because retry
starts beyond the durable processing receipt. Nested write transactions are
rejected rather than committing the caller's transaction.

Competing conforming sync/ingest/backup/check operations fail with the existing
`store_already_in_use` reason. A direct external SQLite writer is bounded by the
existing busy timeout and yields `storage_busy`; neither case causes a refetch.
There is no transaction held across portal/browser I/O.

Verification scans retained metadata; a large first replay can take time.
`--max-observations N` bounds committed work per invocation and can be repeated
to resume. It is not a history cutoff or a reset. Newer receipts beyond the
startup watermark wait for a later invocation.

### Safe result/exit semantics

JSON output contains per-run new/matched/modified/ambiguous counts, lifecycle
change counts, durable generation/last processed attempt and pending eligible
count. It contains no lecture text, UID, content digest, paths or raw payloads.
`initialized=false` with `reason=no_eligible_live_observations` distinguishes a
store with no accepted live evidence. A confirmed first empty live capture can
initialize an empty calendar. `caught_up` refers only to eligible stored
observations, not portal health or absence of quarantine.

New synchronization errors use exit 11 with fixed codes; existing storage exit
9, argument/configuration exit 6 and interruption exit 130 remain in use. A
failed multi-observation command may have committed a valid prefix: rerun sync
after diagnosing the reported problem, not another API fetch to replace old
observations. `check`/backup verification remain available for full diagnosis.
No automatic repair or silent skipping of corrupt/unsupported evidence occurs.

## Inspect and apply

Current Mac checkout: `~/Downloads/otter-m3/otter`. In Terminal or PyCharm's
project terminal:

```sh
cd "$HOME/Downloads/otter-m3/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
```

Require the clean M3 branch at the base above. If Ubuntu independently committed
the same D files, the equivalent committed tree is
`86e74a1caf0733891a6161724892ca5543b4977d`. Verify that tree rather than resetting
or rewriting a host's history. Stop on different content or overlapping edits.
Do not reapply previous increments, clone over a directory, or use `--reject`.

Save the download as `~/Downloads/OTTER_M3_Issue_17_Synchronization.patch`:

```sh
patch_file="$HOME/Downloads/OTTER_M3_Issue_17_Synchronization.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git status --short
git diff --check
```

Exit `less` with `q`; run individually and stop on failure. Applying source
does not open or synchronize a runtime database.

## Tests on macOS/PyCharm and Ubuntu

From each isolated tested checkout:

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_m3_sync*.py' -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Preparation macOS: **53 new tests pass; full discovery 597 tests, 589 passed,
eight intentional Chromium skips**. Python 3.12.14 / SQLite 3.53.1 / installed
Playwright package 1.62.0. Compilation, shell syntax, privacy and diff checks
pass. Forward/reverse application against the exact base and full tests in an
independently patched checkout are verified. No preparation Ubuntu, Chromium
fixtures, live sign-in, remote CI or production run is claimed.

Coverage includes historical/migration replay, identical content/distinct live
UUIDs, reviewed-live late eligibility, ignored imports/failures/quarantine,
all lifecycle/source changes, tombstones/signatures, ambiguity/cursor separation,
limits/watermarks, byte-identical caught-up no-op, restart and backup/restore.
Recovery tests inject every write-stage failure and real subprocess kills before
and after commit; verify durable prefixes, interrupt/nested-transaction rollback,
competing sync/ingest/backup locks and bounded external SQLite writer failures.
Corrupt payloads/receipt versions, invalid namespaces and policies fail closed.
CLI tests exercise redaction/exit codes and actual M1 fake transport through
parser, M2 SQLite and sync, with no extra API GET. Sync also works when all
Playwright imports are blocked. All payloads/stores/profiles are synthetic and
disposable; these tests cannot prove current Microsoft/Provadis live behavior.

PyCharm: select this checkout's `.venv/bin/python`, project-root working directory,
unittest discovery in `tests`, `PYTHONPATH=src`, `OTTER_BROWSER_TESTS=0`, or run
the commands in its project terminal. Report actual results on both hosts before F.

## Safe optional smoke checks

For an empty-store CLI check without any live source data:

```sh
umask 077
sync_probe_root="$(.venv/bin/python -c 'import tempfile; from pathlib import Path; print(Path(tempfile.mkdtemp(prefix="otter-m3-e-")).resolve())')"
./scripts/otter init --directory "$sync_probe_root/empty"
./scripts/otter sync --directory "$sync_probe_root/empty"
./scripts/otter check --directory "$sync_probe_root/empty"
```

Expect initialized=false, no-live-evidence and generation 0. Do not fabricate
live observations or relabel an import to make the result nonempty.

To try real historical replay, use a verified backup restored into a fresh
private directory. Only use the following if `source_dir` names the intended
existing M2/M3 store; `status`/`check` must pass first. Commands are deliberate
owner actions; preparation does not run them on private/production stores.

```sh
source_dir="$PWD/.otter-data"
./scripts/otter status --directory "$source_dir"
./scripts/otter check --directory "$source_dir"
backup_json="$(./scripts/otter backup --directory "$source_dir")"
backup_name="$(printf '%s' "$backup_json" | .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); assert d["ok"]; print(d["result"]["backup_name"])')"
./scripts/otter restore "$source_dir/backups/$backup_name" --directory "$sync_probe_root/replayed"
./scripts/otter migrate --directory "$sync_probe_root/replayed"
./scripts/otter sync --directory "$sync_probe_root/replayed" --max-observations 100
./scripts/otter check --directory "$sync_probe_root/replayed"
./scripts/otter sync --directory "$sync_probe_root/replayed" --max-observations 100
```

Migration is explicit on the restored copy and is a no-op for schema 4. Repeat
bounded sync only while pending eligible count is nonzero. Once caught up,
another sync reports zero processed observations. If your source is older schema
3 and `status` requests migration, inspect/backup it with the original M2 code
and use this runbook from restore onward; do not upgrade your only working copy
just for the test. Never copy an active SQLite file/journal manually or promote
the test copy into a production service during this milestone.

## Review, commit and reverse

After host checks pass, stage exactly these nine paths:

```sh
git add -- README.md docs/m3-synchronization.md src/otter/__main__.py \
  src/otter/storage.py src/otter/event_repository.py src/otter/synchronization.py \
  tests/test_m3_sync.py tests/test_m3_sync_cli.py tests/test_m3_sync_recovery.py
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(sync): reconcile observations atomically with durable replay" -m "Refs #17"
```

No automatic close, commit, push, merge, Issue edit, deployment or service change
is performed. Send the committed SHA and macOS/Ubuntu results before F.

Before committing, if staged, unstage only those paths with
`git restore --staged -- <the nine paths above>`. Then, without overlapping edits:

```sh
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
```

After committing use a reviewed `git revert <E-commit-sha>`. Reversing E source
stops the new sync entry point; it does **not** erase synchronized identities,
history or cursors. Valid E data remains schema-4 compatible with A–D and the
existing check/backup tools. Keep backups and both copies for any intentional
data recovery; restoring a pre-sync snapshot over current data merely to undo
source would discard later event history. Use the existing stopped-writer
restore runbook for an actual data recovery, never overwrite a live DB or remove
tombstones/UIDs. The M4 read-only interface and final M3 acceptance remain open.
