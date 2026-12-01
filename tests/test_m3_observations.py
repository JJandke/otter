"""Eligible source observations remain separate from deduplicated contents."""

import sqlite3
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from otter._store_files import DATABASE, StorageError
from otter.ingestion import CapturedSnapshot, IngestionService, ObservationContext
from otter.models import SnapshotCandidate
from otter.storage import Store, initialize_store
from provadis_m1.errors import InvalidResponse, NetworkError

import test_m2_storage as fixtures


class ObservationReadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m3-observations-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name).resolve() / "data"
        initialize_store(self.directory)
        self.store = Store(self.directory)
        self.addCleanup(self.store.close)
        self.now = fixtures.NOW
        self.service = IngestionService(self.store, clock=lambda: self.now)

    def live(self, candidate=None):
        return self.service.fetch(lambda: CapturedSnapshot(
            fixtures.candidate() if candidate is None else candidate, self.now))

    def test_distinct_identical_live_receipts_are_ordered_and_read_only(self):
        first = self.live()
        self.now += timedelta(minutes=1)
        second = self.live()
        before = (self.directory / DATABASE).read_bytes()
        rows = self.store.eligible_observations()
        self.assertEqual([r.observation_uuid for r in rows], [first.observation_uuid, second.observation_uuid])
        self.assertEqual(rows[0].content_id, rows[1].content_id)
        self.assertLess(rows[0].received_at_utc_us, rows[1].received_at_utc_us)
        self.assertEqual(rows, self.store.eligible_observations())
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.assertNotIn("Synthetic", repr(rows))
        self.assertFalse(hasattr(rows[0], "capture_digest"))
        with self.assertRaises(FrozenInstanceError):
            rows[0].content_id = 99
        self.assertEqual(self.store._db().execute("SELECT generation FROM sync_state").fetchone()[0], 0)

    def test_pagination_limits_and_equal_receipt_times_preserve_distinct_observations(self):
        results = [self.live() for _ in range(3)]
        first = self.store.eligible_observations(limit=1)
        self.assertEqual(first[0].observation_uuid, results[0].observation_uuid)
        rest = self.store.eligible_observations(after_attempt_no=first[0].attempt_no,
                                               through_attempt_no=results[1].attempt_no)
        self.assertEqual([r.observation_uuid for r in rest], [results[1].observation_uuid])
        self.assertEqual(self.store.eligible_observations(after_attempt_no=results[-1].attempt_no), ())
        for kwargs in ({"after_attempt_no": -1}, {"after_attempt_no": True}, {"limit": 0},
                       {"limit": 10001}, {"limit": True}, {"through_attempt_no": -1},
                       {"through_attempt_no": False}, {"after_attempt_no": 2, "through_attempt_no": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(StorageError, "invalid_observation_range"):
                self.store.eligible_observations(**kwargs)

    def test_imports_legacy_holds_invalid_failed_and_interrupted_are_excluded(self):
        expected = self.live()
        self.service.import_candidate(str(uuid4()), fixtures.candidate)
        self.live(SnapshotCandidate(events=()))
        self.service.fetch(lambda: (_ for _ in ()).throw(InvalidResponse("malformed_json")))
        self.service.fetch(lambda: (_ for _ in ()).throw(NetworkError("network_request_failed")))
        with self.assertRaises(KeyboardInterrupt):
            self.service.fetch(lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
        fixtures.seed_observation(self.store)  # Legacy accepted/live row, no capture receipt.
        self.assertEqual([r.observation_uuid for r in self.store.eligible_observations()], [expected.observation_uuid])

    def test_reviewed_live_is_read_once_using_original_receipt_not_approval_time(self):
        first = self.live()
        held = self.live(SnapshotCandidate(events=()))
        receipt = self.store.attempt(held.observation_uuid)["received_at_utc_us"]
        self.assertEqual(len(self.store.eligible_observations(after_attempt_no=first.attempt_no)), 0)
        self.now += timedelta(minutes=20)
        self.service.approve(held.observation_uuid, expected_baseline_attempt_no=first.attempt_no, reason="confirmed_empty")
        rows = self.store.eligible_observations(after_attempt_no=first.attempt_no)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].reviewed)
        self.assertEqual(rows[0].received_at_utc_us, receipt)
        self.assertEqual(rows[0].observation_uuid, held.observation_uuid)
        self.service.approve(held.observation_uuid, expected_baseline_attempt_no=first.attempt_no, reason="confirmed_empty")
        self.assertEqual(self.store.eligible_observations(after_attempt_no=first.attempt_no), rows)

    def test_reviewed_import_remains_ineligible(self):
        first = self.live()
        held = self.service.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=()))
        self.service.approve(held.observation_uuid, expected_baseline_attempt_no=first.attempt_no, reason="confirmed_empty")
        self.assertEqual(self.store.eligible_observations(after_attempt_no=first.attempt_no), ())

    def test_reviewed_duplicates_preserve_rows_without_allocating_any_event(self):
        duplicate = fixtures.candidate().events[0]
        held = self.live(SnapshotCandidate(events=(duplicate, duplicate)))
        self.service.approve(held.observation_uuid, expected_baseline_attempt_no=None, reason="confirmed_duplicates")
        rows = self.store.eligible_observations()
        self.assertEqual(rows[0].candidate.event_count, 2)
        self.assertEqual(rows[0].candidate.events[0], rows[0].candidate.events[1])
        self.assertEqual(self.store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 0)

    def test_reprocessing_same_m2_capture_never_fabricates_an_observation(self):
        result = self.live()
        capture = CapturedSnapshot(fixtures.candidate(), self.now)
        replay = self.service.ingest_captured(ObservationContext(result.observation_uuid, "live", self.now), capture)
        self.assertEqual(result, replay)
        self.assertEqual(len(self.store.eligible_observations()), 1)

    def test_receipt_version_digest_time_and_payload_tampering_fail_closed(self):
        self.live()
        self.store.close()
        original = (self.directory / DATABASE).read_bytes()
        probes = (
            ("UPDATE fetch_attempt SET capture_format_version=99", "unsupported_content_version"),
            ("UPDATE fetch_attempt SET capture_digest='" + "0" * 64 + "'", "invalid_sync_receipt"),
            ("UPDATE fetch_attempt SET capture_received_at_utc_us=0", "invalid_sync_receipt"),
            ("UPDATE snapshot_event SET title='tampered'", "content_integrity_failed"),
        )
        for sql, reason in probes:
            with self.subTest(sql=sql):
                (self.directory / DATABASE).write_bytes(original)
                with sqlite3.connect(self.directory / DATABASE) as db:
                    for trigger in ("accepted_attempt_immutable", "captured_receipt_immutable", "accepted_payload_update_guard"):
                        db.execute(f"DROP TRIGGER {trigger}")
                    db.execute(sql)
                with Store(self.directory) as store:
                    with self.assertRaisesRegex(StorageError, reason):
                        store.eligible_observations()
        (self.directory / DATABASE).write_bytes(original)

    def test_time_regression_is_rejected_across_batch_boundary(self):
        first = self.live()
        self.now += timedelta(minutes=1)
        self.live()
        self.store.close()
        with sqlite3.connect(self.directory / DATABASE) as db:
            db.execute("DROP TRIGGER accepted_attempt_immutable")
            db.execute("DROP TRIGGER captured_receipt_immutable")
            db.execute("UPDATE fetch_attempt SET received_at_utc_us=0,capture_received_at_utc_us=0 WHERE attempt_no>?",
                       (first.attempt_no,))
        with Store(self.directory) as store:
            for after in (0, first.attempt_no):
                with self.subTest(after=after), self.assertRaisesRegex(StorageError, "observation_time_regressed"):
                    store.eligible_observations(after_attempt_no=after)
