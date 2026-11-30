# M3 increment B — conservative event matching (Issue #13)

Prerequisite: the exact delivered foundation increment must already
be applied and tested. This increment adds only `src/otter/event_matching.py`,
`tests/test_m3_matching.py` and this guide. Schema remains **4**. No existing
application source, authentication, database, cursor or migration is changed.

## Verified base and acceptance

Foundation commit: `bb3e6f31e511d7cc6d4a107844f5633a2440d218`.
Accepted B commit: `151ce29c1ba1f0ad5c0f0b83abb8be32d2a77779`.
The owner confirmed **B is Issue #13**, **C is Issue #14**, and B's tests passed
on macOS and Ubuntu. Ubuntu results are owner-reported, not a preparation run.

The originally delivered foundation artifact is still named
`OTTER_M3_Issue_13_Foundation.patch`; its historical filename does not redefine
the confirmed Issue mapping. Its SHA-256 is
`838b23c8ddcd1e25f3c29f36a78f903807f0ed7a70b33db0ff74d3818f07975c`.
The complete prerequisite Git tree is
`1f3e847010c68ac70d055f1521ad0715a19eba61`.

For an unpatched foundation checkout, that tree and the base above identify
B's exact prerequisites. If B is already committed, do not reapply it or reset
a working checkout to the foundation revision.

## Matching contract

`plan_event_matches(candidate, retained)` is a pure planner. `candidate` is a
verified M2 `SnapshotCandidate`. `retained` is an immutable tuple containing one
`RetainedOccurrence` per permanent event, including completed and removed ones.
Each retained occurrence has its persisted event ID, current normalized event,
lifecycle status and a tuple of former end instants (`known_ends`). Its current
end is included automatically. M3 never automatically changes title/start, so
all signatures for one event share its current title/start. A future repository
adapter must retain all signature ends and collapse them into one target per ID;
it must not filter out historical or removed identities.

The result is a frozen `MatchPlan`:

| Field | Meaning |
| --- | --- |
| `candidate` | Source rows in exactly M2's canonical persisted order, retaining duplicate multiplicity |
| `rows` | One `RowMatch` per canonical ordinal: `new`, `matched`, or `ambiguous` |
| `rows[].event_id` | Existing permanent ID for a safe match; `None` for new/ambiguous rows |
| `rows[].match_rule` | `exact` or `duration` for matched rows |
| `rows[].reason_code` | Fixed ambiguity code, compatible with schema 4 |
| `absent_event_ids` | IDs unambiguously absent; no cancellation/completion decision yet |
| `deferred_event_ids` | Entire retained groups frozen by ambiguity; never also absent/matched |
| `policy_version` | Matching policy 1 |

`safe_summary()` returns only counts and fixed reason codes. Ordinary repr
excludes timetable fields. The full `candidate` is private calendar data; do not
dump it with `asdict` into routine logs.

Rules:

1. Group exact normalized title and UTC start. Do not change case/inner spacing,
   use fuzzy similarity, infer a location or consult the current clock.
2. Propose exact end matches against every retained signature. One source row
   must claim one event; no event may be claimed by two source rows.
3. An unfamiliar end can match only when the entire title/start group has one
   source row and one retained event. Greedy exact matching never makes a
   duration fallback artificially unique.
4. A single source row without a retained title/start candidate is new. A title
   or start change is new plus possible old-event absence, not an assumed rename
   or rescheduling. An ID is not allocated in this increment.
5. An unresolved conflict freezes the whole title/start group, including any
   tentative exact matches. Unrelated groups still reconcile in the plan.
6. Only conflict-free unmatched retained identities are absent. Lifecycle code
   added later will decide cancellation versus natural completion.

Ambiguity codes use a deterministic priority: `duplicate_source`, then
`multiple_candidates`, then `competing_claims`, then `unresolved_group`.
Duplicates mean equal title/start/end even when rooms or numeric offsets differ.
Multiple exact candidates include tombstones: a present event has no preference
over a removed event with the same signature. Former durations belonging to one
ID are counted as one candidate, not multiple identities. Sorting IDs is only
for stable output, never a tie breaker.

Canonical source ordinals match M2 persistence rather than input iteration order.
Reordering source rows, retained identities or signature ends does not change
the plan. The existing normalized-field validator is reused; malformed input or
duplicate IDs in the retained catalogue fail with fixed `MatchingError` codes.

This planner neither grants observation eligibility nor changes the database.
Issue E must obtain accepted live observations through the verified repository
interface, reread under its transaction, apply the decisions and persist
ambiguities/cursor atomically. C will detect/apply source-field changes; D will
decide lifecycle transitions. Returning an old ID in a plan does not itself
restore a removed event.

## Inspect and apply in the tested checkout

Use the foundation checkout, in macOS Terminal, PyCharm's project
Terminal or the equivalent isolated Ubuntu checkout. Do not create another clone
or copy any credentials/profile/database for this increment.

```sh
pwd
git status --short --branch
git log -1 --oneline
git rev-parse 'HEAD^{tree}'
```

For a fresh B application, require the M3 branch and a clean foundation tree equal to
`1f3e847010c68ac70d055f1521ad0715a19eba61`. If it differs, inspect the differences
and provide the actual SHA/tree before applying; do not reset or overwrite work.
The current macOS checkout is nested at `~/Downloads/otter-m3/otter`; the
parent directory alone is not the Git checkout.

Download `OTTER_M3_Issue_B_Matching.patch` into Downloads, then from the tested
checkout run these one at a time. Stop on any failure:

```sh
patch_file="$HOME/Downloads/OTTER_M3_Issue_B_Matching.patch"
git apply --stat "$patch_file"
less "$patch_file"
git apply --check "$patch_file"
git apply "$patch_file"
git status --short
git diff --check
```

Exit `less` with `q`. All three additions appear as untracked until staged.
Do not use `--reject` or reapply the foundation patch to make B fit.

## Tests and actual preparation results

```sh
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -p test_m3_matching.py -v
OTTER_BROWSER_TESTS=0 PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests scripts
sh -n scripts/setup scripts/m1 scripts/m1-acceptance scripts/otter .githooks/pre-commit
git diff --check
```

On macOS with Python 3.12.14 / SQLite 3.53.1 / Playwright package 1.62.0:
**36 new tests passed; full discovery 449 tests, 441 passed and eight intentional
Chromium skips.** Compile/shell/privacy checks passed. Forward application and
reversal were verified against the complete prerequisite tree. The full suite
was also run from an independently patched verification checkout. No Ubuntu,
Chromium fixtures or live portal checks were run during preparation.

New tests cover new/exact/duration/reversion cases; repeated titles across days
and semesters; 2023 history; all lifecycle states; location/offset-independent
identity; ambiguous duplicates; simultaneous occurrences; competing old
signatures; tombstone collisions; whole-group freeze and unrelated-group
progress; source/catalogue permutations and canonical ordinals; fixed errors;
immutability and privacy; no database/clock/allocation/output side effects; and
an adversarial matrix checking that matched/absent/deferred identities remain
disjoint and cover the retained catalogue. Existing tests are not changed.

The same commands apply to Ubuntu. In PyCharm select the tested checkout's
`.venv/bin/python`, project-root working directory, `PYTHONPATH=src` and
`OTTER_BROWSER_TESTS=0`. Use unittest discovery in `tests`, or run the focused
command in PyCharm's Terminal. No real browser or university credentials are
needed; existing Chromium tests remain a separate later acceptance gate.

## Review, commit and reverse

After your host checks pass:

```sh
git add -- src/otter/event_matching.py tests/test_m3_matching.py docs/m3-matching.md
git diff --cached --check
git diff --cached
.venv/bin/python scripts/check_public_tree.py
git commit -m "feat(sync): match timetable occurrences conservatively" -m "Refs #13"
```

`Refs #13` links the confirmed matching Issue without an automatic close.
Preparation does not commit, push, merge, create/edit Issues or deploy. The
owner has since supplied the accepted B SHA and both-host passing results;
C (#14) is the next increment.

Before committing, if staged, first unstage just these additions:

```sh
git restore --staged -- src/otter/event_matching.py tests/test_m3_matching.py docs/m3-matching.md
```

Then, with no overlapping edits:

```sh
git apply --reverse --check "$patch_file"
git apply --reverse "$patch_file"
```

Reversal removes B only; it preserves all foundation source and schema-4 data.
After committing use a reviewed `git revert <B-commit-sha>`. No database restore
or migration is needed because B writes no runtime data. Stop after B until the
owner reports tests/approval; C is the next source-modification increment.
