"""Issue #21: deterministic wire/semantic validation, no publication or CLI."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from icalendar import Calendar

from otter.calendar_projection import MAX_SEQUENCE, CalendarExportEvent
from otter.event_query import ICSExportFeed, read_ics_export_feed
from otter.icalendar_output import (
    CALENDAR_PROPERTIES, REQUIRED_EVENT_PROPERTIES,
    CalendarSerializationError, serialize_calendar, validate_calendar,
)

from test_m3_sync import SyncFixture, event as source_event

START = datetime(2027, 1, 1, 9, tzinfo=timezone.utc)
STAMP = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def lecture(**fields):
    return replace(CalendarExportEvent("test@otter.invalid", "Lecture", START,
        START + timedelta(hours=1), None, 0, STAMP, STAMP), **fields)


def output(*events):
    return serialize_calendar(ICSExportFeed(tuple(events or (lecture(),)), 1))


class SerializationTests(unittest.TestCase):
    def test_exact_calendar_and_event_structure_required_fields_and_order(self):
        expected = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//OTTER//Timetable Calendar 1//DE\r\n"
            "CALSCALE:GREGORIAN\r\nBEGIN:VEVENT\r\nSUMMARY:Lecture\r\nDTSTART:20270101T090000Z\r\n"
            "DTEND:20270101T100000Z\r\nDTSTAMP:20261201T120000Z\r\nUID:test@otter.invalid\r\n"
            "SEQUENCE:0\r\nLAST-MODIFIED:20261201T120000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ).encode()
        self.assertEqual(output(), expected)
        parsed = Calendar.from_ical(expected)
        self.assertEqual(set(parsed), set(CALENDAR_PROPERTIES))
        self.assertEqual(set(parsed.subcomponents[0]), REQUIRED_EVENT_PROPERTIES)
        self.assertEqual(validate_calendar(expected).safe_summary(), {
            "profile_version": 1, "event_count": 1, "empty": False,
            "strict_rfc5545": True, "warning": None})

    def test_unicode_and_all_text_escapes_round_trip_exactly(self):
        text = "ÄÖÜ äöü ß 🦦 日本語, Semikolon; Backslash\\\nColon: Ende"
        data = output(lecture(summary=text, location="B1, Raum A; Ebene\\2\noben"))
        actual = validate_calendar(data).events[0]
        self.assertEqual(actual.summary, text)
        self.assertEqual(actual.location, "B1, Raum A; Ebene\\2\noben")
        self.assertIn("ÄÖÜ".encode(), data)
        self.assertIn(b"\\,", data)
        self.assertIn(b"\\;", data)
        self.assertIn(b"\\\\", data)
        self.assertIn(b"\\n", data)
        self.assertEqual(data.count(b"BEGIN:VEVENT"), 1)

    def test_literal_backslash_n_differs_from_a_line_break(self):
        a = validate_calendar(output(lecture(summary=r"literal\ntext"))).events[0]
        b = validate_calendar(output(lecture(summary="literal\ntext"))).events[0]
        self.assertEqual(a.summary, r"literal\ntext")
        self.assertEqual(b.summary, "literal\ntext")
        self.assertNotEqual(a, b)

    def test_cr_and_crlf_text_normalize_without_property_injection(self):
        value = "First\r\nATTENDEE:mailto:synthetic@example.invalid\rLast"
        data = output(lecture(summary=value))
        parsed = Calendar.from_ical(data).subcomponents[0]
        self.assertEqual(str(parsed["SUMMARY"]), value.replace("\r\n", "\n").replace("\r", "\n"))
        self.assertNotIn("ATTENDEE", parsed)
        self.assertNotIn(b"\r\nATTENDEE:", data)

    def test_folding_respects_octets_and_multibyte_character_boundaries(self):
        for prefix in range(60, 78):
            text = "A" * prefix + "🦦ä" * 50 + ",;\\\nEnd"
            data = output(lecture(summary=text))
            physical = data.split(b"\r\n")[:-1]
            self.assertTrue(any(line.startswith(b" ") for line in physical))
            self.assertTrue(all(0 < len(line) <= 75 for line in physical))
            for line in physical:
                line.decode("utf-8")
            self.assertEqual(validate_calendar(data).events[0].summary, text)

    def test_crlf_only_and_final_terminator_without_bom(self):
        data = output()
        self.assertTrue(data.endswith(b"\r\n"))
        self.assertNotIn(b"\r", data.replace(b"\r\n", b""))
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        self.assertFalse(data.startswith(b"\xef\xbb\xbf"))

    def test_optional_location_preserves_original_labels_or_is_omitted(self):
        for location in (None, "A101", "Raum A101", "B1", "B1, Raum A101"):
            with self.subTest(location=location):
                data = output(lecture(location=location))
                value = validate_calendar(data).events[0]
                self.assertEqual(value.location, location)
                self.assertEqual(b"LOCATION:" in data, location is not None)

    def test_empty_exception_is_parseable_explicit_and_never_a_dummy_event(self):
        data = serialize_calendar(ICSExportFeed((), 1))
        self.assertEqual(Calendar.from_ical(data).subcomponents, [])
        self.assertNotIn(b"VEVENT", data)
        with self.assertRaisesRegex(CalendarSerializationError, "^calendar_empty_requires_opt_in$"):
            validate_calendar(data)
        value = validate_calendar(data, allow_empty=True, expected_events=())
        self.assertEqual(value.safe_summary(), {"profile_version": 1, "event_count": 0,
                         "empty": True, "strict_rfc5545": False, "warning": "empty_calendar_exception"})

    def test_generation_and_input_iteration_order_do_not_change_bytes(self):
        events = (lecture(uid="z@otter.invalid"), lecture(uid="a@otter.invalid"),
                  lecture(uid="earlier@otter.invalid", start_utc=START-timedelta(days=1), end_utc=START))
        a = serialize_calendar(ICSExportFeed(events, 1))
        b = serialize_calendar(ICSExportFeed(tuple(reversed(events)), 100))
        self.assertEqual(a, b)
        self.assertEqual([e.uid for e in validate_calendar(a).events],
                         ["earlier@otter.invalid", "a@otter.invalid", "z@otter.invalid"])

    def test_many_folded_events_preserve_count_order_and_values(self):
        events = tuple(lecture(uid=f"event-{i:04d}@otter.invalid", summary="Übung 🦦"*30,
                               location="B1, Raum A101") for i in reversed(range(512)))
        data = serialize_calendar(ICSExportFeed(events, 1))
        result = validate_calendar(data)
        self.assertEqual(len(result.events), 512)
        self.assertEqual(result.events, tuple(reversed(events)))

    def test_utc_values_are_written_without_floating_times_or_timezone_components(self):
        for date in (datetime(2027, 3, 28, 0, 30, tzinfo=timezone.utc),
                     datetime(2027, 10, 31, 0, 30, tzinfo=timezone.utc)):
            value = lecture(start_utc=date, end_utc=date+timedelta(hours=1))
            data = output(value)
            self.assertEqual(validate_calendar(data).events[0], value)
            self.assertNotIn(b"TZID", data)
            self.assertNotIn(b"VTIMEZONE", data)

    def test_four_digit_year_boundaries_are_not_platform_strftime_dependent(self):
        for year in (1, 99, 999, 9999):
            start = datetime(year, 1, 1, tzinfo=timezone.utc)
            value = lecture(start_utc=start, end_utc=start+timedelta(hours=1))
            self.assertEqual(validate_calendar(output(value)).events[0], value)

    def test_no_clock_identity_allocation_network_or_file_access(self):
        feed = ICSExportFeed((lecture(),), 1)
        with patch("time.time", side_effect=AssertionError("clock")), \
                patch("uuid.uuid4", side_effect=AssertionError("identity")), \
                patch("socket.create_connection", side_effect=AssertionError("network")), \
                patch("builtins.open", side_effect=AssertionError("file")), \
                patch.object(Path, "open", side_effect=AssertionError("path")):
            a, b = serialize_calendar(feed), serialize_calendar(feed)
        self.assertEqual(a, b)

    def test_deterministic_across_process_hash_seed_and_host_timezone(self):
        code = """
import hashlib,os,time
from datetime import datetime,timedelta,timezone
from otter.calendar_projection import CalendarExportEvent
from otter.event_query import ICSExportFeed
from otter.icalendar_output import serialize_calendar
time.tzset()
start=datetime(2027,1,1,tzinfo=timezone.utc)
events=tuple(CalendarExportEvent(uid,'Übung 🦦',start,start+timedelta(hours=1),None,0,start,start)
             for uid in {'z@otter.invalid','a@otter.invalid','m@otter.invalid'})
print(hashlib.sha256(serialize_calendar(ICSExportFeed(events,1))).hexdigest())
"""
        digests = []
        for seed, zone in (("1", "UTC"), ("2", "Europe/Berlin"), ("99", "Pacific/Honolulu")):
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                    timeout=15, env={**os.environ, "PYTHONHASHSEED": seed, "TZ": zone})
            self.assertEqual(result.returncode, 0, result.stderr)
            digests.append(result.stdout.strip())
        self.assertEqual(digests, [digests[0]] * 3)

    def test_only_approved_fields_are_serialized_not_extra_source_metadata(self):
        @dataclass(frozen=True, slots=True, repr=False)
        class PrivateEvent(CalendarExportEvent):
            instructor_email: str = "PRIVATE-EMAIL-CANARY"
            person_id: str = "PRIVATE-PERSON-CANARY"
            group: str = "PRIVATE-GROUP-CANARY"
        original = lecture()
        value = PrivateEvent(**{name: getattr(original, name) for name in (
            "uid", "summary", "start_utc", "end_utc", "location", "sequence", "dtstamp", "last_modified")})
        data = output(value)
        self.assertNotIn(b"PRIVATE-", data)
        parsed = Calendar.from_ical(data)
        self.assertEqual(set(parsed.subcomponents[0]), REQUIRED_EVENT_PROPERTIES)
        self.assertNotIn("Lecture", repr(validate_calendar(data)))
        self.assertNotIn("test@otter.invalid", json.dumps(validate_calendar(data).safe_summary()))

    def test_existing_file_is_untouched_by_serialization_failure(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "calendar.ics"
            path.write_bytes(output())
            before = path.read_bytes(), path.stat().st_mtime_ns
            with self.assertRaises(CalendarSerializationError):
                output(lecture(end_utc=START-timedelta(hours=1)))
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_parsed_values_must_match_expected_source_projection(self):
        with self.assertRaisesRegex(CalendarSerializationError, "^calendar_content_mismatch$"):
            validate_calendar(output(), expected_events=(lecture(summary="Other"),))


class InvalidInputTests(unittest.TestCase):
    def test_duplicate_uid_is_rejected_even_when_times_differ(self):
        with self.assertRaisesRegex(CalendarSerializationError, "^duplicate_calendar_uid$"):
            output(lecture(), lecture(start_utc=START-timedelta(days=1)))

    def test_unsupported_feed_contracts_and_readiness_are_rejected(self):
        for value in (None, (), ICSExportFeed((), 0), ICSExportFeed((), True), ICSExportFeed([], 1)):
            with self.subTest(value_type=type(value)), self.assertRaises(CalendarSerializationError):
                serialize_calendar(value)
        feed = ICSExportFeed((lecture(),), 1)
        object.__setattr__(feed, "projection_version", 2)
        with self.assertRaisesRegex(CalendarSerializationError, "^unsupported_calendar_contract$"):
            serialize_calendar(feed)
        object.__setattr__(feed, "projection_version", True)
        with self.assertRaises(CalendarSerializationError):
            serialize_calendar(feed)

    def test_naive_non_utc_and_fractional_instants_are_not_silently_converted(self):
        for name in ("start_utc", "end_utc", "dtstamp", "last_modified"):
            for value in (START.replace(tzinfo=None), START.replace(microsecond=1),
                          START.astimezone(timezone(timedelta(hours=1))), "20270101T090000Z"):
                with self.subTest(field=name), self.assertRaisesRegex(
                        CalendarSerializationError, "^invalid_calendar_time$"):
                    output(lecture(**{name: value}))

    def test_invalid_interval_sequence_or_revision_timestamps(self):
        for changes in ({"end_utc": START}, {"end_utc": START-timedelta(seconds=1)},
                        {"sequence": -1}, {"sequence": True}, {"sequence": MAX_SEQUENCE+1},
                        {"sequence": "0"}, {"last_modified": STAMP+timedelta(seconds=1)}):
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    CalendarSerializationError, "^invalid_calendar_event$"):
                output(lecture(**changes))

    def test_empty_or_invalid_text_is_rejected_instead_of_dropped(self):
        for field in ("uid", "summary", "location"):
            for value in ("", " ", "PRIVATE-CANARY\x00", "PRIVATE-CANARY\x7f", "\ud800", 7):
                with self.subTest(field=field), self.assertRaisesRegex(
                        CalendarSerializationError, "^invalid_calendar_text$") as raised:
                    output(lecture(**{field: value}))
                self.assertNotIn("PRIVATE-CANARY", str(raised.exception))
        with self.assertRaises(CalendarSerializationError):
            output(lecture(uid="UID\nINJECTION"))

    def test_parser_exceptions_are_fixed_and_do_not_leak_private_data(self):
        data = output_before_parser_patch()
        with patch.object(Calendar, "from_ical", side_effect=ValueError("PRIVATE-CANARY")):
            with self.assertRaisesRegex(CalendarSerializationError, "^calendar_parse_failed$") as raised:
                validate_calendar(data)
        self.assertNotIn("PRIVATE-CANARY", str(raised.exception))

    def test_serializer_library_failure_or_wrong_output_is_not_returned(self):
        good = output(lecture(summary="Wrong"))
        for returned in (b"broken", good):
            with patch.object(Calendar, "to_ical", return_value=returned):
                with self.assertRaises(CalendarSerializationError):
                    output()
        with patch.object(Calendar, "to_ical", side_effect=RuntimeError("PRIVATE-CANARY")):
            with self.assertRaisesRegex(CalendarSerializationError, "^calendar_serialization_failed$"):
                output()


def output_before_parser_patch():
    # Literal independent fixture, so generating it does not call the mocked parser.
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//OTTER//Timetable Calendar 1//DE\r\n"
            "CALSCALE:GREGORIAN\r\nBEGIN:VEVENT\r\nUID:test@otter.invalid\r\nSUMMARY:Lecture\r\n"
            "DTSTART:20270101T090000Z\r\nDTEND:20270101T100000Z\r\nDTSTAMP:20261201T120000Z\r\n"
            "LAST-MODIFIED:20261201T120000Z\r\nSEQUENCE:0\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n").encode()


class WireValidationTests(unittest.TestCase):
    def reject(self, data):
        with self.assertRaises(CalendarSerializationError):
            validate_calendar(data)

    def test_invalid_wire_encoding_line_endings_lengths_and_continuations(self):
        data = output()
        for value in (data.decode(), Path("PRIVATE-PATH"), b"", b"\xef\xbb\xbf"+data,
                      data.rstrip(), data.replace(b"\r\n", b"\n"),
                      data.replace(b"SUMMARY:Lecture", b"SUMMARY:\xff"),
                      data.replace(b"SUMMARY:Lecture", b"SUMMARY:"+b"X"*76),
                      b" "+data, data.replace(b"SUMMARY:Lecture", b"SUMMARY:A\x00"),
                      data.replace(b"SUMMARY:Lecture", b"SUMMARY:A\rB"),
                      data.replace(b"SUMMARY:Lecture", b"SUMMARY:A\r\n\r\nB")):
            with self.subTest(value_type=type(value)):
                self.reject(value)

    def test_utf8_character_split_by_fold_is_rejected_even_if_unfolding_would_repair_it(self):
        self.reject(output().replace(b"SUMMARY:Lecture", b"SUMMARY:\xc3\r\n \xa4"))

    def test_duplicate_uids_and_unsorted_wire_events_are_rejected(self):
        data = output(lecture(uid="a@otter.invalid"), lecture(uid="b@otter.invalid"))
        self.reject(data.replace(b"UID:b@otter.invalid", b"UID:a@otter.invalid"))
        swapped = data.replace(b"UID:a@otter.invalid", b"UID:z@otter.invalid")
        self.reject(swapped)

    def test_tab_continuation_and_uppercase_newline_escape_are_unfolded(self):
        data = output().replace(b"SUMMARY:Lecture", b"SUMMARY:First\\N\r\n\tLast")
        self.assertEqual(validate_calendar(data).events[0].summary, "First\nLast")

    def test_unknown_parameters_private_properties_and_components_are_rejected(self):
        data = output()
        for name in ("ATTENDEE", "ORGANIZER", "DESCRIPTION", "STATUS", "X-PRIVATE", "URL"):
            self.reject(data.replace(b"END:VEVENT", name.encode()+b":PRIVATE-CANARY\r\nEND:VEVENT"))
        for name in ("METHOD", "X-WR-CALNAME", "X-GENERATION"):
            self.reject(data.replace(b"BEGIN:VEVENT", name.encode()+b":PRIVATE-CANARY\r\nBEGIN:VEVENT"))
        self.reject(data.replace(b"SUMMARY:", b"SUMMARY;LANGUAGE=de:"))
        self.reject(data.replace(b"DTSTART:", b"DTSTART;TZID=Europe/Berlin:"))
        self.reject(data.replace(b"END:VEVENT", b"BEGIN:VALARM\r\nEND:VALARM\r\nEND:VEVENT"))

    def test_duplicate_missing_and_wrong_calendar_or_event_properties(self):
        data = output()
        for name in ("VERSION", "PRODID", "CALSCALE", *sorted(REQUIRED_EVENT_PROPERTIES)):
            lines = data.split(b"\r\n")
            index = next(i for i, line in enumerate(lines) if line.startswith(name.encode()+b":"))
            self.reject(b"\r\n".join(lines[:index]+lines[index+1:]))
            self.reject(b"\r\n".join(lines[:index]+[lines[index]]+lines[index:]))
        self.reject(data.replace(b"VERSION:2.0", b"VERSION:1.0"))
        self.reject(data.replace(b"CALSCALE:GREGORIAN", b"CALSCALE:OTHER"))
        self.reject(data.replace(b"PRODID:-//OTTER", b"PRODID:-//OTHER"))

    def test_incomplete_nested_multiple_calendars_and_trailing_content(self):
        data = output()
        for value in (data+data, data+b"garbage\r\n", data.replace(b"END:VEVENT\r\n", b""),
                      data.replace(b"BEGIN:VEVENT", b"BEGIN:VEVENT\r\nBEGIN:VEVENT"),
                      data.replace(b"BEGIN:VEVENT", b"END:VEVENT"),
                      data.replace(b"END:VCALENDAR", b"END:VCALENDAR\r\nEND:VCALENDAR")):
            self.reject(value)

    def test_unescaped_delimiters_and_unknown_backslash_escapes(self):
        for value in (b"A,B", b"A;B", b"A\\qB", b"A\\", b"A\\:B"):
            self.reject(output().replace(b"SUMMARY:Lecture", b"SUMMARY:"+value))
        self.assertEqual(validate_calendar(output().replace(b"SUMMARY:Lecture", b"SUMMARY:A:B")).events[0].summary, "A:B")

    def test_invalid_dates_offsets_floating_values_and_sequence(self):
        data = output()
        for value in (b"20270101T090000", b"20270101", b"20270101T090000+0100",
                      b"20270101T090000.1Z", b"20270230T090000Z", b"20270101T090060Z"):
            self.reject(data.replace(b"DTSTART:20270101T090000Z", b"DTSTART:"+value))
        for value in (b"-1", b"+1", b"01", b"2147483648", b"0.1", b"true"):
            self.reject(data.replace(b"SEQUENCE:0", b"SEQUENCE:"+value))
        self.reject(data.replace(b"DTEND:20270101T100000Z", b"DTEND:20270101T080000Z"))
        self.reject(data.replace(b"LAST-MODIFIED:20261201T120000Z", b"LAST-MODIFIED:20261201T120001Z"))

    def test_empty_location_is_invalid_and_empty_opt_in_cannot_bypass_other_validation(self):
        self.reject(output().replace(b"END:VEVENT", b"LOCATION:\r\nEND:VEVENT"))
        empty = serialize_calendar(ICSExportFeed((), 1))
        with self.assertRaises(CalendarSerializationError):
            validate_calendar(empty.replace(b"VERSION:2.0", b"VERSION:1.0"), allow_empty=True)
        with self.assertRaises(CalendarSerializationError):
            validate_calendar(empty, allow_empty="yes")

    def test_parser_semantics_are_compared_with_wire_semantics(self):
        data = output()
        parsed = Calendar.from_ical(data)
        parsed.subcomponents[0]["SUMMARY"] = "Changed"
        with patch.object(Calendar, "from_ical", return_value=parsed):
            with self.assertRaisesRegex(CalendarSerializationError, "^calendar_content_mismatch$"):
                validate_calendar(data)


class QuerySerializationTests(SyncFixture):
    def test_real_disposable_m3_feed_serializes_offline_and_keeps_database_unchanged(self):
        self.live([source_event("Übung 🦦", room="Raum A101", building="B1")])
        self.syncer.sync()
        feed = read_ics_export_feed(self.directory)
        path = self.directory / "otter.sqlite3"
        before = path.read_bytes(), path.stat().st_mtime_ns
        data = serialize_calendar(feed)
        self.assertEqual(validate_calendar(data).events, feed.events)
        self.assertEqual(validate_calendar(data).events[0].location, "B1, Raum A101")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_unchanged_new_sync_generation_does_not_change_ics_bytes(self):
        self.live()
        self.syncer.sync()
        first = serialize_calendar(read_ics_export_feed(self.directory))
        self.live()
        self.syncer.sync()
        second = serialize_calendar(read_ics_export_feed(self.directory))
        self.assertEqual(hashlib.sha256(first).digest(), hashlib.sha256(second).digest())
