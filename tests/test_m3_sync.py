"""Issue #17: actual M2-to-M3 reconciliation using private disposable SQLite."""

import contextlib
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from otter import migrations
from otter._store_files import DATABASE, StorageError
from otter.backups import backup_store, check_store, restore_backup
from otter.event_models import allocate_event_identity
from otter.event_repository import load_lifecycle_states
from otter.ingestion import CapturedSnapshot, IngestionService, ObservationContext
from otter.models import SnapshotCandidate
from otter.normalization import normalize_event
from otter.storage import Store, initialize_store, migrate_store
from otter.synchronization import SynchronizationError, SynchronizationService
from provadis_m1.errors import InvalidResponse, NetworkError

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
M3_TABLES = ("calendar_event", "event_lifecycle", "event_signature", "event_observation",
             "event_change", "sync_observation", "sync_state")


def event(title="Lecture", *, day=0, minutes=60, room=None, building=None):
    start = NOW + timedelta(days=day, hours=1)
    return normalize_event(title=title, start=start, end=start + timedelta(minutes=minutes),
                           building=building, room=room)


class SyncFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m3-sync-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.directory = self.root / "data"
        initialize_store(self.directory)
        self.store = Store(self.directory)
        self.addCleanup(self.store.close)
        self.now = NOW
        self.ingestion = IngestionService(self.store, clock=lambda: self.now)
        self.syncer = SynchronizationService(self.store)

    def live(self, rows=None):
        candidate = SnapshotCandidate(events=tuple([event()] if rows is None else rows))
        return self.ingestion.fetch(lambda: CapturedSnapshot(candidate, self.now))

    def approve(self, result, *, reason="confirmed_empty"):
        baseline = self.store.attempt(result.observation_uuid)["baseline_attempt_no"]
        return self.ingestion.approve(result.observation_uuid, expected_baseline_attempt_no=baseline, reason=reason)

    def empty(self):
        return self.approve(self.live([]))

    def states(self):
        with self.store.transaction() as db:
            return load_lifecycle_states(db)

    def rows(self, table):
        return [tuple(row) for row in self.store._db().execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def snapshot(self):
        return {table: self.rows(table) for table in M3_TABLES}


class SyncTests(SyncFixture):
    def test_empty_store_returns_explicit_no_live_evidence_without_mutation(self):
        before = (self.directory / DATABASE).read_bytes()
        result = self.syncer.sync().safe_summary()
        self.assertEqual(result["processed_observations"], 0)
        self.assertFalse(result["initialized"])
        self.assertTrue(result["caught_up"])
        self.assertEqual(result["reason"], "no_eligible_live_observations")
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)

    def test_new_occurrences_include_history_and_allocate_once_from_canonical_ordinals(self):
        historical = replace(event(), start_utc_us=1672531200000000, end_utc_us=1672534800000000)
        capture = self.live([event(day=1), historical, event()])
        m2_before = {table: self.rows(table) for table in ("fetch_attempt", "snapshot_content", "snapshot_event", "store_state")}
        result = self.syncer.sync()
        self.assertEqual((result.processed_observations, result.new_count, result.generation), (1, 3, 1))
        states = self.states()
        self.assertEqual(sorted(s.status for s in states), ["completed", "present", "present"])
        self.assertEqual(len({s.calendar_uid for s in states}), 3)
        stream = self.store._db().execute("SELECT stream_uuid FROM store_state").fetchone()[0]
        for row in self.store._db().execute("SELECT event_id,calendar_uid,first_ordinal FROM calendar_event"):
            expected = allocate_event_identity(stream, capture.observation_uuid, row["first_ordinal"])
            self.assertEqual((row["event_id"], row["calendar_uid"]), (expected.event_id, expected.calendar_uid))
        self.assertEqual({table: self.rows(table) for table in m2_before}, m2_before)
        check_store(self.directory)

    def test_unchanged_distinct_receipts_share_content_but_each_commit_once(self):
        first, second = self.live(), self.live()
        self.assertNotEqual(first.observation_uuid, second.observation_uuid)
        self.assertEqual(first.content_id, second.content_id)
        result = self.syncer.sync()
        self.assertEqual((result.processed_observations, result.new_count, result.matched_count), (2, 1, 1))
        self.assertEqual(len(self.rows("sync_observation")), 2)
        self.assertEqual(len(self.rows("calendar_event")), 1)
        self.assertEqual(len(self.rows("event_change")), 1)
        self.assertEqual(self.states()[0].source.publication.revision, 1)

    def test_caught_up_replay_is_byte_for_byte_noop_and_does_not_allocate(self):
        self.live()
        self.syncer.sync()
        before = (self.directory / DATABASE).read_bytes()
        with patch("otter.event_repository.allocate_event_identity", side_effect=AssertionError("reallocated")):
            result = self.syncer.sync()
        self.assertEqual(result.processed_observations, 0)
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)

    def test_normal_sync_only_processes_new_receipts_and_retains_uid_after_reopen(self):
        self.live()
        self.syncer.sync()
        uid = self.states()[0].calendar_uid
        self.now += timedelta(seconds=1)
        self.live([event(room="Changed")])
        self.store.close()
        with Store(self.directory) as reopened:
            result = SynchronizationService(reopened).sync()
            with reopened.transaction() as db:
                states = load_lifecycle_states(db)
        self.assertEqual(result.processed_observations, 1)
        self.assertEqual(result.modified_count, 1)
        self.assertEqual(states[0].calendar_uid, uid)
        self.assertEqual(states[0].source.occurrence.event.room, "Changed")

    def test_duration_changes_and_reversion_keep_uid_and_all_signatures(self):
        self.live()
        self.syncer.sync()
        uid = self.states()[0].calendar_uid
        for minutes in (90, 120, 60):
            self.now += timedelta(seconds=1)
            self.live([event(minutes=minutes)])
            result = self.syncer.sync()
            self.assertEqual(result.modified_count, 1)
            self.assertEqual(self.states()[0].calendar_uid, uid)
        self.assertEqual(len(self.rows("event_signature")), 3)
        self.assertEqual(self.states()[0].source.publication.revision, 4)
        check_store(self.directory)

    def test_room_clear_and_offset_change_preserve_uid_and_exact_values(self):
        self.live([event(room="R", building="B")])
        self.syncer.sync()
        uid = self.states()[0].calendar_uid
        changed = replace(event(), start_offset_seconds=3600, end_offset_seconds=7200)
        self.live([changed])
        self.syncer.sync()
        after = self.states()[0]
        self.assertEqual(after.calendar_uid, uid)
        self.assertEqual(after.source.occurrence.event, changed)

    def test_title_or_start_changes_are_new_occurrences_not_reused_uids(self):
        for changed in (event("Different"), event(day=1)):
            with self.subTest(changed=changed):
                directory = self.root / str(uuid4())
                initialize_store(directory)
                with Store(directory) as store:
                    service = IngestionService(store, clock=lambda: NOW)
                    service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(event(),)), NOW))
                    SynchronizationService(store).sync()
                    original = store._db().execute("SELECT calendar_uid FROM calendar_event").fetchone()[0]
                    service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(changed,)), NOW))
                    SynchronizationService(store).sync()
                    self.assertEqual(store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 2)
                    self.assertEqual(store._db().execute("SELECT count(*) FROM calendar_event WHERE calendar_uid=?", (original,)).fetchone()[0], 1)
                check_store(directory)

    def test_three_equal_live_absences_remove_then_restore_original_uid(self):
        self.live()
        self.syncer.sync()
        uid = self.states()[0].calendar_uid
        captures = []
        for count in (1, 2, 3):
            self.now += timedelta(minutes=1)
            captures.append(self.empty())
            result = self.syncer.sync()
            self.assertEqual(self.states()[0].absence_count, count)
            self.assertEqual(result.processed_observations, 1)
        self.assertEqual(len({r.content_id for r in captures}), 1)
        self.assertEqual(len({r.observation_uuid for r in captures}), 3)
        self.assertFalse(self.states()[0].publishable)
        self.live()
        self.syncer.sync()
        after = self.states()[0]
        self.assertEqual((after.status, after.absence_count, after.calendar_uid), ("present", 0, uid))
        self.assertEqual(len(self.rows("calendar_event")), 1)
        check_store(self.directory)

    def test_identical_absences_in_one_backlog_are_not_collapsed(self):
        self.live()
        for _ in range(3):
            self.now += timedelta(minutes=1)
            self.empty()
        result = self.syncer.sync()
        self.assertEqual(result.processed_observations, 4)
        self.assertEqual(self.states()[0].absence_count, 3)

    def test_late_review_after_caught_up_sync_is_not_lost(self):
        self.live()
        self.syncer.sync()
        held = self.live([])
        self.assertEqual(self.syncer.sync().processed_observations, 0)
        self.assertEqual(self.rows("sync_state")[0][1], 1)
        self.approve(held)
        self.assertEqual(self.syncer.sync().processed_observations, 1)
        self.assertEqual(self.states()[0].absence_count, 1)
        self.approve(held)
        self.assertEqual(self.syncer.sync().processed_observations, 0)
        self.assertEqual(self.states()[0].absence_count, 1)

    def test_first_reviewed_empty_is_valid_initialized_empty_calendar(self):
        self.empty()
        summary = self.syncer.sync().safe_summary()
        self.assertTrue(summary["initialized"])
        self.assertIsNone(summary["reason"])
        self.assertEqual(summary["processed_observations"], 1)
        self.assertEqual(self.states(), ())

    def test_imports_failures_quarantine_and_legacy_receiptless_rows_are_not_evidence(self):
        self.live()
        self.syncer.sync()
        before = self.snapshot()
        self.live([])
        self.ingestion.fetch(lambda: (_ for _ in ()).throw(InvalidResponse("malformed_json")))
        self.ingestion.fetch(lambda: (_ for _ in ()).throw(NetworkError("network_request_failed")))
        self.ingestion.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=(event(),)))
        imported = self.ingestion.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=()))
        self.approve(imported)
        import test_m2_storage as legacy
        legacy.seed_observation(self.store)  # accepted/live without a capture receipt
        self.assertEqual(self.syncer.sync().processed_observations, 0)
        self.assertEqual(self.snapshot(), before)

    def test_started_attempt_is_not_recovered_or_promoted_by_sync(self):
        self.live()
        self.syncer.sync()
        pending_id = str(uuid4())
        with self.store.transaction():
            self.store.begin_attempt(pending_id, origin="live", started_at=self.now)
        self.assertEqual(self.syncer.sync().processed_observations, 0)
        self.assertEqual(self.store.attempt(pending_id)["status"], "started")

    def test_completed_disappearance_and_pre_end_cancellation_remain_distinct(self):
        self.live([event("Complete", minutes=30), event("Cancel", minutes=90)])
        self.syncer.sync()
        self.now = NOW + timedelta(hours=1, minutes=45)
        self.empty()
        self.syncer.sync()
        states = {s.source.occurrence.event.title: s for s in self.states()}
        self.assertEqual(states["Complete"].status, "completed")
        self.assertEqual(states["Cancel"].absence_count, 1)
        for _ in range(2):
            self.now += timedelta(hours=1)
            self.empty()
            self.syncer.sync()
        states = {s.source.occurrence.event.title: s for s in self.states()}
        self.assertTrue(states["Complete"].publishable)
        self.assertEqual(states["Cancel"].status, "removed")
        check_store(self.directory)

    def test_review_after_end_uses_original_pre_end_receipt(self):
        self.live()
        self.syncer.sync()
        self.now = NOW + timedelta(hours=1, minutes=59)
        held = self.live([])
        self.now += timedelta(minutes=30)
        self.approve(held)
        self.syncer.sync()
        self.assertEqual(self.states()[0].status, "cancelled")

    def test_reviewed_duplicate_group_freezes_event_but_cursor_advances(self):
        self.live()
        self.syncer.sync()
        before = self.states()[0]
        self.now += timedelta(hours=3)
        duplicate = self.live([event(), event()])
        self.approve(duplicate, reason="confirmed_duplicates")
        result = self.syncer.sync()
        self.assertEqual(result.ambiguous_count, 2)
        self.assertEqual(self.states()[0], before)
        self.assertGreater(result.last_processed_attempt_no, before.last_applied.attempt_no)
        self.assertEqual(len(self.rows("calendar_event")), 1)
        check_store(self.directory)

    def test_initial_ambiguous_rows_allocate_nothing_then_later_unique_row_can_create(self):
        duplicate = self.live([event(), event()])
        self.approve(duplicate, reason="confirmed_duplicates")
        self.syncer.sync()
        self.assertEqual(self.states(), ())
        self.live()
        result = self.syncer.sync()
        self.assertEqual(result.new_count, 1)
        self.assertEqual(len(self.states()), 1)

    def test_unrelated_group_still_updates_when_another_group_is_ambiguous(self):
        self.live([event("A"), event("B")])
        self.syncer.sync()
        duplicate = self.live([event("A"), event("A", room="Other"), event("B", room="Changed")])
        # M2 distinguishes rows by all fields, so these identity-key duplicates need no override.
        self.assertEqual(duplicate.status, "accepted")
        result = self.syncer.sync()
        states = {s.source.occurrence.event.title: s for s in self.states()}
        self.assertEqual((result.ambiguous_count, result.modified_count), (2, 1))
        self.assertEqual(states["A"].last_applied.attempt_no, 1)
        self.assertEqual(states["B"].source.occurrence.event.room, "Changed")

    def test_max_observations_commits_prefix_then_resumes_without_duplicates(self):
        for _ in range(4):
            self.live()
        first = self.syncer.sync(max_observations=2)
        self.assertEqual((first.processed_observations, first.generation, first.pending_eligible_observations), (2, 2, 2))
        second = self.syncer.sync(max_observations=1)
        self.assertEqual((second.generation, second.pending_eligible_observations), (3, 1))
        self.assertEqual(self.syncer.sync().processed_observations, 1)
        self.assertEqual(len(self.rows("calendar_event")), 1)

    def test_invalid_limits_reject_before_any_transaction(self):
        before = self.snapshot()
        for limit in (0, -1, True, 1.2, "private"):
            with self.subTest(limit=limit), self.assertRaisesRegex(SynchronizationError, "^invalid_sync_limit$"):
                self.syncer.sync(max_observations=limit)
        self.assertEqual(self.snapshot(), before)

    def test_backup_restore_resumes_original_cursor_and_uid(self):
        self.live()
        self.syncer.sync()
        uid = self.states()[0].calendar_uid
        self.live([event(room="Pending")])
        report = backup_store(self.directory)
        restored = self.root / "restored"
        restore_backup(self.directory / "backups" / report["backup_name"], restored)
        with Store(restored) as store:
            result = SynchronizationService(store).sync()
            with store.transaction() as db:
                after = load_lifecycle_states(db)[0]
        self.assertEqual(result.processed_observations, 1)
        self.assertEqual(after.calendar_uid, uid)
        self.assertEqual(after.source.occurrence.event.room, "Pending")
        self.assertEqual(self.states()[0].source.occurrence.event.room, None)
        check_store(restored)

    def test_migrate_populated_m2_then_replay_complete_history_without_fetch(self):
        old = self.root / "schema-three"
        with patch("otter.migrations.MIGRATIONS", migrations.MIGRATIONS[:3]):
            initialize_store(old)
            with Store(old) as store:
                service = IngestionService(store, clock=lambda: NOW)
                service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(event(),)), NOW))
                service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(event(room="New"),)), NOW))
        migrate_store(old)
        with Store(old) as store, patch("otter.ingestion.IngestionService.fetch", side_effect=AssertionError("refetch")):
            result = SynchronizationService(store).sync()
            self.assertEqual((result.processed_observations, result.new_count, result.modified_count), (2, 1, 1))
        check_store(old)

    def test_semester_replay_keeps_completed_and_repeated_titles_without_cutoff(self):
        old = replace(event(), start_utc_us=1672531200000000, end_utc_us=1672534800000000)
        self.live([old, event()])
        self.now += timedelta(hours=3)
        self.live([event(day=180), event(day=181)])
        result = self.syncer.sync()
        self.assertEqual(result.new_count, 4)
        self.assertEqual(len(self.states()), 4)
        self.assertEqual(sum(s.status == "completed" for s in self.states()), 2)
        self.assertTrue(all(s.publishable for s in self.states()))

    def test_source_and_restoration_changes_persist_one_revision_and_final_projection(self):
        self.live()
        self.syncer.sync()
        for _ in range(3):
            self.empty()
            self.syncer.sync()
        before = self.states()[0]
        self.live([event(minutes=90, room="Changed")])
        self.syncer.sync()
        after = self.states()[0]
        self.assertEqual(after.source.publication.revision, before.source.publication.revision + 1)
        self.assertEqual(after.calendar_uid, before.calendar_uid)
        self.assertEqual(after.absence_count, 0)
        check_store(self.directory)

    def test_unknown_policy_or_corrupt_cursor_fails_without_rewriting_state(self):
        self.live()
        with self.assertRaises(StorageError):
            with self.store.transaction() as db:
                db.execute("UPDATE sync_state SET matching_policy_version=99")
        with self.assertRaises(StorageError):
            with self.store.transaction() as db:
                db.execute("UPDATE sync_state SET generation=1")
        self.assertEqual(self.syncer.sync().processed_observations, 1)

    def test_m2_retry_of_same_uuid_does_not_enqueue_another_sync_observation(self):
        first = self.live()
        self.syncer.sync()
        replay = self.ingestion.ingest_captured(ObservationContext(first.observation_uuid, "live", self.now),
                                                CapturedSnapshot(SnapshotCandidate(events=(event(),)), self.now))
        self.assertEqual(replay.observation_uuid, first.observation_uuid)
        self.assertEqual(self.syncer.sync().processed_observations, 0)
        self.assertEqual(len(self.rows("sync_observation")), 1)

    def test_corrupt_pending_payload_fails_before_any_state_is_committed(self):
        self.live()
        self.store._db().execute("UPDATE snapshot_content SET digest=?", ("0" * 64,))
        before = self.snapshot()
        with self.assertRaisesRegex(StorageError, "^content_integrity_failed$"):
            self.syncer.sync()
        self.assertEqual(self.snapshot(), before)

    def test_corrupt_already_processed_content_is_not_used_as_matching_evidence(self):
        self.live()
        self.syncer.sync()
        self.store._db().execute("UPDATE snapshot_content SET digest=?", ("0" * 64,))
        before = self.snapshot()
        with self.assertRaisesRegex(StorageError, "^invalid_sync_receipt$"):
            self.syncer.sync()
        self.assertEqual(self.snapshot(), before)

    def test_future_bad_capture_version_stops_at_that_receipt_after_good_prefix(self):
        self.live()
        bad = self.live([event("Other")])
        with sqlite3.connect(self.directory / DATABASE) as db:
            guards = [(name, db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0])
                      for name in ("accepted_attempt_immutable", "captured_receipt_immutable")]
            for name, _ in guards:
                db.execute(f"DROP TRIGGER {name}")
            db.execute("UPDATE fetch_attempt SET capture_format_version=99 WHERE attempt_no=?", (bad.attempt_no,))
            for _, sql in guards:
                db.execute(sql)
        with self.assertRaisesRegex(StorageError, "^unsupported_content_version$"):
            self.syncer.sync()
        self.assertEqual(self.rows("sync_state")[0][1], 1)
        self.assertEqual(len(self.rows("calendar_event")), 1)

    def test_invalid_namespace_is_rejected_even_with_no_current_events(self):
        self.empty()
        db = self.store._db()
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='stream_identity_immutable'").fetchone()[0]
        db.execute("DROP TRIGGER stream_identity_immutable")
        db.execute("UPDATE store_state SET stream_uuid=?", ("x" * 36,))
        db.execute(trigger)
        before = self.snapshot()
        with self.assertRaisesRegex(StorageError, "^invalid_store_state$"):
            self.syncer.sync()
        self.assertEqual(self.snapshot(), before)

    def test_new_receipt_after_start_watermark_waits_until_next_sync(self):
        self.live()
        original = self.store.transaction
        injected = []

        @contextlib.contextmanager
        def transaction():
            with original() as db:
                yield db
            if not injected:
                injected.append(True)
                # Simulate new evidence after a commit without inventing an old UUID.
                with patch.object(self.store, "transaction", original):
                    self.live()

        with patch.object(self.store, "transaction", transaction):
            result = self.syncer.sync()
        self.assertEqual(result.processed_observations, 1)
        self.assertEqual(result.pending_eligible_observations, 1)
        self.assertEqual(self.syncer.sync().processed_observations, 1)

    def test_repository_writer_cannot_be_called_in_autocommit_mode(self):
        from otter.event_repository import persist_lifecycle_plan
        with self.assertRaisesRegex(StorageError, "^sync_transaction_required$"):
            persist_lifecycle_plan(self.store._db(), None, None, generation=1)
