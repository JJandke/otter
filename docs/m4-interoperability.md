# M4 increment E — independent validation and interoperability (#25)

Exact base: **4226211b32635120b5136c1658b397ae98844bd3**, accepted D (#24).
Equivalent base tree: **33e4afb6f424a7a602709f5333184ee66a1f3a8b**.
Prerequisites: accepted B (#22), A (#21), C (#23), D (#24), already included.
GitHub Issue: <https://github.com/JJandke/otter/issues/25>.

## Scope and dependencies

E adds mandatory independent parsing with **vobject 0.9.9** in the opt-in `test`
dependency group. Production still uses only the existing icalendar 7.3.2 and
Playwright dependencies. The lock adds vobject plus its test-only six/pytz
dependencies, reusing python-dateutil; no existing dependency record is upgraded.
The upstream wheel is platform-independent; actual supported-host results still
need recording rather than being inferred from wheel availability.

Production `src/`, schema/migrations, identities/revisions, synchronization,
serializer, exporter and CLI behavior remain unchanged. CI now requests
`--group test` so independent tests cannot silently disappear. Missing vobject
causes a clear import failure, not a skipped test. `scripts/setup` remains the
normal application/browser setup; run the explicit test sync below afterwards.

References: [vobject 0.9.9](https://pypi.org/project/vobject/0.9.9/),
[upstream documentation](https://py-vobject.github.io/),
[RFC 5545](https://www.rfc-editor.org/rfc/rfc5545).

## Automated evidence and limits

The **21 new tests** use synthetic events and disposable stores. Independent
vobject decoding compares every UID, summary, start/end UTC instant, location,
sequence, DTSTAMP and LAST-MODIFIED to the projection; icalendar must recover the
same values. vobject serialization is parsed again by both libraries and compared
semantically. Different property order/folding is permitted in those independent
round-trips; production determinism is checked separately.

Coverage includes one/zero/10,000 events, Unicode/emoji, escaping and source
linebreak variants, optional locations and existing room labels, metadata,
equal-time ordering, stable bytes, visible cancellation warnings, omission and
reappearance with the same UID, natural historical retention, CET/CEST transitions
and both explicit offsets of the ambiguous autumn hour. Physical bytes are checked
separately for UTF-8 boundaries, CRLF, 75-octet folding and escaped text.

Negative fixtures reject malformed components, duplicate/missing required
properties, duplicate UIDs, wrong order, private fields, unsupported cancellation/
recurrence properties, malformed escapes, non-UTC/fractional wire forms and invalid
time order. General-purpose parsers can accept material outside OTTER's allowlist;
parser acceptance alone is not RFC validation or a privacy check. OTTER validation
enforces its own restricted profile. The approved empty envelope remains explicitly
`strict_rfc5545:false`; a parser accepting it does not remove that exception.

The 10,000-event test compares every decoded row and deterministic bytes, records
byte count/hash and elapsed time, and has no fragile universal timing threshold.
A subprocess blocks all vobject imports and still completes production export,
demonstrating that the independent parser is not a production requirement.

## Store location, upgrades and initialization

`store_dir` means **the existing directory containing `otter.sqlite3`**. It is not
the checkout directory and not the SQLite filename. Current M4 code can use an
owned store under another checkout, for example
`$HOME/Downloads/otter-m2/otter/.otter-data`. Use your actual path; nested checkout
layouts differ. Passing M3 tests does not leave an initialized persistent store:
their temporary SQLite directories are removed by cleanup.

The owner's manual D test reported schema migration required, then an uninitialized
calendar after migration, then successful export after fresh fetch and sync.
That sequence matches the existing guards; it does not establish why that store's
old observations were insufficient. The previous failure JSON established no
reported publication, but did not independently verify preservation of an existing
file. No new diagnosis of the owner's private database is claimed here.

The new upgrade journey builds controlled schema-1 receipt-less and schema-3
import-only/empty stores. With a real valid ICS already present, it checks:

1. Old schema export fails with storage/schema_migration_required (exit 9).
2. Explicit real migration succeeds; export then fails with
   calendar_projection/calendar_not_initialized (exit 12).
3. Sync with no eligible evidence leaves generation zero; export still fails.
4. An accepted new live-origin fetch through the real M1 adapter, validation and
   M2 ingestion supplies a receipt. Export still fails before first sync.
5. Real sync initializes generation 1; pinned export succeeds and both parsers
   recover the expected event. Private source canaries do not reach the calendar.

At **each rejected export**, the test compares actual existing ICS bytes, inode,
nanosecond modification time and permissions, plus unchanged database bytes. It
does not merely assert `published:false`/`changed:false`. M1 transport and clocks
are controlled: this is offline acceptance evidence, not a genuine university
fetch. The owner's reported genuine manual success is separate evidence.

A second test migrates retained eligible schema-3 live receipts and initializes by
sync **without another fetch**. Migration preserves evidence and upgrades schema;
it never invents a feed. `caught_up:true` at generation zero is not initialization.
Imports, failed/held evidence and receipt-less legacy observations are not eligible
live receipts. Do not repair provenance with SQL or bypass review safeguards.

Use this setup sequence on a store you intend to upgrade:
**migrate if required → check sync status → fetch if needed → sync → export**.
Keep the existing M2 backup/recovery procedure available; run current M4 commands
from its checkout, stop on any error, and do not run an older M2 binary on the
upgraded store. No upgrade or live fetch is performed automatically by E.

```sh
store_dir="$HOME/Downloads/otter-m2/otter/.otter-data"
test -f "$store_dir/otter.sqlite3"
scripts/otter status --directory "$store_dir"
# Only if schema_migration_required was reported:
scripts/otter migrate --directory "$store_dir"
scripts/otter sync-status --directory "$store_dir"
```

Inspect generation, initialization, pending eligible observations and source
diagnostics. Retained eligible observations can be processed by `sync` directly.
If suitable source evidence is missing, use the existing approved fetch options
with an explicit separate profile/credentials file; for example, after replacing
the profile path with the intended existing dedicated profile:

```sh
profile_dir="/absolute/physical/path/to/intended/.m1-state"
scripts/otter fetch --directory "$store_dir" --state-dir "$profile_dir" --credentials-file "$HOME/.config/otter/credentials.env" --decline-passkey
scripts/otter sync --directory "$store_dir"
scripts/otter sync-status --directory "$store_dir"
```

Do not continue from a failed, held or unaccepted fetch. Review suspicious evidence
only under the existing M2 policy; do not approve it just to make export work.
Require initialized generation >0 and no eligible backlog. With the existing
private output directory and positive generation returned by sync:

```sh
output_file="$HOME/otter-calendar-export/calendar.ics"
generation=1  # Replace with the actual current M3 generation.
scripts/otter ics-export --directory "$store_dir" --output "$output_file" --expected-generation "$generation"
scripts/otter ics-validate "$output_file" --allow-empty
scripts/otter ics-inspect "$output_file"
```

The output directory must already satisfy D's separate owner-owned 0700 physical
path rules. Migration/fetch/sync may write only when deliberately invoked by the
owner. Offline export does not run them. In M5, an upstream pipeline failure must
skip export; a ready old snapshot is not a claim that the latest fetch succeeded.
F will retain these upgrade/preservation checks in its acceptance matrix. Any
genuine live acceptance run must record accepted receipt, sync generation and
export result separately; these offline tests cannot substitute for that evidence.

## Apply and install the test environment

The inspected macOS checkout is clean on local main at the exact D base, four
accepted M4 commits ahead of remote main. Remote main was rechecked at M3 merge
`935ed6ead23883bb42774449ca3598fb7ed60f88`. No owner checkout/profile/store or
GitHub state is changed by preparation; separate disposable clones are used.

Download `OTTER_M4_Issue_25_Interoperability.patch` to Downloads. Run individually,
stop on failure, and exit `less` with `q`:

```sh
cd "$HOME/Downloads/otter-m4/otter"
git status --short --branch
git rev-parse HEAD
git rev-parse 'HEAD^{tree}'
patch_file="$HOME/Downloads/OTTER_M4_Issue_25_Interoperability.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check --whitespace=error "$patch_file"
git apply --whitespace=error "$patch_file"
uv sync --locked --no-build --group test --python .venv/bin/python
uv pip check --python .venv/bin/python
```

Use the accepted D Python 3.12 environment. The sync installs only locked packages;
do not use `uv lock --upgrade` or manually upgrade dependencies. If Ubuntu committed
D independently, compare the equivalent tree instead of resetting its history.
Do not force a patch over existing changes or overwrite an existing branch.

## Tests on macOS, PyCharm and Ubuntu

The same commands work on both systems; adjust only checkout/download paths:

```sh
.venv/bin/python -c 'import sys,sqlite3,importlib.metadata as m; print(sys.version); print(sqlite3.sqlite_version); print(m.version("icalendar")); print(m.version("vobject"))'
OTTER_BROWSER_TESTS=0 PYTHONPATH=src:tests .venv/bin/python -m unittest test_m4_interoperability test_m4_upgrade_export -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Expected focused result: **21 tests, OK**. Expected complete discovery: **852 tests,
844 passes and eight intentional browser skips**, no failures. The accompanying
delivery guide records actual preparation results, including the large-calendar
measurement. Ubuntu, CI execution and real calendar-client tests are not claimed
unless their results are explicitly recorded. No long authentication test is run.

PyCharm: select the checkout's `.venv/bin/python`, project-root working directory,
`PYTHONPATH=src:tests`, `OTTER_BROWSER_TESTS=0`; run the two named unittest modules
or discovery in `tests`. Its Terminal can run the exact commands above. If vobject
is missing, run the locked test-group sync; do not skip its tests. A later plain
`uv sync`/`scripts/setup` can remove the opt-in test packages; reinstall the group
before complete discovery. Product export remains independent of vobject.

## Optional real client imports: synthetic fixtures only

Create a new private fixture directory and generate six synthetic calendars:

```sh
umask 077
fixture_dir=$(mktemp -d "$HOME/otter-m4-client-XXXXXX")
PYTHONPATH=src:tests .venv/bin/python -m m4_interop_fixtures --directory "$fixture_dir"
printf '%s\n' "$fixture_dir"
```

The test utility requires an existing empty physical 0700 directory, creates 0600
files exclusively and refuses overwrites. It does not read a database or fetch
university data. It is a fixture writer, not D's durable publication API; if writing
fails, use a fresh directory, not automatic cleanup of unknown files. Keep generated
ICS files out of Git. The six files represent baseline (9 events), first/second
warning (9 events, identical bytes), removal (8), restoration (9) and the empty
exception (0). UIDs end in `@otter.invalid`; all titles are synthetic.

Use a new disposable calendar for each snapshot import so re-import behavior does
not obscure basic field checks. Do not import into an existing personal calendar.
Useful official instructions:

- [Apple Calendar import](https://support.apple.com/en-ie/guide/calendar/-icl1023/mac)
- [Google Calendar import](https://support.google.com/calendar/answer/37118?hl=en)
- [Outlook import/subscription](https://support.microsoft.com/en-us/outlook/import-or-subscribe-to-a-calendar-in-outlook-com-or-outlook-on-the-web)

For each client record product/version (or web product and test date), OS/browser,
account type, filename/hash, imported count, warnings and observed values. Inspect
Unicode, multiline title, punctuation/backslash and long title; three location
shapes and omitted location; retained 2023 history; visible `Abgesagt:` title with
no STATUS:CANCELLED. For Europe/Berlin display, spring begins at 01:30 and ends at
03:30 on 28 March 2027, spanning one actual hour; the autumn fixtures begin at the
two distinct instants of 02:30 on 31 October 2027. Inspect native UID/update metadata
by exporting the disposable client calendar if practical; UI titles alone cannot
establish identity preservation. Record empty-import rejection as an interoperability
limitation, not a reason to generate dummy events.

| Product | Version/date | Import result/count | Text/location/time | UID/metadata | Subscription update/removal |
| --- | --- | --- | --- | --- | --- |
| Apple Calendar | Not tested | Not tested | Not tested | Not tested | Deferred to M5 |
| Google Calendar | Not tested | Not tested | Not tested | Not tested | Deferred to M5 |
| Outlook | Not tested | Not tested | Not tested | Not tested | Deferred to M5 |

No live client import is claimed by this delivery. Parser tests do not prove client
compatibility. Snapshot imports do not prove subscribed update/removal behavior;
ordinary full-feed omission must be checked later with an actual refreshed
subscription. Do not add cancellation semantics to compensate without approval.
M4 needs no hosted URL. M5 will test subscriptions and client-controlled refresh;
the hourly requirement concerns source synchronization only.

## Review, commit and reverse

After both-system tests, stage only these eight paths and review the dependency
diff, source-free change and test evidence:

```sh
git add -- pyproject.toml uv.lock .github/workflows/tests.yml tests/m4_interop_fixtures.py tests/test_m4_interoperability.py tests/test_m4_upgrade_export.py docs/m4-atomic-export.md docs/m4-interoperability.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "test(calendar): verify independent ICS interoperability" -m "Refs #25"
```

These commands are for the owner. Preparation never commits, pushes, merges,
closes Issues or deploys. `Refs #25` links the Issue without automatic closure.

To reverse an uncommitted patch without overlapping edits, unstage only its paths
if necessary, then check/reverse and restore the old locked environment:

```sh
git restore --staged -- pyproject.toml uv.lock .github/workflows/tests.yml tests/m4_interop_fixtures.py tests/test_m4_interoperability.py tests/test_m4_upgrade_export.py docs/m4-atomic-export.md docs/m4-interoperability.md
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
uv sync --locked --no-build --python .venv/bin/python
git status --short
```

Skip `git restore --staged` when nothing is staged. After committing, use a reviewed
`git revert <E-commit-sha>`, then sync the reverted lock. No database or ICS restore
is needed for E. Report Mac/Ubuntu results and the accepted commit before F; final
M4 acceptance and M5 hosting/scheduling remain separate work.
