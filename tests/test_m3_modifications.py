"""Issue #14: safe source replacements, publication revisions and history values."""

import itertools
import json
import unittest
from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch

from otter.event_integrity import PROJECTION_KEYS, check_projection
from otter.event_matching import MatchPlan, RowMatch
from otter.event_modifications import (
    EventSourceState, ModificationError, PublicationRevision, event_history_json,
    plan_event_modifications, revise_publication,
)
from otter.models import SnapshotCandidate
from otter.normalization import utc_microseconds

import test_m3_matching as fixtures

RECEIPT = utc_microseconds(fixtures.BASE) - 3600 * 1000000


def state(number=1, row=None, *, status="present", count=None, known_ends=(), revision=3):
    occurrence = fixtures.target(number, row, known_ends=known_ends, status=status)
    if count is None:
        count = {"present": 0, "completed": 0, "cancelled": 1, "removed": 3}[status]
    return EventSourceState(occurrence, f"{occurrence.event_id}@otter.invalid",
                            PublicationRevision(revision, RECEIPT - 100), RECEIPT - 50, count)


def plan(rows=(), current=(), *, received=RECEIPT):
    return plan_event_modifications(SnapshotCandidate(events=tuple(rows)), tuple(current),
                                    received_at_utc_us=received)


class ModificationTests(unittest.TestCase):
    def test_unchanged_appearance_only_proposes_last_seen_without_history_or_revision(self):
        before = state()
        update = plan([fixtures.event()], [before]).updates[0]
        self.assertFalse(update.changed)
        self.assertEqual(update.changed_fields, ())
        self.assertIsNone(update.history_change)
        self.assertIsNone(update.signature_end_to_add)
        self.assertEqual(update.after, replace(before, last_seen_utc_us=RECEIPT))
        self.assertEqual(update.after.publication, before.publication)

    def test_building_only_change_preserves_id_uid_and_updates_revision(self):
        before = state(row=fixtures.event(building="Old"))
        update = plan([fixtures.event(building="New")], [before]).updates[0]
        self.assertEqual(update.changed_fields, ("building",))
        self.assertEqual(update.event_id, before.occurrence.event_id)
        self.assertEqual(update.calendar_uid, before.calendar_uid)
        self.assertEqual(update.after.calendar_uid, before.calendar_uid)
        self.assertEqual(update.after.occurrence.event.building, "New")
        self.assertEqual(update.after.publication, PublicationRevision(4, RECEIPT))

    def test_room_only_change_is_a_source_update_not_new_event(self):
        before = state(row=fixtures.event(room="A"))
        result = plan([fixtures.event(room="B")], [before])
        self.assertEqual(result.matches.rows[0].outcome, "matched")
        self.assertEqual(result.updates[0].changed_fields, ("room",))
        self.assertEqual(result.updates[0].after.occurrence.event.room, "B")

    def test_combined_location_change_increments_revision_only_once(self):
        before = state(row=fixtures.event(building="A", room="B"))
        update = plan([fixtures.event(building="C", room="D")], [before]).updates[0]
        self.assertEqual(update.changed_fields, ("building", "room"))
        self.assertEqual(update.after.publication.revision, before.publication.revision + 1)
        self.assertIsNone(update.signature_end_to_add)

    def test_missing_location_clears_stored_fields_to_none(self):
        before = state(row=fixtures.event(building="A", room="B"))
        update = plan([fixtures.event()], [before]).updates[0]
        self.assertIsNone(update.after.occurrence.event.building)
        self.assertIsNone(update.after.occurrence.event.room)
        self.assertEqual(update.changed_fields, ("building", "room"))
        after = json.loads(update.history_change.after_json)
        self.assertIsNone(after["building"])
        self.assertIsNone(after["room"])

    def test_normalized_blank_location_behaves_as_absence_not_online_inference(self):
        before = state(row=fixtures.event(building="Old", room="Old"))
        row = fixtures.event(building="  ", room="\t")
        update = plan([row], [before]).updates[0]
        self.assertIsNone(update.after.occurrence.event.building)
        self.assertIsNone(update.after.occurrence.event.room)
        self.assertNotIn("Online", update.history_change.after_json)

    def test_none_to_known_location_is_preserved_exactly(self):
        before = state()
        row = fixtures.event(building="Building X", room="Room 12")
        update = plan([row], [before]).updates[0]
        self.assertEqual(update.after.occurrence.event, row)
        self.assertEqual(update.calendar_uid, before.calendar_uid)

    def test_unique_end_change_preserves_identity_and_marks_one_new_signature(self):
        before = state()
        row = fixtures.event(duration=90)
        result = plan([row], [before])
        update = result.updates[0]
        self.assertEqual(result.matches.rows[0].match_rule, "duration")
        self.assertEqual(update.changed_fields, ("end_utc_us",))
        self.assertEqual(update.signature_end_to_add, row.end_utc_us)
        self.assertIn(before.occurrence.event.end_utc_us, update.after.occurrence.known_ends)
        self.assertEqual(update.after.calendar_uid, before.calendar_uid)

    def test_duration_reversion_uses_original_uid_without_duplicate_signature(self):
        before = state()
        longer = plan([fixtures.event(duration=90)], [before]).updates[0].after
        result = plan([before.occurrence.event], [longer], received=RECEIPT + 1)
        update = result.updates[0]
        self.assertEqual(result.matches.rows[0].match_rule, "exact")
        self.assertEqual(update.calendar_uid, before.calendar_uid)
        self.assertIsNone(update.signature_end_to_add)
        self.assertEqual(update.after.publication.revision, 5)
        self.assertIn(longer.occurrence.event.end_utc_us, update.after.occurrence.known_ends)

    def test_multiple_duration_changes_retain_every_observed_end(self):
        original = state()
        current = original
        ends = {original.occurrence.event.end_utc_us}
        for index, duration in enumerate((90, 120, 45, 90, 60)):
            row = fixtures.event(duration=duration)
            update = plan([row], [current], received=RECEIPT + index).updates[0]
            self.assertEqual(update.signature_end_to_add is None, row.end_utc_us in ends)
            ends.add(row.end_utc_us)
            current = update.after
            self.assertEqual({current.occurrence.event.end_utc_us, *current.occurrence.known_ends}, ends)
            self.assertEqual(current.calendar_uid, original.calendar_uid)

    def test_one_microsecond_end_change_is_detected_without_rounding(self):
        before = state()
        row = replace(before.occurrence.event, end_utc_us=before.occurrence.event.end_utc_us + 1)
        update = plan([row], [before]).updates[0]
        self.assertEqual(update.after.occurrence.event.end_utc_us - update.before.occurrence.event.end_utc_us, 1)
        self.assertEqual(update.changed_fields, ("end_utc_us",))

    def test_end_offsets_and_locations_changed_together_still_increment_once(self):
        before = state()
        row = replace(fixtures.event(duration=90, building="B", room="R"),
                      start_offset_seconds=3600, end_offset_seconds=7200)
        update = plan([row], [before]).updates[0]
        self.assertEqual(update.changed_fields, ("end_utc_us", "start_offset_seconds", "end_offset_seconds", "building", "room"))
        self.assertEqual(update.after.publication.revision, 4)
        self.assertEqual(update.calendar_uid, before.calendar_uid)

    def test_offset_only_change_updates_representation_not_identity_or_signatures(self):
        before = state()
        row = replace(before.occurrence.event, start_offset_seconds=3600, end_offset_seconds=7200)
        update = plan([row], [before]).updates[0]
        self.assertEqual(update.changed_fields, ("start_offset_seconds", "end_offset_seconds"))
        self.assertEqual(update.after.occurrence.event.start_utc_us, before.occurrence.event.start_utc_us)
        self.assertEqual(update.after.occurrence.event.end_utc_us, before.occurrence.event.end_utc_us)
        self.assertIsNone(update.signature_end_to_add)
        self.assertEqual(update.calendar_uid, before.calendar_uid)

    def test_dst_boundary_numeric_offsets_round_trip_without_timezone_inference(self):
        before = state(row=replace(fixtures.event(), start_offset_seconds=7200, end_offset_seconds=3600))
        update = plan([replace(before.occurrence.event, room="New")], [before]).updates[0]
        values = json.loads(update.history_change.after_json)
        self.assertEqual((values["start_offset_seconds"], values["end_offset_seconds"]), (7200, 3600))
        self.assertNotIn("timezone", values)

    def test_ambiguous_duration_change_produces_no_source_update(self):
        first, second = state(), state(2, fixtures.event(duration=90))
        result = plan([fixtures.event(duration=75)], [first, second])
        self.assertEqual(result.updates, ())
        self.assertEqual(set(result.matches.deferred_event_ids), {first.occurrence.event_id, second.occurrence.event_id})
        self.assertEqual(result.matches.absent_event_ids, ())

    def test_duplicate_rows_with_different_locations_do_not_overwrite_either_location(self):
        before = state(row=fixtures.event(room="Old"))
        result = plan([fixtures.event(room="A"), fixtures.event(room="B")], [before])
        self.assertEqual(result.updates, ())
        self.assertEqual(before.occurrence.event.room, "Old")

    def test_ambiguous_group_freezes_tentative_exact_updates_too(self):
        first, second = state(), state(2, fixtures.event(duration=90))
        result = plan([fixtures.event(room="Changed"), fixtures.event(duration=120)], [first, second])
        self.assertEqual(result.updates, ())
        self.assertTrue(all(row.outcome == "ambiguous" for row in result.matches.rows))

    def test_unrelated_safe_location_update_survives_another_groups_ambiguity(self):
        ambiguous, safe = state(), state(2, fixtures.event("Safe", room="Old"))
        result = plan([fixtures.event(), fixtures.event(room="Duplicate"), fixtures.event("Safe", room="New")], [ambiguous, safe])
        self.assertEqual(len(result.updates), 1)
        self.assertEqual(result.updates[0].event_id, safe.occurrence.event_id)
        self.assertEqual(result.updates[0].changed_fields, ("room",))

    def test_changed_title_is_new_plus_absent_not_a_source_title_update(self):
        before = state()
        result = plan([fixtures.event("New title")], [before])
        self.assertEqual(result.updates, ())
        self.assertEqual(result.matches.rows[0].outcome, "new")
        self.assertEqual(result.matches.absent_event_ids, (before.occurrence.event_id,))

    def test_changed_start_is_not_applied_to_the_existing_uid(self):
        before = state()
        row = replace(before.occurrence.event, start_utc_us=before.occurrence.event.start_utc_us + 1)
        result = plan([row], [before])
        self.assertEqual(result.updates, ())
        self.assertEqual(result.matches.rows[0].outcome, "new")

    def test_repeated_titles_on_different_days_update_only_the_correct_occurrence(self):
        first, second = state(), state(2, fixtures.event(day=1))
        result = plan([fixtures.event(room="First"), fixtures.event(day=1, room="Second")], [second, first])
        self.assertEqual({u.event_id: u.after.occurrence.event.room for u in result.updates},
                         {first.occurrence.event_id: "First", second.occurrence.event_id: "Second"})

    def test_all_prior_lifecycle_states_and_counts_are_carried_without_restoration(self):
        for status, count in (("present", 0), ("completed", 0), ("cancelled", 1), ("cancelled", 2), ("removed", 3)):
            with self.subTest(status=status, count=count):
                before = state(status=status, count=count)
                update = plan([fixtures.event(room="New")], [before]).updates[0]
                self.assertEqual(update.after.occurrence.status, status)
                self.assertEqual(update.after.absence_count, count)
                self.assertEqual(update.calendar_uid, before.calendar_uid)
                self.assertEqual(json.loads(update.history_change.after_json)["title"], "Lecture")

    def test_unchanged_removed_reappearance_leaves_revision_decision_to_lifecycle(self):
        before = state(status="removed")
        update = plan([before.occurrence.event], [before]).updates[0]
        self.assertIsNone(update.history_change)
        self.assertEqual(update.after.publication, before.publication)
        self.assertEqual(update.after.occurrence.status, "removed")

    def test_absent_new_and_ambiguous_rows_generate_no_modification_history(self):
        absent = state(row=fixtures.event("Absent"))
        result = plan([fixtures.event("New"), fixtures.event("Duplicate"), fixtures.event("Duplicate")], [absent])
        self.assertEqual(result.updates, ())
        self.assertEqual(result.safe_summary()["modified_count"], 0)

    def test_source_and_catalogue_permutations_produce_identical_updates(self):
        current = (state(row=fixtures.event("A")), state(2, fixtures.event("B")))
        rows = (fixtures.event("A", room="New"), fixtures.event("B", duration=90), fixtures.event("C"))
        expected = plan(rows, current)
        for source in itertools.permutations(rows):
            for catalogue in itertools.permutations(current):
                self.assertEqual(plan(source, catalogue), expected)

    def test_repeated_source_content_is_unchanged_after_the_first_proposed_update(self):
        before = state()
        source = fixtures.event(room="New")
        first = plan([source], [before]).updates[0]
        second = plan([source], [first.after], received=RECEIPT + 1).updates[0]
        self.assertFalse(second.changed)
        self.assertIsNone(second.history_change)
        self.assertEqual(second.after.publication, first.after.publication)
        self.assertEqual(second.after.last_seen_utc_us, RECEIPT + 1)

    def test_history_values_match_schema4_and_contain_only_allowlisted_fields(self):
        update = plan([fixtures.event(room="New")], [state()]).updates[0]
        history = update.history_change
        self.assertEqual(history.kind, "modified")
        for encoded in (history.before_json, history.after_json):
            check_projection(encoded)
            self.assertEqual(json.loads(encoded).keys(), PROJECTION_KEYS)
            self.assertEqual(encoded, json.dumps(json.loads(encoded), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        self.assertEqual(json.loads(history.before_json)["revision"], 3)
        self.assertEqual(json.loads(history.after_json)["revision"], 4)

    def test_publication_version_uses_original_receipt_time(self):
        before = state()
        update = plan([fixtures.event(room="New")], [before], received=RECEIPT + 123).updates[0]
        self.assertEqual(update.after.publication.last_modified_utc_us, RECEIPT + 123)
        self.assertEqual(update.after.last_seen_utc_us, RECEIPT + 123)
        self.assertEqual(before.publication.last_modified_utc_us, RECEIPT - 100)

    def test_equal_receipt_times_allow_distinct_source_changes_with_monotonic_revision(self):
        first = plan([fixtures.event(room="A")], [state()]).updates[0]
        second = plan([fixtures.event(room="B")], [first.after]).updates[0]
        self.assertEqual(second.after.publication.revision, 5)
        self.assertEqual(second.after.publication.last_modified_utc_us, RECEIPT)

    def test_shared_revision_helper_combines_source_and_lifecycle_changes_once(self):
        before = state(status="cancelled", count=2)
        update = plan([fixtures.event(room="New")], [before]).updates[0]
        lifecycle_view_changed = before.occurrence.status != "present"
        combined = revise_publication(before.publication, received_at_utc_us=RECEIPT,
                                       changed=update.changed or lifecycle_view_changed)
        self.assertEqual(combined, update.after.publication)
        self.assertEqual(combined.revision, 4)

    def test_counter_only_change_with_same_publication_keeps_revision_and_time(self):
        current = PublicationRevision(7, RECEIPT - 1)
        self.assertEqual(revise_publication(current, received_at_utc_us=RECEIPT, changed=False), current)

    def test_no_database_clock_identity_allocation_or_input_mutation(self):
        before = state()
        row = fixtures.event(room="Changed")
        with patch("sqlite3.connect", side_effect=AssertionError("database access")), \
                patch("otter.storage.Store", side_effect=AssertionError("store access")), \
                patch("otter.storage._time", side_effect=AssertionError("clock access")), \
                patch("otter.event_models.allocate_event_identity", side_effect=AssertionError("new identity")):
            result = plan([row], [before])
            check_projection(result.updates[0].history_change.after_json)
        self.assertIsNone(before.occurrence.event.room)
        self.assertEqual(before.publication.revision, 3)
        self.assertEqual(row.room, "Changed")

    def test_output_models_are_immutable(self):
        result = plan([fixtures.event(room="Changed")], [state()])
        update = result.updates[0]
        for obj, name, value in ((result, "updates", ()), (update, "ordinal", 99),
                                 (update.after, "calendar_uid", "other"), (update.after.publication, "revision", 1)):
            with self.subTest(name=name), self.assertRaises(FrozenInstanceError):
                setattr(obj, name, value)

    def test_repr_and_summary_hide_source_values_and_history_payloads(self):
        row = fixtures.event("PRIVATE-TITLE", building="PRIVATE-BUILDING", room="PRIVATE-ROOM")
        before = state(row=replace(row, room="OLD-PRIVATE-ROOM"))
        result = plan([row], [before])
        update = result.updates[0]
        output = repr(result) + repr(before) + repr(update.history_change) + json.dumps(result.safe_summary())
        for forbidden in (row.title, row.building, row.room, before.occurrence.event.room):
            self.assertNotIn(forbidden, output)
        self.assertEqual(result.safe_summary()["changed_fields"], {"room": 1})

    def test_regressing_receipt_fails_before_any_partial_update(self):
        before = state()
        for received in (RECEIPT - 51, RECEIPT - 101):
            with self.subTest(received=received), self.assertRaisesRegex(ModificationError, "^modification_time_regressed$"):
                plan([fixtures.event(room="New")], [before], received=received)
        with self.assertRaisesRegex(ModificationError, "^modification_time_regressed$"):
            revise_publication(before.publication, received_at_utc_us=RECEIPT - 101, changed=False)

    def test_invalid_receipt_types_and_ranges_fail_with_fixed_errors(self):
        for received in (None, True, 1.5, "private-time", 10**100):
            with self.subTest(received=received), self.assertRaisesRegex(ModificationError, "^invalid_modification_time$"):
                plan([fixtures.event()], [state()], received=received)

    def test_invalid_uid_revision_state_count_and_aliases_are_rejected(self):
        before = state()
        cases = (replace(before, calendar_uid="changed"), replace(before, publication=PublicationRevision(0, RECEIPT)),
                 replace(before, publication=PublicationRevision(True, RECEIPT)), replace(before, last_seen_utc_us=True),
                 replace(before, absence_count=1), replace(before, occurrence=replace(before.occurrence, status="removed")),
                 replace(before, occurrence=replace(before.occurrence, known_ends=(0,))))
        for current in cases:
            with self.subTest(current=current), self.assertRaises(ModificationError):
                plan([fixtures.event()], [current])
        with self.assertRaisesRegex(ModificationError, "invalid_modification_catalogue"):
            plan([fixtures.event()], [before, before])

    def test_invalid_candidate_and_collection_type_do_not_return_partial_plans(self):
        with self.assertRaisesRegex(ModificationError, "^invalid_modification_candidate$"):
            plan([replace(fixtures.event(), room="   ")], [state()])
        with self.assertRaisesRegex(ModificationError, "^invalid_modification_catalogue$"):
            plan_event_modifications(SnapshotCandidate(events=()), [], received_at_utc_us=RECEIPT)

    def test_publication_helper_rejects_invalid_change_flags_and_versions(self):
        with self.assertRaisesRegex(ModificationError, "^invalid_publication_change$"):
            revise_publication(PublicationRevision(1, RECEIPT), received_at_utc_us=RECEIPT, changed=1)
        with self.assertRaisesRegex(ModificationError, "^invalid_publication_revision$"):
            revise_publication(PublicationRevision(0, RECEIPT), received_at_utc_us=RECEIPT, changed=True)

    def test_identity_keys_cannot_change_even_if_a_future_matcher_returns_bad_claim(self):
        before = state()
        source = SnapshotCandidate(events=(fixtures.event("Other title"),))
        bad = MatchPlan(source, (RowMatch(0, "matched", before.occurrence.event_id, "exact"),), (), ())
        with patch("otter.event_modifications.plan_event_matches", return_value=bad):
            with self.assertRaisesRegex(ModificationError, "^matching_identity_conflict$"):
                plan_event_modifications(source, (before,), received_at_utc_us=RECEIPT)

    def test_history_renderer_rejects_objects_without_a_valid_source_projection(self):
        for invalid in (None, replace(state(), absence_count=True), replace(state(), occurrence=None)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ModificationError, "^invalid_event_source_state$"):
                event_history_json(invalid)
