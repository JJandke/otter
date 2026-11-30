"""Pure conservative matching, with adversarial aliases and order permutations."""

import contextlib
import io
import itertools
import json
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import UUID

from otter.event_matching import MatchingError, RetainedOccurrence, RowMatch, plan_event_matches
from otter.models import SnapshotCandidate
from otter.normalization import canonical_snapshot_bytes, normalize_event

BASE = datetime(2030, 1, 1, 8, tzinfo=timezone.utc)


def event(title="Lecture", *, day=0, duration=60, building=None, room=None):
    start = BASE + timedelta(days=day)
    return normalize_event(title=title, start=start, end=start + timedelta(minutes=duration),
                           building=building, room=room)


def target(number=1, row=None, *, known_ends=(), status="present"):
    return RetainedOccurrence(str(UUID(int=number)), event() if row is None else row, known_ends, status)


def plan(rows=(), retained=()):
    return plan_event_matches(SnapshotCandidate(events=tuple(rows)), tuple(retained))


class MatchingTests(unittest.TestCase):
    def test_new_row_has_no_prematurely_allocated_identity(self):
        result = plan([event()])
        self.assertEqual(result.rows, (RowMatch(0, "new"),))
        self.assertEqual(result.absent_event_ids, ())
        self.assertEqual(result.deferred_event_ids, ())

    def test_unchanged_exact_match_returns_existing_identity(self):
        old = target()
        result = plan([event()], [old])
        self.assertEqual(result.rows, (RowMatch(0, "matched", old.event_id, "exact"),))
        self.assertEqual(result.absent_event_ids, ())

    def test_location_changes_and_empty_locations_do_not_change_identity(self):
        old = target(row=event(building="Old building", room="Old room"))
        for row in (event(building="New building", room="New room"), event(), event(room="Remote room")):
            with self.subTest(row=row):
                result = plan([row], [old])
                self.assertEqual(result.rows[0], RowMatch(0, "matched", old.event_id, "exact"))
                self.assertEqual(result.candidate.events[0], row)
        self.assertEqual(old.event.room, "Old room")  # Planning did not modify the retained event.

    def test_unique_duration_change_preserves_identity_without_applying_update(self):
        old = target()
        changed = replace(event(), end_utc_us=event().end_utc_us + 1)
        result = plan([changed], [old])
        self.assertEqual(result.rows, (RowMatch(0, "matched", old.event_id, "duration"),))
        self.assertEqual(old.event.end_utc_us, event().end_utc_us)

    def test_duration_reversion_matches_a_retained_signature_exactly(self):
        original, current = event(duration=60), event(duration=90)
        old = target(row=current, known_ends=(original.end_utc_us,))
        result = plan([original], [old])
        self.assertEqual(result.rows, (RowMatch(0, "matched", old.event_id, "exact"),))

    def test_repeated_signatures_for_one_identity_are_not_multiple_candidates(self):
        row = event()
        old = target(known_ends=(row.end_utc_us, row.end_utc_us, row.end_utc_us))
        self.assertEqual(plan([row], [old]).rows[0].event_id, old.event_id)

    def test_changed_title_never_uses_fuzzy_matching(self):
        old = target(row=event("Lecture A"))
        for title in ("lecture A", "Lecture  A", "Lecture B", "Abgesagt: Lecture A"):
            with self.subTest(title=title):
                result = plan([event(title)], [old])
                self.assertEqual(result.rows, (RowMatch(0, "new"),))
                self.assertEqual(result.absent_event_ids, (old.event_id,))

    def test_changed_start_even_one_microsecond_is_new_plus_absent(self):
        old = target()
        for delta in (1, 60 * 1000000, 86400 * 1000000):
            with self.subTest(delta=delta):
                changed = replace(event(), start_utc_us=event().start_utc_us + delta,
                                  end_utc_us=event().end_utc_us + delta)
                result = plan([changed], [old])
                self.assertEqual(result.rows, (RowMatch(0, "new"),))
                self.assertEqual(result.absent_event_ids, (old.event_id,))

    def test_same_title_on_different_dates_keeps_distinct_occurrences(self):
        old = [target(i + 1, event(day=i)) for i in range(4)]
        result = plan([event(day=i) for i in range(4)], old)
        self.assertEqual({r.event_id for r in result.rows}, {r.event_id for r in old})
        self.assertTrue(all(r.outcome == "matched" and r.match_rule == "exact" for r in result.rows))
        self.assertEqual(result.absent_event_ids, ())

    def test_simultaneous_distinct_known_ends_can_all_match_exactly(self):
        first, second = target(row=event(duration=60)), target(2, event(duration=90))
        result = plan([first.event, second.event], [first, second])
        self.assertEqual(result.rows, (RowMatch(0, "matched", first.event_id, "exact"),
                                       RowMatch(1, "matched", second.event_id, "exact")))

    def test_exact_matches_can_prove_another_same_start_occurrence_absent(self):
        first, second = target(), target(2, event(duration=90))
        result = plan([first.event], [first, second])
        self.assertEqual(result.rows, (RowMatch(0, "matched", first.event_id, "exact"),))
        self.assertEqual(result.absent_event_ids, (second.event_id,))

    def test_duplicate_source_rows_are_ambiguous_even_without_history(self):
        for retained in ([], [target()]):
            with self.subTest(retained=retained):
                result = plan([event(), event()], retained)
                self.assertEqual(result.rows, (RowMatch(0, "ambiguous", reason_code="duplicate_source"),
                                               RowMatch(1, "ambiguous", reason_code="duplicate_source")))
                self.assertEqual(result.absent_event_ids, ())
                self.assertEqual(result.deferred_event_ids, tuple(t.event_id for t in retained))

    def test_different_locations_cannot_disambiguate_duplicate_identity_signatures(self):
        old = target(row=event(room="A"))
        result = plan([event(room="A"), event(room="B")], [old])
        self.assertTrue(all(r.reason_code == "duplicate_source" for r in result.rows))
        self.assertEqual(result.deferred_event_ids, (old.event_id,))

    def test_new_simultaneous_same_title_start_different_ends_are_deferred(self):
        result = plan([event(duration=60), event(duration=90)])
        self.assertTrue(all(r.outcome == "ambiguous" and r.reason_code == "unresolved_group" for r in result.rows))
        self.assertTrue(all(r.event_id is None for r in result.rows))

    def test_multiple_exact_candidates_do_not_prefer_current_location(self):
        first, second = target(row=event(room="A")), target(2, event(room="B"))
        result = plan([event(room="A")], [second, first])
        self.assertEqual(result.rows, (RowMatch(0, "ambiguous", reason_code="multiple_candidates"),))
        self.assertEqual(set(result.deferred_event_ids), {first.event_id, second.event_id})

    def test_multiple_duration_candidates_do_not_use_nearest_end(self):
        first, second = target(), target(2, event(duration=90))
        result = plan([event(duration=61)], [first, second])
        self.assertEqual(result.rows, (RowMatch(0, "ambiguous", reason_code="multiple_candidates"),))
        self.assertEqual(result.absent_event_ids, ())

    def test_greedy_exact_match_cannot_make_duration_fallback_unique(self):
        first, second = target(), target(2, event(duration=90))
        result = plan([event(duration=60), event(duration=120)], [first, second])
        self.assertTrue(all(r.outcome == "ambiguous" for r in result.rows))
        self.assertEqual(set(result.deferred_event_ids), {first.event_id, second.event_id})
        self.assertEqual(result.absent_event_ids, ())

    def test_exact_plus_unresolved_extra_row_does_not_create_a_new_identity(self):
        old = target()
        result = plan([event(duration=60), event(duration=90)], [old])
        self.assertEqual([r.outcome for r in result.rows], ["ambiguous", "ambiguous"])
        self.assertEqual(result.deferred_event_ids, (old.event_id,))

    def test_two_old_signatures_claiming_one_event_freeze_the_group(self):
        first, second = event(duration=60), event(duration=90)
        old = target(row=second, known_ends=(first.end_utc_us,))
        result = plan([first, second], [old])
        self.assertTrue(all(r.reason_code == "competing_claims" for r in result.rows))
        self.assertEqual(result.deferred_event_ids, (old.event_id,))

    def test_one_conflict_freezes_tentative_exact_matches_in_the_same_group(self):
        first, second = target(), target(2, event(duration=90))
        third = target(3, event(duration=120), known_ends=(second.event.end_utc_us,))
        result = plan([first.event, second.event], [first, second, third])
        self.assertTrue(all(r.reason_code == "multiple_candidates" for r in result.rows))
        self.assertEqual(set(result.deferred_event_ids), {r.event_id for r in (first, second, third)})

    def test_ambiguous_group_does_not_block_unrelated_new_matched_or_absent(self):
        ambiguous, matched, absent = target(), target(2, event("B")), target(3, event("D"))
        result = plan([event(), event(room="Duplicate"), event("B"), event("C")],
                      [ambiguous, matched, absent])
        self.assertEqual([r.outcome for r in result.rows], ["matched", "new", "ambiguous", "ambiguous"])
        self.assertEqual(result.absent_event_ids, (absent.event_id,))
        self.assertEqual(result.deferred_event_ids, (ambiguous.event_id,))
        self.assertEqual(next(r for r in result.rows if r.outcome == "matched").event_id, matched.event_id)

    def test_all_lifecycle_states_participate_in_exact_and_duration_matches(self):
        for status in ("present", "cancelled", "completed", "removed"):
            with self.subTest(status=status):
                old = target(status=status)
                self.assertEqual(plan([event()], [old]).rows[0].event_id, old.event_id)
                self.assertEqual(plan([event(duration=90)], [old]).rows[0].match_rule, "duration")
                self.assertEqual(old.status, status)

    def test_removed_alias_colliding_with_present_event_is_ambiguous(self):
        present = target(row=event(duration=60))
        removed = target(2, event(duration=90), known_ends=(present.event.end_utc_us,), status="removed")
        result = plan([present.event], [present, removed])
        self.assertEqual(result.rows[0].reason_code, "multiple_candidates")
        self.assertEqual(set(result.deferred_event_ids), {present.event_id, removed.event_id})

    def test_completed_old_semester_and_2023_data_have_no_cutoff(self):
        past = normalize_event(title="Lecture", start=datetime(2023, 1, 1, 8, tzinfo=timezone.utc),
                               end=datetime(2023, 1, 1, 9, tzinfo=timezone.utc), building=None, room=None)
        old = target(row=past, status="completed")
        result = plan([past, event()], [old])
        self.assertEqual(result.rows, (RowMatch(0, "matched", old.event_id, "exact"), RowMatch(1, "new")))

    def test_equal_utc_instants_with_different_source_offsets_still_match(self):
        old = target()
        source = replace(event(), start_offset_seconds=3600, end_offset_seconds=7200)
        self.assertEqual(plan([source], [old]).rows, (RowMatch(0, "matched", old.event_id, "exact"),))
        result = plan([old.event, source], [old])
        self.assertTrue(all(r.reason_code == "duplicate_source" for r in result.rows))

    def test_m2_unicode_normalization_is_reused_without_fuzzy_title_changes(self):
        old = target(row=event("Caf\u00e9"))
        source = event("  Cafe\u0301  ")
        self.assertEqual(plan([source], [old]).rows[0].event_id, old.event_id)

    def test_empty_snapshot_reports_all_retained_identities_absent_without_deleting(self):
        retained = [target(i + 1, event(day=i), status=status) for i, status in
                    enumerate(("present", "cancelled", "completed", "removed"))]
        result = plan([], reversed(retained))
        self.assertEqual(result.rows, ())
        self.assertEqual(set(result.absent_event_ids), {t.event_id for t in retained})
        self.assertEqual(result.deferred_event_ids, ())
        self.assertEqual(len(retained), 4)
        self.assertEqual(plan().safe_summary()["source_row_count"], 0)

    def test_source_and_catalogue_permutations_give_identical_canonical_plans(self):
        rows = (event(duration=60), event(duration=90), event("Z", room="R"))
        retained = (target(row=event(duration=90), known_ends=(event().end_utc_us,)),
                    target(2, event("Z")), target(3, event("Old", day=-1), status="completed"))
        expected = plan(rows, retained)
        for source in itertools.permutations(rows):
            for catalogue in itertools.permutations(retained):
                self.assertEqual(plan(source, catalogue), expected)

    def test_canonical_ordinals_match_m2_persistence_not_input_order(self):
        rows = (event("Z", room=None), event("A", room="R"), event("A", room=None))
        result = plan(rows)
        canonical = json.loads(canonical_snapshot_bytes(SnapshotCandidate(events=rows)))["events"]
        self.assertEqual([list((r.title, r.start_utc_us, r.end_utc_us, r.start_offset_seconds,
                               r.end_offset_seconds, r.building, r.room)) for r in result.candidate.events], canonical)
        self.assertEqual([r.ordinal for r in result.rows], [0, 1, 2])
        self.assertEqual(result, plan(tuple(reversed(rows))))

    def test_input_and_output_are_immutable_and_planning_is_repeatable(self):
        source, old = event(), target()
        result = plan([source], [old])
        self.assertEqual(result, plan([source], [old]))
        for obj, name, value in ((result, "rows", ()), (result.rows[0], "event_id", "other"),
                                 (old, "status", "removed"), (source, "title", "other")):
            with self.subTest(name=name), self.assertRaises(FrozenInstanceError):
                setattr(obj, name, value)

    def test_no_database_clock_id_allocation_or_output_side_effects(self):
        source, old = event(), target()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
                patch("sqlite3.connect", side_effect=AssertionError("unexpected database access")), \
                patch("otter.storage.Store", side_effect=AssertionError("unexpected store access")), \
                patch("otter.storage._time", side_effect=AssertionError("unexpected clock access")), \
                patch("otter.event_models.allocate_event_identity", side_effect=AssertionError("unexpected allocation")):
            self.assertEqual(plan([source], [old]).rows[0].event_id, old.event_id)
            self.assertEqual(plan([source]).rows[0].outcome, "new")
        self.assertEqual(output.getvalue(), "")

    def test_safe_diagnostics_and_repr_do_not_disclose_timetable_fields(self):
        canary = "SYNTHETIC-PRIVATE-LECTURE"
        row = event(canary, building="SYNTHETIC-BUILDING", room="SYNTHETIC-ROOM")
        result = plan([row], [target(row=row)])
        output = repr(result) + repr(target(row=row)) + json.dumps(result.safe_summary())
        for value in (canary, row.building, row.room):
            self.assertNotIn(value, output)
        self.assertEqual(result.safe_summary(), {"matching_policy_version": 1, "source_row_count": 1,
                         "new_count": 0, "matched_count": 1, "ambiguous_count": 0, "absent_count": 0,
                         "deferred_count": 0, "ambiguity_reasons": {}})

    def test_invalid_source_fails_with_fixed_error_not_partial_plan(self):
        good = event()
        for row in (replace(good, title=""), replace(good, title=" NOT-NORMALIZED "),
                    replace(good, start_utc_us=True), replace(good, end_utc_us=good.start_utc_us),
                    replace(good, building=""), replace(good, room=42)):
            with self.subTest(row=row), self.assertRaisesRegex(MatchingError, "^invalid_matching_candidate$"):
                plan([good, row], [target()])
        with self.assertRaisesRegex(MatchingError, "^invalid_matching_candidate$"):
            plan_event_matches(None, ())

    def test_invalid_catalogue_and_duplicate_identity_fail_closed(self):
        old = target()
        cases = ((old, old), (replace(old, event_id="not-a-uuid"),), (replace(old, status="unknown"),),
                 (replace(old, known_ends=[old.event.end_utc_us]),),
                 (replace(old, known_ends=(True,)),),
                 (replace(old, known_ends=(old.event.start_utc_us,)),),
                 (replace(old, known_ends=(10**100,)),),
                 (replace(old, event=replace(old.event, title=" unnormalized ")),), (None,))
        for retained in cases:
            with self.subTest(retained=retained), self.assertRaisesRegex(MatchingError, "^invalid_matching_catalogue$"):
                plan_event_matches(SnapshotCandidate(events=(event(),)), retained)
        with self.assertRaisesRegex(MatchingError, "^invalid_matching_catalogue$"):
            plan_event_matches(SnapshotCandidate(events=(event(),)), [old])

    def test_semester_growth_does_not_merge_repeated_titles_or_lose_old_identities(self):
        retained = [target(i + 1, event(day=i)) for i in range(100)]
        result = plan([event(day=i) for i in range(1, 200)], retained)
        summary = result.safe_summary()
        self.assertEqual((summary["matched_count"], summary["new_count"], summary["absent_count"]), (99, 100, 1))
        self.assertEqual(result.absent_event_ids, (retained[0].event_id,))

    def test_small_adversarial_matrix_preserves_identity_and_row_partitions(self):
        catalogue = (target(), target(2, event(duration=90), status="removed"))
        options = (event(), event(duration=90), event(duration=120))
        for size in range(4):
            for rows in itertools.product(options, repeat=size):
                result = plan(rows, catalogue)
                assigned = [r.event_id for r in result.rows if r.outcome == "matched"]
                absent, deferred = set(result.absent_event_ids), set(result.deferred_event_ids)
                self.assertEqual(len(assigned), len(set(assigned)))
                self.assertFalse(set(assigned) & absent or set(assigned) & deferred or absent & deferred)
                self.assertEqual(set(assigned) | absent | deferred, {t.event_id for t in catalogue})
                self.assertEqual([r.ordinal for r in result.rows], list(range(size)))
                self.assertTrue(all(r.event_id is None for r in result.rows if r.outcome != "matched"))
