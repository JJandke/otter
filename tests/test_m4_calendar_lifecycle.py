"""Issue #23: real synthetic M2 receipts -> M3 lifecycle -> validated ICS.

No lifecycle/query/serializer mocks or hand-written lifecycle SQL. Synthetic
live-origin receipts here are test evidence, never proof of a university fetch.
Only disposable stores are used; no browser, production data or output service.
"""

import json
from dataclasses import replace
from datetime import timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from icalendar import Calendar

from otter._store_files import DATABASE
from otter.backups import backup_store, restore_backup
from otter.calendar_projection import CalendarProjectionError
from otter.event_query import read_event_feed, read_ics_export_feed, read_sync_diagnostics
from otter.icalendar_output import (
    CALENDAR_PROPERTIES, EVENT_PROPERTIES, REQUIRED_EVENT_PROPERTIES,
    serialize_calendar, validate_calendar,
)
from otter.ingestion import CapturedSnapshot, IngestionService
from otter.models import SnapshotCandidate
from otter.normalization import EPOCH
from otter.storage import Store
from otter.synchronization import SynchronizationService
from provadis_m1.errors import InvalidResponse, NetworkError
from provadis_m1.validation import parse_candidate_response

from test_m3_sync import SyncFixture, NOW, event

PRIVATE = {"instructorname": "PRIVATE-INSTRUCTOR-23", "email": "PRIVATE-EMAIL-23@example.invalid",
           "personid": "PRIVATE-PERSON-ID-23", "groupname": "PRIVATE-GROUP-23",
           "eventid": "PRIVATE-SOURCE-ID-23", "datasource": "PRIVATE-SOURCE-METADATA-23"}


def api_row(source):
    def instant(value, offset):
        return (EPOCH + timedelta(microseconds=value)).astimezone(
            timezone(timedelta(seconds=offset))).isoformat()
    return {"eventtitle": source.title, "startdate": instant(source.start_utc_us, source.start_offset_seconds),
            "enddate": instant(source.end_utc_us, source.end_offset_seconds),
            "buildingname": source.building, "roomname": source.room, **PRIVATE}


class CalendarPipelineFixture(SyncFixture):
    def render(self, directory=None):
        directory = self.directory if directory is None else directory
        path = directory / DATABASE
        before = path.read_bytes(), path.stat().st_mtime_ns
        feed = read_ics_export_feed(directory)
        content = serialize_calendar(feed)
        validated = validate_calendar(content, allow_empty=not feed.events, expected_events=feed.events)
        self.assertEqual(validated.events, feed.events)
        calendar = Calendar.from_ical(content)
        self.assertEqual(set(calendar), set(CALENDAR_PROPERTIES))
        self.assertNotIn("METHOD", calendar)
        components = {str(component["UID"]): component for component in calendar.subcomponents}
        self.assertEqual(len(components), len(feed.events))
        for component in components.values():
            self.assertNotIn("STATUS", component)  # Visible warning, never iTIP cancellation.
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        return content, components

    def observe(self, rows):
        receipt = self.live(rows)
        self.assertEqual(receipt.status, "accepted")
        self.syncer.sync()
        return self.render()

    def step(self, rows):
        self.now += timedelta(seconds=1)
        return self.observe(rows)

    def missing(self, *, advance=True):
        if advance:
            self.now += timedelta(seconds=1)
        self.empty()  # Explicitly reviewed synthetic empty evidence, not failed input.
        self.syncer.sync()
        return self.render()

    def observe_api(self, rows):
        self.now += timedelta(seconds=1)
        raw = json.dumps({"ok": True, "message": "PRIVATE-ENVELOPE-23", "count": len(rows),
                          "data": rows}, ensure_ascii=False).encode()
        result = self.ingestion.fetch(lambda: CapturedSnapshot(
            parse_candidate_response(200, "application/json", raw), self.now))
        self.assertEqual(result.status, "accepted")
        self.syncer.sync()
        return self.render()


class CalendarLifecycleTests(CalendarPipelineFixture):
    def test_three_absences_omit_event_retain_identity_then_restore_original_uid(self):
        _, original = self.observe([event()])
        uid = next(iter(original))
        first_bytes, first = self.missing()
        self.assertEqual(str(first[uid]["SUMMARY"]), "Abgesagt: Lecture")
        self.assertEqual(int(first[uid]["SEQUENCE"]), 1)
        self.assertGreater(first[uid]["DTSTAMP"].dt, original[uid]["DTSTAMP"].dt)
        second_bytes, second = self.missing()
        self.assertEqual(second_bytes, first_bytes)
        self.assertEqual(second[uid].to_ical(), first[uid].to_ical())
        removed_bytes, removed = self.missing()
        self.assertEqual(removed, {})
        self.assertNotIn(uid.encode(), removed_bytes)
        empty = validate_calendar(removed_bytes, allow_empty=True)
        self.assertFalse(empty.strict_rfc5545)
        retained = self.store._db().execute("""SELECT calendar_uid,status,absence_count
            FROM calendar_event JOIN event_lifecycle USING(event_id)""").fetchall()
        self.assertEqual([tuple(row) for row in retained], [(uid, "removed", 3)])
        with patch("otter.event_repository.allocate_event_identity", side_effect=AssertionError("new identity")):
            _, restored = self.step([event()])
        self.assertEqual(set(restored), {uid})
        self.assertEqual(str(restored[uid]["SUMMARY"]), "Lecture")
        self.assertEqual(int(restored[uid]["SEQUENCE"]), 3)
        self.assertEqual(restored[uid]["DTSTART"].dt, original[uid]["DTSTART"].dt)
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 1)

    def restore_before_removal(self, absences):
        _, original = self.observe([event()])
        uid = next(iter(original))
        for _ in range(absences):
            self.missing()
        with patch("otter.event_repository.allocate_event_identity", side_effect=AssertionError("new identity")):
            _, restored = self.step([event(room="Raum B2", minutes=90)])
        self.assertEqual(set(restored), {uid})
        self.assertEqual(str(restored[uid]["SUMMARY"]), "Lecture")
        self.assertEqual(str(restored[uid]["LOCATION"]), "Raum B2")
        self.assertEqual(int(restored[uid]["SEQUENCE"]), 2)  # Combined modification/restoration once.
        self.assertEqual(restored[uid]["DTEND"].dt-original[uid]["DTEND"].dt, timedelta(minutes=30))

    def test_restoration_after_first_absence_and_source_change_keeps_uid(self):
        self.restore_before_removal(1)

    def test_restoration_after_second_absence_and_source_change_keeps_uid(self):
        self.restore_before_removal(2)

    def test_reappearance_resets_streak_and_a_later_absence_starts_at_one(self):
        _, original = self.observe([event()])
        uid = next(iter(original))
        self.missing()
        self.step([event()])
        _, cancelled = self.missing()
        self.assertEqual((str(cancelled[uid]["SUMMARY"]), int(cancelled[uid]["SEQUENCE"])),
                         ("Abgesagt: Lecture", 3))
        row = self.store._db().execute("SELECT status,absence_count FROM event_lifecycle").fetchone()
        self.assertEqual(tuple(row), ("cancelled", 1))

    def test_cancellation_started_before_end_continues_after_end_until_removed(self):
        _, original = self.observe([event()])
        uid = next(iter(original))
        first, _ = self.missing()
        self.now = NOW + timedelta(days=1)
        second, components = self.missing()
        self.assertEqual(second, first)
        self.assertEqual(str(components[uid]["SUMMARY"]), "Abgesagt: Lecture")
        _, components = self.missing()
        self.assertEqual(components, {})
        _, restored = self.step([event()])
        self.assertEqual(str(restored[uid]["SUMMARY"]), "Lecture")
        self.assertEqual(read_event_feed(self.directory).events[0].status, "completed")

    def test_late_review_uses_recorded_receipt_and_m4_does_not_recalculate_from_clock(self):
        self.observe([event()])
        self.now = NOW + timedelta(hours=1, minutes=59)
        held = self.live([])
        self.assertEqual(held.status, "suspicious")
        self.now += timedelta(minutes=20)  # After end, still inside M2's review freshness bound.
        self.approve(held)
        self.syncer.sync()
        first, components = self.render()
        self.assertEqual(str(next(iter(components.values()))["SUMMARY"]), "Abgesagt: Lecture")
        self.now += timedelta(days=1000)
        self.assertEqual(self.render()[0], first)

    def test_natural_completion_and_repeated_missing_history_preserve_exact_ics_bytes(self):
        original, _ = self.observe([event()])
        self.now = NOW + timedelta(hours=2)  # Scheduled end, without prior cancellation.
        for index in range(4):
            current, components = self.missing(advance=index > 0)
            self.assertEqual(current, original)
            self.assertEqual(str(next(iter(components.values()))["SUMMARY"]), "Lecture")
        self.assertEqual(read_event_feed(self.directory).events[0].status, "completed")

    def test_offset_only_source_changes_keep_identical_ics_and_existing_uid(self):
        original, components = self.observe([event()])
        uid = next(iter(components))
        changed, components = self.step([replace(event(), start_offset_seconds=3600, end_offset_seconds=7200)])
        self.assertEqual(changed, original)
        self.assertEqual(set(components), {uid})
        self.assertEqual(read_event_feed(self.directory).events[0].revision, 2)

    def test_safe_location_end_changes_and_reversion_preserve_identity_and_history(self):
        original, components = self.observe([event()])
        uid = next(iter(components))
        for sequence, row in enumerate((event(room="A1", building="B1"), event(minutes=90), event()), 1):
            _, components = self.step([row])
            self.assertEqual(set(components), {uid})
            self.assertEqual(int(components[uid]["SEQUENCE"]), sequence)
        self.assertNotIn("LOCATION", components[uid])
        self.assertNotEqual(self.render()[0], original)  # Reversion has newer metadata.
        count = self.store._db().execute("SELECT count(*) FROM event_signature").fetchone()[0]
        self.assertEqual(count, 2)

    def test_changed_start_follows_m3_identity_policy_instead_of_inventing_a_reschedule(self):
        _, original = self.observe([event()])
        old_uid = next(iter(original))
        shifted = replace(event(), start_utc_us=event().start_utc_us+3600000000,
                          end_utc_us=event().end_utc_us+3600000000)
        _, current = self.step([shifted])
        self.assertEqual(len(current), 2)
        self.assertEqual(str(current[old_uid]["SUMMARY"]), "Abgesagt: Lecture")
        new_uid = (set(current)-{old_uid}).pop()
        self.assertEqual(str(current[new_uid]["SUMMARY"]), "Lecture")
        self.assertEqual(current[new_uid]["DTSTART"].dt-original[old_uid]["DTSTART"].dt, timedelta(hours=1))

    def test_changed_title_follows_m3_identity_policy(self):
        _, original = self.observe([event("Original")])
        old_uid = next(iter(original))
        _, current = self.step([event("Renamed")])
        self.assertEqual(len(current), 2)
        self.assertEqual(str(current[old_uid]["SUMMARY"]), "Abgesagt: Original")
        new_uid = (set(current)-{old_uid}).pop()
        self.assertEqual(str(current[new_uid]["SUMMARY"]), "Renamed")

    def test_completed_2023_and_previous_semester_events_remain_in_growing_calendar(self):
        old = replace(event("Physics"), start_utc_us=1672531200000000, end_utc_us=1672534800000000)
        soon = replace(event("Physics"), start_utc_us=event().start_utc_us-4200000000,
                       end_utc_us=event().start_utc_us-3300000000)
        future = [event("Physics", day=1), event("Physics", day=2)]
        _, original = self.observe([old, soon, *future])
        self.assertEqual(len(original), 4)
        self.now = NOW + timedelta(minutes=10)
        _, completed = self.step(future)
        self.assertEqual(set(completed), set(original))
        for uid in original:
            self.assertEqual(completed[uid].to_ical(), original[uid].to_ical())
        self.now = NOW + timedelta(days=120)
        next_semester = [event("Physics", day=180+i) for i in range(30)]
        _, grown = self.step(next_semester)
        self.assertEqual(len(grown), 34)
        for uid in original:
            self.assertEqual(grown[uid].to_ical(), original[uid].to_ical())
        self.assertTrue(any(component["DTSTART"].dt.year == 2023 for component in grown.values()))
        self.assertTrue(all("LOCATION" not in component for component in grown.values()))

    def test_ambiguity_freezes_m3_group_and_does_not_create_warning_or_guess_location(self):
        original, components = self.observe([event(room="Original")])
        duplicate = self.live([event(room="Original"), event(room="Other")])
        # Distinct locations are not exact M2 duplicate rows, but M3 must not use
        # them to disambiguate equal title/start/end identity signatures.
        self.assertEqual(duplicate.status, "accepted")
        self.syncer.sync()
        self.assertEqual(self.render()[0], original)
        status = read_sync_diagnostics(self.directory).safe_summary()
        self.assertEqual(status["latest_processed_ambiguous_rows"], 2)
        self.assertEqual(str(next(iter(components.values()))["LOCATION"]), "Original")

    def test_held_invalid_failed_and_imported_evidence_do_not_change_calendar(self):
        original, _ = self.observe([event()])
        self.assertEqual(self.live([]).status, "suspicious")
        for exception in (InvalidResponse("synthetic_invalid"), NetworkError("synthetic_network")):
            def provider():
                raise exception
            self.ingestion.fetch(provider)
        self.ingestion.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=(event("Imported only"),)))
        self.assertEqual(self.syncer.sync().processed_observations, 0)
        self.assertEqual(self.render()[0], original)

    def test_equal_receipts_are_distinct_absences_but_second_warning_is_byte_identical(self):
        _, original = self.observe([event()])
        uid = next(iter(original))
        first, current = self.missing(advance=False)
        self.assertEqual(current[uid]["DTSTAMP"].dt, original[uid]["DTSTAMP"].dt)
        second, _ = self.missing(advance=False)
        self.assertEqual(second, first)
        _, removed = self.missing(advance=False)
        self.assertFalse(removed)
        _, restored = self.observe([event()])
        self.assertEqual((int(restored[uid]["SEQUENCE"]), restored[uid]["DTSTAMP"].dt),
                         (3, original[uid]["DTSTAMP"].dt))

    def test_removed_backup_restoration_keeps_uid_and_known_duration_signature(self):
        _, original = self.observe([event()])
        uid = next(iter(original))
        self.step([event(minutes=90)])
        for _ in range(3):
            self.missing()
        removed, _ = self.render()
        backup = backup_store(self.directory)
        restored_directory = self.root / "restored"
        restore_backup(self.directory / "backups" / backup["backup_name"], restored_directory)
        self.assertEqual(self.render(restored_directory)[0], removed)
        self.now += timedelta(seconds=1)
        with Store(restored_directory) as store:
            service = IngestionService(store, clock=lambda: self.now)
            receipt = service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(event(),)), self.now))
            self.assertEqual(receipt.status, "accepted")
            with patch("otter.event_repository.allocate_event_identity", side_effect=AssertionError("new identity")):
                SynchronizationService(store).sync()
        _, restored = self.render(restored_directory)
        self.assertEqual(set(restored), {uid})
        self.assertEqual(str(restored[uid]["SUMMARY"]), "Lecture")
        self.assertEqual(restored[uid]["DTEND"].dt, original[uid]["DTEND"].dt)
        self.assertEqual(int(restored[uid]["SEQUENCE"]), 4)

    def test_pending_accepted_observation_cannot_be_serialized_as_empty_or_partial_feed(self):
        self.observe([event()])
        self.now += timedelta(seconds=1)
        self.live([event(room="Pending")])
        with self.assertRaisesRegex(CalendarProjectionError, "^calendar_sync_pending$"):
            self.render()
        self.syncer.sync()
        _, components = self.render()
        self.assertEqual(str(next(iter(components.values()))["LOCATION"]), "Pending")


class CalendarLocationsAndPrivacyTests(CalendarPipelineFixture):
    def test_location_variants_through_api_normalization_keep_labels_and_uid(self):
        uid = None
        for building, room, expected in (
                ("B1", "A101", "B1, A101"), ("B1", "Raum A101", "B1, Raum A101"),
                ("B1", "Room A101", "B1, Room A101"), (None, "Raum: A101", "Raum: A101"),
                ("B1", None, "B1"), (None, "A101", "A101"), (None, None, None)):
            with self.subTest(building=building, room=room):
                _, components = self.observe_api([api_row(event(building=building, room=room))])
                current = next(iter(components))
                uid = current if uid is None else uid
                self.assertEqual(current, uid)
                component = components[uid]
                self.assertEqual(str(component["LOCATION"]) if "LOCATION" in component else None, expected)

    def test_missing_empty_and_whitespace_locations_omit_property_without_online_inference(self):
        original = None
        for fields in (None, {"buildingname": None, "roomname": None},
                       {"buildingname": "", "roomname": ""},
                       {"buildingname": " \t ", "roomname": "\r\n "}):
            row = api_row(event("Online-Seminar"))
            if fields is None:
                row.pop("buildingname")
                row.pop("roomname")
            else:
                row.update(fields)
            content, components = self.observe_api([row])
            original = content if original is None else original
            self.assertEqual(content, original)
            self.assertNotIn("LOCATION", next(iter(components.values())))
            self.assertNotIn(b"LOCATION:", content)
            self.assertNotIn(b"URL:", content)

    def test_moving_same_location_text_between_fields_does_not_generate_artificial_update(self):
        original, _ = self.observe([event(building="B1")])
        changed, _ = self.step([event(room="B1")])
        self.assertEqual(changed, original)
        self.assertEqual(read_event_feed(self.directory).events[0].revision, 2)

    def test_unicode_delimiters_and_existing_room_label_survive_complete_pipeline(self):
        source = event("Übung ÄÖÜ ß 🦦", building="Gebäude Ä, Nord; \\Trakt", room="Raum Ö;2\\West")
        content, components = self.observe_api([api_row(source)])
        component = next(iter(components.values()))
        self.assertEqual(str(component["SUMMARY"]), source.title)
        self.assertEqual(str(component["LOCATION"]), "Gebäude Ä, Nord; \\Trakt, Raum Ö;2\\West")
        self.assertIn(b"\\,", content)
        self.assertIn(b"\\;", content)
        self.assertIn("🦦".encode(), content)

    def test_raw_api_personal_metadata_is_discarded_and_cannot_reach_ics_or_safe_summaries(self):
        content, components = self.observe_api([api_row(event("Public lecture", building="B1", room="Raum R"))])
        parsed = Calendar.from_ical(content)
        decoded_values = "\n".join(str(value) for component in (parsed, *components.values())
                                   for value in component.values())
        safe = json.dumps(read_ics_export_feed(self.directory).safe_summary())
        for canary in (*PRIVATE.values(), "PRIVATE-ENVELOPE-23"):
            self.assertNotIn(canary.encode(), content)
            self.assertNotIn(canary, decoded_values)
            self.assertNotIn(canary, safe)
            self.assertNotIn(canary.encode(), (self.directory / DATABASE).read_bytes())
        self.assertEqual(set(parsed), set(CALENDAR_PROPERTIES))
        self.assertEqual(set(next(iter(components.values()))), EVENT_PROPERTIES)

    def test_privacy_allowlist_holds_during_cancellation_and_restoration(self):
        self.observe_api([api_row(event())])
        for render in (lambda: self.missing(), lambda: self.missing(),
                       lambda: self.observe_api([api_row(event(room="Raum R"))])):
            content, components = render()
            component = next(iter(components.values()))
            self.assertTrue(REQUIRED_EVENT_PROPERTIES <= set(component) <= EVENT_PROPERTIES)
            for value in PRIVATE.values():
                self.assertNotIn(value.encode(), content)

    def test_literal_source_cancellation_prefix_is_never_stripped_or_prefixed_twice_by_m4(self):
        _, original = self.observe([event("Abgesagt: Physik")])
        uid = next(iter(original))
        first, components = self.missing()
        self.assertEqual(str(components[uid]["SUMMARY"]), "Abgesagt: Abgesagt: Physik")
        self.assertEqual(self.missing()[0], first)
        _, restored = self.step([event("Abgesagt: Physik")])
        self.assertEqual(str(restored[uid]["SUMMARY"]), "Abgesagt: Physik")

    def test_pipeline_needs_no_live_network_or_browser(self):
        with patch("socket.create_connection", side_effect=AssertionError("network")), \
                patch("provadis_m1.browser.browser_run", side_effect=AssertionError("browser")):
            self.observe_api([api_row(event())])
            self.missing()
            self.observe_api([api_row(event(room="A1"))])
