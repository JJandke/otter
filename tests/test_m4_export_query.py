"""Issue B: real disposable M2/M3 stores, history, readiness and read-only API."""

import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from unittest.mock import patch

import otter.event_query as query
from otter._store_files import DATABASE, StorageError
from otter.backups import backup_store, restore_backup
from otter.calendar_projection import CalendarProjectionError
from otter.event_query import read_event_feed, read_ics_export_feed, read_sync_diagnostics
from otter.normalization import utc_microseconds
from provadis_m1.errors import NetworkError

from test_m3_sync import SyncFixture, NOW, event


class ExportQueryTests(SyncFixture):
    def feed(self, **kwargs):
        return read_ics_export_feed(self.directory, **kwargs)

    def step(self, rows):
        self.now += timedelta(seconds=1)
        self.live(rows)
        self.syncer.sync()
        return self.feed()

    def absent(self):
        self.now += timedelta(seconds=1)
        self.empty()
        self.syncer.sync()
        return self.feed()

    def test_uninitialized_is_not_empty_and_reads_do_not_initialize(self):
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaisesRegex(CalendarProjectionError, "^calendar_not_initialized$"):
            self.feed()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.assertEqual(read_event_feed(self.directory).generation, 0)

    def test_confirmed_empty_generation_is_explicit_ready_input_not_an_ics_claim(self):
        self.empty()
        self.syncer.sync()
        value = self.feed(expected_generation=1)
        self.assertEqual(value.events, ())
        self.assertEqual(value.safe_summary(), {
            "contract_version": 1, "projection_version": 1, "generation": 1,
            "initialized": True, "caught_up": True, "pending_eligible_observations": 0,
            "publishable_event_count": 0, "empty": True})

    def test_initial_and_unchanged_generations_have_identical_events(self):
        self.live()
        self.syncer.sync()
        first = self.feed(expected_generation=1)
        second = self.step([event()])
        self.assertEqual(first.events, second.events)
        self.assertEqual((first.generation, second.generation), (1, 2))
        self.assertEqual(first.events[0].sequence, 0)
        self.assertEqual(first.events[0].uid, read_event_feed(self.directory).events[0].uid)

    def test_pending_and_partially_processed_observations_block_export(self):
        self.live()
        self.syncer.sync()
        self.now += timedelta(seconds=1)
        self.live([event(room="First")])
        self.now += timedelta(seconds=1)
        self.live([event(room="Second")])
        for expected_pending in (2, 1):
            self.assertEqual(read_event_feed(self.directory).pending_eligible_observations, expected_pending)
            with self.assertRaisesRegex(CalendarProjectionError, "^calendar_sync_pending$"):
                self.feed()
            self.syncer.sync(max_observations=1)
        self.assertEqual((self.feed().generation, self.feed().events[0].location), (3, "Second"))

    def test_expected_generation_must_be_positive_integer_and_match_snapshot(self):
        self.live()
        self.syncer.sync()
        for expected in (True, 0, -1, "1", 1.0):
            with self.subTest(expected=expected), self.assertRaisesRegex(
                    CalendarProjectionError, "^invalid_expected_generation$"):
                self.feed(expected_generation=expected)
        with self.assertRaisesRegex(CalendarProjectionError, "^calendar_generation_mismatch$"):
            self.feed(expected_generation=2)
        self.assertEqual(self.feed(expected_generation=1).generation, 1)

    def test_offset_only_then_completion_keeps_export_metadata_but_m3_changes(self):
        self.live()
        self.syncer.sync()
        first = self.feed().events
        changed = replace(event(), start_offset_seconds=7200, end_offset_seconds=7200)
        self.step([changed])
        self.assertEqual(self.feed().events, first)
        self.now = NOW + timedelta(hours=2)
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.feed().events, first)
        m3 = read_event_feed(self.directory).events[0]
        self.assertEqual((m3.status, m3.revision), ("completed", 3))

    def test_room_end_reversion_and_clear_use_existing_uid_and_revisions(self):
        self.live()
        self.syncer.sync()
        original = self.feed().events[0]
        for number, row in enumerate((event(room="Raum A101", building="B1"), event(minutes=90), event()), 1):
            value = self.step([row]).events[0]
            self.assertEqual(value.uid, original.uid)
            self.assertEqual(value.sequence, number)
        self.assertIsNone(value.location)
        self.assertEqual(value.end_utc, original.end_utc)

    def test_cancellation_second_absence_removal_and_same_uid_reappearance(self):
        self.live()
        self.syncer.sync()
        original = self.feed().events[0]
        first = self.absent().events[0]
        second = self.absent().events[0]
        self.assertEqual(first.summary, "Abgesagt: Lecture")
        self.assertEqual(second, first)
        removed = self.absent()
        self.assertTrue(removed.safe_summary()["empty"])
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 1)
        restored = self.step([event()]).events[0]
        self.assertEqual((restored.uid, restored.summary, restored.sequence), (original.uid, "Lecture", 3))

    def test_restore_from_first_and_second_absence_with_modified_location(self):
        for count in (1, 2):
            # Each scenario uses another retained event and keeps other rows visible.
            title = f"Lecture {count}"
            self.step([event(title)])
            uid = next(e.uid for e in self.feed().events if e.summary == title)
            for _ in range(count):
                self.absent()
            self.step([event(title, room="Room", minutes=90)])
            value = next(e for e in self.feed().events if e.uid == uid)
            self.assertEqual((value.summary, value.location, value.sequence), (title, "Room", 2))

    def test_equal_receipts_and_combined_modification_restoration_are_not_double_counted(self):
        self.live()
        self.syncer.sync()
        stamp = self.feed().events[0].dtstamp
        for sequence, room in enumerate(("One", "Two", "Three"), 1):
            self.live([event(room=room)])
            self.syncer.sync()
            self.assertEqual((self.feed().events[0].sequence, self.feed().events[0].dtstamp), (sequence, stamp))
        self.empty()
        self.syncer.sync()
        self.live([event(room="Final")])
        self.syncer.sync()
        records = self.store._db().execute("SELECT kind FROM event_change WHERE attempt_no=6 ORDER BY kind").fetchall()
        self.assertEqual([r[0] for r in records], ["modified", "restored"])
        self.assertEqual((self.feed().events[0].sequence, self.feed().events[0].dtstamp), (5, stamp))

    def test_historical_event_and_missing_locations_survive_without_cutoff(self):
        old = replace(event("2023 source event"), start_utc_us=1672531200000000, end_utc_us=1672534800000000)
        self.live([event("Later", day=200), old, event("Shorter", minutes=30)])
        self.syncer.sync()
        value = self.feed()
        self.assertEqual([e.summary for e in value.events], ["2023 source event", "Shorter", "Later"])
        self.assertEqual(value.events[0].start_utc.year, 2023)
        self.assertTrue(all(e.location is None for e in value.events))

    def test_fractional_current_times_are_rejected_without_changing_database(self):
        self.live([replace(event(), end_utc_us=event().end_utc_us+1)])
        self.syncer.sync()
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaisesRegex(CalendarProjectionError, "^fractional_calendar_time$"):
            self.feed()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.assertEqual(read_event_feed(self.directory).events[0].end_utc_us % 1_000_000, 1)

    def test_failed_or_held_source_is_not_empty_or_a_live_health_guarantee(self):
        self.live()
        self.syncer.sync()
        original = self.feed()
        def failed():
            raise NetworkError("synthetic_failure")
        self.ingestion.fetch(failed)
        self.assertEqual(self.feed(), original)
        held = self.live([])
        self.assertEqual(held.status, "suspicious")
        self.assertEqual(self.feed(), original)
        self.assertEqual(read_sync_diagnostics(self.directory).latest_live_observation.status, "suspicious")

    def test_read_only_closed_writer_preserves_all_files_and_v1_contracts(self):
        self.live()
        self.syncer.sync()
        old_feed = read_event_feed(self.directory)
        old_diagnostics = read_sync_diagnostics(self.directory)
        self.store.close()
        lock = self.directory / ".lock"
        lock.unlink()
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.directory.iterdir()}
        queries = []
        original_connect = sqlite3.connect
        def connect(*args, **kwargs):
            self.assertTrue(args[0].endswith("?mode=ro"))
            db = original_connect(*args, **kwargs)
            db.set_trace_callback(queries.append)
            return db
        with patch.object(query.sqlite3, "connect", side_effect=connect) as opened, \
                patch.object(query, "read_event_feed", side_effect=AssertionError("separate feed")), \
                patch.object(query, "read_sync_diagnostics", side_effect=AssertionError("separate status")), \
                patch("socket.create_connection", side_effect=AssertionError("network")), \
                patch("provadis_m1.browser.browser_run", side_effect=AssertionError("browser")):
            value = self.feed()
            self.assertEqual(opened.call_count, 1)
        self.assertEqual(queries.count("BEGIN"), 1)
        self.assertFalse(any(q.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "COMMIT")) for q in queries))
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.directory.iterdir()}, before)
        self.assertEqual(read_event_feed(self.directory), old_feed)
        self.assertEqual(read_sync_diagnostics(self.directory), old_diagnostics)
        self.assertFalse(lock.exists())
        self.assertEqual(value.events[0].uid, old_feed.events[0].uid)

    def test_readiness_and_history_share_snapshot_even_with_uncommitted_corruption(self):
        self.live()
        self.syncer.sync()
        original = self.feed()
        db = sqlite3.connect(self.directory / DATABASE, autocommit=True)
        self.addCleanup(db.close)
        db.execute("BEGIN IMMEDIATE")
        # Deliberately corrupt only this disposable uncommitted transaction.
        db.execute("DROP TRIGGER event_change_immutable")
        db.execute("UPDATE event_change SET after_json='{}'")
        self.assertEqual(self.feed(), original)
        db.execute("ROLLBACK")

    def test_export_result_is_detached_immutable_and_summary_is_private(self):
        self.live([event("PRIVATE-TITLE", room="PRIVATE-ROOM")])
        self.syncer.sync()
        value = self.feed()
        self.store.close()
        self.assertEqual(value.events[0].summary, "PRIVATE-TITLE")
        self.assertNotIn("PRIVATE", repr(value))
        self.assertNotIn("PRIVATE", json.dumps(value.safe_summary()))
        with self.assertRaises(FrozenInstanceError):
            value.generation = 99

    def test_restart_backup_restore_preserves_projection_and_generation(self):
        self.live()
        self.syncer.sync()
        self.step([event(room="Raum R")])
        original = self.feed()
        backup = backup_store(self.directory)
        restored = self.root / "restored"
        restore_backup(self.directory / "backups" / backup["backup_name"], restored)
        self.assertEqual(read_ics_export_feed(restored), original)
        self.store.close()
        self.assertEqual(self.feed(), original)

    def test_generation_validation_closes_snapshot_after_failure(self):
        self.live()
        self.syncer.sync()
        with self.assertRaises(CalendarProjectionError):
            self.feed(expected_generation=2)
        with self.store.transaction():
            pass
        self.assertEqual(self.feed().generation, 1)

    def corrupt_history(self, sql, args=()):
        self.store.close()
        with sqlite3.connect(self.directory / DATABASE) as db:
            # Fault injection only; restore the exact guards before the reader.
            guards = db.execute("""SELECT name,sql FROM sqlite_master WHERE type='trigger'
                AND name IN ('event_change_immutable','event_change_retained','event_progress_monotonic')""").fetchall()
            for name, _ in guards:
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute(sql, args)
            for _, statement in guards:
                db.execute(statement)

    def test_owner_read_only_files_are_sufficient(self):
        self.live()
        self.syncer.sync()
        original = self.feed()
        self.store.close()
        database = self.directory / DATABASE
        def restore_permissions():
            self.directory.chmod(0o700)
            database.chmod(0o600)
        self.addCleanup(restore_permissions)
        database.chmod(0o400)
        self.directory.chmod(0o500)
        self.assertEqual(self.feed(), original)

    def test_another_process_recovers_identical_projection_without_network(self):
        self.live([event("Übung 🦦", room="Raum A101")])
        self.syncer.sync()
        value = self.feed()
        self.store.close()
        code = """
import json,socket,sys
from pathlib import Path
from otter.event_query import read_ics_export_feed
def blocked(*args,**kwargs):
    raise AssertionError('network')
socket.create_connection=blocked
feed=read_ics_export_feed(Path(sys.argv[1]),expected_generation=1)
event=feed.events[0]
print(json.dumps([feed.safe_summary(),event.uid,event.summary,event.location,event.sequence,
                  event.dtstamp.isoformat(),event.start_utc.isoformat()],ensure_ascii=False))
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.directory)],
                               capture_output=True, text=True, timeout=15, env=os.environ)
        self.assertEqual(child.returncode, 0, child.stderr)
        event_value = value.events[0]
        self.assertEqual(json.loads(child.stdout), [value.safe_summary(),event_value.uid,
                         event_value.summary,event_value.location,event_value.sequence,
                         event_value.dtstamp.isoformat(),event_value.start_utc.isoformat()])

    def test_malformed_json_is_rejected_by_existing_snapshot_integrity(self):
        self.live()
        self.syncer.sync()
        self.corrupt_history("UPDATE event_change SET after_json='{}'")
        with self.assertRaisesRegex(StorageError, "^invalid_event_history$"):
            self.feed()

    def test_pathologically_nested_history_has_a_fixed_error_and_no_repair(self):
        self.live()
        self.syncer.sync()
        nested = "[" * 2000 + "0" + "]" * 2000
        self.corrupt_history("UPDATE event_change SET after_json=?", (nested,))
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaises((CalendarProjectionError, StorageError)) as raised:
            self.feed()
        self.assertIn(str(raised.exception), {"invalid_calendar_history", "invalid_event_history"})
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)

    def test_disconnected_but_individually_valid_history_fails_closed(self):
        self.live()
        self.syncer.sync()
        self.step([event(room="R1")])
        self.step([event(room="R2")])
        self.corrupt_history("DELETE FROM event_change WHERE attempt_no=2")
        with self.assertRaisesRegex(CalendarProjectionError, "^invalid_calendar_history$"):
            self.feed()

    def test_wrong_last_modified_history_is_rejected_without_repair(self):
        self.live()
        self.syncer.sync()
        self.step([event(room="R")])
        self.corrupt_history("UPDATE calendar_event SET last_modified_utc_us=?", (utc_microseconds(NOW),))
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaisesRegex(CalendarProjectionError, "^invalid_calendar_history$"):
            self.feed()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
