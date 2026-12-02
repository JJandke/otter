"""Issue #25: independent decoding, wire checks and 10,000-event exercise.

No live client/network claims. vobject is mandatory in the test group: a missing
test dependency is an import failure, not a silently skipped interoperability test.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import astuple, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import vobject
from icalendar import Calendar

from otter.calendar_export import export_calendar
from otter.event_query import ICSExportFeed, read_ics_export_feed
from otter.icalendar_output import CalendarSerializationError, serialize_calendar, validate_calendar
from otter.normalization import normalize_event

from m4_interop_fixtures import client_feeds, lecture, write_fixtures
from test_m3_sync import SyncFixture, event


def vobject_values(data):
    # No production parser/validator or icalendar decoding is used here.
    calendars = list(vobject.readComponents(data.decode("utf-8"), validate=True))
    if len(calendars) != 1 or calendars[0].name != "VCALENDAR":
        raise AssertionError("Expected one calendar")
    result = []
    for component in calendars[0].contents.get("vevent", []):
        get = lambda key: component.contents[key][0].value
        result.append((get("uid"), get("summary"), get("dtstart"), get("dtend"),
                       get("location") if "location" in component.contents else None,
                       int(get("sequence")), get("dtstamp"), get("last-modified")))
    return tuple(result)


def icalendar_values(data):
    return tuple((str(e["UID"]), str(e["SUMMARY"]), e["DTSTART"].dt, e["DTEND"].dt,
                  str(e["LOCATION"]) if "LOCATION" in e else None, int(e["SEQUENCE"]),
                  e["DTSTAMP"].dt, e["LAST-MODIFIED"].dt)
                 for e in Calendar.from_ical(data).subcomponents)


def expected_values(feed):
    return tuple(astuple(e) for e in sorted(feed.events, key=lambda e: (e.start_utc, e.end_utc, e.uid)))


class IndependentCalendarTests(unittest.TestCase):
    def assert_decoded(self, feed):
        data = serialize_calendar(feed)
        expected = expected_values(feed)
        self.assertEqual(vobject_values(data), expected)
        self.assertEqual(icalendar_values(data), expected)
        return data

    def test_calendar_metadata_and_single_event_required_native_properties(self):
        feed = ICSExportFeed((lecture(),), 1)
        data = self.assert_decoded(feed)
        parsed = vobject.readOne(data.decode(), validate=True)
        self.assertEqual(parsed.version.value, "2.0")
        self.assertEqual(parsed.prodid.value, "-//OTTER//Timetable Calendar 1//DE")
        self.assertEqual(parsed.calscale.value, "GREGORIAN")
        self.assertEqual(set(parsed.contents), {"version", "prodid", "calscale", "vevent"})
        self.assertEqual(set(parsed.vevent.contents), {"uid", "summary", "dtstart", "dtend",
                          "dtstamp", "sequence", "last-modified"})
        for key in ("dtstart", "dtend", "dtstamp", "last-modified"):
            line = parsed.vevent.contents[key][0]
            self.assertEqual(line.value.utcoffset(), timedelta(0))
            self.assertEqual(line.params, {})

    def test_all_client_fixtures_decode_same_semantics_with_both_parsers(self):
        for name, feed in client_feeds().items():
            with self.subTest(name=name):
                self.assert_decoded(feed)

    def test_unicode_text_escaping_and_linebreak_variants(self):
        for text in ("ÄÖÜ äöü ß 🦦 Ελληνικά 中文", "a,b;c\\d\ne", "x\r\ny\rz\nt",
                     "\\n is literal, newline follows:\nnext", "line\nATTENDEE:injected@example.invalid"):
            with self.subTest(text=text):
                canonical = text.replace("\r\n", "\n").replace("\r", "\n")
                data = serialize_calendar(ICSExportFeed((lecture(summary=text, location=text),), 1))
                expected = expected_values(ICSExportFeed((lecture(summary=canonical, location=canonical),), 1))
                self.assertEqual(vobject_values(data), expected)
                self.assertEqual(icalendar_values(data), expected)
                self.assertNotIn(b"\r\nATTENDEE:", data)

    def test_utf8_physical_lines_crlf_and_75_octet_folding_independently(self):
        for width in range(60, 84):
            source = lecture(summary="a"*width + "Ü🦦"*50 + ",;\\\nEnd",
                             location="Raum Ä, "*25)
            data = self.assert_decoded(ICSExportFeed((source,), 1))
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(data.endswith(b"\r\n"))
            self.assertNotIn(b"\r", data.replace(b"\r\n", b""))
            self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
            lines = data.split(b"\r\n")[:-1]
            self.assertTrue(any(line.startswith(b" ") for line in lines))
            for line in lines:
                self.assertLessEqual(len(line), 75)
                self.assertGreater(len(line), 0)
                line.decode("utf-8")  # A fold may not split a Unicode code point.
            unfolded = re.sub(br"\r\n[ \t]", b"", data)
            self.assertIn(b"\\,", unfolded)
            self.assertIn(b"\\;", unfolded)
            self.assertIn(b"\\\\", unfolded)
            self.assertIn(b"\\n", unfolded)

    def test_optional_location_shapes_and_labels(self):
        for location in (None, "Gebäude B", "Raum A101", "Gebäude B, Raum A101", "Room A101"):
            with self.subTest(location=location):
                data = self.assert_decoded(ICSExportFeed((lecture(location=location),), 1))
                self.assertEqual(b"\r\nLOCATION:" in data, location is not None)

    def test_empty_exception_is_parseable_but_needs_explicit_profile_opt_in(self):
        data = self.assert_decoded(ICSExportFeed((), 1))
        self.assertNotIn(b"BEGIN:VEVENT", data)
        with self.assertRaisesRegex(CalendarSerializationError, "calendar_empty_requires_opt_in"):
            validate_calendar(data)
        report = validate_calendar(data, allow_empty=True).safe_summary()
        self.assertEqual((report["empty"], report["strict_rfc5545"], report["warning"]),
                         (True, False, "empty_calendar_exception"))
        # A parser accepting this envelope does not establish strict RFC conformance.

    def test_independent_serialization_round_trip_preserves_values_not_wire_order(self):
        for name, feed in client_feeds().items():
            with self.subTest(name=name):
                data = serialize_calendar(feed)
                independent = vobject.readOne(data.decode()).serialize(validate=True).encode("utf-8")
                self.assertEqual(vobject_values(independent), expected_values(feed))
                self.assertEqual(icalendar_values(independent), expected_values(feed))

    def test_order_and_identity_are_deterministic_for_equal_instants(self):
        events = tuple(lecture(uid=f"{i:03d}@otter.invalid") for i in reversed(range(30)))
        data = self.assert_decoded(ICSExportFeed(events, 1))
        self.assertEqual(data, serialize_calendar(ICSExportFeed(tuple(reversed(events)), 100)))
        self.assertEqual([row[0] for row in vobject_values(data)], sorted(e.uid for e in events))

    def test_sequence_and_modification_timestamps_survive_independent_reserialization(self):
        for sequence in (0, 1, 25, 2147483647):
            with self.subTest(sequence=sequence):
                source = replace(lecture(), sequence=sequence)  # Keep a valid ordinary timestamp.
                data = self.assert_decoded(ICSExportFeed((source,), 1))
                rewritten = vobject.readOne(data.decode()).serialize().encode()
                self.assertEqual(vobject_values(rewritten), (astuple(source),))

    def test_10000_events_have_no_row_loss_deterministic_order_and_independent_values(self):
        events = tuple(lecture(uid=f"large-{i:05d}@otter.invalid", summary=f"Übung {i}",
                       location="Gebäude B, Raum A101" if i % 3 == 0 else None,
                       start=datetime(2027, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i // 3))
                       for i in reversed(range(10000)))
        feed = ICSExportFeed(events, 1)
        started = time.perf_counter()
        data = serialize_calendar(feed)
        serialized = time.perf_counter()
        self.assertEqual(data, serialize_calendar(ICSExportFeed(tuple(reversed(events)), 99)))
        self.assertEqual(vobject_values(data), expected_values(feed))
        self.assertEqual(icalendar_values(data), expected_values(feed))
        self.assertEqual(len(validate_calendar(data).events), 10000)
        ended = time.perf_counter()
        print(json.dumps({"check": "m4_10000_events", "event_count": 10000, "byte_count": len(data),
                          "sha256": hashlib.sha256(data).hexdigest(),
                          "serialization_seconds": round(serialized-started, 3),
                          "total_seconds": round(ended-started, 3)}, sort_keys=True), flush=True)
        # Record cost without a machine-dependent performance assertion.

    def test_malformed_structure_and_duplicate_required_properties_are_rejected(self):
        good = serialize_calendar(ICSExportFeed((lecture(),), 1))
        cases = {
            "missing-end": good.replace(b"END:VCALENDAR\r\n", b""),
            "nested-event": good.replace(b"BEGIN:VEVENT\r\n", b"BEGIN:VEVENT\r\nBEGIN:VEVENT\r\n"),
            "multiple-calendars": good + good,
            "duplicate-version": good.replace(b"VERSION:2.0\r\n", b"VERSION:2.0\r\nVERSION:2.0\r\n"),
            "duplicate-uid-property": good.replace(b"UID:single@otter.invalid", b"UID:single@otter.invalid\r\nUID:other@otter.invalid"),
            "missing-uid": re.sub(br"UID:[^\r]*\r\n", b"", good),
            "wrong-version": good.replace(b"VERSION:2.0", b"VERSION:1.0"),
            "missing-dtstamp": re.sub(br"DTSTAMP:[^\r]*\r\n", b"", good),
            "alarm": good.replace(b"END:VEVENT", b"BEGIN:VALARM\r\nEND:VALARM\r\nEND:VEVENT"),
        }
        for name, data in cases.items():
            with self.subTest(name=name), self.assertRaises(CalendarSerializationError):
                validate_calendar(data)

    def test_private_properties_and_unapproved_semantics_fail_even_if_parser_accepts(self):
        good = serialize_calendar(ICSExportFeed((lecture(),), 1))
        for name, value in (("ATTENDEE", "mailto:PRIVATE@example.invalid"), ("ORGANIZER", "PRIVATE"),
                            ("DESCRIPTION", "PRIVATE-INSTRUCTOR"), ("X-SOURCE-ID", "PRIVATE-ID"),
                            ("STATUS", "CANCELLED"), ("RRULE", "FREQ=DAILY")):
            data = good.replace(b"END:VEVENT", f"{name}:{value}\r\nEND:VEVENT".encode())
            with self.subTest(name=name), self.assertRaises(CalendarSerializationError):
                validate_calendar(data)
        for key in (b"METHOD:PUBLISH", b"X-WR-CALNAME:PRIVATE"):
            data = good.replace(b"BEGIN:VEVENT", key + b"\r\nBEGIN:VEVENT")
            with self.subTest(key=key), self.assertRaises(CalendarSerializationError):
                validate_calendar(data)
        permissive = good.replace(b"END:VEVENT", b"DESCRIPTION:PRIVATE\r\nEND:VEVENT")
        self.assertEqual(vobject.readOne(permissive.decode()).vevent.description.value, "PRIVATE")

    def test_bad_wire_escaping_and_non_utc_values_are_rejected(self):
        good = serialize_calendar(ICSExportFeed((lecture(summary="Lecture"),), 1))
        cases = [good.replace(b"\r\n", b"\n"), b"\xef\xbb\xbf" + good,
                 good.replace(b"SUMMARY:Lecture", b"SUMMARY:a,b;c"),
                 good.replace(b"SUMMARY:Lecture", b"SUMMARY:bad\\q"),
                 good.replace(b"SUMMARY:Lecture", b"SUMMARY:" + b"a"*80),
                 good.replace(b"SUMMARY:Lecture", b"SUMMARY:\xc3\r\n \x9c"),
                 good.replace(b"DTSTART:20270115T090000Z", b"DTSTART:20270115T090000"),
                 good.replace(b"DTSTART:20270115T090000Z", b"DTSTART:20270115T090000.1Z"),
                 good.replace(b"DTEND:20270115T100000Z", b"DTEND:20270115T100000.1Z"),
                 good.replace(b"DTSTART:20270115T090000Z", b"DTSTART;TZID=Europe/Berlin:20270115T090000"),
                 good.replace(b"DTEND:20270115T100000Z", b"DTEND:20270115T080000Z"),
                 good.replace(b"SEQUENCE:0", b"SEQUENCE:-1")]
        for index, data in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(CalendarSerializationError):
                validate_calendar(data)

    def test_duplicate_uids_and_wrong_event_order_are_rejected(self):
        first, second = lecture(uid="a@otter.invalid"), lecture(uid="b@otter.invalid")
        good = serialize_calendar(ICSExportFeed((first, second), 1))
        duplicate = good.replace(b"UID:b@otter.invalid", b"UID:a@otter.invalid")
        wrong_order = good.replace(b"UID:a@otter.invalid", b"UID:z@otter.invalid")
        for data in (duplicate, wrong_order):
            with self.assertRaises(CalendarSerializationError):
                validate_calendar(data)


class IndependentPipelineTests(SyncFixture):
    def exported(self):
        output = self.root / "publication"
        output.mkdir(mode=0o700, exist_ok=True)
        path = output / "calendar.ics"
        export_calendar(self.directory, path)
        feed = read_ics_export_feed(self.directory)
        data = path.read_bytes()
        self.assertEqual(vobject_values(data), expected_values(feed))
        self.assertEqual(icalendar_values(data), expected_values(feed))
        return data, vobject_values(data)

    def test_cancellation_removal_restoration_and_completed_history_through_real_store(self):
        past = event("Historische Übung", day=-100)
        current = event("Übung", room="Raum A101")
        self.live([past, current])
        self.syncer.sync()
        original_bytes, original = self.exported()
        uid = next(row[0] for row in original if row[1] == "Übung")
        for absence in range(1, 4):
            self.now += timedelta(seconds=1)
            self.live([past])
            self.syncer.sync()
            data, rows = self.exported()
            self.assertIn(next(row for row in original if row[1] == past.title), rows)
            if absence < 3:
                self.assertEqual(next(row[1] for row in rows if row[0] == uid), "Abgesagt: Übung")
                if absence == 1:
                    warning = data
                else:
                    self.assertEqual(data, warning)
            else:
                self.assertNotIn(uid, {row[0] for row in rows})
        self.now += timedelta(seconds=1)
        self.live([past, replace(current, room="Raum A102")])
        self.syncer.sync()
        restored_bytes, restored = self.exported()
        row = next(row for row in restored if row[0] == uid)
        self.assertEqual((row[1], row[4], row[5]), ("Übung", "Raum A102", 3))
        self.assertNotEqual(original_bytes, restored_bytes)
        self.assertEqual(restored_bytes, self.exported()[0])

    def test_explicit_cet_cest_and_ambiguous_offsets_keep_exact_instants(self):
        starts = ("2027-03-28T01:30:00+01:00", "2027-03-28T03:30:00+02:00",
                  "2027-10-31T02:30:00+02:00", "2027-10-31T02:30:00+01:00")
        expected = []
        sources = []
        for index, text in enumerate(starts):
            start = datetime.fromisoformat(text)
            sources.append(normalize_event(title=f"DST {index}", start=start, end=start+timedelta(minutes=30),
                                           building=None, room=None))
            expected.append(start.astimezone(timezone.utc))
        self.live(sources)
        self.syncer.sync()
        _, rows = self.exported()
        self.assertEqual([row[2] for row in rows], expected)
        local = [row[2].astimezone(ZoneInfo("Europe/Berlin")) for row in rows]
        self.assertEqual([(d.hour, d.minute) for d in local], [(1, 30), (3, 30), (2, 30), (2, 30)])
        self.assertEqual([d.fold for d in local[-2:]], [0, 1])
        self.assertEqual([d.utcoffset() for d in local], [timedelta(hours=h) for h in (1, 2, 2, 1)])

    def test_production_export_does_not_import_test_parser(self):
        self.live()
        self.syncer.sync()
        output = self.root / "publication"
        output.mkdir(mode=0o700)
        code = '''
import importlib.abc,sys
from pathlib import Path
class Block(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,path,target=None):
  if fullname=='vobject' or fullname.startswith('vobject.'):
   raise AssertionError('test parser imported by production')
sys.meta_path.insert(0,Block())
from otter.calendar_export import export_calendar
export_calendar(Path(sys.argv[1]),Path(sys.argv[2]))
'''
        result = subprocess.run([sys.executable, "-c", code, str(self.directory), str(output/"calendar.ics")],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")


class ClientFixtureTests(unittest.TestCase):
    def test_manual_fixture_writer_produces_only_synthetic_private_files_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            result = write_fixtures(root)
            self.assertEqual(len(result), 6)
            for name, feed in client_feeds().items():
                path = root/name
                self.assertEqual(vobject_values(path.read_bytes()), expected_values(feed))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual((root/"02-warning.ics").read_bytes(), (root/"03-second-warning.ics").read_bytes())
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            with self.assertRaises(ValueError):
                write_fixtures(root)
            self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)

    def test_manual_fixture_command_works_offline_in_a_subprocess(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(__file__).resolve().parents[1]
            env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(root/"src"), str(root/"tests")))}
            result = subprocess.run([sys.executable, "-m", "m4_interop_fixtures", "--directory", str(Path(temp).resolve())],
                                    capture_output=True, text=True, timeout=15, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["synthetic"])
            self.assertEqual(len(report["files"]), 6)
