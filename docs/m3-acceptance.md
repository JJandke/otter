# M3 acceptance and recovery — Issue #19

Exact patch base: **9906aff3c3e1567abc2fbb366bfd95ce18a59995** (accepted F #18).
Equivalent base tree: **9408097a33f786f68df72f70fde1395f6d2f8290**.
Prerequisites: accepted A–F, including B #13, C #14, D #16, E #17 and F #18,
already in that revision. No previous patch needs reapplying.

This increment adds composed acceptance tests, a deliberately invoked finite
live-check script, CI descriptions and this runbook. All application files under
`src/`, migration checksums, dependencies, browser/sandbox settings and identity,
matching/lifecycle policies remain unchanged. Schema stays **4**. M1 and M2 are
previously accepted milestones; G runs their relevant regressions again.

**Implementation is ready for final owner testing; M3 acceptance and merge are
still pending.** Offline tests cannot substitute for Chromium fixtures, the live
fresh/wet journey or the target Ubuntu checks. Earlier increment guides are
historical evidence, not the current test total or current acceptance decision.

## Behavior delivered by M3

1. M2 retains distinct observations, including identical content under distinct
   live UUIDs. Fetch/review does not automatically reconcile.
2. Explicit `sync` processes accepted-live receipts with provenance in order,
   using recorded receipt time, one atomic observation transaction and a durable
   eligible cursor/ledger. Replay does not fabricate observations or reset UIDs.
3. Conservative whole-group matching preserves identities for safe exact,
   location and unambiguous end changes. Changed title/start is not inferred as
   a reschedule. Ambiguity freezes affected groups while others reconcile.
4. First qualifying pre-end absence warns, second keeps the warning and third
   removes feed membership while retaining identity/history. Reappearance restores
   the original UID. First post-end absence preserves completed history; an
   already-started cancellation streak continues after end.
5. `read_event_feed()` / `events` return all publishable history with stable UID,
   effective title, exact times/offsets, nullable location and publication revision.
   Removed rows remain internal. No semester cutoff, location inference or special
   2023 filter exists. M4 owns later ICS formatting/publication.
6. Read-only `sync-status` distinguishes backlog, no evidence, ambiguity and
   latest live fetch status. Caught up is not a source-health claim. `events`
   explicitly contains private calendar content; routine diagnostics do not.

The three-absence rule counts distinct eligible accepted-live observations,
including explicitly reviewed live evidence once. Imports, invalid/failed/held/
started/interrupted/legacy receipt-less observations do not contribute. A latest
held receipt can later be reviewed because scanning it never advances the cursor.
M2's latest-attempt-only review rule remains part of that ordering contract.

## Automated acceptance matrix

All ordinary tests use synthetic observations, injected clocks, local fake M1
transport and disposable SQLite/profile directories. No ordinary discovery test
can contact Provadis or use a university credential file.

| Requirement | Automated evidence under `tests/` |
| --- | --- |
| Permanent identity, stored UIDs and immutable guards | `test_m3_foundation.py`, `test_m3_sync.py`, `test_m3_acceptance.py` |
| Exact/repeated/modified occurrences and ambiguity | `test_m3_matching.py`, `test_m3_modifications.py`, semester acceptance journey |
| Cancellation, before/at/after end, restoration at every stage | `test_m3_lifecycle.py`, `test_m3_lifecycle_storage.py`, `test_m3_sync.py`, cancellation/restore acceptance journey |
| Live eligibility, late review, imports, failures, equal content | `test_m3_observations.py`, `test_m3_sync.py`, `test_m3_query_diagnostics.py`, acceptance journeys |
| Completed history, semester growth, nullable locations, 2023 | Semester acceptance journey, `test_m3_query.py`, all M2 normalization/assessment tests |
| Atomic rollback, prefix commits, kills before/after commit, locks/busy | `test_m3_sync_recovery.py`, `test_m3_query_concurrency.py`, failed-reconciliation acceptance journey |
| Populated schema 1/2/3 upgrades, old checksums, replay and pre-migration restore | `test_m3_foundation.py`, `test_m2_migrations.py`, migration/replay acceptance journey |
| UIDs/tombstones/cursor survive backup/restore and process restart | Cancellation, equal-capture and failed-reconciliation acceptance journeys; existing backup/query tests |
| Read contract, exact precision, no reader writes, privacy canaries | `test_m3_query*.py`, composed API-to-feed/backup journeys, indexed publication guard |
| Live gate cannot accept missing proof, auto-review or retry a failure | `test_m3_live_probe.py`, using fake M1 and real local subprocess sync/query/restore |
| M1/M2 regressions | Complete discovery, including all existing parsing/auth/ingestion/retention/recovery tests |
| Actual browser behavior against local fixtures | Eight explicit `test_auth_browser.py` tests, separate opt-in gate |

New G tests are five composed journeys in `test_m3_acceptance.py` and thirteen
live-script tests in `test_m3_live_probe.py`. The schema-2 fixture simulates its
original pre-expiry availability check only while constructing old reviewed
receipts; actual migration, replay, queries and restore run current code without
that compatibility patch. This does not add schema-2 runtime support to M3.

## Inspect/apply without changing an existing checkout's history

In Terminal or PyCharm's project terminal:

```sh
cd "$HOME/Downloads/otter-m3/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
```

Require the clean M3 branch and exact base above. If Ubuntu independently
committed the same F files, verify the equivalent tree instead of resetting or
rewriting that host's history. Adjust only `cd` for its existing checkout.
Stop on overlapping edits or different content. Preserve all databases,
credentials, profiles and the existing M1/M2 checkouts.

Download `OTTER_M3_Issue_19_Acceptance.patch` into `~/Downloads`, then run each
command separately and stop on failure (`q` exits `less`):

```sh
patch_file="$HOME/Downloads/OTTER_M3_Issue_19_Acceptance.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git diff --check
git status --short
```

Applying this patch does not open a runtime database, launch a browser or run a
live test. No new venv, dependency upgrade or database migration is needed for G.

## Gate 1 — offline regressions on macOS and Ubuntu 22.04.5

Use the existing project-root Python 3.12 virtual environment on each host:

```sh
.venv/bin/python --version
.venv/bin/python -c 'import sqlite3; print(sqlite3.sqlite_version)'
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_m3_acceptance.py -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_m3_live_probe.py -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Expected discovery at this increment: **669 tests; 661 passed, eight intentional
browser skips**. Focused G tests: 5 + 13, all passing. Any failure needs resolution;
do not treat browser skips as fixture evidence or weaken a gate to match a total.
The new live-script unit tests are fully offline despite their name.

PyCharm: select this checkout's `.venv/bin/python`, project-root working directory,
unittest discovery under `tests`, `PYTHONPATH=src`, `OTTER_BROWSER_TESTS=0`. Its
terminal can run the exact commands. Never place credentials or private runtime
paths in a shared IDE configuration or use a real profile for ordinary discovery.

## Gate 2 — Chromium fixtures on both hosts

```sh
.venv/bin/python scripts/check_browser.py
OTTER_BROWSER_TESTS=1 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_auth_browser.py -v
```

Require the smoke check and **eight fixture passes**, with no skips/errors.
All fixture network requests are locally routed/aborted; these do not log in to
Microsoft or prove real tenant transitions. Keep `chromium_sandbox=True` and the
locked browser stack. If Chromium is actually missing, install only its locked
runtime using `.venv/bin/python -m playwright install chromium`; on Ubuntu the
documented dependency installation is
`.venv/bin/python -m playwright install --with-deps chromium` (may require sudo).
An environment startup/permission failure is not fixed by disabling the sandbox
or repeatedly reinstalling the same version. Use the normal local host terminal
and record the actual result.

## Gate 3 — deliberately invoked fresh/wet full pipeline on both hosts

This runs **two real timetable fetch commands** using a new private test root and
profile. The first permits automatic credential login; the second runs in a new
process with the same profile and **no credentials or passkey-decline flag**.
It then performs explicit sync, process-separated event/status reads, repeat
sync, check, backup, verification and restore. It does not use a production store
or service. Do this after the local browser gate passes.

```sh
umask 077
m3_live_root="$(.venv/bin/python -c 'import tempfile; from pathlib import Path; print(Path(tempfile.mkdtemp(prefix="otter-m3-live-")).resolve())')"
PYTHONPATH=src .venv/bin/python scripts/check_m3_live.py \
  --directory "$m3_live_root" \
  --credentials-file "$HOME/.config/otter/credentials.env" \
  --decline-passkey
```

Use the existing owner-only credential file outside Git; never paste credentials
into a command, report or Issue. There is no implicit credential search. The root
must already exist, be empty/private/owned, have a dedicated `otter-m3-live-*`
name and have no symlink ancestors. The `resolve()` above avoids macOS's symlinked
temporary-directory aliases. Reusing an old run is rejected, never reset.

Exit **0** and `ok=true` require all of the following:

- Two distinct genuine accepted-live receipts, each with one direct API sample;
  no import, review, forced acceptance or fabricated source observation.
- Explicit boolean authentication evidence and credential-free strict wet reuse.
- Generation 1 after the first sync and 2 after the second; initialized, caught-up,
  version-1 feeds from independent processes with no matching ambiguity.
- At least one exact unchanged title/start/end occurring in an unambiguous
  title/start group in both actual M2 source observations, with its stored UID
  preserved in both feeds. This comparison uses verified source receipts rather
  than guessing identity from retained output.
- Repeat sync processes zero observations and leaves the feed unchanged.
- Backup/restore preserves the exact feed/cursor, with restored sync a no-op and
  both integrity checks passing.

Output is one redacted JSON summary: booleans/counts, runtime versions and fixed
reason codes, never titles, UIDs, observation IDs, account metadata, credential
or profile paths. `shared_content=true` is expected if unchanged, but **false is
valid** after a real source change; UID assertions still apply to unchanged
unambiguous source rows. If none are comparable, the gate is inconclusive/fails
with `no_comparable_unchanged_events`, not an invented match. Fresh credential
attempt/submission booleans are reported; strict wet evidence must be explicitly
false, not missing.

The tool has no input-payload, reset, review, retry, migration or scheduler option.
Each fetch has a 420-second child deadline (180-second bootstrap budget); each
local command has a 120-second deadline. Timeout/interruption stops only the
owned child process group, preserving the private run for investigation. It does
not retry a fetch, recover a pending receipt or delete a profile. No child stderr
or private `events` JSON is copied into the summary. Backend transport retries
remain M1's existing bounded behavior; the probe does not alter them.

On nonzero exit, stop. A suspicious empty response, duplicate ambiguity, failed
fetch, MFA requirement or missing wet evidence is not a pass. Inspect fixed
diagnostics locally, for example:

```sh
./scripts/otter sync-status --directory "$m3_live_root/data"
```

Do not approve source data just to pass the gate or rerun bad credentials.
The test directory/profile/backup remain for the owner; do not upload them.
Lifecycle cancellation coverage stays synthetic: never manufacture omissions or
change live receipts to test cancellation on genuine university observations.
M1's existing 25/26-hour evidence is not rerun solely for G because auth/session
code is unchanged. Reopen that gate only if new evidence identifies an auth
regression; a successful M3 probe is not a new long-duration proof.

## Migration, backup and recovery operations

Use the existing [M2 recovery runbook](m2-recovery.md),
[E synchronization guide](m3-synchronization.md) restored-copy commands and
[F reader contract](m3-event-query.md). Deliberate migration/recovery belongs to
the owner workflow, not to readers or this live probe.

| Situation | Safe action |
| --- | --- |
| Existing schema 1/2/3 | Stop writers, retain a verified original backup, restore into a fresh private destination, explicitly migrate the copy, then replay all eligible history |
| Old accepted records lack capture provenance | Report them; never invent eligibility or seed M3 from imports |
| Accepted history awaits M3 | Explicit `sync`, optionally bounded with `--max-observations 100`; repeat only while eligible work remains |
| First replay fails partway | Preserve committed prefix and failing receipt; diagnose fixed code and resume without resetting cursor/UIDs or refetching old observations |
| M2 started/interrupted receipt | Use the existing explicit M2 recovery rules; it remains ineligible and does not become an extra absence |
| SIGKILL/hot journal | Preserve all DB/journal files; follow stopped-writer check/recovery on a verified copy, never delete a journal or bypass recovery using immutable mode |
| Concurrent writer/busy | Respect fixed lock/busy failure; no partial observation commit or automatic fetch retry |
| Restoring current schema-4 backup | Restore into a new private directory; feed, identities, tombstones, signatures and cursor resume unchanged |
| Undoing G source | Reverse/revert G; no schema/data restore is needed |
| Returning to M2-era application code | It cannot open schema 4; preserve the current history and use a separately restored compatible backup for any deliberate older-code experiment |

Never copy just an active SQLite file or overwrite an existing store with restore.
Never restore an older backup merely to undo source: it discards later evidence
and history. Retain tombstones and original UIDs indefinitely. Backups contain
private timetable data even though unrelated personal API metadata is omitted.
Quarantine expiry remains explicit M2 maintenance; no history cutoff, automatic
rotation, secure-erasure claim or schema downgrade is added by M3.

## Evidence and closure decision

| Gate | Preparation here | Owner macOS | Owner Ubuntu 22.04.5 |
| --- | --- | --- | --- |
| A–F increments | Exact committed source inspected | Reported passing | Reported passing |
| G offline | 669 discovered, 661 passed, 8 intentional browser skips | Pending G result | Pending G result |
| G Chromium | 8 startup errors, 0 fixture assertions passed | Pending explicit gate | Pending explicit gate |
| G live fresh/wet->sync->read->restore | Not run | Pending redacted probe result | Pending redacted probe result |
| CI at final branch revision | Workflow reviewed locally; not run remotely | Review after owner-authorized push | Ubuntu runner result pending |

Preparation runtime: macOS arm64, Python 3.12.14, SQLite 3.53.1, Playwright 1.62.0.
The opted-in Chromium suite fails here at startup with TargetClosedError/SIGABRT
and EPERM diagnostics; these are **errors, not skips or passing assertions**.
No live login/API call was attempted after the browser startup failure. No
credential file, owner runtime store, production service or remote CI was used.
This limits preparation evidence; it does not erase the owner's earlier accepted
M1/M2 evidence. The owner must supply the current G gates before final acceptance.

Compilation, shell syntax, indexed publication guard, diff checks, forward/reverse
patch application and full offline tests in an independently patched checkout
pass. CI retains pinned actions/dependencies, Ubuntu 22.04, read-only repository
permissions and synthetic full discovery (now including all M3 tests), plus the
separate Chromium gate. It never invokes the live probe, injects credentials or
uploads private artifacts. No push was performed to obtain remote CI evidence.

Record per host: base+patch or G commit SHA, OS/architecture, Python/SQLite/
Playwright versions, offline passed/skipped counts, explicit smoke/fixture result
and redacted live probe JSON. Do not send event exports, raw browser logs,
credential files, profiles, databases or backup files. After an explicitly
authorized push, review the workflow result at the actual final revision.

M3 can be accepted when both hosts' required gates pass, final CI evidence is
reviewed after an authorized push, any failures are resolved and the owner
approves the result. Issue closure, PR creation, merge and deployment remain
separate owner actions. This patch does not close #19, merge into main, implement
ICS, publish a feed, add scheduling or change systemd/Nginx.

## Commit and reverse

After the applicable local checks pass, stage exactly these six paths:

```sh
git add -- .github/workflows/tests.yml README.md docs/m3-acceptance.md \
  scripts/check_m3_live.py tests/test_m3_acceptance.py tests/test_m3_live_probe.py
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "test(sync): verify M3 acceptance and document recovery" -m "Refs #19"
```

Before committing, if staged, unstage only those paths. With no overlapping edits:

```sh
git restore --staged -- .github/workflows/tests.yml README.md docs/m3-acceptance.md \
  scripts/check_m3_live.py tests/test_m3_acceptance.py tests/test_m3_live_probe.py
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
```

After committing, use a reviewed `git revert <G-commit-sha>`. Application schema-4
data and A–F behavior remain intact. A deliberately invoked live probe's private
test directories remain intact too; source reversal does not delete them.
No commit, push, Issue mutation, merge, production change or deployment is
performed by preparation. Wait for the owner's actual G results and approval.
