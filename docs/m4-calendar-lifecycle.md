# M4 increment C — lifecycle, locations and history (Issue #23)

Exact base: **f658c062fd1655cc11fb5cb2c568fe2192ae8145**, accepted A (#21).
Equivalent base tree: **1ff1e6446125d2921f8864787784c6c6894fd9f9**.
Prerequisites: accepted B (#22) and A (#21), both included in that revision.
Do not reapply their patches. The owner reported A works and authorized C #23.

## Scope and implementation

This increment adds **25 composed tests** and this runbook. The accepted runtime
already satisfies C's behavior; the new journeys found no runtime defect.
All `src/` files, schema/migrations, dependency declarations/lockfile, scripts,
matching, lifecycle, projection and serialization behavior remain unchanged.
No additional identity, revision or cancellation system is introduced.

`tests/test_m4_calendar_lifecycle.py` drives real disposable SQLite stores:

1. Synthetic captured observations enter real M2 ingestion/assessment/review.
2. Real M3 synchronization persists identities, changes and lifecycle states.
3. B's read-only export query derives current events and relevant revisions.
4. A serializes complete ICS bytes, validates them and compares parsed values.

The API/privacy journeys additionally parse raw synthetic JSON using the real
M1/M2 candidate validator and normalizer. Providers/receipts are synthetic test
evidence, not genuine university fetch proof. No browser/credential file or
production data is needed. There is no manual lifecycle SQL or mocked lifecycle,
query or serializer. SQL assertions only read state. A narrow identity-allocation
spy verifies that restoration does not allocate another permanent identity.
Each rendering also verifies database bytes/mtime remain unchanged.

## Lifecycle behavior verified at the ICS boundary

| Recorded M3 state/transition | Serialized result |
| --- | --- |
| Present | Original title and permanent UID |
| First qualifying absence | Visible `Abgesagt: <original title>`; same UID, relevant update metadata |
| Second qualifying absence | Byte-identical warning/calendar if no other event changed |
| Third qualifying absence | Omit VEVENT; retain internal identity/history |
| Reappearance from absence 1, 2 or removal | Restore original UID/title; source changes compose into one revision |
| Completed, without prior cancellation | Preserve historical VEVENT and its bytes |

Every rendered calendar lacks METHOD and STATUS. There is no STATUS:CANCELLED
or invented cancellation component. A genuinely empty feed after removal uses
A's approved empty-profile exception, not a dummy event. This demonstrates
source-snapshot omission; it does not prove a specific client's deletion behavior.
Real hosted subscription removal/restoration remains M5 work.

The tests also verify:

- a restored event begins a new absence streak at one;
- a pre-end cancellation continues through later absences after the end;
- a review performed after end still uses the original pre-end receipt, within
  M2's existing freshness bound; advancing the caller clock does not rewrite ICS;
- natural completion at the exact end and repeated completed absences preserve
  the calendar, including modification metadata;
- distinct equal-time receipts still count separately, with sequence identifying
  real changes while the second warning stays byte-identical;
- location/end changes and reversions preserve the known UID; start/title changes
  follow M3's existing new-identity behavior rather than an invented reschedule;
- ambiguity with competing location values freezes M3's group without a guessed
  location, extra UID or cancellation warning;
- offset-only/source-field changes with identical published values leave bytes
  unchanged; returning visible values still retains appropriate revision history;
- 2023 and previous-semester completed lectures remain while the next semester
  grows; there is no age/semester cutoff;
- removed identities and historical duration signatures survive real backup/
  restore and allow later restoration with the original UID;
- held, invalid, failed and imported evidence does not create calendar changes;
  accepted-but-unprocessed observations block export instead of yielding partial
  or empty output.

These are assertions about the accepted M3 decisions consumed by B/A. C does not
recalculate cancellation, match a changed start/title, run synchronization from
an export read, or alter source normalization.

## Locations and privacy

Raw synthetic API cases exercise building-only, room-only, combined, missing,
null, empty and whitespace-only locations. Existing `Raum`, `Room` and `Raum:`
labels are retained literally. Known fields join with `, `; no extra room label,
building, online location or URL is invented. Clearing both fields omits LOCATION.
Moving identical text between building and room does not create an artificial
ICS update when the final LOCATION remains identical.

Unicode/emoji, commas, semicolons and backslashes survive normalization and ICS
escaping. A literal source title beginning `Abgesagt:` stays intact: M3 adds its
one warning prefix only when cancelled, and M4 adds none of its own.

Separate canaries in instructor names, email, person IDs, groups, source IDs,
source metadata and the API envelope are checked against serialized bytes,
decoded properties, safe summaries and the disposable database. Private metadata
is discarded by the existing projection; only approved calendar properties occur.
Canaries and all fixture event content are synthetic. Actual live room data is
not inspected or claimed verified by these fixtures.

## Current Git baseline and applying the patch

The macOS Git root is **`~/Downloads/otter-m4/otter`**, not its parent. It was
inspected clean on local main at the exact A commit, two commits ahead of remote
main. Remote main was rechecked at the M3 merge
`935ed6ead23883bb42774449ca3598fb7ed60f88`. GitHub #23 is open with dependencies
#21/#22; no Issue, commit, branch, remote or service was changed by preparation.
Development and verification use separate disposable clones.

Download `OTTER_M4_Issue_23_Lifecycle.patch` to Downloads. Run commands
individually and stop on failure; exit `less` with `q`:

```sh
cd "$HOME/Downloads/otter-m4/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
patch_file="$HOME/Downloads/OTTER_M4_Issue_23_Lifecycle.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git diff --check
git status --short
```

Require a clean accepted A checkout. If Ubuntu committed the same accepted A
files independently, verify the equivalent tree rather than resetting its Git
history. Do not force patch application over edits or reapply an existing patch.
An optional M4 feature branch can be created from the accepted current revision
if absent; do not overwrite an existing branch. No pull is needed to apply this
patch to the accepted local base.

## Tests on macOS, PyCharm and Ubuntu

Use the already working A Python 3.12 environment. **No dependency sync/update is
required for C.** The same commands work on Ubuntu; adjust only the checkout and
download paths to its accepted A installation:

```sh
.venv/bin/python --version
.venv/bin/python -c 'import sqlite3,importlib.metadata as m; print(sqlite3.sqlite_version); print(m.version("icalendar"))'
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_m4_calendar_lifecycle.py -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Expected focused result: **25 tests, OK**. Expected complete discovery: **783
tests, 775 passes and eight deliberate Chromium skips**, with no failures. The
full run includes M1–M3 and accepted A/B regressions. Actual preparation results
are recorded in the accompanying delivery summary; no Ubuntu, browser-fixture or
real calendar-client run is claimed here. Authentication longevity is not rerun.

PyCharm: open the nested Git root; choose its `.venv/bin/python`; project-root
working directory; PYTHONPATH=src; OTTER_BROWSER_TESTS=0; unittest discovery in
`tests`, or use the commands in its terminal. Do not share real credentials or
private runtime paths in IDE configurations.

If imports fail, check interpreter/PYTHONPATH/root and the accepted A environment.
If that environment is missing icalendar, resolve A's locked setup first; do not
manually upgrade packages. A failed patch check requires base/tree/diff review,
not reset/cleanup. Do not change production data or weaken lifecycle/review
guards to make a synthetic test pass.

## Review, commit and reverse

After both-host tests and review, stage only these two paths and use #23:

```sh
git add -- tests/test_m4_calendar_lifecycle.py docs/m4-calendar-lifecycle.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "test(calendar): verify lifecycle history and location projection" -m "Refs #23"
```

This commit command is for the owner. Preparation does not commit/push/merge,
close Issues or deploy. `Refs #23` links the Issue without automatic closure.
Send the accepted commit SHA and both-host results before authorizing D.

To reverse an uncommitted patch without overlapping edits, first unstage these
paths if you staged them, then check/reverse:

```sh
git restore --staged -- tests/test_m4_calendar_lifecycle.py docs/m4-calendar-lifecycle.md
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
git status --short
```

Skip `git restore --staged` when nothing was staged. After committing, use a
reviewed `git revert <C-commit-sha>`. No database restore or environment rollback
is needed: C adds tests/docs only and preserves the accepted A/B runtime.

Atomic publication/CLI, independent vobject 0.9.9 parsing, real client checks,
cross-platform final acceptance and M5 hosting/scheduling remain their agreed
later work. This increment proves composed local behavior, not hosted refresh
frequency or a client's reaction to omitted events.
