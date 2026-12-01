"""Issue #18: detached, exact, versioned read-only M4 events over real SQLite."""

import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from datetime import timedelta
from unittest.mock import patch

from otter import migrations
from otter._store_files import BUSY_MS, DATABASE, StorageError
from otter.backups import backup_store, restore_backup
from otter.event_query import CalendarEventView, EventFeed, _read_snapshot, read_event_feed, read_sync_diagnostics
from otter.storage import initialize_store

from test_m3_sync import SyncFixture, NOW, event


class EventQueryTests(SyncFixture):
    def feed(self):
        return read_event_feed(self.directory)

    def test_no_evidence_is_distinct_from_confirmed_empty_calendar(self):
        initial = self.feed()
        self.assertEqual(initial.events, ())
        self.assertEqual(initial.contract_version, 1)
        self.assertFalse(initial.initialized)
        self.assertTrue(initial.caught_up)
        self.assertEqual(initial.safe_summary()["reason"], "no_eligible_live_observations")
        self.empty()
        self.syncer.sync()
        confirmed = self.feed()
        self.assertTrue(confirmed.initialized)
        self.assertEqual(confirmed.events, ())
        self.assertEqual(confirmed.generation, 1)
        self.assertIsNone(confirmed.safe_summary()["reason"])

    def test_read_reports_pending_evidence_without_creating_events_or_cursor(self):
        self.live()
        before = self.snapshot()
        feed = self.feed()
        self.assertEqual(feed.events, ())
        self.assertEqual(feed.pending_eligible_observations, 1)
        self.assertFalse(feed.caught_up)
        self.assertFalse(feed.initialized)
        self.assertEqual(self.snapshot(), before)

    def test_full_history_order_is_start_end_then_uid_without_title_sort_or_cutoff(self):
        ordinary_2023 = replace(event("2023 source event"), start_utc_us=1672531200000000,
                                end_utc_us=1672534800000000)
        rows = [event("Z"), event("A"), event("Shorter", minutes=30), event("Next semester", day=200),
                ordinary_2023, event("Same title", day=1), event("Same title", day=2)]
        self.live(rows)
        self.syncer.sync()
        feed = self.feed()
        keys = [(e.start_utc_us, e.end_utc_us, e.uid) for e in feed.events]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(feed.events), 7)
        self.assertEqual(feed.events[0].title, "2023 source event")
        self.assertEqual(feed.events[0].status, "completed")
        self.assertEqual(feed.events[1].title, "Shorter")
        self.assertEqual(len({e.uid for e in feed.events if e.title == "Same title"}), 2)
        # A caller's clock cannot change completed membership or the stored status.
        self.now += timedelta(days=1000)
        self.assertEqual(self.feed(), feed)

    def test_exact_microseconds_offsets_unicode_and_nullable_location(self):
        source = replace(event("Übung 🦦"), start_utc_us=1798765200000123, end_utc_us=1798768800000456,
                         start_offset_seconds=7200, end_offset_seconds=3600)
        self.live([source])
        self.syncer.sync()
        actual = self.feed().events[0]
        for key in ("start_utc_us", "end_utc_us", "start_offset_seconds", "end_offset_seconds", "building", "room"):
            self.assertEqual(getattr(actual, key), getattr(source, key))
        self.assertEqual(actual.title, source.title)
        self.assertIsNone(actual.building)
        self.assertIsNone(actual.room)
        self.assertIs(type(actual.start_utc_us), int)

    def test_new_and_location_duration_changes_expose_same_uid_and_persisted_revision(self):
        self.live()
        self.syncer.sync()
        first = self.feed().events[0]
        for index, row in enumerate((event(room="R1", building="B1"), event(minutes=90), event())):
            self.now += timedelta(seconds=1)
            self.live([row])
            self.syncer.sync()
            current = self.feed().events[0]
            self.assertEqual(current.uid, first.uid)
            self.assertEqual(current.revision, index + 2)
            self.assertEqual(current.last_modified_utc_us, self.store.eligible_observations()[-1].received_at_utc_us)
            self.assertEqual((current.building, current.room), (row.building, row.room))
        self.assertEqual(current.end_utc_us, first.end_utc_us)

    def test_cancellation_second_absence_removal_and_restoration_membership(self):
        self.live()
        self.syncer.sync()
        original = self.feed().events[0]
        self.empty()
        self.syncer.sync()
        cancelled = self.feed().events[0]
        self.assertEqual(cancelled.title, "Abgesagt: Lecture")
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(cancelled.revision, original.revision + 1)
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.feed().events[0], cancelled)
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.feed().events, ())
        self.assertEqual(len(self.rows("calendar_event")), 1)
        self.live()
        self.syncer.sync()
        restored = self.feed().events[0]
        self.assertEqual((restored.uid, restored.title, restored.status), (original.uid, "Lecture", "present"))
        self.assertEqual(restored.revision, original.revision + 3)

    def test_reappearance_before_removal_restores_original_title_and_uid(self):
        for absences in (1, 2):
            with self.subTest(absences=absences):
                self.live()
                self.syncer.sync()
                original = self.feed().events[0]
                for _ in range(absences):
                    self.empty()
                    self.syncer.sync()
                self.live()
                self.syncer.sync()
                self.assertEqual(self.feed().events[0].uid, original.uid)
                self.assertEqual(self.feed().events[0].title, "Lecture")
        self.assertEqual(self.rows("calendar_event")[0][4], "Lecture")

    def test_original_title_with_prefix_is_preserved_and_display_prefix_does_not_accumulate(self):
        self.live([event("Abgesagt: original source title")])
        self.syncer.sync()
        self.empty()
        self.syncer.sync()
        title = self.feed().events[0].title
        self.assertEqual(title, "Abgesagt: Abgesagt: original source title")
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.feed().events[0].title, title)
        self.live([event("Abgesagt: original source title")])
        self.syncer.sync()
        self.assertEqual(self.feed().events[0].title, "Abgesagt: original source title")

    def test_first_disappearance_at_end_is_completed_history_without_cancellation(self):
        self.live()
        self.syncer.sync()
        original = self.feed().events[0]
        self.now = NOW + timedelta(hours=2)
        for _ in range(5):
            self.empty()
            self.syncer.sync()
        completed = self.feed().events[0]
        self.assertEqual((completed.uid, completed.title, completed.status), (original.uid, "Lecture", "completed"))
        self.assertEqual(completed.revision, original.revision + 1)

    def test_pre_end_cancellation_remains_cancelled_after_end_and_then_is_excluded(self):
        self.live()
        self.syncer.sync()
        self.empty()
        self.syncer.sync()
        self.now += timedelta(days=1)
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.feed().events[0].status, "cancelled")
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.feed().events, ())

    def test_changed_title_and_start_are_distinct_views_while_old_occurrences_remain(self):
        self.live([event("Original")])
        self.syncer.sync()
        uid = self.feed().events[0].uid
        self.live([event("Changed title"), event("Original", day=1)])
        self.syncer.sync()
        feed = self.feed()
        self.assertEqual(len(feed.events), 3)
        self.assertEqual(len({e.uid for e in feed.events}), 3)
        old = next(e for e in feed.events if e.uid == uid)
        self.assertEqual((old.title, old.status), ("Abgesagt: Original", "cancelled"))

    def test_ambiguity_retains_previous_view_but_feed_generation_advances(self):
        self.live()
        self.syncer.sync()
        before = self.feed()
        self.approve(self.live([event(), event()]), reason="confirmed_duplicates")
        self.syncer.sync()
        after = self.feed()
        self.assertEqual(after.events, before.events)
        self.assertEqual(after.generation, before.generation + 1)

    def test_frozen_detached_values_and_explicit_private_export_allowlist(self):
        self.live()
        self.syncer.sync()
        feed = self.feed()
        self.assertIsInstance(feed, EventFeed)
        self.assertIsInstance(feed.events[0], CalendarEventView)
        self.assertIsInstance(feed.events, tuple)
        with self.assertRaises(FrozenInstanceError):
            feed.events[0].title = "mutated"
        with self.assertRaises(FrozenInstanceError):
            feed.generation = 99
        expected = {"uid", "title", "start_utc_us", "end_utc_us", "start_offset_seconds", "end_offset_seconds",
                    "building", "room", "status", "revision", "last_modified_utc_us"}
        self.assertEqual(feed.events[0].to_private_dict().keys(), expected)
        private = feed.to_private_dict()
        private["events"][0]["title"] = "changed only exported dict"
        self.assertEqual(feed.events[0].title, "Lecture")
        for text in (repr(feed), repr(feed.events[0]), json.dumps(feed.safe_summary())):
            self.assertNotIn("Lecture", text)
            self.assertNotIn(feed.events[0].uid, text)
        self.store.close()
        self.assertEqual(feed.events[0].title, "Lecture")

    def test_process_restart_and_backup_restore_preserve_exact_contract(self):
        self.live([event(room="Private room")])
        self.syncer.sync()
        before = self.feed().to_private_dict()
        self.store.close()
        code = """import json,sys
from pathlib import Path
from otter.event_query import read_event_feed
print(json.dumps(read_event_feed(Path(sys.argv[1])).to_private_dict()))
"""
        process = subprocess.run([sys.executable, "-c", code, str(self.directory)], capture_output=True,
                                 text=True, timeout=15, check=True)
        self.assertEqual(process.stderr, "")
        self.assertEqual(json.loads(process.stdout), before)
        backup = backup_store(self.directory)
        restored = self.root / "restored"
        restore_backup(self.directory / "backups" / backup["backup_name"], restored)
        self.assertEqual(read_event_feed(restored).to_private_dict(), before)

    def test_both_readers_leave_database_files_mtimes_and_directory_entries_unchanged(self):
        self.live()
        self.syncer.sync()
        (self.directory / ".lock").unlink()

        def capture():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                    for p in self.directory.iterdir()}

        before = capture()
        for _ in range(3):
            self.feed()
            read_sync_diagnostics(self.directory)
        self.assertEqual(capture(), before)
        self.assertFalse((self.directory / ".lock").exists())

    def test_mode_ro_and_query_only_reject_writes_including_when_query_only_is_disabled(self):
        before = (self.directory / DATABASE).read_bytes()
        with _read_snapshot(self.directory) as db:
            self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA trusted_schema").fetchone()[0], 0)
            self.assertTrue(db.in_transaction)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE sync_state SET generation=0")
            db.execute("PRAGMA query_only=OFF")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE sync_state SET generation=0")
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)

    def test_connection_uri_snapshot_and_close_are_enforced_for_each_call(self):
        real_connect = sqlite3.connect
        connections, statements = [], []

        def connect(database, **kwargs):
            self.assertIn("?mode=ro", database)
            self.assertNotIn("immutable", database)
            self.assertEqual(kwargs["timeout"], BUSY_MS / 1000)
            db = real_connect(database, **kwargs)
            db.set_trace_callback(statements.append)
            connections.append(db)
            return db

        with patch("otter.event_query.sqlite3.connect", side_effect=connect):
            self.feed()
            read_sync_diagnostics(self.directory)
        self.assertEqual(len(connections), 2)
        self.assertEqual(statements.count("BEGIN"), 2)
        self.assertNotIn("COMMIT", statements)
        self.assertNotIn("BEGIN IMMEDIATE", statements)
        for db in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")

    def test_read_only_file_and_directory_modes_are_supported(self):
        self.live()
        self.syncer.sync()
        path = self.directory / DATABASE
        path.chmod(0o400)
        self.directory.chmod(0o500)
        try:
            self.assertEqual(len(self.feed().events), 1)
            self.assertEqual(read_sync_diagnostics(self.directory).generation, 1)
        finally:
            self.directory.chmod(0o700)
            path.chmod(0o600)

    def test_missing_directory_marker_and_database_fail_without_creating_anything(self):
        missing = self.root / "missing"
        for reader in (read_event_feed, read_sync_diagnostics):
            with self.assertRaises(StorageError):
                reader(missing)
            self.assertFalse(missing.exists())
        self.store.close()
        (self.directory / DATABASE).unlink()
        before = set(self.directory.iterdir())
        with self.assertRaises(StorageError):
            self.feed()
        self.assertEqual(set(self.directory.iterdir()), before)
        (self.directory / ".owner").unlink()
        with self.assertRaises(StorageError):
            read_sync_diagnostics(self.directory)
        self.assertFalse((self.directory / ".owner").exists())

    def test_schema_three_is_not_migrated_and_newer_or_corrupt_schema_is_not_repaired(self):
        older = self.root / "m2"
        with patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:3]):
            initialize_store(older)
        before = {p.name: p.read_bytes() for p in older.iterdir()}
        for reader in (read_event_feed, read_sync_diagnostics):
            with self.assertRaisesRegex(StorageError, "^schema_migration_required$"):
                reader(older)
        self.assertEqual({p.name: p.read_bytes() for p in older.iterdir()}, before)
        with self.store.transaction() as db:
            db.execute("INSERT INTO schema_migration VALUES (99,?,0)", ("a" * 64,))
        before_bytes = (self.directory / DATABASE).read_bytes()
        with self.assertRaisesRegex(StorageError, "^schema_newer_than_application$"):
            self.feed()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before_bytes)

    def test_checksum_invalid_namespace_and_policy_fail_closed_without_writes(self):
        cases = (("UPDATE schema_migration SET checksum=? WHERE version=4", ("a" * 64,), "schema_checksum_mismatch"),
                 ("UPDATE store_state SET stream_uuid=?", ("x" * 36,), "invalid_store_state"),
                 ("UPDATE sync_state SET lifecycle_policy_version=2", (), "unsupported_sync_policy"))
        for index, (sql, args, expected) in enumerate(cases):
            directory = self.root / f"bad-{index}"
            initialize_store(directory)
            db = sqlite3.connect(directory / DATABASE, autocommit=True)
            if expected == "invalid_store_state":
                db.execute("DROP TRIGGER stream_identity_immutable")
            db.execute(sql, args)
            db.close()
            before = (directory / DATABASE).read_bytes()
            with self.assertRaisesRegex(StorageError, f"^{expected}$"):
                read_event_feed(directory)
            self.assertEqual((directory / DATABASE).read_bytes(), before)

    def test_symlink_world_readable_hardlinked_and_bad_marker_stores_are_rejected(self):
        path = self.directory / DATABASE
        alias = self.root / "alias"
        alias.symlink_to(self.directory, target_is_directory=True)
        with self.assertRaisesRegex(StorageError, "^unsafe_store_directory$"):
            read_event_feed(alias)
        path.chmod(0o644)
        with self.assertRaisesRegex(StorageError, "^unsafe_store_file$"):
            self.feed()
        path.chmod(0o600)
        hardlink = self.root / "hardlink"
        os.link(path, hardlink)
        with self.assertRaisesRegex(StorageError, "^unsafe_store_file$"):
            self.feed()
        hardlink.unlink()
        (self.directory / ".owner").write_text("incorrect marker\n")
        with self.assertRaisesRegex(StorageError, "^invalid_store_marker$"):
            self.feed()

    def test_unsafe_sidecar_and_unsupported_wal_are_rejected(self):
        sidecar = self.directory / (DATABASE + "-journal")
        sidecar.symlink_to(self.root / "nonexistent")
        with self.assertRaisesRegex(StorageError, "^unsafe_store_file$"):
            self.feed()
        sidecar.unlink()
        self.store.close()
        db = sqlite3.connect(self.directory / DATABASE, autocommit=True)
        db.execute("PRAGMA journal_mode=WAL")
        db.close()
        before = set(self.directory.iterdir())
        with self.assertRaisesRegex(StorageError, "^unsupported_store_configuration$"):
            self.feed()
        self.assertEqual(set(self.directory.iterdir()), before)
        self.assertEqual((self.directory / DATABASE).read_bytes()[:16], b"SQLite format 3\x00")

    def test_journal_disappearing_during_connection_validation_is_a_normal_writer_race(self):
        import otter.event_query as query
        real_private_file = query.private_file

        def disappearing(path):
            if path.name == DATABASE + "-journal":
                raise FileNotFoundError()
            return real_private_file(path)

        with patch.object(query, "private_file", side_effect=disappearing):
            self.assertEqual(self.feed().events, ())
            self.assertEqual(read_sync_diagnostics(self.directory).generation, 0)

    def test_partial_lifecycle_and_corrupt_sqlite_are_not_silently_excluded(self):
        self.live()
        self.syncer.sync()
        db = self.store._db()
        db.execute("DROP TRIGGER event_lifecycle_retained")
        db.execute("DELETE FROM event_lifecycle")
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaisesRegex(StorageError, "^invalid_event_state$"):
            self.feed()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        corrupt = self.root / "corrupt"
        initialize_store(corrupt)
        (corrupt / DATABASE).write_bytes(b"not SQLite PRIVATE-CANARY")
        before = (corrupt / DATABASE).read_bytes()
        with self.assertRaisesRegex(StorageError, "^storage_sql_failed$"):
            read_event_feed(corrupt)
        self.assertEqual((corrupt / DATABASE).read_bytes(), before)
