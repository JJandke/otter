# M3 increment C — source modifications (Issue #14)

Exact patch base: **151ce29c1ba1f0ad5c0f0b83abb8be32d2a77779**.
Prerequisites: committed foundation `bb3e6f31e511d7cc6d4a107844f5633a2440d218`
and accepted matching increment B (**#13**), both already included in this base.
The owner reports B's tests passed on macOS and Ubuntu. C is **#14**.

This increment adds a pure source-modification planner, publication revision
helper, allowlisted history projections and tests. It also updates the B guide
with the confirmed Issue mapping, checkout path and acceptance evidence.
Schema stays **4**; no migration, runtime write, authentication/CLI change, new
dependency, ICS or deployment is introduced. Source replacement proposals become
database updates when transactional synchronization is implemented in E.

## Contracts and behavior

`plan_event_modifications(candidate, current, received_at_utc_us=...)` accepts
a normalized M2 candidate and a tuple of `EventSourceState` values. Each state
contains the full `RetainedOccurrence` from B, its stored UID,
`PublicationRevision`, last-seen receipt time and existing absence count. Use
every retained identity/signature, including removed/completed ones. Do not
infer a cancelled count from status alone: it can be either 1 or 2.

The planner calls B's observation-wide matching rules itself. Only uniquely
matched rows produce `EventSourceUpdate` values. New, absent and ambiguous rows
retain B's decisions and receive no source update. Source ordinals remain M2's
canonical persisted ordinals, independent of input iteration order.

| Source evidence | Proposed result |
| --- | --- |
| Room/building changes | Replace the exact normalized fields; preserve ID and UID |
| Missing/blank normalized location | Replace with `None`; infer no online/physical location |
| Unique end change | Replace end and preserve identity; flag a new signature end only if not previously observed |
| Return to a known former end | Use B's exact historical signature; preserve UID; do not insert the signature twice |
| Numeric offset change with equal UTC instants | Preserve identity; update offsets and publication revision |
| Changed title/start | B reports new plus possible old-event absence; no update to the old identity keys |
| Ambiguous group | No update/history/revision proposal for any affected event, including tentative exact matches |
| Unchanged matched row | Propose last-seen receipt only; no modification history, signature insertion or revision change |

`changed_fields` uses a stable allowlist: `end_utc_us`,
`start_offset_seconds`, `end_offset_seconds`, `building`, `room`.
Title/start cannot change under the same identity. Old duration signatures are
never discarded, including across repeated changes and reversions. The original
input state is frozen and remains unchanged.

Each update has `before`, `after`, canonical `ordinal`, copied ID/UID,
`changed_fields` and `signature_end_to_add`. The last field tells E to insert a
retained signature using this observation/ordinal; it is not a timestamp guess
or a new event ID. `after.occurrence` can be supplied to B for later matching.

### Publication revision and lifecycle composition

`revise_publication(current, received_at_utc_us=..., changed=...)` increments
the existing revision once when the effective projection changes. It uses the
original M2 receipt time, never the processing/review clock. Equal receipt
instants are allowed for distinct observations; the revision still increases.
An unchanged projection retains its revision and last-modified instant.

Multiple source-field changes in one observation increment once. D/E must
combine source and lifecycle changes against the **original** publication:

```python
final_publication = revise_publication(
    update.before.publication,
    received_at_utc_us=observation.received_at_utc_us,
    changed=update.changed or lifecycle_projection_changed,
)
```

Do not increment from `update.after.publication` a second time for the same
observation. Counter-only changes with identical visible status/title/membership
pass `changed=False`. Lifecycle decisions themselves are not implemented in C.
Source updates carry the prior status/count unchanged; only D will restore a
cancelled/removed event or classify completion. A source proposal is not a
complete ready-to-commit lifecycle state.

The planner rejects malformed states/UIDs, invalid revisions/counts, unsupported
matching input and receipt regression before returning a partial plan. Its
time checks do not replace E's observation-order/cursor validation.

### Change history and privacy

For a changed row, `update.history_change` provides a `modified` record with
canonical `before_json`/`after_json`. Unchanged rows return `None`.
`event_history_json(state)` validates and renders precisely the schema-4
allowlist: normalized title/start/end/offsets/building/room, status, absence count
and revision. It contains no raw envelope, account/instructor/group metadata,
capture digest, UID, authentication fields or computed cancellation prefix.

When lifecycle also changes, D/E must first combine the final source/state/
revision and render that final projection; do not persist C's provisional
status/count directly. Existing full integrity checks remain authoritative.
`safe_summary()` returns only counts and fixed field names/reasons. Repr omits
source/history payloads; do not serialize full dataclasses into routine logs.

## Apply in the actual checkout

The current macOS checkout is **`~/Downloads/otter-m3/otter`**. Its parent is
not a Git checkout. Use this project and its `.venv` in PyCharm. Ubuntu should
use the existing tested M3 checkout at the same exact base; do not clone or
copy profiles/data just for this increment.

```sh
cd "$HOME/Downloads/otter-m3/otter"
git status --short --branch
git rev-parse HEAD
```

Require the M3 branch, a clean tree, and the exact base SHA above. Stop if
anything differs; do not reset, switch over edits, or reapply A/B.
Save the download as `~/Downloads/OTTER_M3_Issue_14_Modifications.patch`:

```sh
patch_file="$HOME/Downloads/OTTER_M3_Issue_14_Modifications.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git status --short
git diff --check
```

Exit `less` with `q`; stop on any failed command. Applying the patch changes
source/tests/docs only and never opens or upgrades a timetable database.

## Tests on macOS/PyCharm and Ubuntu

From each tested M3 checkout:

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_m3_modifications.py -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

Preparation macOS results: **41 new tests passed; full discovery 490 tests,
482 passed and eight intentional Chromium skips**. Python 3.12.14,
Python-linked SQLite 3.53.1, installed Playwright package 1.62.0. No browser or
university credentials are needed. Compilation, shell syntax, indexed-file
privacy and diff checks pass. Forward/reverse application is verified against
the exact base and full tests also pass in a separately patched checkout.

Tests cover single/combined/cleared locations, end changes/reversions and full
signature retention, microsecond precision, numeric offsets/DST representations,
unchanged appearances, original receipt timestamps, combined revision accounting,
all prior lifecycle states/counts, ambiguity freezes, repeated titles, canonical
order, schema-valid history, privacy, malformed inputs and no I/O/clock/allocation
side effects. Existing M1/M2/A/B tests are unchanged and remain included.

No preparation Ubuntu, Chromium fixture or live portal run is claimed. Run the
commands on both hosts and report results before D. In PyCharm choose this
checkout's `.venv/bin/python`, project-root working directory, `PYTHONPATH=src`
and `OTTER_BROWSER_TESTS=0`; use unittest discovery in `tests` or its terminal.

## Inspect, commit and reverse

After your checks pass, stage only these four paths:

```sh
git add -- src/otter/event_modifications.py tests/test_m3_modifications.py \
  docs/m3-modifications.md docs/m3-matching.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(sync): retain event identity across safe modifications" -m "Refs #14"
```

This links #14 without closing it automatically. Preparation makes no commit,
push, merge, Issue mutation or deployment. Share your committed SHA and both-host
results; D waits for that result/approval.

Before committing, if already staged, first unstage just these four paths:

```sh
git restore --staged -- src/otter/event_modifications.py tests/test_m3_modifications.py \
  docs/m3-modifications.md docs/m3-matching.md
```

With no overlapping edits, reverse C:

```sh
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
```

After committing use a reviewed `git revert <C-commit-sha>`. No database restore
or migration is needed for C: source reversal preserves all A/B source and
existing schema-4 data. No hard reset, Git cleanup or service change is needed.
