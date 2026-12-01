"""Issue #16: deterministic lifecycle transitions, replay and C/D composition."""

import itertools
import json
import unittest
from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch
from uuid import UUID

from otter.event_integrity import check_projection
from otter.event_lifecycle import (
    LifecycleError, initial_lifecycle, observation_ref,
    plan_event_lifecycle, validate_lifecycle_state,
)
from otter.event_modifications import PublicationRevision
from otter.event_models import EligibleObservation
from otter.models import SnapshotCandidate

import test_m3_matching as rows
import test_m3_modifications as sources

START = sources.RECEIPT
END = rows.event().end_utc_us


def observation(number, events=(), *, at=None, reviewed=False, content_id=1):
    return EligibleObservation(number, str(UUID(int=100000 + number)),
                               START + number if at is None else at,
                               content_id, reviewed, SnapshotCandidate(events=tuple(events)))


def initial(number=1, event=None, *, at=START):
    source = sources.state(number, row=event, revision=1)
    source = replace(source, publication=PublicationRevision(1, at), last_seen_utc_us=at)
    return initial_lifecycle(source, observation_ref(observation(1, at=at)))


def advance(current, number, events=(), *, at=None):
    result = plan_event_lifecycle(observation(number, events, at=at), (current,))
    return result.updates[0].after


def cancelled(count=1):
    current = initial()
    for number in range(2, 2 + count):
        current = advance(current, number)
    return current


class LifecycleTests(unittest.TestCase):
    def test_first_pre_end_absence_warns_without_modifying_original_title(self):
        before = initial()
        result = plan_event_lifecycle(observation(2), (before,))
        after = result.updates[0].after
        self.assertEqual((after.status, after.absence_count), ("cancelled", 1))
        self.assertEqual(after.effective_title, "Abgesagt: Lecture")
        self.assertEqual(after.source.occurrence.event.title, "Lecture")
        self.assertEqual(after.first_cancel, observation_ref(observation(2)))
        self.assertEqual(after.first_cancel, after.last_absence)
        self.assertTrue(after.publishable)
        self.assertEqual([c.kind for c in result.updates[0].history_changes], ["cancelled"])

    def test_second_absence_keeps_warning_and_publication_revision(self):
        before = cancelled()
        result = plan_event_lifecycle(observation(3), (before,))
        after = result.updates[0].after
        self.assertEqual((after.status, after.absence_count), ("cancelled", 2))
        self.assertEqual(after.effective_title, "Abgesagt: Lecture")
        self.assertEqual(after.source.publication, before.source.publication)
        self.assertEqual(after.first_cancel, before.first_cancel)
        self.assertEqual(result.updates[0].history_changes[0].kind, "absence")

    def test_third_absence_removes_publication_but_retains_identity_and_source(self):
        before = cancelled(2)
        result = plan_event_lifecycle(observation(4), (before,))
        after = result.updates[0].after
        self.assertEqual((after.status, after.absence_count), ("removed", 3))
        self.assertFalse(after.publishable)
        self.assertEqual(after.calendar_uid, before.calendar_uid)
        self.assertEqual(after.event_id, before.event_id)
        self.assertEqual(after.source.occurrence.event, before.source.occurrence.event)
        self.assertEqual(after.source.publication.revision, before.source.publication.revision + 1)
        self.assertEqual(result.updates[0].history_changes[0].kind, "removed")

    def test_more_absences_after_removal_never_advance_counter_or_duplicate_history(self):
        before = cancelled(3)
        for number in range(5, 15):
            result = plan_event_lifecycle(observation(number), (before,))
            after = result.updates[0].after
            self.assertEqual(after.absence_count, 3)
            self.assertEqual(after.last_absence, before.last_absence)
            self.assertEqual(after.source.publication, before.source.publication)
            self.assertEqual(result.updates[0].history_changes, ())
            before = after

    def test_reappearance_after_absence_one_two_or_three_restores_original_uid(self):
        for count in (1, 2, 3):
            with self.subTest(count=count):
                before = cancelled(count)
                result = plan_event_lifecycle(observation(5, [rows.event()]), (before,))
                after = result.updates[0].after
                self.assertEqual((after.status, after.absence_count), ("present", 0))
                self.assertEqual((after.event_id, after.calendar_uid), (before.event_id, before.calendar_uid))
                self.assertEqual(after.effective_title, "Lecture")
                self.assertTrue(after.publishable)
                self.assertIsNone(after.first_cancel)
                self.assertIsNone(after.last_absence)
                self.assertEqual(result.updates[0].history_changes[0].kind, "restored")

    def test_long_removed_event_reappears_after_end_as_completed_with_same_uid(self):
        before = cancelled(3)
        before = advance(before, 20, at=END + 86400 * 1000000)
        after = advance(before, 21, [rows.event()], at=END + 2 * 86400 * 1000000)
        self.assertEqual((after.status, after.absence_count), ("completed", 0))
        self.assertEqual(after.calendar_uid, before.calendar_uid)
        self.assertTrue(after.publishable)
        self.assertEqual(after.effective_title, "Lecture")

    def test_reappearance_resets_streak_and_a_later_disappearance_starts_at_one(self):
        current = cancelled(2)
        current = advance(current, 4, [rows.event()])
        current = advance(current, 5)
        self.assertEqual(current.absence_count, 1)
        self.assertEqual(current.first_cancel, observation_ref(observation(5)))

    def test_cancellation_prefix_does_not_accumulate_across_cycles_or_reads(self):
        current = initial()
        for number in range(2, 12, 2):
            current = advance(current, number)
            for _ in range(3):
                self.assertEqual(current.effective_title, "Abgesagt: Lecture")
            current = advance(current, number + 1, [rows.event()])
            self.assertEqual(current.effective_title, "Lecture")
            self.assertEqual(current.source.occurrence.event.title, "Lecture")

    def test_source_title_that_already_contains_prefix_is_not_interpreted_or_stripped(self):
        row = rows.event("Abgesagt: Source wording")
        before = initial(event=row)
        self.assertEqual(before.status, "present")
        after = advance(before, 2)
        self.assertEqual(after.source.occurrence.event.title, row.title)
        self.assertEqual(after.effective_title, "Abgesagt: " + row.title)

    def test_first_absence_at_or_after_end_is_completed_not_cancelled(self):
        for instant in (END, END + 1):
            with self.subTest(instant=instant):
                after = advance(initial(), 2, at=instant)
                self.assertEqual((after.status, after.absence_count), ("completed", 0))
                self.assertEqual(after.effective_title, "Lecture")
                self.assertTrue(after.publishable)
                self.assertIsNone(after.first_cancel)
                self.assertEqual(after.completed_missing.received_at_utc_us, instant)

    def test_first_absence_one_microsecond_before_end_starts_cancellation(self):
        after = advance(initial(), 2, at=END - 1)
        self.assertEqual((after.status, after.absence_count), ("cancelled", 1))

    def test_pre_end_cancellation_continues_through_end_then_removal(self):
        first = advance(initial(), 2, at=END - 1)
        second = advance(first, 3, at=END)
        third = advance(second, 4, at=END + 1)
        self.assertEqual((second.status, second.absence_count), ("cancelled", 2))
        self.assertEqual((third.status, third.absence_count), ("removed", 3))
        self.assertEqual(third.first_cancel.received_at_utc_us, END - 1)

    def test_matched_event_is_classified_completed_using_its_observed_end(self):
        before = initial()
        result = plan_event_lifecycle(observation(2, [rows.event()], at=END), (before,))
        after = result.updates[0].after
        self.assertEqual(after.status, "completed")
        self.assertIsNone(after.completed_missing)
        self.assertEqual(result.updates[0].history_changes[0].kind, "completed")

    def test_completed_first_disappearance_records_once_without_publication_change(self):
        before = initial(at=END)
        result = plan_event_lifecycle(observation(2, at=END + 1), (before,))
        after = result.updates[0].after
        self.assertEqual(after.status, "completed")
        self.assertEqual(after.source.publication, before.source.publication)
        self.assertEqual(result.updates[0].history_changes[0].kind, "completed")
        for number in range(3, 20):
            later = plan_event_lifecycle(observation(number, at=END + number), (after,))
            self.assertEqual(later.updates[0].history_changes, ())
            self.assertEqual(later.updates[0].after.completed_missing, after.completed_missing)
            after = later.updates[0].after

    def test_completed_reappearance_clears_disappearance_marker_without_false_revision(self):
        before = advance(initial(at=END), 2, at=END + 1)
        result = plan_event_lifecycle(observation(3, [rows.event()], at=END + 2), (before,))
        after = result.updates[0].after
        self.assertEqual(after.status, "completed")
        self.assertIsNone(after.completed_missing)
        self.assertEqual(after.source.publication, before.source.publication)
        self.assertEqual(result.updates[0].history_changes[0].kind, "restored")

    def test_new_past_or_future_event_is_initialized_once_without_extra_revision(self):
        for instant, expected in ((START, "present"), (END, "completed"), (END + 1, "completed")):
            with self.subTest(instant=instant):
                current = initial(at=instant)
                self.assertEqual(current.status, expected)
                self.assertEqual(current.source.publication.revision, 1)
                self.assertEqual(current.absence_count, 0)

    def test_duration_shortening_can_complete_a_matched_event(self):
        shortened = rows.event(duration=30)
        after = advance(initial(), 2, [shortened], at=shortened.end_utc_us)
        self.assertEqual(after.status, "completed")
        self.assertEqual(after.calendar_uid, initial().calendar_uid)

    def test_duration_extension_can_return_a_completed_identity_to_present(self):
        before = initial(at=END)
        longer = rows.event(duration=120)
        result = plan_event_lifecycle(observation(2, [longer], at=END + 1), (before,))
        self.assertEqual(result.updates[0].after.status, "present")
        self.assertEqual([c.kind for c in result.updates[0].history_changes], ["modified", "restored"])

    def test_first_absence_uses_latest_observed_end_after_duration_change(self):
        extended = advance(initial(), 2, [rows.event(duration=120)])
        after = advance(extended, 3, at=END + 1)
        self.assertEqual(after.status, "cancelled")
        shortened = advance(initial(), 2, [rows.event(duration=30)])
        after = advance(shortened, 3, at=END - 1)
        self.assertEqual(after.status, "completed")

    def test_source_modification_and_restoration_share_one_revision_and_final_history(self):
        before = cancelled(3)
        result = plan_event_lifecycle(observation(5, [rows.event(duration=90, room="New")]), (before,))
        update = result.updates[0]
        self.assertEqual(update.after.source.publication.revision, before.source.publication.revision + 1)
        self.assertEqual([c.kind for c in update.history_changes], ["modified", "restored"])
        for change in update.history_changes:
            check_projection(change.after_json)
            values = json.loads(change.after_json)
            self.assertEqual((values["status"], values["absence_count"], values["room"]), ("present", 0, "New"))
            self.assertEqual(values["revision"], update.after.source.publication.revision)
        self.assertEqual(update.history_changes[0].after_json, update.history_changes[1].after_json)

    def test_removed_reappearance_with_end_before_old_cancellation_clears_old_markers(self):
        before = advance(initial(), 2, at=rows.event().start_utc_us + 60 * 1000000)
        before = advance(before, 3, at=before.last_applied.received_at_utc_us + 1)
        before = advance(before, 4, at=before.last_applied.received_at_utc_us + 1)
        short = rows.event(duration=0.5)
        after = advance(before, 5, [short], at=END + 1)
        self.assertEqual(after.status, "completed")
        self.assertIsNone(after.first_cancel)
        self.assertIsNone(after.last_absence)

    def test_unchanged_appearance_produces_no_false_history_or_revision(self):
        before = initial()
        result = plan_event_lifecycle(observation(2, [rows.event()]), (before,))
        after = result.updates[0].after
        self.assertEqual(result.updates[0].history_changes, ())
        self.assertEqual(after.source.publication, before.source.publication)
        self.assertEqual(after.last_seen, observation_ref(observation(2)))

    def test_latest_receipt_replay_never_advances_any_cancellation_transition_twice(self):
        current = initial()
        for number in (2, 3, 4):
            packet = observation(number)
            current = plan_event_lifecycle(packet, (current,)).updates[0].after
            replay = plan_event_lifecycle(packet, (current,))
            self.assertEqual(replay.updates[0].outcome, "replayed")
            self.assertEqual(replay.updates[0].after, current)
            self.assertEqual(replay.updates[0].history_changes, ())

    def test_matched_and_restored_receipts_replay_without_false_updates(self):
        for before in (initial(), cancelled(3)):
            packet = observation(5, [rows.event(room="New")])
            current = plan_event_lifecycle(packet, (before,)).updates[0].after
            result = plan_event_lifecycle(packet, (current,))
            self.assertEqual(result.updates[0].outcome, "replayed")
            self.assertEqual(result.updates[0].after, current)

    def test_distinct_observations_at_equal_receipt_times_count_separately(self):
        current = initial()
        for number in (2, 3, 4):
            current = advance(current, number, at=START + 1)
        self.assertEqual((current.status, current.absence_count), ("removed", 3))

    def test_old_receipt_replay_fails_closed_without_mutating_current_state(self):
        current = cancelled(2)
        with self.assertRaisesRegex(LifecycleError, "^stale_lifecycle_observation$"):
            plan_event_lifecycle(observation(2), (current,))
        self.assertEqual(current.absence_count, 2)

    def test_same_receipt_identity_with_conflicting_time_or_attempt_is_rejected(self):
        current = cancelled()
        packet = observation(2)
        for conflict in (replace(packet, received_at_utc_us=packet.received_at_utc_us + 1),
                         replace(packet, observation_uuid=str(UUID(int=999))),
                         replace(packet, attempt_no=3)):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(LifecycleError, "^lifecycle_observation_conflict$"):
                plan_event_lifecycle(conflict, (current,))

    def test_same_receipt_cannot_switch_presence_or_modify_previously_seen_fields(self):
        absent = cancelled()
        with self.assertRaisesRegex(LifecycleError, "^lifecycle_observation_conflict$"):
            plan_event_lifecycle(observation(2, [rows.event()]), (absent,))
        seen = advance(initial(), 2, [rows.event()])
        for packet in (observation(2), observation(2, [rows.event(room="Conflict")])):
            with self.assertRaisesRegex(LifecycleError, "^lifecycle_observation_conflict$"):
                plan_event_lifecycle(packet, (seen,))

    def test_ambiguous_group_pauses_streak_without_resetting_or_advancing_last_applied(self):
        current = cancelled()
        packet = observation(3, [rows.event(), rows.event(room="Duplicate")], at=END + 1)
        result = plan_event_lifecycle(packet, (current,))
        self.assertEqual(result.updates[0].outcome, "deferred")
        self.assertEqual(result.updates[0].after, current)
        self.assertEqual(result.updates[0].history_changes, ())
        after = advance(current, 4, at=END + 2)
        self.assertEqual((after.status, after.absence_count), ("cancelled", 2))

    def test_ambiguous_present_event_after_end_is_not_silently_completed(self):
        before = initial()
        after = plan_event_lifecycle(observation(2, [rows.event(), rows.event()], at=END + 1), (before,)).updates[0].after
        self.assertEqual(after, before)
        validate_lifecycle_state(after)

    def test_ambiguous_removed_event_is_not_restored(self):
        before = cancelled(3)
        result = plan_event_lifecycle(observation(5, [rows.event(), rows.event(room="Duplicate")]), (before,))
        self.assertEqual(result.updates[0].after, before)
        self.assertFalse(result.updates[0].after.publishable)

    def test_ambiguity_does_not_block_an_unrelated_qualifying_absence(self):
        first, second = initial(), initial(2, rows.event("Other"))
        result = plan_event_lifecycle(observation(2, [rows.event(), rows.event()]), (first, second))
        states = {u.event_id: u.after for u in result.updates}
        self.assertEqual(states[first.event_id], first)
        self.assertEqual(states[second.event_id].absence_count, 1)

    def test_repeated_titles_new_semester_and_2023_history_have_no_reset_or_cutoff(self):
        old_row = replace(rows.event(), start_utc_us=1672531200000000, end_utc_us=1672534800000000)
        historical = initial(event=old_row)
        future = initial(2, rows.event(day=180))
        result = plan_event_lifecycle(observation(2, [rows.event(day=180), rows.event(day=360)]), (historical, future))
        states = {u.event_id: u.after for u in result.updates}
        self.assertEqual(states[historical.event_id].status, "completed")
        self.assertTrue(states[historical.event_id].publishable)
        self.assertEqual(states[future.event_id].absence_count, 0)
        self.assertEqual(result.modifications.matches.safe_summary()["new_count"], 1)

    def test_changed_title_and_start_are_absences_not_identity_restoration(self):
        before = cancelled()
        for row in (rows.event("New title"), rows.event(day=1)):
            result = plan_event_lifecycle(observation(3, [row]), (before,))
            self.assertEqual(result.updates[0].after.absence_count, 2)
            self.assertEqual(result.modifications.matches.rows[0].outcome, "new")

    def test_missing_location_stays_none_during_cancellation_and_restoration(self):
        before = cancelled()
        after = advance(before, 3, [rows.event()])
        self.assertIsNone(after.source.occurrence.event.building)
        self.assertIsNone(after.source.occurrence.event.room)

    def test_source_and_catalogue_permutations_give_identical_lifecycle_plans(self):
        current = (initial(), initial(2, rows.event("Other")))
        source = (rows.event(room="New"), rows.event("Other", duration=90), rows.event("New"))
        expected = plan_event_lifecycle(observation(2, source), current)
        for events in itertools.permutations(source):
            for catalogue in itertools.permutations(current):
                self.assertEqual(plan_event_lifecycle(observation(2, events), catalogue), expected)

    def test_invalid_failed_or_untyped_packets_cannot_advance_state(self):
        before = initial()
        for packet in (None, SnapshotCandidate(events=()), {"status": "failed"}):
            with self.subTest(packet=packet), self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_observation$"):
                plan_event_lifecycle(packet, (before,))
        self.assertEqual(before.absence_count, 0)

    def test_regressing_recorded_time_is_rejected_even_with_new_attempt_number(self):
        before = cancelled()
        with self.assertRaisesRegex(LifecycleError, "^lifecycle_time_regressed$"):
            plan_event_lifecycle(observation(3, at=START), (before,))

    def test_invalid_reference_identity_types_and_ranges_are_rejected(self):
        good = observation(2)
        for packet in (replace(good, attempt_no=True), replace(good, observation_uuid="private-bad-id"),
                       replace(good, received_at_utc_us=True), replace(good, received_at_utc_us=10**100),
                       replace(good, content_id=0), replace(good, reviewed="yes")):
            with self.subTest(packet=packet), self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_observation$"):
                plan_event_lifecycle(packet, (initial(),))

    def test_inconsistent_source_counts_and_receipt_markers_fail_closed(self):
        active, warning = initial(), cancelled()
        invalid = (replace(active, last_seen=None), replace(active, source=replace(active.source, absence_count=1)),
                   replace(warning, first_cancel=None), replace(warning, last_absence=None),
                   replace(warning, completed_missing=warning.last_applied),
                   replace(active, last_applied=replace(active.last_applied, observation_uuid=str(UUID(int=999)))),
                   replace(active, source=replace(active.source, last_seen_utc_us=START - 1)))
        for state in invalid:
            with self.subTest(state=state), self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_state$"):
                validate_lifecycle_state(state)

    def test_initialization_does_not_reset_existing_revision_or_cancelled_state(self):
        reference = observation_ref(observation(5))
        for current in (cancelled().source, replace(initial().source, publication=PublicationRevision(2, START))):
            with self.assertRaisesRegex(LifecycleError, "^invalid_initial_lifecycle$"):
                initial_lifecycle(current, reference)

    def test_empty_catalogue_reports_new_rows_without_allocating_identities(self):
        with patch("otter.event_models.allocate_event_identity", side_effect=AssertionError("unexpected allocation")):
            result = plan_event_lifecycle(observation(1, [rows.event()]), ())
        self.assertEqual(result.updates, ())
        self.assertEqual(result.modifications.matches.rows[0].outcome, "new")

    def test_no_database_clock_or_identity_allocation_side_effects(self):
        before = cancelled()
        with patch("sqlite3.connect", side_effect=AssertionError("database access")), \
                patch("otter.storage._time", side_effect=AssertionError("clock access")), \
                patch("otter.event_models.allocate_event_identity", side_effect=AssertionError("new identity")):
            after = advance(before, 3)
        self.assertEqual(after.absence_count, 2)
        self.assertEqual(before.absence_count, 1)

    def test_models_are_immutable_and_diagnostics_do_not_expose_source_fields(self):
        before = initial(event=rows.event("PRIVATE-TITLE", building="PRIVATE-BUILDING", room="PRIVATE-ROOM"))
        result = plan_event_lifecycle(observation(2), (before,))
        output = repr(result) + repr(before) + json.dumps(result.safe_summary())
        for value in ("PRIVATE-TITLE", "PRIVATE-BUILDING", "PRIVATE-ROOM"):
            self.assertNotIn(value, output)
        for obj, key, value in ((result, "updates", ()), (before, "first_cancel", result.observation),
                                (result.observation, "attempt_no", 99)):
            with self.assertRaises(FrozenInstanceError):
                setattr(obj, key, value)

    def test_final_history_is_schema_valid_and_keeps_source_title_separate(self):
        result = plan_event_lifecycle(observation(2), (initial(),))
        change = result.updates[0].history_changes[0]
        for value in (change.before_json, change.after_json):
            check_projection(value)
            self.assertEqual(json.loads(value)["title"], "Lecture")
        self.assertEqual(json.loads(change.after_json)["status"], "cancelled")

    def test_conflicting_receipt_metadata_across_the_catalogue_is_rejected(self):
        first, second = initial(), initial(2, rows.event("Other"))
        other_ref = replace(second.last_seen, observation_uuid=str(UUID(int=999)))
        second = replace(second, last_seen=other_ref, last_applied=other_ref)
        with self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_catalogue$"):
            plan_event_lifecycle(observation(2), (first, second))

    def test_impossible_cancelled_last_applied_pointer_is_rejected(self):
        current = cancelled()
        current = replace(current, last_applied=observation_ref(observation(3)))
        with self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_state$"):
            validate_lifecycle_state(current)

    def test_malformed_collection_duplicate_ids_and_bad_source_candidate_fail_closed(self):
        current = initial()
        with self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_catalogue$"):
            plan_event_lifecycle(observation(2), [current])
        with self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_input$"):
            plan_event_lifecycle(observation(2), (current, current))
        packet = observation(2, [replace(rows.event(), title=" NOT-NORMALIZED ")])
        with self.assertRaisesRegex(LifecycleError, "^invalid_lifecycle_input$"):
            plan_event_lifecycle(packet, (current,))
        self.assertEqual(current.absence_count, 0)

    def test_removed_event_reappears_under_older_duration_signature_without_new_uid(self):
        current = advance(initial(), 2, [rows.event(duration=90)])
        for number in (3, 4, 5):
            current = advance(current, number)
        self.assertEqual(current.status, "removed")
        original_uid = current.calendar_uid
        result = plan_event_lifecycle(observation(6, [rows.event()], at=END + 1), (current,))
        update = result.updates[0]
        self.assertEqual(result.modifications.matches.rows[0].match_rule, "exact")
        self.assertIsNone(update.source_update.signature_end_to_add)
        self.assertEqual(update.after.status, "completed")
        self.assertEqual(update.after.calendar_uid, original_uid)
        self.assertEqual(update.after.absence_count, 0)
