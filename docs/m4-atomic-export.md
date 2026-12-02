# M4 increment D — atomic export and offline CLI (Issue #24)

Exact base: **a9a3c33cb9c56e98e14e089beaab8e9497f19b37**, accepted C (#23).
Equivalent base tree: **65a1375a836d3ac314ca3bbdddf918c3fff77c40**.
Prerequisites: accepted B (#22), A (#21) and C (#23), included in this revision.
Do not reapply their patches. No dependency, lockfile, schema or migration change.

## Publication contract

`otter.calendar_export.export_calendar(directory, output, expected_generation=None)`
locks the destination before reading B's consistent, read-only M3 snapshot. It
requires an initialized, fully processed generation, and optionally the exact
generation supplied by the caller. It never fetches, ingests or synchronizes.
The source store is not opened for writing or migrated.

The exporter serializes and validates the complete calendar in memory, compares
existing bytes, and returns without replacing identical content. Generation may
advance while identical content retains its inode and modification time.
Otherwise it creates a private staging directory beside the destination, writes
the complete file with short-write handling, fsyncs it, reads it back and validates
both bytes and event values again. It fsyncs the staging directory, checks that
the old destination did not change, atomically replaces it, then fsyncs its parent.
The directory descriptors and same-filesystem staging avoid path-following writes.

The atomic replacement is the publication commit point:

| Outcome | Report | Meaning |
| --- | --- | --- |
| Identical bytes | `changed:false`, `published:false`, `durability:"unchanged"` | Existing file retained |
| Replacement and parent fsync succeeded | `changed:true`, `published:true`, `durability:"synced"` | Complete new file published |
| Failure before replacement | `published:false` | Previous file retained; no partial calendar published |
| Failure after replacement | `published:true`, `durability:"uncertain"`, exit 12 | New file published; durability/finalization not fully confirmed |
| Replacement result cannot be established | `published:null`, `changed:null`, `durability:"unknown"`, exit 12 | Do not assume the previous file remains |

`synced` means the operating system accepted fsync, not a guarantee about physical
hardware power loss. An asynchronous interruption after replacement is reported
truthfully when the process can handle it. SIGKILL cannot produce a JSON report.
After any uncertain result, inspect/validate the destination and retry the export;
do not blindly restore an older file over a successfully published new calendar.

Readers opening the pathname see complete old or new files. An already open old
inode remains readable after replacement; inspection permits that consistent old
snapshot. A file changing in place during inspection is rejected.

## Paths, permissions and locking

Create an existing, separate, owner-owned **0700** output directory. The exporter
does not create parent directories or repair their permissions. The output must
have a non-hidden `.ics` basename. Existing targets must be owned regular files,
have one link, and mode 0400 or 0600; generated files are **0600**. Staging
directories are **0700**, their files **0600**, independently of caller umask.

All path components are opened without following symlinks. Ancestors must belong
to root/current user and must not be group/world writable, with an exception for
root-owned sticky temporary ancestors. Use physical paths: on macOS, `/tmp` and
`/var` aliases may be symlinks; use the resolved `/private/...` path or a directory
under your home. Parent traversal (`..`) is rejected.

Output must be outside the source store and its ancestors, and outside marked
store trees, protected profiles, backup/runtime directories and the legacy
production application tree. A store marker encountered in an output ancestor
is rejected. Symlinks, hardlinked targets, FIFOs and permissive existing files
are rejected rather than overwritten or chmodded. M5 will configure web-server
access; do not broaden these permissions for M4 tests.

A persistent 0600 lock file has the name `.otter-ics-<sha256-of-basename>.lock`.
Nonblocking flock is taken before the database snapshot. A competing export to
the same destination fails with `calendar_export_busy`, exit 12, before reading
the database. Different destinations can proceed independently. **Never unlink
the lock file to bypass contention**: the stable inode prevents split locks.
Process exit, including SIGKILL, releases the lock automatically.

Only identified staging entries belonging to the current invocation are cleaned.
`cleanup_pending:true` reports a known cleanup failure; a successful publication
may still return exit 0 with this flag. SIGKILL can leave a private staging
directory. Retries never adopt, publish or automatically delete such remnants.
If needed, review them manually with all exporters stopped; do not use broad
cleanup globs or delete a persistent lock file. Output permissions prevent
accidental exposure of partial staging files.

## Readiness, empty calendars and M5 integration

No synchronization, generation zero, pending eligible observations, mismatched
expected generation, invalid history/timestamps, database errors and serializer
failures are errors, never empty calendars. A successfully synchronized zero-event
feed is the approved parseable empty VCALENDAR exception: `empty:true`,
`strict_rfc5545:false`, `warning:"empty_calendar_exception"`. No dummy event is
generated. Explicit `--allow-empty` is required for standalone validation.

An offline exporter can only establish readiness of committed M3 state. A failed
fetch, held observation or rejected source response may leave an older ready
generation intact; it cannot tell the exporter that the latest pipeline failed.
M5 must gate export on successful source acquisition/acceptance and complete M3
synchronization, then pass the generation returned by synchronization. A concurrent
later generation causes the expected-generation check to fail safely. If upstream
fails, M5 must skip export and retain the prior output.

The safe export result records generation, contract/projection/profile versions,
event/byte counts, SHA-256, publication/durability state and empty-profile warning.
It omits event titles, locations, UIDs, private source metadata and filesystem
paths. A generation is not embedded in ICS: several generations may produce the
same bytes, so validate/inspect cannot recover it. M5 can retain the export JSON.
The diagnostic `finished_at` changes per invocation; it is not calendar content.
Hourly source orchestration, HTTP/HTTPS, scheduling and client refresh remain M5.

## Applying the patch

The inspected macOS Git root is **`~/Downloads/otter-m4/otter`**, at the accepted
C commit above. Its local main contains the three accepted M4 increments; remote
main was last verified at M3 merge `935ed6ead23883bb42774449ca3598fb7ed60f88`.
No owner checkout, branch, Issue, service or production database is changed during
preparation. Development and verification use separate disposable clones.

Download `OTTER_M4_Issue_24_Atomic_Export.patch` to Downloads. Require a clean
accepted C checkout; inspect each command's result and stop on failure:

```sh
cd "$HOME/Downloads/otter-m4/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
patch_file="$HOME/Downloads/OTTER_M4_Issue_24_Atomic_Export.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check --whitespace=error "$patch_file"
git apply --whitespace=error "$patch_file"
git diff --check
git status --short
```

Exit `less` with `q`. If Ubuntu committed accepted C independently, compare the
equivalent tree above; do not reset its history. Do not force patch application
over edits. A feature branch may be created from the accepted current revision
if desired and absent; do not overwrite an existing branch or pull older remote
main over the locally accepted increments.

## Tests: macOS, PyCharm and Ubuntu

Use the already working Python 3.12 environment from A/C. No package sync or
upgrade is needed for D. Run from the repository root; the same commands work
on Ubuntu after adjusting only checkout/download paths:

```sh
.venv/bin/python --version
.venv/bin/python -c 'import sqlite3,importlib.metadata as m; print(sqlite3.sqlite_version); print(m.version("icalendar"))'
OTTER_BROWSER_TESTS=0 PYTHONPATH=src:tests .venv/bin/python -m unittest test_m4_export test_m4_export_cli test_m4_export_concurrency -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Expected focused result: **48 tests, OK**. The delivery summary records actual
full-suite results. Browser fixture checks are intentionally skipped by the flag;
no long-duration authentication run is needed for this isolated change.

The new tests cover ready/empty/uninitialized/pending/generation states, unchanged
files, read-only source access, short writes/ENOSPC, serialization/validation/readback,
file/stage/parent fsync, rename, interruption, unsafe paths/permissions, safe CLI
errors and Playwright/network-free subprocess operation. Real subprocess tests
verify competing locks before the snapshot, concurrent readers, independent
destinations, and SIGKILL before/after replacement and while holding the lock.
All event data and SQLite stores are synthetic and disposable.

PyCharm: open the nested Git root, select `.venv/bin/python`, set project-root
working directory and `PYTHONPATH=src:tests`, `OTTER_BROWSER_TESTS=0`; run the three
named unittest modules or full discovery in `tests`. Its Terminal can run the exact
commands above. Keep private runtime paths and credentials out of shared configs.

If imports fail, check interpreter/root/PYTHONPATH and A's locked environment;
do not upgrade unrelated packages. A failed patch check needs base/tree/diff
review. A failed concurrency checkpoint is a test failure: inspect its traceback,
not production services. Restrictive path errors should be solved using an owned
physical directory, not by weakening the checks.

## Offline CLI examples

`store_dir` is the **existing data directory containing `otter.sqlite3`**, not a
code checkout or the database filename. It can belong to another checkout: run
the current M4 `scripts/otter` and pass, for example, the physical path to the
M2 checkout's `.otter-data`. The M3 checkout need not contain a persistent store.
Automated M3 tests use disposable stores and remove them when tests finish; a
passing test suite does not initialize `.otter-data` in any checkout.

For an older store the setup order is **migrate if required → check synchronization
status → fetch if needed → sync → export**. Migration upgrades schema and preserves
observations; it does not initialize M3's feed. Retained eligible accepted-live
receipts may initialize it on `sync` without another fetch. Imports, receipt-less
legacy observations and missing/held/failed evidence are not interchangeable with
eligible receipts. Use `sync-status` to inspect initialization, generation, backlog
and source diagnostics rather than guessing why a particular store has no feed.

The owner's manual test reported `schema_migration_required`, then after migration
`calendar_not_initialized`, then success after fresh fetch and sync. Both failures
reported no publication. The cause of insufficient old observations was not
established. Issue #25 adds a disposable upgrade journey that also checks actual
last-good bytes, inode, modification time and permissions at each rejected export;
this is stronger evidence than the JSON flags alone.

Use an existing ready synchronized store; replace the example source path.
Create the output directory only if absent, separately from any store:

```sh
umask 077
mkdir -m 700 "$HOME/otter-calendar-export"
store_dir="/absolute/physical/path/to/ready-store"
output_file="$HOME/otter-calendar-export/calendar.ics"
scripts/otter ics-export --directory "$store_dir" --output "$output_file"
scripts/otter ics-validate "$output_file" --allow-empty
scripts/otter ics-inspect "$output_file"
```

Do not recreate an existing output directory or automatically chmod someone
else's directory. To pin a generation, append `--expected-generation N` to export,
where N is the positive generation returned by M3 (not a literal `N`). Validation
checks OTTER's approved ICS profile, not every possible RFC 5545 feature. Inspect
recognizes the empty exception and reports counts/digest and UTC time extent;
it does not print private event text or invent a source generation.

Exit codes: **0** success/no-op, **6** invalid CLI/configuration, **9** store error,
**12** calendar/readiness/validation/publication error or contention, **130** handled
interruption before publication. Read JSON publication fields even on nonzero
exit. Post-replacement interruption is exit 12 with truthful publication status.
A busy export can be retried after the current process finishes.

## Review, commit and reverse

After local Mac/Ubuntu tests and review, stage these six paths explicitly:

```sh
git add -- src/otter/calendar_export.py src/otter/__main__.py tests/test_m4_export.py tests/test_m4_export_cli.py tests/test_m4_export_concurrency.py docs/m4-atomic-export.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(cli): export calendars atomically with safe diagnostics" -m "Refs #24"
```

This commit command is for the owner. `Refs #24` links the Issue without automatic
closure. No automatic commit, push, merge, Issue mutation or deployment occurs.

To reverse the uncommitted patch without overlapping edits, unstage its six paths
if necessary, then check and reverse. Skip the first command if nothing is staged:

```sh
git restore --staged -- src/otter/calendar_export.py src/otter/__main__.py tests/test_m4_export.py tests/test_m4_export_cli.py tests/test_m4_export_concurrency.py docs/m4-atomic-export.md
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
git status --short
```

After committing, use a reviewed `git revert <D-commit-sha>`. D requires no database
restore or environment rollback. Keep the last valid ICS and private runtime data
outside Git. Independent parser checks (E), final cross-platform M4 acceptance (F),
real client checks and hosted refresh behavior are not claimed by these tests.
Process crash tests and fsync fault injection do not constitute physical power-loss
testing. Report both-host results and the accepted commit before authorizing E.
