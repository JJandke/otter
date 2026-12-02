# M4 integration and acceptance — Issue #26

Exact patch base: **78b4b8eb848359138c67c8fc71fab8249a641e04**, accepted E (#25).
Equivalent base tree: **de66b0feed0372055e07bac2558a15fc4bc35c48**.
Prerequisites: accepted B (#22), A (#21), C (#23), D (#24), E (#25), included in
that revision. No previous patch needs reapplying. GitHub:
<https://github.com/JJandke/otter/issues/26>.

F adds seven composed acceptance journeys, seven acceptance-runner tests, a finite
offline runner, CI integration and operator documentation. Production `src/`,
schema/migration checksums, dependencies/lockfile, browser/authentication and
matching/lifecycle/revision policies remain unchanged.

**F is ready for owner testing; M4 is not automatically accepted or closed.**
Require final host-specific results below. The owner reported successful E tests
and a displayable ICS under `otter-calendar-export`; this is manual export evidence.
No particular calendar client/version, import count or subscribed update/removal
result is inferred from that report. Existing private stores/output were not read
or altered to prepare F.

## What the composed tests establish

`tests/test_m4_acceptance.py` drives actual CLI ingestion from the existing fake M1
transport, then separate Python processes for sync, export, inspection, backup,
restore and restart. Parsing, source assessment, SQLite receipts/provenance,
identity/history, readiness, ICS serialization and file publication are real.
Controlled clocks and HTTP/browser transport are synthetic; no genuine university
fetch or existing profile is used. Both parsers compare full decoded event values.

| Journey/requirement | Evidence |
| --- | --- |
| M1 response → M2 accepted receipt → M3 sync → M4 export | F pipeline journey; distinct repeated receipt, generation advances with identical bytes/inode/mtime/UID/metadata |
| Process restart, no-op sync/export, stale generation | F restart journey; generation mismatch preserves actual previous file |
| Modified event and history survive backup/restore | F backup journey verifies restored output byte-for-byte, same UID/sequence and read-only source export |
| Failed fetch and held observation | F failed/held journey retains real 14-event ICS; no empty publication or forced review; offline reuse remains source-health neutral |
| Incomplete sync and interrupted processing | F limited-sync and injected transaction-failure journeys block partial-generation export; durable prefix resumes after restart |
| Fractional timestamp rejection and safe recovery | F fractional journey preserves bytes/inode/mtime/mode; verified backup restored to a new store reproduces original calendar |
| Warning 1/2, removal 3, restoration and completion | F lifecycle journey across export processes; completed history retained, original UID restored |
| Upgrade-required → migrated but uninitialized → accepted receipt/sync/export | E `test_m4_upgrade_export.py`; checks actual existing file state at every failure; eligible retained receipts can sync without another fetch |
| Concurrent exporters, readers and process crashes | D `test_m4_export_concurrency.py`; real subprocess flock, partial staging, SIGKILL before/after replacement, safe retries |
| Serialization/filesystem faults and truthful commit-point results | D export/CLI tests; ENOSPC, short writes, readback/validation, fsync, rename, interruption, post-replacement uncertainty |
| RFC profile, offsets/DST, privacy, revisions and 10,000 rows | Accepted B/A/C/E tests; independent vobject/icalendar comparison and physical UTF-8/CRLF/folding checks |
| Upstream regressions and actual browser fixtures | Complete M1–M4 offline discovery plus the separate eight Chromium fixtures |

The runner `scripts/check_m4_acceptance.py` executes F's seven journeys, E's two
upgrade tests and D's six concurrency/recovery tests: **15 checks**, no skips
permitted. It captures test output and emits one safe JSON record with counts,
fixed reasons, safe test identifiers and runtime versions. It does not expose
event text, paths, credentials, exception details or source receipts. Empty suites,
failures, errors and skipped acceptance tests cannot report success. Its seven
unit tests verify these reporting/error paths. Exit 0 means these 15 checks passed;
it does not assert completion of all M4 tests, both-host gates or real client checks.

CI installs E's locked test group, runs the finite entry point and complete offline
discovery, then its existing sandboxed browser gate. A CI configuration change is
not evidence that a remote CI run occurred. No fresh/long-duration authentication
test is added or automatically invoked.

## Apply against the accepted E checkout

The inspected macOS Git root is **`~/Downloads/otter-m4/otter`**, clean at the base
above on local main, five accepted M4 commits ahead of remote main. Remote main
was rechecked at M3 merge `935ed6ead23883bb42774449ca3598fb7ed60f88`. Preparation
uses disposable clones and does not modify existing worktrees, GitHub Issues,
production databases/services, credentials or existing browser profiles.

Download `OTTER_M4_Issue_26_Acceptance.patch` to Downloads. Run individually, inspect
results and stop on unexpected failure (`q` exits `less`):

```sh
cd "$HOME/Downloads/otter-m4/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
patch_file="$HOME/Downloads/OTTER_M4_Issue_26_Acceptance.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check --whitespace=error "$patch_file"
git apply --whitespace=error "$patch_file"
git diff --check
```

Require clean accepted E content. On an independently committed Ubuntu checkout,
compare the equivalent tree rather than resetting its history. Do not force patch
application over edits or overwrite an existing branch. There is no dependency
change in F; retain the working E Python 3.12 environment. If its opt-in test group
was removed by ordinary setup/sync, restore it using:

```sh
uv sync --locked --no-build --group test --python .venv/bin/python
uv pip check --python .venv/bin/python
```

## Gate 1 — offline acceptance and regressions on both hosts

Run the same commands on macOS and Ubuntu 22.04.5 LTS using their accepted Python
3.12 installations. Adjust only checkout/download paths; preserve existing data.

```sh
.venv/bin/python -c 'import sys,sqlite3,platform,importlib.metadata as m; print(sys.version); print(platform.platform()); print("SQLite",sqlite3.sqlite_version); print("icalendar",m.version("icalendar")); print("vobject",m.version("vobject")); print("Playwright",m.version("playwright"))'
PYTHONPATH=src .venv/bin/python scripts/check_m4_acceptance.py
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p 'test_m4*.py' -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Expected: runner exit **0**, `ok:true`, `tests_run:15`, zero failures/errors/skips;
M4 discovery **197 passes**; complete discovery **866 tests, 858 passes and eight
intentional browser skips**, no failures/errors. Record actual versions/results on
each host. The 10,000-event test prints size/hash/time, without a timing threshold.
F's new tests alone, useful for troubleshooting:

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src:tests .venv/bin/python -m unittest test_m4_acceptance test_m4_acceptance_runner -v
```

Expected **14 passes**. PyCharm: choose the checkout's `.venv/bin/python`, set
project-root working directory, `PYTHONPATH=src:tests`, `OTTER_BROWSER_TESTS=0`;
run those modules or full discovery in `tests`. Its Terminal can run the exact
commands above. Keep private runtime paths/credentials out of shared configs.

Runner exit 1 means tests failed/errored/skipped or none ran; inspect safe failed
test IDs and rerun the documented unittest command for local details. Exit 6 means
invalid arguments/runner setup; exit 130 means interruption. The runner accepts
no store, profile, credentials, output or scheduling flags. Missing vobject means
the locked test group needs installation, not that tests should be skipped.

## Gate 2 — eight sandboxed Chromium fixtures on both hosts

```sh
.venv/bin/python scripts/check_browser.py
OTTER_BROWSER_TESTS=1 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_auth_browser.py -v
```

Require the smoke check plus **eight fixture passes**, no skips/errors, on both
hosts. These fixtures route requests locally, create temporary profiles, and do
not sign into Microsoft or Provadis. Never disable Chromium's sandbox to make
them pass. If the locked browser is actually absent, use the existing documented
install (`.venv/bin/python -m playwright install chromium`, or Ubuntu's
`--with-deps chromium` when needed). Startup restrictions are not fixed by blind
reinstallation or repeated retries; use the normal host terminal and preserve
the failing diagnostic for review. Do not rerun M1 longevity tests for F.

Actual preparation evidence is in the delivery guide. A failed gate here remains
unresolved until host results establish a pass; the offline suite's eight skips
are not substitute evidence.

## Gate 3 — existing local export and interoperability record

Do not recreate a store just because another checkout lacks `.otter-data`.
**`store_dir` is the existing directory containing `otter.sqlite3`, independent of
which checkout holds it.** M3 tests use disposable stores and do not leave a
persistently initialized database. Use current M4 code and the setup order:
**migrate if required → check synchronization status → fetch if needed → sync →
export**. See [E's setup and migration guide](m4-interoperability.md#store-location-upgrades-and-initialization)
for exact commands and how retained eligible receipts may avoid another fetch.
Schema migration alone never initializes M3's feed; do not infer why particular
old observations were insufficient without their diagnostics.

For the owner's already-generated calendar, run only offline validation/inspection
against its actual physical path; the following is an example, not a discovery
claim about its location:

```sh
output_file="$HOME/otter-calendar-export/calendar.ics"
scripts/otter ics-validate "$output_file" --allow-empty
scripts/otter ics-inspect "$output_file"
```

Use the actual owned output path if different; do not overwrite or chmod it for
these checks. When deliberately exporting again, pin the positive generation from
sync using `--expected-generation`. Keep output outside Git in a separate physical
0700 directory, with files 0600. The approved empty VCALENDAR exception is parseable
but explicitly not strict RFC 5545; no dummy event is generated.

The owner reported a displayable ICS and successful E tests. Record any real import
product/version, file/hash, count, text/locations/times and available UID metadata
using [E's synthetic fixtures/checklist](m4-interoperability.md#optional-real-client-imports-synthetic-fixtures-only).
Do not claim all Apple/Google/Outlook products passed from one display result.
M4 has no stable hosted URL requirement. Subscribed updates, omission/removal,
reappearance and refresh behavior remain explicit M5 checks; imports/parser tests
do not establish them. The hourly requirement concerns source synchronization.

## Recovery and M5 handoff

Before atomic replacement, export errors preserve the last valid file. Afterwards,
`published:true` with uncertain durability means a complete new file was published;
`published:null` means the outcome could not be established. Inspect and validate
before retrying rather than blindly rolling back a successful publication.
Unchanged bytes retain inode/mtime even when the synchronized generation advances.
Persistent destination lock files must not be deleted to bypass contention.
SIGKILL can leave private staging remnants; retries never adopt them. See
[D's commit-point and cleanup contract](m4-atomic-export.md#publication-contract).

Corrupt/unsupported/inconsistent/fractional source history stops export; M4 does
not rewrite history or repair provenance. Follow existing backup/verification and
restore into a new private store for reviewed recovery. F demonstrates restoration
without overwriting the original database or last-good ICS. A successfully restored
backup may be older than source; it is not proof of a new source fetch.

M5 must require successful accepted upstream input and fully processed M3 state
before invoking export with that generation. Failure/held input must skip publication.
M4's read-only ready snapshot cannot guarantee latest-source health. The finite F
runner is test tooling, not a second production orchestrator. Nginx, systemd,
hourly execution, HTTPS access and client refresh/removal tests remain M5.

## Commit, reverse and final closure

After both-host results and review, stage these six paths explicitly:

```sh
git add -- README.md .github/workflows/tests.yml scripts/check_m4_acceptance.py tests/test_m4_acceptance.py tests/test_m4_acceptance_runner.py docs/m4-acceptance.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "test(calendar): establish M4 integration and acceptance gates" -m "Refs #26"
```

This command is for the owner; `Refs #26` links without automatically closing it.
No commit, push, merge, Issue mutation or deployment occurs during preparation.
The owner can create an absent M4 feature branch from the accepted current history
before committing (`git switch -c milestone/m4-ics-generation`); do not overwrite
an existing branch or reset local main's accepted commits. Pushing/PR/merge remains
a separate reviewed Git action after acceptance.

To reverse the uncommitted patch without overlapping edits, unstage only these
paths if necessary, then check/reverse:

```sh
git restore --staged -- README.md .github/workflows/tests.yml scripts/check_m4_acceptance.py tests/test_m4_acceptance.py tests/test_m4_acceptance_runner.py docs/m4-acceptance.md
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
git status --short
```

Skip `git restore --staged` when nothing is staged. After committing, use a reviewed
`git revert <F-commit-sha>`. F needs no schema/environment rollback or data restore.
Keep private ICS files, SQLite data, raw responses and browser logs out of commits.

Close M4 only after the owner has reviewed final Mac and Ubuntu Gate 1 results,
both Gate 2 passes, the local-export/interoperability evidence and remaining M5
limitations, and accepted F. Record the accepted commit/tree, runtime versions,
runner JSON, test counts, browser results and actual client evidence in the closure
record. Then review/merge the complete M4 diff and close accepted Issues/milestone
with explicit authorization. A patch delivery or passing offline runner alone is
not milestone closure, deployment or hosted client compatibility evidence.
