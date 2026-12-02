# M4 increment A — deterministic ICS serialization (Issue #21)

Exact base: **893a2438e9df1f015f55e380932f19d4b63357f6** (accepted B, Issue #22).
Equivalent base tree: **e0b4f32dc56fd3ad4aa3976571c087bf1c59ae50**.
Prerequisite: B is already committed in that base; do not reapply its patch.
The owner reported B's tests passed and explicitly authorized A as **#21**.

## Current checkout and Git workflow

The actual macOS Git root is **`~/Downloads/otter-m4/otter`**, not its parent.
It is a clean separate clone, currently on local `main` one accepted B commit
ahead of `origin/main`. Remote main was rechecked and remains at the M3 merge
`935ed6ead23883bb42774449ca3598fb7ed60f88`. GitHub read access now works: #21 is
"Deterministic ICS and calendar metadata" and names #22 as its dependency.
Previous B setup/remote-access notes describe its earlier preparation state.

All preparation uses disposable clones. No owner checkout, venv, profile,
database, service, Issue, branch or remote has been changed automatically.
No commit, push, merge, Issue closure, deployment or live university call.

Before applying, inspect your actual project in Terminal/PyCharm:

```sh
cd "$HOME/Downloads/otter-m4/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
git branch --list milestone/m4-ics-generation
```

Require a clean checkout at the exact base above. If Ubuntu independently
committed the same B changes, the documented equivalent tree is acceptable;
inspect the tree and `git apply --check` rather than resetting its history.

The inspected macOS checkout has no M4 feature branch yet. To keep subsequent
M4 commits off local main, create it from the accepted current B revision:

```sh
git switch -c milestone/m4-ics-generation
```

Run that only when the branch is absent. If it already exists, inspect/switch
to the correct accepted branch; do not force or overwrite it. No pull is needed
to apply this patch: the accepted B base is currently local, ahead of remote main.

## What this increment implements

`otter.icalendar_output` provides two pure functions:

```python
from pathlib import Path
from otter.event_query import read_ics_export_feed
from otter.icalendar_output import serialize_calendar, validate_calendar

feed = read_ics_export_feed(Path(".otter-data"), expected_generation=42)
content = serialize_calendar(feed)  # complete validated bytes, no file writes
result = validate_calendar(content, allow_empty=not feed.events,
                           expected_events=feed.events)
print(result.safe_summary())  # count/profile/empty warning, no private content
```

`serialize_calendar(ICSExportFeed) -> bytes` requires B's supported, positive-
generation projection contract. It explicitly copies approved fields into plain
icalendar Calendar/Event objects, sorts events by UTC start/end/UID and invokes
sorted property serialization. It never uses automatic UID/timestamp constructors,
queries the database, reads a caller clock, synchronizes or opens output files.
No generation, source offsets or diagnostics enter the ICS. No arbitrary object
or raw API serialization is used.

Calendar properties are exactly `VERSION:2.0`,
`PRODID:-//OTTER//Timetable Calendar 1//DE` and `CALSCALE:GREGORIAN`.
Each VEVENT has UID, SUMMARY, DTSTART, DTEND, DTSTAMP, LAST-MODIFIED and SEQUENCE;
LOCATION is present only for known nonempty text. There is no METHOD, STATUS,
DESCRIPTION, organizer/attendee, alarm, recurrence, timezone component or private
source metadata. Titles and location labels come from accepted B; no additional
`Abgesagt:`/`Raum` prefix or cancellation decision is added.

Times are UTC Z datetimes at whole-second precision. Naive, non-UTC or fractional
projected instants are rejected rather than silently converted/truncated. B
already derives/floors modification receipt metadata. UID/SEQUENCE/stamps are
copied unchanged from B. Text preserves Unicode, normalizes CRLF/lone CR to logical
LF, rejects unsupported controls, and lets the library escape TEXT/fold UTF-8.
Output uses CRLF, including the final terminator, with physical lines <=75 octets
and no split UTF-8 character.

`validate_calendar(bytes, allow_empty=False, expected_events=None)` validates
OTTER's restricted profile, not every possible third-party iCalendar file. It:

- checks UTF-8/no BOM, CRLF, line length, folding and supported components;
- rejects duplicate/missing/unknown properties, parameters, duplicate UIDs and
  noncanonical event order;
- validates TEXT escapes, UTC datetime syntax, positive intervals and sequence;
- parses with icalendar and compares decoded values to the wire values and,
  optionally, the expected source projection;
- returns frozen detached event values and a safe count/profile summary.

Parse success alone is not validation. Parser/library failures become fixed
CalendarSerializationError reasons without raw exception text. The serializer
always validates its own complete output against the source before returning it.
There is no partial result or silently omitted malformed event.

**Empty exception:** A confirmed ready B feed with no events serializes as a
parseable VCALENDAR envelope without dummy components. Validation requires
`allow_empty=True` and reports `empty=true`, `strict_rfc5545=false`,
`warning=empty_calendar_exception`. Nonempty valid output reports true/no warning.
The exception does not bypass other checks. B still rejects uninitialized or
backlogged stores; M5 must separately gate failed/held fetches before export.

This increment does not publish files or add CLI commands. Atomic last-good-file
preservation is D. It does not extend M3 lifecycle logic (C), add the independent
vobject 0.9.9 parser (E), or claim actual Apple/Google/Outlook compatibility tests.

## Dependencies and environment

The native uv 0.13.9 lock operation succeeded. Runtime additions are:

| Package | Locked version |
| --- | --- |
| icalendar | 7.3.2 |
| python-dateutil | 4.0.0 |
| tzdata | 2026.6 |

Existing greenlet 3.5.5, Playwright 1.62.0, pyee 13.0.1 and typing-extensions
4.16.0 package records, distribution hashes and versions are unchanged. No
test dependency group/parser is added yet. Schema/migrations/B interfaces and
authentication/synchronization remain unchanged.

Use the existing project Python 3.12 environment. Applying the patch requires
one locked environment sync; it does not install browsers or alter profiles.

## Apply and test on macOS/PyCharm and Ubuntu

Download `OTTER_M4_Issue_21_ICS_Serialization.patch` to Downloads. Run commands
individually and stop on failure; `q` exits `less`:

```sh
cd "$HOME/Downloads/otter-m4/otter"
patch_file="$HOME/Downloads/OTTER_M4_Issue_21_ICS_Serialization.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git diff --check
UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --locked --no-build --python .venv/bin/python
.venv/bin/python --version
.venv/bin/python -c 'import sqlite3,importlib.metadata as m; print(sqlite3.sqlite_version); print(m.version("icalendar"))'
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_m4_serialization.py -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

On Ubuntu, change only `cd` and the downloaded patch location if necessary; use
its already accepted B checkout. All Python/sync/test commands are identical.
Do not recreate an existing venv or use system Python 3.10. If an isolated
checkout has no venv yet, create it with `uv venv --python 3.12.14 .venv` first.

PyCharm: open the nested Git root above; interpreter `.venv/bin/python`;
project-root working directory; PYTHONPATH=src; OTTER_BROWSER_TESTS=0; unittest
discovery in `tests`, or use these exact terminal commands.

Expected tests: **37 A tests**, **758 full tests**, with **750 passes and eight
intentional Chromium skips** when browsers are off. Coverage includes exact wire
structure/property order, Unicode/delimiters/newlines/control rejection,
multibyte fold boundaries, empty exception, UTC/year boundaries, private fields,
duplicates/malformed input/parameters/components, parser failure/mismatch,
hash-seed/timezone determinism, 512 folded events, pure no-I/O operation and a
real disposable M3-to-bytes smoke test. Runtime tests need no network/credentials.

Actual preparation/clean-application results are in the delivery summary.
Ubuntu, real browser fixtures and actual calendar clients have not been tested
in preparation. Full interop/10,000-event and atomic/crash/concurrency acceptance
remain later Issues. Existing longevity tests are not repeated for isolated ICS.

If icalendar cannot be imported, run the locked sync with the correct venv.
Do not manually pip-upgrade the environment or hand-edit hashes. A resolver/
download error is an environment failure, not a passed check. Patch conflicts
need base/tree/diff inspection; do not force application. Fractional data or
invalid histories are errors, never an empty-calendar fallback.

## Review, commit and reverse

After both-host tests pass, stage only the five delivered paths:

```sh
git add -- pyproject.toml uv.lock src/otter/icalendar_output.py \
  tests/test_m4_serialization.py docs/m4-ics-serialization.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(calendar): serialize deterministic RFC 5545 events" -m "Refs #21"
```

That commit command is for the owner after review. Preparation makes no commit,
push, merge, deployment or Issue mutation; `Refs` does not automatically close #21.
Send the accepted commit SHA plus macOS/Ubuntu results before authorizing C.

To reverse an uncommitted patch without overlapping edits, first unstage these
paths if you staged them, then check/reverse and resync the restored lock:

```sh
git restore --staged -- pyproject.toml uv.lock src/otter/icalendar_output.py \
  tests/test_m4_serialization.py docs/m4-ics-serialization.md
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --locked --no-build --python .venv/bin/python
git status --short
```

Skip `git restore --staged` if nothing was staged. After committing, use a
reviewed `git revert <A-commit-sha>` and locked sync instead. No database restore
is needed: no migration/write. Keep existing private state and accepted B work.

References: [Issue #21](https://github.com/JJandke/otter/issues/21),
[RFC 5545](https://www.rfc-editor.org/rfc/rfc5545.html),
[icalendar 7.3.2](https://pypi.org/project/icalendar/7.3.2/).
