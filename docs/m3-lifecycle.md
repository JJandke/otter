# M3 increment D — lifecycle management (Issue #16)

Exact patch base: **9d95e0ce626abb84072c3df5468c124c86cea767**.
Prerequisites: accepted A/B/C increments, including B **#13** and C **#14**,
all included in this commit. The owner accepted C after reporting all tests
passed. D is **#16**, as confirmed by the owner; no Issue number is inferred
from sequential numbering. No GitHub Issue, commit or service was changed by
preparation.

This increment implements pure lifecycle decisions, source/lifecycle revision
composition, display-title/publication properties and schema-compatible history
values. Schema remains **4**. It does not add the `sync` CLI, a durable processing
service, ICS or deployment. E will persist the plans atomically through M2's
verified observations, cursor, locks and ledger. Applying D never opens/migrates
an existing database or touches profiles/credentials.

## Rules implemented

| Qualifying evidence | Result |
| --- | --- |
| First absence with original receipt before current scheduled end | `cancelled`, count 1, `Abgesagt: <source title>`, publishable |
| Second qualifying absence | `cancelled`, count 2, same warning; no publication revision bump |
| Third qualifying absence | `removed`, count 3, not publishable; identity/source/signatures retained |
| Later absences after removal | Count stays 3; no repeated removal history/revision |
| First absence at or after end, without an earlier cancellation | `completed`, count 0, original title, publishable history |
| Safely matched appearance at or after its observed end | `completed`, count 0, publishable history |
| Safe reappearance of a cancelled/removed identity | Restore original UID/title, count 0, clear cancellation markers; classify present/completed from observed end and receipt |
| Ambiguous group | Preserve the whole existing state, including last-applied receipt; do not count/reset/complete/restore |

Cancellation begun before the end continues through absences two and three
after the end. That branch takes precedence over natural completion. A genuine
reappearance resets the streak, so a later pre-end disappearance starts at one.
Past observations and the 2023 source event have no cutoff or special rule.

The original normalized source title is never changed. `effective_title`
constructs the warning from the source each time; prefixes cannot accumulate
from previous display values. A source title that already contains the word
`Abgesagt:` is preserved literally and is not interpreted as cancellation data.
`publishable` excludes only removed events; completed events remain included.

All decisions use the **recorded receipt**, not processing/review time. Equality
with the scheduled end means the lecture has ended. Distinct accepted live
observations with identical content and/or equal receipt instants still count
separately by their UUID/attempt identity.

## Model and composition contract

`plan_event_lifecycle(observation, current)` takes a verified
`EligibleObservation` and an immutable tuple of `LifecycleState` values.
Each lifecycle state contains C's `EventSourceState` plus `ObservationRef`
references for last seen, last applied, first cancellation, last qualifying
absence and optional first completed disappearance.

References contain attempt number, observation UUID and original receipt time;
they map directly to existing M2 receipts and schema-4 columns:

| State field | Persistence mapping for E |
| --- | --- |
| `source` | Current normalized event/UID, revision/last-modified, status/count |
| `last_seen` | `calendar_event.last_seen_attempt_no` and source last-seen time |
| `last_applied` | `event_lifecycle.last_applied_attempt_no` |
| `first_cancel` | `first_cancel_attempt_no` / `first_cancel_utc_us` |
| `last_absence` | `last_absence_attempt_no` |
| `completed_missing` | `completed_missing_attempt_no` |

The planner calls C/B's conservative source matcher itself. It returns one
`LifecycleUpdate` per retained identity with matched/absent/deferred/replayed
outcome, complete before/after states, an optional source update, and relevant
history changes. New source rows remain in the matching result for E to allocate
once using A. D never invents an identity.

After E allocates a confirmed new identity, `initial_lifecycle(source, ref)`
classifies it as present/completed at publication revision 1. It is not a reset
API for existing cancellation/history. `validate_lifecycle_state` checks UID/
source/count/receipt invariants, including first-cancellation timing.

Source and status changes share **one** publication revision increment computed
from the original C state. A room/end change plus restoration can produce both
`modified` and `restored` history records, each containing the same final merged
projection/revision. Counter-only second absences retain publication revision
and last-modified time, but record the counter transition in history.

A completed event's first disappearance is recorded once; repeated completed
absences create no duplicate history. Reappearance clears that disappearance
marker and can record `restored` without changing identical publication output.
Source fields, cancellation markers and publication membership are separate.

### Eligibility, replay and cursor boundary

E must obtain `EligibleObservation` from `Store.eligible_observations` in its
transaction. Accepted reviewed live observations qualify once with their
original receipt time. Failed/held/invalid/imported observations do not reach D.
The dataclass is a trusted local projection, not cryptographic proof of a fetch;
do not relabel file data as eligible live input. Synthetic tests use disposable
stores and deliberately injected providers only.

Reapplying the latest applied receipt produces a no-op for that event. Conflicting
metadata/source presence fails closed. Older receipts are rejected without a
state change: E's durable observation ledger must skip already committed older
observations before calling D. Global crash recovery/transactional replay is E's
scope, not an additional fetch or a reset operation in D.

**Per-event last-applied is not the global processing cursor.** A deferred group
keeps its old last-applied reference, even after end; advancing it while leaving
status present could incorrectly imply natural completion. E still commits the
observation/ambiguity and advances its separate global cursor atomically.

`safe_summary` exposes counts/fixed codes, and repr omits source/history values.
Explicit history projections contain schema-4 public calendar fields only;
source titles stay separate from cancellation display text. No account metadata,
raw API envelopes or authentication values are added.

## Apply the patch

Current macOS checkout: `~/Downloads/otter-m3/otter` (the nested Git checkout).
From Terminal or PyCharm's project terminal:

```sh
cd "$HOME/Downloads/otter-m3/otter"
git status --short --branch
git rev-parse HEAD
```

Require a clean M3 branch at the exact base above. Stop on a different revision
or overlapping edits; do not reset or reapply previous increments. Save the
delivered file as `~/Downloads/OTTER_M3_Issue_16_Lifecycle.patch`, then:

```sh
patch_file="$HOME/Downloads/OTTER_M3_Issue_16_Lifecycle.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git status --short
git diff --check
```

Exit `less` with `q`. Run commands individually and stop on failure; never use
`--reject` or overwrite existing files to force application.

## Run tests on macOS and Ubuntu

Use the existing tested Ubuntu M3 checkout at the same base; the Python commands
are identical. No credentials, real browser, Docker or external DB is needed.

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_m3_lifecycle*.py' -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Preparation macOS results: **54 new tests passed; full suite 544 tests,
536 passed, eight intentional Chromium skips**. Python 3.12.14 / SQLite 3.53.1 /
installed Playwright package 1.62.0. Compilation, shell syntax, indexed-file
privacy and diff checks passed. Forward/reverse application against the exact
base and full discovery in an independently patched checkout were verified.
No preparation Ubuntu, Chromium fixture or live portal run is claimed.

Tests cover every cancellation transition; all reappearance stages and old
duration signatures after removal; before/at/after-end and changed-duration
boundaries; equal-time distinct receipts; latest replay, stale/conflicting
receipts; ambiguity pauses including after end; completed history; 2023/semester
retention; original/display titles; C/D revision composition; source/UID/history
privacy; invalid state; and no I/O/clock/allocation side effects.

Five composed tests also exercise real M2 ingestion/review/eligibility and
disposable SQLite. They verify shared content with distinct live receipts,
non-counting imports/failures/quarantine, review after the event end using the
pre-end receipt, full schema/history invariants, freeze/cursor separation and
UID preservation through removal/restoration and backup/restore. Their narrow
SQL fixture writer is test code, not a shipped synchronization implementation.
Existing M1/M2/A/B/C tests are unchanged and remain included.

PyCharm: select this checkout's `.venv/bin/python`, project-root working directory,
unittest discovery in `tests`, `PYTHONPATH=src` and `OTTER_BROWSER_TESTS=0`, or run
the exact commands above in its terminal. Record actual host results before E.

## Review, commit and reverse

After your checks pass, stage only the four additions:

```sh
git add -- src/otter/event_lifecycle.py tests/test_m3_lifecycle.py \
  tests/test_m3_lifecycle_storage.py docs/m3-lifecycle.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(sync): manage cancellation and completed-event history" -m "Refs #16"
```

No automatic Issue close, commit, push, merge or deployment is performed. Send
the resulting SHA and both-host results. E remains pending that result/approval.

Before committing, if staged, first unstage those additions:

```sh
git restore --staged -- src/otter/event_lifecycle.py tests/test_m3_lifecycle.py \
  tests/test_m3_lifecycle_storage.py docs/m3-lifecycle.md
```

Then, with no overlapping edits:

```sh
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
```

After committing use a reviewed `git revert <D-commit-sha>`. D writes no runtime
state and changes no schema, so reversal requires no database rollback and
preserves all accepted A/B/C code, databases, profiles and credentials.
