# M4 increment B — UTC projection and stable event metadata

Exact base: **935ed6ead23883bb42774449ca3598fb7ed60f88** (M3 merge PR #20).
Equivalent tree: **c573e96148dd64d3872edc8d363c959522c6eca9**.
Prerequisites: completed M1–M3 in that base; **no preceding M4 patch**.

The owner approved M4 Phase A and authorized B first. This increment adds a
pure calendar projection, an additive read-only query and synthetic tests.
Schema stays **4**, shipped migration checksums, M3 query contracts and all
synchronization/matching/lifecycle behavior remain unchanged. No dependencies
are added: icalendar 7.3.2 belongs to A, test-only vobject **0.9.9** to E. There
is no ICS serializer, export CLI, file publication, live fetch or deployment.

## GitHub and checkout findings

The inspected clean Git root is `~/Downloads/otter-m3/otter`, on `main` at the
exact base above; its cached `origin/main` agrees. A live `git ls-remote` and
`gh issue list` both failed because GitHub was unreachable. The actual B Issue
number and current remote tip therefore remain **unverified**, not assumed.
No Issue number is invented and no GitHub action has been performed.

`~/Downloads/otter-m4` exists and is empty, with no Git checkout. No M4 branch
is registered in the inspected repository. All implementation/verification
uses disposable checkouts; previous worktrees and runtime state are untouched.

Before setup, run commands individually and stop on unexpected results:

```sh
repo="$HOME/Downloads/otter-m3/otter"
git -C "$repo" status --short --branch
git -C "$repo" rev-parse HEAD
git -C "$repo" ls-remote origin refs/heads/main
git -C "$repo" worktree list
git -C "$repo" branch --list milestone/m4-ics-generation
```

If the remote SHA differs, do not reset or silently change bases. This patch
targets the documented base. Check for overlapping changes before proceeding.
If the branch/worktree already exists, inspect it; do not recreate or force it.
The currently empty destination can be used directly by `git worktree add`:

```sh
git -C "$repo" worktree add -b milestone/m4-ics-generation \
  "$HOME/Downloads/otter-m4" 935ed6ead23883bb42774449ca3598fb7ed60f88
cd "$HOME/Downloads/otter-m4"
umask 077
uv venv --python 3.12.14 .venv
UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --locked --python .venv/bin/python
.venv/bin/python --version
.venv/bin/python -c 'import sqlite3; print(sqlite3.sqlite_version)'
```

Do not recreate an existing `.venv`; inspect it. Do not copy profiles,
credentials or databases. Offline B tests do not need Chromium. Avoid
`scripts/setup` here: it also installs Chromium and changes repository-local
hook configuration shared by linked worktrees.

## Contract and metadata semantics

```python
from pathlib import Path
from otter.event_query import read_ics_export_feed

feed = read_ics_export_feed(Path(".otter-data"), expected_generation=42)
print(feed.safe_summary())  # counts, generation and fixed readiness only
for event in feed.events:
    # Explicit private use: title/location/UID do not belong in routine logs.
    uid, summary, start, end = event.uid, event.summary, event.start_utc, event.end_utc
```

The new frozen `ICSExportFeed` has `events`, `generation`, `contract_version=1`
and `projection_version=1`. `CalendarExportEvent` exposes only `uid`, `summary`,
`start_utc`, `end_utc`, `location`, `sequence`, `dtstamp`, `last_modified`.
Datetimes are aware UTC. Repr excludes private content; safe summaries contain
counts/versions/readiness, not event text, UIDs, locations or timestamps.

The reader reuses M3's validated `mode=ro` transaction and closes it before
returning detached values. State, backlog, current rows and history share that
single snapshot. It never uses Store, another public reader, synchronization,
Playwright or a caller clock. Two ordered bulk reads load current rows/history;
existing M3 integrity checks retain their own queries. No schema writes/repair.

Readiness requires generation > 0 and zero pending eligible observations.
`expected_generation` is optional but must be a positive integer and match the
snapshot. A confirmed zero-event generation returns `events=()`/`empty=true`;
an uninitialized store or pending sync raises a fixed error. This validates
input for the approved future zero-event profile, not an already generated ICS.
Caught up still does not imply live source health: M5 must gate accepted fetch
and successful sync before invoking export. Failed/held fetches do not mean
empty data. M4 reads an explicitly requested committed offline state.

The pure helper `project_calendar_event(PublicationContext, tuple[EventChange])`
validates creation, chronological grouping, equal original receipt times,
before/after continuity, existing M3 revision steps, recorded change labels,
immutable title/start and final agreement with current state. Multiple history
kinds for one observation must agree and are processed once. Removed identities
are validated too, then omitted. Malformed histories fail without repair.

It compares membership, effective title, exact UTC instants and formatted
location. Offsets, absence counters and present/completed differences are not
published. Select the most recent existing M3 revision whose projection changed:

| Field | Value |
| --- | --- |
| UID | Exact permanent M3 UID |
| SEQUENCE | Selected M3 revision minus 1, initial 0; gaps are intentional |
| DTSTAMP / LAST-MODIFIED | Original selected receipt, floored to UTC seconds |

No second persisted revision system. Offset-only changes, natural completion,
second absences and repeated reads retain event values/metadata. Relevant
modifications, reversions, cancellation/restoration select later revisions.
Equal receipt times preserve timestamps while sequence increases. Restored
events retain the original UID. Changed title/start follows existing M3 identity
rules; this increment does not infer a reschedule.

Whole-second lecture instants are converted using integer epoch arithmetic.
Fractional start/end values fail with `fractional_calendar_time`; they are not
rounded and M3 values stay intact. Historical fractional end values can be
corrected by a later legitimate update. Source numeric offsets are never treated
as named zones. Host timezone cannot affect output.

No live source database was available in the inspected checkouts. The tracked
fixture uses `A101`; actual current labels cannot be claimed verified. Preserve
supplied location strings without adding a label: `B1` + `A101` → `B1, A101`;
`B1` + `Raum A101` → `B1, Raum A101`; one field → that field; neither → None.
This avoids duplicating Raum/Room and invents no online location. TEXT line
endings normalize to LF; unsupported controls fail, Unicode stays unchanged.

Projection errors use fixed reasons, including `calendar_not_initialized`,
`calendar_sync_pending`, `invalid_expected_generation`,
`calendar_generation_mismatch`, `invalid_calendar_history`,
`fractional_calendar_time`, `invalid_calendar_time`, `invalid_calendar_text`
and `calendar_sequence_overflow`. M3 integrity/I/O errors retain StorageError
and existing fixed reasons. No new CLI exit codes are added in B.

## Inspect and apply

Save `OTTER_M4_B_UTC_Projection.patch` to Downloads. Require a clean M4 checkout
at the exact base before applying; do not force application over edits.

```sh
cd "$HOME/Downloads/otter-m4"
git status --short --branch
git rev-parse HEAD
patch_file="$HOME/Downloads/OTTER_M4_B_UTC_Projection.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git diff --check
git status --short
```

Exit `less` with `q`. Stop on any failed command. No `--reject`, reset or cleanup.
Applying B does not open or migrate runtime data.

## Tests on macOS, PyCharm and Ubuntu

Run the same commands in the isolated M4 checkout on each host (adjust only cd
on Ubuntu). No credentials, real browser or university access is required:

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_m4_*.py' -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Expected B discovery: **52 new tests**; complete suite **721 tests**, with
**713 passes and eight deliberate Chromium skips** when browser tests are off.
Any failure needs investigation; do not weaken readiness/history checks.

Coverage includes creation/repeat, raw-versus-published revisions, locations,
duration changes, cancellation/removal/restoration, multiple kinds, reversions,
equal receipts, CET/CEST/autumn ambiguity/spring transition, host timezone,
fractional rejection, schema-compatible corrupt history, readiness/backlog,
read-only files and byte/mtime preservation, privacy, separate-process reads,
uncommitted transaction isolation, backup/restore and unchanged v1 contracts.
Fault injection drops/recreates guards only in disposable synthetic test stores.

Actual preparation results are recorded in the accompanying delivery summary;
Ubuntu and actual calendar-client runs are not claimed. Existing long-duration
authentication tests are not repeated for this isolated change. M4 final browser
fixture/interop/publication gates remain later work.

PyCharm: open `~/Downloads/otter-m4`; select its `.venv/bin/python`; project-root
working directory; `PYTHONPATH=src`, `OTTER_BROWSER_TESTS=0`; unittest discovery
under `tests`. Its terminal can run the exact commands above. Python must be 3.12;
record the linked SQLite version too. Do not share real runtime paths/credentials
in IDE run configurations.

If imports fail, check interpreter, working directory and PYTHONPATH. If patch
application fails, compare HEAD/base and overlapping edits; do not reset. An
uninitialized/import-only/legacy store is not export-ready: B tests construct
proper eligible synthetic observations, and runtime synchronization remains an
explicit existing operation. Treat invalid history as a stop condition and use
the existing check/backup/recovery workflow; this reader never repairs it.

## Reviewed staging, commit and reversal

After both-host tests pass and the actual GitHub Issue is confirmed:

```sh
git add -- src/otter/calendar_projection.py src/otter/event_query.py \
  tests/test_m4_projection.py tests/test_m4_export_query.py docs/m4-utc-projection.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
```

Use the real B number in the second commit message paragraph. No number is
currently verified; do not commit a literal placeholder or invent a number:

```text
feat(calendar): derive stable UTC export metadata

Refs #<actual B Issue number>
```

Use `Refs`, not an automatic closing reference, while acceptance is pending.
Preparation does not commit/push/merge or modify Issues. Send the actual accepted
commit SHA and macOS/Ubuntu results before authorizing A.

To reverse an uncommitted B patch with no overlapping edits, first unstage these
paths if you staged them:

```sh
git restore --staged -- src/otter/calendar_projection.py src/otter/event_query.py \
  tests/test_m4_projection.py tests/test_m4_export_query.py docs/m4-utc-projection.md
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
git status --short
```

After committing, use a reviewed `git revert <B-commit-sha>`. No database restore
is necessary: B has no migration/write. Keep the worktree and private state.
