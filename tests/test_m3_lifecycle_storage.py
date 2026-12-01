"""Compose M2 receipts and D with real SQLite; SQL writes are test fixtures only."""

import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from otter.backups import backup_store, check_store, restore_backup, verify_backup
from otter.event_lifecycle import initial_lifecycle, observation_ref, plan_event_lifecycle
from otter.event_matching import RetainedOccurrence
from otter.event_modifications import EventSourceState, PublicationRevision
from otter.ingestion import CapturedSnapshot, IngestionService
from otter.models import SnapshotCandidate
from otter.storage import Store, initialize_store
from provadis_m1.errors import InvalidResponse, NetworkError

import test_m2_storage as source_fixtures
from test_m3_foundation import seed_event


class LifecycleStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m3-lifecycle-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.directory = self.root / "data"
        initialize_store(self.directory)
        self.store = Store(self.directory)
        self.addCleanup(self.store.close)
        self.identity = seed_event(self.store)
        self.now = source_fixtures.NOW
        self.service = IngestionService(self.store, clock=lambda: self.now)
        first = self.store.eligible_observations()[0]
        self.row = first.candidate.events[0]
        source = EventSourceState(RetainedOccurrence(self.identity.event_id, self.row), self.identity.calendar_uid,
                                  PublicationRevision(1, first.received_at_utc_us), first.received_at_utc_us)
        self.current = initial_lifecycle(source, observation_ref(first))
        self.cursor = first.attempt_no

    def live(self, candidate):
        return self.service.fetch(lambda: CapturedSnapshot(candidate, self.now))

    def approve(self, result, reason="confirmed_empty"):
        baseline = self.store.attempt(result.observation_uuid)["baseline_attempt_no"]
        return self.service.approve(result.observation_uuid, expected_baseline_attempt_no=baseline, reason=reason)

    def apply_fixture(self, observation):
        """Persist one existing-event plan to verify schema/history compatibility.

        Not an implementation of E: no new allocation, discovery cursor service,
        CLI, arbitrary catalogue reconciliation, recovery or eligibility override.
        """
        plan = plan_event_lifecycle(observation, (self.current,))
        update = plan.updates[0]
        after = update.after
        self.assertTrue(all(row.outcome != "new" for row in plan.modifications.matches.rows))
        summary = plan.modifications.safe_summary()
        with self.store.transaction() as db:
            generation = db.execute("SELECT generation FROM sync_state").fetchone()[0] + 1
            db.execute("""INSERT INTO sync_observation(attempt_no,observation_uuid,received_at_utc_us,content_id,
                generation,matching_policy_version,lifecycle_policy_version,matched_count,modified_count,ambiguous_count)
                VALUES (?,?,?,?,?,1,1,?,?,?)""", (observation.attempt_no, observation.observation_uuid,
                    observation.received_at_utc_us, observation.content_id, generation,
                    summary["matched_count"], summary["modified_count"], summary["ambiguous_count"]))
            for row in plan.modifications.matches.rows:
                db.execute("INSERT INTO event_observation VALUES (?,?,?,?,?)",
                           (observation.attempt_no, row.ordinal, row.event_id, row.outcome, row.reason_code))
            if update.outcome != "deferred":
                event = after.source.occurrence.event
                db.execute("""UPDATE calendar_event SET end_utc_us=?,start_offset_seconds=?,end_offset_seconds=?,
                    building=?,room=?,last_seen_utc_us=?,last_seen_attempt_no=?,revision=?,last_modified_utc_us=?
                    WHERE event_id=?""", (event.end_utc_us, event.start_offset_seconds, event.end_offset_seconds,
                        event.building, event.room, after.source.last_seen_utc_us, after.last_seen.attempt_no,
                        after.source.publication.revision, after.source.publication.last_modified_utc_us, after.event_id))
                db.execute("""UPDATE event_lifecycle SET status=?,absence_count=?,first_cancel_attempt_no=?,
                    first_cancel_utc_us=?,last_absence_attempt_no=?,completed_missing_attempt_no=?,last_applied_attempt_no=?
                    WHERE event_id=?""", (after.status, after.absence_count,
                        after.first_cancel.attempt_no if after.first_cancel else None,
                        after.first_cancel.received_at_utc_us if after.first_cancel else None,
                        after.last_absence.attempt_no if after.last_absence else None,
                        after.completed_missing.attempt_no if after.completed_missing else None,
                        after.last_applied.attempt_no, after.event_id))
                if update.source_update is not None and update.source_update.signature_end_to_add is not None:
                    db.execute("INSERT INTO event_signature VALUES (?,?,?,?,?,?)", (after.event_id, event.title,
                        event.start_utc_us, event.end_utc_us, observation.attempt_no, update.source_update.ordinal))
                for change in update.history_changes:
                    db.execute("INSERT INTO event_change VALUES (?,?,?,?,?)", (after.event_id,
                        observation.attempt_no, change.kind, change.before_json, change.after_json))
            db.execute("UPDATE sync_state SET last_attempt_no=?,last_observation_uuid=?,last_received_at_utc_us=?,generation=?",
                       (observation.attempt_no, observation.observation_uuid, observation.received_at_utc_us, generation))
        self.current, self.cursor = after, observation.attempt_no
        check_store(self.directory)  # Full independent schema/content/lifecycle verification.
        return plan

    def apply_new_eligible(self):
        results = []
        for observation in self.store.eligible_observations(after_attempt_no=self.cursor):
            results.append(self.apply_fixture(observation))
        return results

    def accepted_empty(self):
        return self.approve(self.live(SnapshotCandidate(events=())))

    def test_invalid_failed_quarantined_and_reviewed_imports_do_not_count(self):
        self.now += timedelta(minutes=1)
        self.live(SnapshotCandidate(events=()))  # Suspicious; never approved.
        self.service.fetch(lambda: (_ for _ in ()).throw(InvalidResponse("malformed_json")))
        self.service.fetch(lambda: (_ for _ in ()).throw(NetworkError("network_request_failed")))
        self.service.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=(self.row,)))
        imported = self.service.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=()))
        self.approve(imported)
        self.assertEqual(self.apply_new_eligible(), [])
        self.assertEqual(self.current.absence_count, 0)
        self.assertEqual(self.cursor, 1)
        self.now += timedelta(minutes=1)
        self.accepted_empty()
        self.assertEqual(len(self.apply_new_eligible()), 1)
        self.assertEqual(self.current.absence_count, 1)

    def test_identical_live_empty_contents_are_three_distinct_counted_receipts(self):
        captures = []
        for count in (1, 2, 3):
            self.now += timedelta(minutes=1)
            result = self.accepted_empty()
            captures.append(result)
            self.apply_new_eligible()
            self.assertEqual(self.current.absence_count, count)
        self.assertEqual(len({result.content_id for result in captures}), 1)
        self.assertEqual(len({result.observation_uuid for result in captures}), 3)
        self.assertFalse(self.current.publishable)
        self.assertEqual(self.apply_new_eligible(), [])
        self.assertEqual(self.current.absence_count, 3)
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 1)

    def test_review_uses_original_pre_end_receipt_and_removal_restore_survives_backup(self):
        self.now = source_fixtures.NOW + timedelta(hours=1, seconds=-1)
        held = self.live(SnapshotCandidate(events=()))
        self.now += timedelta(minutes=30)
        self.approve(held)
        self.apply_new_eligible()
        self.assertEqual((self.current.status, self.current.absence_count), ("cancelled", 1))
        self.assertLess(self.current.first_cancel.received_at_utc_us, self.row.end_utc_us)
        # Re-approving the SAME receipt creates no new eligible observation.
        self.approve(held)
        self.assertEqual(self.apply_new_eligible(), [])
        for hour in (2, 3, 4):
            self.now = source_fixtures.NOW + timedelta(hours=hour)
            self.accepted_empty()
            self.apply_new_eligible()
        self.assertEqual((self.current.status, self.current.absence_count), ("removed", 3))
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM event_change").fetchone()[0], 4)
        removed_revision = self.current.source.publication.revision
        self.now = source_fixtures.NOW + timedelta(hours=5)
        short = replace(self.row, end_utc_us=self.row.start_utc_us + 30 * 1000000, room="Changed")
        self.assertEqual(self.live(SnapshotCandidate(events=(short,))).status, "accepted")
        result = self.apply_new_eligible()[0]
        self.assertEqual((self.current.status, self.current.absence_count), ("completed", 0))
        self.assertEqual(self.current.source.publication.revision, removed_revision + 1)
        self.assertEqual([change.kind for change in result.updates[0].history_changes], ["modified", "restored"])
        self.assertEqual(self.current.calendar_uid, self.identity.calendar_uid)
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM event_signature").fetchone()[0], 2)
        report = backup_store(self.directory)
        backup = self.directory / "backups" / report["backup_name"]
        destination = self.root / "restored"
        restore_backup(backup, destination)
        self.assertEqual(check_store(destination), verify_backup(backup))
        with Store(destination) as restored:
            self.assertEqual(restored._db().execute("SELECT calendar_uid FROM calendar_event").fetchone()[0], self.identity.calendar_uid)
            self.assertEqual(restored._db().execute("SELECT status,absence_count FROM event_lifecycle").fetchone()[:], ("completed", 0))

    def test_first_post_end_absence_remains_completed_history_without_warning(self):
        self.now = source_fixtures.NOW + timedelta(hours=1)
        self.accepted_empty()
        self.apply_new_eligible()
        self.assertEqual((self.current.status, self.current.absence_count), ("completed", 0))
        original_revision = self.current.source.publication.revision
        original_history = self.store._db().execute("SELECT count(*) FROM event_change").fetchone()[0]
        for _ in range(3):
            self.now += timedelta(hours=1)
            self.accepted_empty()
            self.apply_new_eligible()
        self.assertTrue(self.current.publishable)
        self.assertEqual(self.current.effective_title, self.row.title)
        self.assertEqual(self.current.source.publication.revision, original_revision)
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM event_change").fetchone()[0], original_history)

    def test_reviewed_duplicates_after_end_freeze_state_and_full_sqlite_check_still_passes(self):
        before = self.current
        self.now = source_fixtures.NOW + timedelta(hours=2)
        duplicate = self.live(SnapshotCandidate(events=(self.row, self.row)))
        self.approve(duplicate, reason="confirmed_duplicates")
        self.apply_new_eligible()
        self.assertEqual(self.current, before)
        self.assertGreater(self.cursor, self.current.last_applied.attempt_no)
        self.assertEqual(self.store._db().execute("SELECT generation FROM sync_state").fetchone()[0], 2)
        self.now += timedelta(seconds=1)
        self.accepted_empty()
        self.apply_new_eligible()
        self.assertEqual((self.current.status, self.current.absence_count), ("completed", 0))
