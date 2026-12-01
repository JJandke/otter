"""Issue #13: real SQLite fixtures, not a premature synchronization engine."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from otter import migrations
from otter._store_files import DATABASE, StorageError
from otter.backups import backup_store, check_store, restore_backup, verify_backup
from otter.event_integrity import check_projection
from otter.event_models import allocate_event_identity
from otter.ingestion import CapturedSnapshot, IngestionService
from otter.models import SnapshotCandidate
from otter.storage import Store, initialize_store, migrate_store

import test_m2_storage as fixtures

M3_TABLES = {"calendar_event", "event_lifecycle", "event_signature", "sync_observation",
             "event_observation", "event_change", "sync_state"}


def single_candidate():
    return SnapshotCandidate(events=(fixtures.candidate().events[0],))


def seed_event(store, *, include_lifecycle=True):
    """Seed a coherent processed row to test persistence before Issue E exists."""
    result = IngestionService(store, clock=lambda: fixtures.NOW).fetch(
        lambda: CapturedSnapshot(single_candidate(), fixtures.NOW))
    observation = store.eligible_observations()[0]
    row = observation.candidate.events[0]
    with store.transaction() as db:
        stream = db.execute("SELECT stream_uuid FROM store_state").fetchone()[0]
        identity = allocate_event_identity(stream, result.observation_uuid, 0)
        db.execute("""INSERT INTO sync_observation(attempt_no,observation_uuid,received_at_utc_us,
            content_id,generation,matching_policy_version,lifecycle_policy_version,new_count)
            VALUES (?,?,?,?,1,1,1,1)""", (result.attempt_no, result.observation_uuid,
                                         observation.received_at_utc_us, result.content_id))
        db.execute("""INSERT INTO calendar_event VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (identity.event_id, identity.calendar_uid, result.attempt_no, 0, row.title,
                    row.start_utc_us, row.end_utc_us, row.start_offset_seconds, row.end_offset_seconds,
                    row.building, row.room, observation.received_at_utc_us, observation.received_at_utc_us,
                    result.attempt_no, 1, observation.received_at_utc_us))
        if include_lifecycle:
            db.execute("INSERT INTO event_lifecycle VALUES (?,'present',0,NULL,NULL,NULL,NULL,?)",
                       (identity.event_id, result.attempt_no))
        db.execute("INSERT INTO event_signature VALUES (?,?,?,?,?,0)",
                   (identity.event_id, row.title, row.start_utc_us, row.end_utc_us, result.attempt_no))
        db.execute("INSERT INTO event_observation VALUES (?,0,?,'new',NULL)",
                   (result.attempt_no, identity.event_id))
        projection = {**asdict(row), "status": "present", "absence_count": 0, "revision": 1}
        db.execute("INSERT INTO event_change VALUES (?,?,'created',NULL,?)",
                   (identity.event_id, result.attempt_no, json.dumps(projection)))
        db.execute("UPDATE sync_state SET last_attempt_no=?,last_observation_uuid=?,last_received_at_utc_us=?,generation=1",
                   (result.attempt_no, result.observation_uuid, observation.received_at_utc_us))
    return identity


class FoundationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m3-foundation-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.directory = self.root / "data"

    def old_snapshot(self, directory):
        with sqlite3.connect(directory / DATABASE) as db:
            return {name: db.execute(f"SELECT * FROM {name} ORDER BY 1").fetchall() for name in
                    ("schema_migration", "store_state", "fetch_attempt", "snapshot_content", "snapshot_event")}

    def test_fresh_store_has_empty_projection_without_replay(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            names = {r["name"] for r in store.schema()}
            self.assertTrue(M3_TABLES <= names)
            self.assertEqual(store._db().execute("SELECT generation,last_attempt_no FROM sync_state").fetchone()[:], (0, None))
            for name in M3_TABLES - {"sync_state"}:
                self.assertEqual(store._db().execute(f"SELECT count(*) FROM {name}").fetchone()[0], 0)
            self.assertEqual(store.eligible_observations(), ())
        self.assertEqual(check_store(self.directory)["schema_version"], 4)

    def test_populated_versions_one_two_three_upgrade_preserving_all_m2_data(self):
        original = migrations.MIGRATIONS
        for version in (1, 2, 3):
            with self.subTest(version=version):
                directory = self.root / f"version-{version}"
                with patch("otter.migrations.MIGRATIONS", original[:version]):
                    initialize_store(directory)
                    with Store(directory) as store:
                        fixtures.seed_observation(store)
                        if version >= 2:
                            IngestionService(store, clock=lambda: fixtures.NOW).fetch(
                                lambda: CapturedSnapshot(fixtures.candidate(), fixtures.NOW))
                before = self.old_snapshot(directory)
                with self.assertRaisesRegex(StorageError, "schema_migration_required"):
                    Store(directory)
                self.assertTrue(migrate_store(directory))
                after = self.old_snapshot(directory)
                self.assertEqual(after["schema_migration"][:version], before.pop("schema_migration"))
                for name, rows in before.items():
                    # Older versions acquire only the already shipped M2 columns.
                    self.assertEqual([row[:len(rows[0])] for row in after[name]], rows)
                backup = next((directory / "backups").glob("*.sqlite3"))
                self.assertEqual(verify_backup(backup)["schema_version"], version)
                restored = self.root / f"restored-{version}"
                self.assertTrue(restore_backup(backup, restored)["migration_required"])
                self.assertTrue(migrate_store(restored))
                self.assertEqual(check_store(restored)["schema_version"], 4)
                with Store(directory) as store:
                    self.assertEqual(store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 0)
                    self.assertEqual(len(store.eligible_observations()), 1 if version >= 2 else 0)
                stable = (directory / DATABASE).read_bytes()
                self.assertFalse(migrate_store(directory))
                self.assertEqual((directory / DATABASE).read_bytes(), stable)
                with patch("otter.migrations.MIGRATIONS", original[:3]):
                    with self.assertRaisesRegex(StorageError, "schema_newer_than_application"):
                        Store(directory)

    def test_version_three_upgrade_is_byte_for_byte_m2_row_preserving(self):
        with patch("otter.migrations.MIGRATIONS", migrations.MIGRATIONS[:3]):
            initialize_store(self.directory)
            with Store(self.directory) as store:
                seed_event_source = IngestionService(store, clock=lambda: fixtures.NOW)
                seed_event_source.fetch(lambda: CapturedSnapshot(single_candidate(), fixtures.NOW))
        before = self.old_snapshot(self.directory)
        migrate_store(self.directory)
        after = self.old_snapshot(self.directory)
        self.assertEqual(after.pop("schema_migration")[:3], before.pop("schema_migration"))
        self.assertEqual(after, before)

    def test_migration_backup_and_ddl_failure_leave_schema_three_intact(self):
        original = migrations.MIGRATIONS
        with patch("otter.migrations.MIGRATIONS", original[:3]):
            initialize_store(self.directory)
            with Store(self.directory) as store:
                fixtures.seed_observation(store)
        before = self.old_snapshot(self.directory)
        with patch("otter.storage.migration_backup", side_effect=StorageError("injected")):
            with self.assertRaisesRegex(StorageError, "injected"):
                migrate_store(self.directory)
        broken = migrations.Migration(4, (*original[3].statements, "INSERT INTO missing_table VALUES (1)"))
        with patch("otter.migrations.MIGRATIONS", (*original[:3], broken)):
            with self.assertRaises(StorageError):
                migrate_store(self.directory)
        self.assertEqual(self.old_snapshot(self.directory), before)
        with sqlite3.connect(self.directory / DATABASE) as db:
            self.assertFalse(M3_TABLES & {r[0] for r in db.execute("SELECT name FROM sqlite_master")})
        self.assertEqual(verify_backup(next((self.directory / "backups").glob("*.sqlite3")))["schema_version"], 3)

    def test_corrupt_old_payload_is_rejected_before_migration_or_backup(self):
        with patch("otter.migrations.MIGRATIONS", migrations.MIGRATIONS[:3]):
            initialize_store(self.directory)
            with Store(self.directory) as store:
                fixtures.seed_observation(store)
        with sqlite3.connect(self.directory / DATABASE) as db:
            db.execute("UPDATE snapshot_content SET digest=?", ("0" * 64,))
        with self.assertRaisesRegex(StorageError, "content_integrity_failed"):
            migrate_store(self.directory)
        self.assertFalse((self.directory / "backups").exists())

    def test_shipped_migration_checksums_and_identity_name_format_are_fixed(self):
        self.assertEqual([migration.checksum for migration in migrations.MIGRATIONS[:3]], [
            "2d7140d2c9d89720db5c70623bb42fb7f7b558e9ddc3e2d0e79fddbb3d300efd",
            "7610f50a4a3f2a88dff00abd0264a2d8eb00f0f83e424d8f93037b20a7b1f202",
            "2af9622815467789804161101b7216ea093e675aac3e70d8ef71bdd35af858f6",
        ])
        identity = allocate_event_identity("b070f157-9bf9-43a3-b437-d0c0edf45952",
                                           "17e13509-67d8-4da9-9300-449bdbb12ed4", 0)
        self.assertEqual(identity.event_id, "e81204f9-9bf8-57a8-a88e-a307d21788e1")
        self.assertEqual(identity.calendar_uid, "e81204f9-9bf8-57a8-a88e-a307d21788e1@otter.invalid")

    def test_identity_allocation_is_stable_distinct_and_validated(self):
        stream, observation = str(uuid4()), str(uuid4())
        identity = allocate_event_identity(stream, observation, 0)
        self.assertEqual(identity, allocate_event_identity(stream, observation, 0))
        self.assertNotEqual(identity, allocate_event_identity(stream, observation, 1))
        self.assertNotEqual(identity, allocate_event_identity(stream, str(uuid4()), 0))
        self.assertNotEqual(identity, allocate_event_identity(str(uuid4()), observation, 0))
        for args in (("bad", observation, 0), (stream, "bad", 0), (stream, observation, -1),
                     (stream, observation, True), (stream, observation, 1.0)):
            with self.subTest(args=args), self.assertRaisesRegex(StorageError, "invalid_event_identity_context"):
                allocate_event_identity(*args)

    def test_identity_history_cursor_survive_restart_backup_and_restore(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            identity = seed_event(store)
        check_store(self.directory)
        report = backup_store(self.directory)
        self.assertEqual(report["calendar_event_count"], 1)
        self.assertEqual(report["event_change_count"], 1)
        self.assertEqual(report["sync_generation"], 1)
        backup = self.directory / "backups" / report["backup_name"]
        restored = self.root / "restored"
        self.assertFalse(restore_backup(backup, restored)["migration_required"])
        self.assertEqual(check_store(restored), verify_backup(backup))
        for name in M3_TABLES:
            with sqlite3.connect(self.directory / DATABASE) as source, sqlite3.connect(restored / DATABASE) as target:
                self.assertEqual(source.execute(f"SELECT * FROM {name}").fetchall(),
                                 target.execute(f"SELECT * FROM {name}").fetchall())
        child = subprocess.run([sys.executable, "-c", "from pathlib import Path; from otter.storage import Store; "
                                "import sys; s=Store(Path(sys.argv[1])); "
                                "print(s._db().execute('SELECT calendar_uid FROM calendar_event').fetchone()[0]); s.close()",
                                str(restored)], capture_output=True, text=True, timeout=10)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(child.stdout.strip(), identity.calendar_uid)

    def test_id_history_stream_and_cursor_cannot_be_deleted_or_replaced(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            seed_event(store)
            statements = [f"DELETE FROM {name}" for name in M3_TABLES]
            statements += [f"INSERT OR REPLACE INTO {name} SELECT * FROM {name}" for name in M3_TABLES]
            statements += ["UPDATE calendar_event SET event_id='00000000-0000-0000-0000-000000000000'",
                           "UPDATE calendar_event SET first_ordinal=1", "UPDATE calendar_event SET calendar_uid='changed'",
                           "UPDATE store_state SET stream_uuid='00000000-0000-0000-0000-000000000000'",
                           "UPDATE sync_observation SET generation=2", "UPDATE event_signature SET title='changed'",
                           "UPDATE event_observation SET ordinal=1", "UPDATE event_change SET after_json='{}'"]
            for sql in statements:
                with self.subTest(sql=sql), self.assertRaises(StorageError):
                    with store.transaction() as db:
                        db.execute(sql)
        check_store(self.directory)

    def test_inconsistent_cursor_and_partial_event_roll_back_atomically(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            with self.assertRaises(StorageError):
                with store.transaction() as db:
                    db.execute("UPDATE sync_state SET generation=1")
            self.assertEqual(store._db().execute("SELECT generation FROM sync_state").fetchone()[0], 0)
            # The M2 receipt commits, but every incomplete M3 write must roll back.
            with self.assertRaisesRegex(StorageError, "invalid_event_state"):
                seed_event(store, include_lifecycle=False)
            self.assertEqual(store._db().execute("SELECT count(*) FROM calendar_event").fetchone()[0], 0)
            self.assertEqual(store._db().execute("SELECT count(*) FROM sync_observation").fetchone()[0], 0)
            self.assertEqual(len(store.eligible_observations()), 1)
        check_store(self.directory)

    def test_lifecycle_state_count_constraints_reject_invalid_combinations(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            seed_event(store)
            for status, count in (("cancelled", 0), ("cancelled", 3), ("removed", 2), ("completed", 1), ("present", 1)):
                with self.subTest(status=status, count=count), self.assertRaises(StorageError):
                    with store.transaction() as db:
                        db.execute("UPDATE event_lifecycle SET status=?,absence_count=?", (status, count))

    def test_full_check_rejects_signature_corruption_with_intact_schema(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            seed_event(store)
        with sqlite3.connect(self.directory / DATABASE) as db:
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='event_signature_immutable'").fetchone()[0]
            db.execute("DROP TRIGGER event_signature_immutable")
            db.execute("UPDATE event_signature SET title='different'")
            db.execute(trigger)
        with self.assertRaisesRegex(StorageError, "invalid_event_signature"):
            backup_store(self.directory)
        self.assertFalse((self.directory / "backups").exists())

    def test_full_check_rejects_private_history_with_intact_schema(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            seed_event(store)
        with sqlite3.connect(self.directory / DATABASE) as db:
            trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='event_change_immutable'").fetchone()[0]
            db.execute("DROP TRIGGER event_change_immutable")
            db.execute("UPDATE event_change SET after_json=?", ('{"email":"PRIVATE-CANARY"}',))
            db.execute(trigger)
        with self.assertRaisesRegex(StorageError, "invalid_event_history"):
            check_store(self.directory)

    def test_full_check_rejects_current_fields_without_matching_source_evidence(self):
        initialize_store(self.directory)
        with Store(self.directory) as store:
            seed_event(store)
            with store.transaction() as db:
                db.execute("UPDATE calendar_event SET room='invented'")
        with self.assertRaisesRegex(StorageError, "invalid_event_state"):
            backup_store(self.directory)

    def test_history_rejects_private_unknown_fields_malformed_and_duplicate_keys(self):
        projection = {**asdict(single_candidate().events[0]), "status": "present", "absence_count": 0, "revision": 1}
        check_projection(json.dumps(projection))
        for value in ("{}", "[]", "null", "not-json", json.dumps({**projection, "email": "PRIVATE"}),
                      json.dumps(projection)[:-1] + ',"title":"duplicate"}',
                      json.dumps({**projection, "absence_count": True})):
            with self.subTest(value=value), self.assertRaisesRegex(StorageError, "invalid_event_history"):
                check_projection(value)
