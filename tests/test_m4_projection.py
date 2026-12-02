"""Issue B: pure UTC projection and complete history validation, no serializer."""

import json
import os
import time
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from otter.calendar_projection import (
    CalendarProjectionError, EventChange, PublicationContext, format_location,
    project_calendar_event, utc_datetime,
)
from otter.normalization import utc_microseconds

UID = "12345678-1234-5678-9234-567812345678@otter.invalid"
RECEIPT = 1798761600000123
SOURCE = {"title": "Übung 🦦", "start_utc_us": 1798765200000000,
          "end_utc_us": 1798768800000000, "start_offset_seconds": 3600,
          "end_offset_seconds": 3600, "building": None, "room": None,
          "status": "present", "absence_count": 0, "revision": 1}


def encoded(state):
    return json.dumps(state, ensure_ascii=False)


def initial(state=None):
    state = dict(SOURCE if state is None else state)
    context = PublicationContext(UID, encoded(state), 1, RECEIPT, 1, RECEIPT, RECEIPT)
    return context, (EventChange(1, RECEIPT, "created", None, encoded(state)),)


def transition(context, changes, *, kinds=("modified",), receipt=None, revision=True, **fields):
    before = json.loads(context.current_json)
    after = {**before, **fields, "revision": before["revision"] + int(revision)}
    attempt = context.last_applied_attempt_no + 1
    receipt = context.last_applied_utc_us + 1_000_000 if receipt is None else receipt
    records = tuple(EventChange(attempt, receipt, kind, encoded(before), encoded(after)) for kind in kinds)
    context = replace(context, current_json=encoded(after), last_applied_attempt_no=attempt,
                      last_applied_utc_us=receipt,
                      last_modified_utc_us=receipt if revision else context.last_modified_utc_us)
    return context, changes + records


class ProjectionTests(unittest.TestCase):
    def test_creation_revision_zero_and_original_receipt_floored_to_seconds(self):
        value = project_calendar_event(*initial())
        self.assertEqual(value.uid, UID)
        self.assertEqual(value.summary, "Übung 🦦")
        self.assertEqual(value.sequence, 0)
        self.assertEqual(value.dtstamp, datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(value.last_modified, value.dtstamp)
        self.assertEqual(value.start_utc, datetime(2027, 1, 1, 1, tzinfo=timezone.utc))
        self.assertIsNone(value.location)

    def test_repeat_is_pure_immutable_and_does_not_read_clock_or_allocate(self):
        inputs = initial()
        with patch("time.time", side_effect=AssertionError("clock")), \
                patch("uuid.uuid4", side_effect=AssertionError("identity")):
            a, b = project_calendar_event(*inputs), project_calendar_event(*inputs)
        self.assertEqual(a, b)
        self.assertEqual(inputs, initial())
        with self.assertRaises(FrozenInstanceError):
            a.sequence = 9
        self.assertNotIn("Übung", repr(a))
        self.assertNotIn(UID, repr(a))
        self.assertNotIn("Übung", repr(inputs))

    def test_offsets_only_keep_all_published_fields_and_metadata(self):
        context, history = initial()
        original = project_calendar_event(context, history)
        context, history = transition(context, history, start_offset_seconds=7200, end_offset_seconds=7200)
        self.assertEqual(project_calendar_event(context, history), original)

    def test_completion_and_counter_only_history_keep_projection(self):
        context, history = initial()
        original = project_calendar_event(context, history)
        context, history = transition(context, history, kinds=("completed",), status="completed")
        context, history = transition(context, history, kinds=("completed",), revision=False)
        context, history = transition(context, history, kinds=("restored",), revision=False)
        self.assertEqual(project_calendar_event(context, history), original)

    def test_location_duration_multiple_changes_and_reversion_select_existing_revisions(self):
        context, history = initial()
        first = project_calendar_event(context, history)
        for expected, fields in enumerate((
                {"room": "Raum A101", "building": "B1"},
                {"end_utc_us": SOURCE["end_utc_us"] + 60_000_000},
                {"room": None, "building": None, "end_utc_us": SOURCE["end_utc_us"]}), 1):
            context, history = transition(context, history, **fields)
            value = project_calendar_event(context, history)
            self.assertEqual((value.uid, value.sequence), (UID, expected))
        self.assertEqual((value.summary, value.start_utc, value.end_utc, value.location),
                         (first.summary, first.start_utc, first.end_utc, first.location))
        self.assertGreater(value.dtstamp, first.dtstamp)

    def test_irrelevant_changes_leave_sequence_gaps_not_a_second_counter(self):
        context, history = initial()
        context, history = transition(context, history, start_offset_seconds=7200)
        context, history = transition(context, history, end_offset_seconds=7200)
        context, history = transition(context, history, room="A101")
        self.assertEqual(project_calendar_event(context, history).sequence, 3)

    def test_location_text_can_stay_identical_across_a_raw_field_change(self):
        context, history = initial({**SOURCE, "building": "B1"})
        old = project_calendar_event(context, history)
        context, history = transition(context, history, building=None, room="B1")
        self.assertEqual(project_calendar_event(context, history), old)

    def test_first_second_absence_removal_and_restoration(self):
        context, history = initial()
        context, history = transition(context, history, kinds=("cancelled",), status="cancelled", absence_count=1)
        cancelled = project_calendar_event(context, history)
        self.assertEqual((cancelled.summary, cancelled.sequence), ("Abgesagt: Übung 🦦", 1))
        context, history = transition(context, history, kinds=("absence",), revision=False, absence_count=2)
        self.assertEqual(project_calendar_event(context, history), cancelled)
        context, history = transition(context, history, kinds=("removed",), status="removed", absence_count=3)
        self.assertIsNone(project_calendar_event(context, history))
        context, history = transition(context, history, kinds=("restored",), status="present", absence_count=0)
        value = project_calendar_event(context, history)
        self.assertEqual((value.uid, value.summary, value.sequence), (UID, "Übung 🦦", 3))

    def test_same_observation_source_change_and_restore_increments_once(self):
        context, history = initial()
        context, history = transition(context, history, kinds=("cancelled",), status="cancelled", absence_count=1)
        context, history = transition(context, history, kinds=("modified", "restored"),
                                      status="present", absence_count=0, room="R")
        value = project_calendar_event(context, history)
        self.assertEqual((value.sequence, value.location), (2, "R"))

    def test_distinct_changes_with_equal_receipts_have_distinct_sequences(self):
        context, history = initial()
        previous = project_calendar_event(context, history)
        for number in range(1, 4):
            context, history = transition(context, history, receipt=RECEIPT, room=f"R{number}")
            value = project_calendar_event(context, history)
            self.assertEqual(value.dtstamp, previous.dtstamp)
            self.assertEqual(value.sequence, number)
            previous = value

    def test_prefix_and_unicode_source_information_are_preserved(self):
        context, history = initial({**SOURCE, "title": "Abgesagt: ÄÖÜ ß 🦦"})
        self.assertEqual(project_calendar_event(context, history).summary, "Abgesagt: ÄÖÜ ß 🦦")
        context, history = transition(context, history, kinds=("cancelled",), status="cancelled", absence_count=1)
        self.assertEqual(project_calendar_event(context, history).summary, "Abgesagt: Abgesagt: ÄÖÜ ß 🦦")

    def test_text_newlines_have_one_logical_representation(self):
        context, history = initial({**SOURCE, "room": "Raum A\r\nEtage 1"})
        value = project_calendar_event(context, history)
        self.assertEqual(value.location, "Raum A\nEtage 1")
        context, history = transition(context, history, room="Raum A\nEtage 1")
        self.assertEqual(project_calendar_event(context, history), value)

    def test_literal_location_fields_add_no_room_label(self):
        cases = ((None, None, None), ("B1", None, "B1"), (None, "A101", "A101"),
                 ("B1", "Raum A101", "B1, Raum A101"), ("B1", "A101", "B1, A101"),
                 (None, "Raum: A101", "Raum: A101"))
        for building, room, expected in cases:
            with self.subTest(building=building, room=room):
                self.assertEqual(format_location(building, room), expected)

    def test_cet_cest_ambiguous_offsets_and_transition_spanning_interval(self):
        for start, end, hours in (
                ("2027-03-28T01:30:00+01:00", "2027-03-28T03:30:00+02:00", 1),
                ("2027-10-31T02:30:00+02:00", "2027-10-31T02:30:00+01:00", 1),
                ("2027-01-01T10:00:00+01:00", "2027-01-01T11:00:00+01:00", 1),
                ("2027-07-01T10:00:00+02:00", "2027-07-01T11:00:00+02:00", 1)):
            start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
            state = {**SOURCE, "start_utc_us": utc_microseconds(start), "end_utc_us": utc_microseconds(end),
                     "start_offset_seconds": int(start.utcoffset().total_seconds()),
                     "end_offset_seconds": int(end.utcoffset().total_seconds())}
            value = project_calendar_event(*initial(state))
            self.assertEqual(value.start_utc, start.astimezone(timezone.utc))
            self.assertEqual(value.end_utc - value.start_utc, timedelta(hours=hours))

    def test_server_timezone_is_irrelevant(self):
        original_tz = os.environ.get("TZ")
        try:
            results = []
            for name in ("UTC", "Europe/Berlin", "Pacific/Honolulu"):
                os.environ["TZ"] = name
                time.tzset()
                results.append(project_calendar_event(*initial()))
            self.assertEqual(results, [results[0]] * 3)
        finally:
            if original_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original_tz
            time.tzset()

    def test_fractional_lecture_instants_rejected_but_receipts_supported(self):
        for field in ("start_utc_us", "end_utc_us"):
            with self.subTest(field=field), self.assertRaisesRegex(CalendarProjectionError, "^fractional_calendar_time$"):
                project_calendar_event(*initial({**SOURCE, field: SOURCE[field] + 1}))
        self.assertEqual(utc_datetime(-1, whole_seconds=False).microsecond, 999999)
        for value in (True, 1.0, "1", 10**30):
            with self.subTest(value=value), self.assertRaisesRegex(CalendarProjectionError, "^invalid_calendar_time$"):
                utc_datetime(value)

    def test_historical_fractional_end_can_be_corrected_without_rounding(self):
        context, history = initial({**SOURCE, "end_utc_us": SOURCE["end_utc_us"] + 123})
        context, history = transition(context, history, end_utc_us=SOURCE["end_utc_us"])
        self.assertEqual(project_calendar_event(context, history).end_utc.microsecond, 0)

    def test_sequence_limit_is_checked_without_wrapping(self):
        context, history = transition(*initial(), room="R")
        with patch("otter.calendar_projection.MAX_SEQUENCE", 0):
            with self.assertRaisesRegex(CalendarProjectionError, "^calendar_sequence_overflow$"):
                project_calendar_event(context, history)


class MalformedHistoryTests(unittest.TestCase):
    def rejected(self, context, history):
        with self.assertRaisesRegex(CalendarProjectionError, "^invalid_calendar_history$"):
            project_calendar_event(context, history)

    def test_empty_wrong_type_or_missing_creation(self):
        context, history = transition(*initial(), room="R")
        for changes in ((), list(history), history[1:]):
            with self.subTest(changes_type=type(changes)):
                self.rejected(context, changes)

    def test_malformed_extra_duplicate_keys_or_private_fields(self):
        context, history = initial()
        values = ("{", "[]", "[" * 2000 + "0" + "]" * 2000, '{"title":"secret","title":"second"}',
                  encoded({**SOURCE, "instructor_email": "PRIVATE-CANARY"}),
                  encoded({**SOURCE, "revision": True}))
        for value in values:
            with self.subTest(value=value):
                self.rejected(context, (replace(history[0], after_json=value),))

    def test_wrong_creation_revision_status_or_receipt(self):
        context, history = initial()
        for record in (replace(history[0], kind="modified"), replace(history[0], received_at_utc_us=RECEIPT+1),
                       replace(history[0], before_json=encoded(SOURCE)),
                       replace(history[0], after_json=encoded({**SOURCE, "revision": 2}))):
            self.rejected(context, (record,))

    def test_missing_intermediate_change_and_disconnected_before(self):
        context, history = transition(*initial(), room="R1")
        context, history = transition(context, history, room="R2")
        self.rejected(context, (history[0], history[2]))
        self.rejected(context, history[:-1] + (replace(history[-1], before_json=encoded(SOURCE)),))

    def test_current_state_or_modified_receipt_must_match_history(self):
        context, history = transition(*initial(), room="R")
        self.rejected(replace(context, current_json=encoded(SOURCE)), history)
        self.rejected(replace(context, last_modified_utc_us=RECEIPT), history)

    def test_duplicate_conflicting_or_reordered_observation_records(self):
        context, history = transition(*initial(), room="R")
        self.rejected(context, history + (history[-1],))
        self.rejected(context, tuple(reversed(history)))
        self.rejected(context, history + (replace(history[-1], kind="restored", after_json=encoded(SOURCE)),))
        self.rejected(context, history + (replace(history[-1], kind="restored", received_at_utc_us=RECEIPT),))

    def test_regressed_future_or_noninteger_history_receipt(self):
        context, history = transition(*initial(), room="R")
        for receipt in (RECEIPT - 1, context.last_applied_utc_us + 1, True, "secret"):
            self.rejected(context, history[:-1] + (replace(history[-1], received_at_utc_us=receipt),))

    def test_revision_jump_or_hidden_title_start_change(self):
        for fields in ({"title": "Other"}, {"start_utc_us": SOURCE["start_utc_us"] + 1_000_000}):
            context, history = transition(*initial(), **fields)
            self.rejected(context, history)
        context, history = transition(*initial(), room="R")
        after = json.loads(context.current_json)
        after["revision"] = 3
        self.rejected(replace(context, current_json=encoded(after)),
                      history[:-1] + (replace(history[-1], after_json=encoded(after)),))

    def test_invalid_kind_or_lifecycle_claim(self):
        context, history = transition(*initial(), room="R")
        for kind in ("secret", "created", "cancelled", "restored"):
            self.rejected(context, history[:-1] + (replace(history[-1], kind=kind),))

    def test_invalid_context_or_control_text_fails_without_exposing_values(self):
        context, history = initial()
        for changes in ({"uid": "PRIVATE-CANARY"}, {"first_attempt_no": True},
                        {"last_applied_attempt_no": 0}, {"last_modified_utc_us": RECEIPT - 1}):
            self.rejected(replace(context, **changes), history)
        with self.assertRaisesRegex(CalendarProjectionError, "^invalid_calendar_text$") as raised:
            project_calendar_event(*initial({**SOURCE, "title": "PRIVATE-CANARY\x00"}))
        self.assertNotIn("PRIVATE-CANARY", str(raised.exception))
