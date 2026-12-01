"""Read-only synchronization counts distinguish evidence, ambiguity and source failures."""

import json
from datetime import timedelta
from uuid import uuid4

from otter._store_files import DATABASE, StorageError
from otter.event_query import read_event_feed, read_sync_diagnostics
from otter.ingestion import ObservationContext
from otter.models import SnapshotCandidate
from provadis_m1.errors import InvalidResponse, NetworkError

from test_m3_sync import SyncFixture, NOW, event


class QueryDiagnosticsTests(SyncFixture):
    def diagnostics(self):
        return read_sync_diagnostics(self.directory).safe_summary()

    def test_empty_status_has_explicit_initialization_and_zero_counts(self):
        result = self.diagnostics()
        self.assertEqual(result["contract_version"], 1)
        self.assertFalse(result["initialized"])
        self.assertTrue(result["caught_up"])
        self.assertEqual(result["reason"], "no_eligible_live_observations")
        self.assertEqual(result["retained_event_count"], 0)
        self.assertEqual(result["lifecycle_counts"], {"present": 0, "cancelled": 0, "completed": 0, "removed": 0})
        self.assertEqual(result["latest_processed_ambiguous_rows"], 0)
        self.assertIsNone(result["last_processed_attempt_no"])
        self.assertIsNone(result["source"]["latest_live_observation"])

    def test_identical_contents_are_distinct_pending_receipts_and_limit_is_visible(self):
        first, second = self.live(), self.live()
        self.assertEqual(first.content_id, second.content_id)
        self.assertEqual(self.diagnostics()["pending_eligible_observations"], 2)
        self.syncer.sync(max_observations=1)
        result = self.diagnostics()
        self.assertEqual((result["generation"], result["pending_eligible_observations"]), (1, 1))
        self.assertEqual(result["last_processed_attempt_no"], first.attempt_no)
        self.assertFalse(result["caught_up"])
        self.syncer.sync()
        result = self.diagnostics()
        self.assertEqual(result["last_processed_attempt_no"], second.attempt_no)
        self.assertEqual(result["last_processed_received_at_utc_us"], 1798761600000000)
        self.assertTrue(result["caught_up"])

    def test_held_live_review_becomes_pending_once_without_reader_advancement(self):
        self.live()
        self.syncer.sync()
        held = self.live([])
        before = self.snapshot()
        result = self.diagnostics()
        self.assertEqual(result["pending_eligible_observations"], 0)
        self.assertEqual(result["source"]["held_live_observations"], 1)
        latest = result["source"]["latest_live_observation"]
        self.assertEqual(latest["status"], "suspicious")
        self.assertEqual(latest["assessment_reasons"], ["empty_timetable"])
        self.assertFalse(latest["eligible_for_sync"])
        self.assertEqual(self.snapshot(), before)
        self.now += timedelta(minutes=10)
        self.approve(held)
        result = self.diagnostics()
        self.assertEqual(result["pending_eligible_observations"], 1)
        self.assertEqual(result["source"]["held_live_observations"], 0)
        self.assertTrue(result["source"]["latest_live_observation"]["reviewed"])
        self.assertEqual(result["source"]["latest_live_observation"]["received_at_utc_us"], 1798761600000000)
        self.syncer.sync()
        self.assertEqual(self.diagnostics()["lifecycle_counts"]["cancelled"], 1)

    def test_caught_up_does_not_hide_failed_invalid_or_interrupted_live_observations(self):
        self.live()
        self.syncer.sync()
        for error, status, reason in ((NetworkError("PRIVATE-CANARY"), "failed", "fetch_failed"),
                                      (InvalidResponse("malformed_json"), "invalid", "malformed_json"),
                                      (KeyboardInterrupt(), "interrupted", "operator_interrupted")):
            with self.subTest(status=status):
                try:
                    self.ingestion.fetch(lambda: (_ for _ in ()).throw(error))
                except KeyboardInterrupt:
                    pass
                result = self.diagnostics()
                self.assertTrue(result["caught_up"])
                self.assertEqual(result["generation"], 1)
                source = result["source"]["latest_live_observation"]
                self.assertEqual(source["status"], status)
                self.assertEqual(source["reason"], reason)
                self.assertFalse(source["eligible_for_sync"])
                self.assertNotIn("PRIVATE-CANARY", json.dumps(result))

    def test_pending_started_attempt_is_reported_without_recovery_or_acceptance(self):
        context = ObservationContext(str(uuid4()), "live", NOW)
        self.ingestion._start(context)
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        result = self.diagnostics()
        self.assertEqual(result["source"]["started_live_observations"], 1)
        self.assertEqual(result["source"]["latest_live_observation"]["status"], "started")
        self.assertEqual(result["pending_eligible_observations"], 0)
        self.assertEqual({p.name: p.read_bytes() for p in self.directory.iterdir()}, before)

    def test_accepted_import_is_reported_but_does_not_replace_latest_live_status(self):
        self.ingestion.fetch(lambda: (_ for _ in ()).throw(NetworkError("network_request_failed")))
        self.ingestion.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=(event(),)))
        result = self.diagnostics()
        self.assertEqual(result["source"]["accepted_import_observations"], 1)
        self.assertEqual(result["source"]["latest_live_observation"]["status"], "failed")
        self.assertFalse(result["initialized"])
        self.assertEqual(result["pending_eligible_observations"], 0)
        self.assertEqual(read_event_feed(self.directory).events, ())

    def test_legacy_live_accepted_without_capture_is_reported_and_never_promoted(self):
        from test_m2_storage import seed_observation
        seed_observation(self.store)
        result = self.diagnostics()
        self.assertEqual(result["source"]["legacy_live_without_receipt"], 1)
        self.assertFalse(result["source"]["latest_live_observation"]["eligible_for_sync"])
        self.assertEqual(result["pending_eligible_observations"], 0)
        self.assertEqual(read_event_feed(self.directory).events, ())

    def test_lifecycle_counts_include_removed_and_publishable_history_separately(self):
        historical = event("Historical", day=-100)
        self.live([historical, event("Remove")])
        self.syncer.sync()
        for expected, status in ((1, "cancelled"), (1, "cancelled"), (0, "removed")):
            self.empty()
            self.syncer.sync()
            result = self.diagnostics()
            self.assertEqual(result["retained_event_count"], 2)
            self.assertEqual(result["publishable_event_count"], expected + 1)
            self.assertEqual(result["lifecycle_counts"]["completed"], 1)
            self.assertEqual(result["lifecycle_counts"][status], 1)
        self.live([event("Remove")])
        self.syncer.sync()
        result = self.diagnostics()
        self.assertEqual(result["lifecycle_counts"]["removed"], 0)
        self.assertEqual(result["retained_event_count"], 2)

    def test_current_ambiguity_rows_groups_deferred_events_and_history_are_distinct(self):
        self.live()
        self.syncer.sync()
        duplicate = self.live([event(), event(), event("New duplicate"), event("New duplicate")])
        self.approve(duplicate, reason="confirmed_duplicates")
        self.syncer.sync()
        result = self.diagnostics()
        self.assertEqual(result["latest_processed_ambiguous_rows"], 4)
        self.assertEqual(result["latest_processed_ambiguous_groups"], 2)
        self.assertEqual(result["latest_processed_deferred_events"], 1)
        self.assertEqual(result["latest_processed_ambiguity_reasons"]["duplicate_source"], 4)
        self.assertEqual(result["observations_with_ambiguity"], 1)
        self.assertTrue(result["caught_up"])
        self.live()
        self.syncer.sync()
        result = self.diagnostics()
        self.assertEqual(result["latest_processed_ambiguous_rows"], 0)
        self.assertEqual(result["latest_processed_deferred_events"], 0)
        self.assertEqual(result["observations_with_ambiguity"], 1)

    def test_all_ambiguous_first_observation_can_be_initialized_without_any_identity(self):
        self.approve(self.live([event(), event()]), reason="confirmed_duplicates")
        self.syncer.sync()
        result = self.diagnostics()
        self.assertTrue(result["initialized"])
        self.assertEqual(result["retained_event_count"], 0)
        self.assertEqual(result["latest_processed_ambiguous_rows"], 2)
        self.assertEqual(result["latest_processed_deferred_events"], 0)

    def test_unknown_stored_reason_is_fixed_and_malformed_assessment_fails_privately(self):
        failed = self.ingestion.fetch(lambda: (_ for _ in ()).throw(NetworkError("network_request_failed")))
        db = self.store._db()
        db.execute("UPDATE fetch_attempt SET reason_code='private_canary_unknown_reason' WHERE attempt_no=?",
                   (failed.attempt_no,))
        result = self.diagnostics()
        self.assertEqual(result["source"]["latest_live_observation"]["reason"], "unclassified_observation_failure")
        self.assertNotIn("private_canary_unknown_reason", json.dumps(result))
        db.execute("UPDATE fetch_attempt SET assessment_reasons=? WHERE attempt_no=?", ('["PRIVATE-CANARY"]', failed.attempt_no))
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaisesRegex(StorageError, "^invalid_source_diagnostics$"):
            self.diagnostics()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.assertEqual(read_event_feed(self.directory).events, ())

    def test_counts_only_summaries_do_not_contain_lecture_receipt_uid_hash_or_paths(self):
        result = self.live([event("PRIVATE-TITLE-CANARY", room="PRIVATE-ROOM-CANARY")])
        self.syncer.sync()
        data = read_sync_diagnostics(self.directory)
        feed = read_event_feed(self.directory)
        text = json.dumps(data.safe_summary()) + repr(data) + json.dumps(feed.safe_summary()) + repr(feed)
        digest = self.store._db().execute("SELECT digest FROM snapshot_content").fetchone()[0]
        for forbidden in ("PRIVATE-TITLE-CANARY", "PRIVATE-ROOM-CANARY", result.observation_uuid,
                          feed.events[0].uid, digest, str(self.root), "source_title", "content_id"):
            self.assertNotIn(forbidden, text)
