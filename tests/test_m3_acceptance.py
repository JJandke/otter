"""Issue #19: composed offline M1->M2->M3->M4-view acceptance and recovery.

Only the existing HTML-backed M1 transport is fake. Parsing, assessment,
receipts, SQLite, sync, process restarts, queries and backups are real. Synthetic
origin=live is test evidence, never proof of a genuine university request.
"""

import contextlib
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import test_auth_runner as runner
from test_m3_sync import SyncFixture, NOW, event
from otter import migrations
from otter._store_files import DATABASE, StorageError
from otter.backups import backup_store, check_store, restore_backup, verify_backup
from otter.event_query import read_event_feed
from otter.ingestion import CapturedSnapshot, IngestionService
from otter.m1_adapter import FetchOptions, M1Provider
from otter.models import SnapshotCandidate
from otter.normalization import EPOCH
from otter.storage import Store, initialize_store

PERSONAL = "SYNTHETIC-API-PERSONAL-CANARY"


def body(events):
    def instant(value, offset):
        return (EPOCH + timedelta(microseconds=value)).astimezone(timezone(timedelta(seconds=offset))).isoformat()

    return json.dumps({"ok": True, "message": PERSONAL, "count": len(events), "data": [
        {"eventtitle": row.title, "startdate": instant(row.start_utc_us, row.start_offset_seconds),
         "enddate": instant(row.end_utc_us, row.end_offset_seconds), "buildingname": row.building,
         "roomname": row.room, "email": PERSONAL, "instructorname": PERSONAL,
         "groupname": PERSONAL, "personid": 987654321, "datasource": PERSONAL} for row in events]}).encode()


class M3AcceptanceTests(SyncFixture):
    def capture(self, rows, *, directory=None, status=200, raw=None):
        directory = self.directory if directory is None else directory
        harness = runner.RunnerTests()
        with Store(directory) as store, patch.dict(os.environ, {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}):
            provider = M1Provider(FetchOptions(state_dir=self.root / "runtime" / ".m1-state"),
                                  database_directory=directory, clock=lambda: self.now)
            result = harness.invoke([runner.plan(runner.WET, "WetLogin")], statuses=(status,),
                                    body=body(rows) if raw is None else raw,
                                    operation=lambda: IngestionService(store, clock=lambda: self.now).fetch(provider))
        harness.context.request.get.assert_called_once()
        harness.context.close.assert_called_once()
        self.assertNotIn(PERSONAL, json.dumps(result.safe_summary()))
        return result

    def cli(self, command, *args, directory=None, expected=0, private=False):
        argv = [sys.executable, "-m", "otter", command, *map(str, args)]
        if command not in {"verify-backup"}:
            argv += ["--directory", str(self.directory if directory is None else directory)]
        process = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
        self.assertEqual(process.stderr, "")
        for forbidden in (PERSONAL, "987654321", "Bearer", str(self.root)):
            self.assertNotIn(forbidden, process.stdout)
        if not private:
            self.assertNotIn("Physics", process.stdout)
        response = json.loads(process.stdout)
        return response.get("result", response)

    def sync_feed(self, directory=None):
        self.cli("sync", directory=directory)
        return self.cli("events", directory=directory, private=True)

    def assert_no_api_personal_data(self, *paths):
        for path in paths:
            self.assertNotIn(PERSONAL.encode(), path.read_bytes())
            self.assertNotIn(b"987654321", path.read_bytes())

    def test_semester_natural_completion_safe_modification_and_ambiguity_to_query(self):
        old = replace(event("Physics"), start_utc_us=1672531200000000, end_utc_us=1672534800000000)
        soon = replace(event("Physics"), start_utc_us=event().start_utc_us - 3600000000,
                       end_utc_us=event().start_utc_us - 3300000000)
        future = [event("Physics", day=1), event("Physics", day=2)]
        self.assertEqual(self.capture([old, soon, *future]).status, "accepted")
        first = self.sync_feed()
        original_uids = {row["start_utc_us"]: row["uid"] for row in first["events"]}
        self.now += timedelta(minutes=10)
        self.assertEqual(self.capture(future).status, "accepted")
        completed = self.sync_feed()
        self.assertEqual(len(completed["events"]), 4)
        self.assertEqual(sum(row["status"] == "completed" for row in completed["events"]), 2)
        semester = [*future, *(event("Physics", day=180 + n) for n in range(30))]
        self.assertEqual(self.capture(semester).status, "accepted")
        grown = self.sync_feed()
        self.assertEqual(len(grown["events"]), 34)
        self.assertEqual(len({row["uid"] for row in grown["events"]}), 34)
        self.assertTrue(all(row["building"] is None and row["room"] is None for row in grown["events"]))
        changed = replace(future[0], end_utc_us=future[0].end_utc_us + 1800000000, building="B", room="R")
        semester[0] = changed
        self.capture(semester)
        modified = self.sync_feed()
        updated = next(row for row in modified["events"] if row["start_utc_us"] == changed.start_utc_us)
        self.assertEqual((updated["uid"], updated["room"], updated["revision"]),
                         (original_uids[changed.start_utc_us], "R", 2))
        duplicate = self.capture([*semester, changed])
        self.assertEqual(duplicate.status, "suspicious")
        self.assertEqual(self.sync_feed(), modified)  # No qualifying evidence while held.
        self.approve(duplicate, reason="confirmed_duplicates")
        frozen = self.sync_feed()
        self.assertEqual(frozen["events"], modified["events"])
        status = self.cli("sync-status")
        self.assertEqual((status["latest_processed_ambiguous_rows"], status["latest_processed_deferred_events"]), (2, 1))
        self.capture(semester)
        final = self.sync_feed()
        self.assertEqual(final["events"], modified["events"])
        self.assertEqual(self.cli("sync-status")["latest_processed_ambiguous_rows"], 0)
        self.cli("check")
        self.assert_no_api_personal_data(self.directory / DATABASE)

    def test_before_end_cancellation_ignored_evidence_removal_restore_and_past_reappearance(self):
        self.capture([event("Physics")])
        original = self.sync_feed()["events"][0]
        self.now = NOW + timedelta(hours=1, minutes=59)
        held = self.capture([])
        self.assertEqual(self.cli("sync")["processed_observations"], 0)
        self.now += timedelta(minutes=20)  # Review is after end; original receipt remains before end.
        self.approve(held)
        cancelled = self.sync_feed()["events"][0]
        self.assertEqual((cancelled["title"], cancelled["uid"]), ("Abgesagt: Physics", original["uid"]))
        self.capture([], raw=b"PRIVATE-MALFORMED")
        self.capture([], status=503)
        self.ingestion.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=(event("Imported only"),)))
        self.capture([])  # Held and never reviewed; cannot contribute an absence.
        self.assertEqual(self.sync_feed()["events"], [cancelled])
        absent = [held]
        for count in (2, 3):
            self.now += timedelta(minutes=1)
            observation = self.capture([])
            absent.append(observation)
            self.approve(observation)
            feed = self.sync_feed()
            self.assertEqual(len(feed["events"]), 1 if count == 2 else 0)
            if count == 2:
                self.assertEqual(feed["events"][0], cancelled)
        self.assertEqual(len({row.observation_uuid for row in absent}), 3)
        self.assertEqual(len({row.content_id for row in absent}), 1)
        for _ in range(3):
            self.approve(self.capture([]))
            self.sync_feed()
        self.assertEqual(self.cli("sync-status")["lifecycle_counts"]["removed"], 1)
        report = self.cli("backup")
        backup = self.directory / "backups" / report["backup_name"]
        self.cli("verify-backup", backup)
        restored = self.root / "restored"
        self.cli("restore", backup, directory=restored)
        self.assertEqual(self.cli("sync", directory=restored)["processed_observations"], 0)
        self.assertEqual(self.capture([event("Physics")], directory=restored).status, "accepted")
        reappeared = self.sync_feed(restored)["events"][0]
        self.assertEqual((reappeared["uid"], reappeared["title"], reappeared["status"]),
                         (original["uid"], "Physics", "completed"))
        self.assertEqual(reappeared["revision"], original["revision"] + 3)
        self.assertEqual(self.cli("sync-status")["lifecycle_counts"]["removed"], 1)
        self.assertEqual(self.cli("sync-status", directory=restored)["lifecycle_counts"]["removed"], 0)
        self.cli("check", directory=restored)
        self.assert_no_api_personal_data(self.directory / DATABASE, backup, restored / DATABASE)

    def test_distinct_equal_captures_process_once_across_cli_restarts_and_restore(self):
        rows = [event("Physics", day=1), event("Physics", day=2)]
        first = self.capture(rows)
        before = self.sync_feed()
        second = self.capture(list(reversed(rows)))
        after = self.sync_feed()
        self.assertNotEqual(first.observation_uuid, second.observation_uuid)
        self.assertEqual(first.content_id, second.content_id)
        self.assertEqual(after["events"], before["events"])
        self.assertEqual(after["generation"], before["generation"] + 1)
        data = (self.directory / DATABASE).read_bytes()
        self.assertEqual(self.cli("sync")["processed_observations"], 0)
        self.assertEqual(self.cli("events", private=True), after)
        self.assertEqual((self.directory / DATABASE).read_bytes(), data)
        report = self.cli("backup")
        restored = self.root / "restored-equal"
        self.cli("restore", self.directory / "backups" / report["backup_name"], directory=restored)
        self.assertEqual(self.sync_feed(restored), after)

    def test_m2_versions_one_two_three_backup_migrate_replay_tombstones_without_fetch(self):
        from test_m2_storage import seed_observation
        original = migrations.MIGRATIONS
        for version in (1, 2, 3):
            with self.subTest(version=version):
                directory = self.root / f"schema-{version}"
                # Schema 2 predates expiry. Simulate its original availability
                # check while constructing old reviewed receipts, then exercise
                # real current migration/replay with no compatibility patch.
                availability = (patch.object(Store, "content_expired", return_value=False)
                                if version == 2 else contextlib.nullcontext())
                with patch.object(migrations, "MIGRATIONS", original[:version]), availability:
                    initialize_store(directory)
                    with Store(directory) as store:
                        if version == 1:
                            seed_observation(store)
                        else:
                            service = IngestionService(store, clock=lambda: NOW)
                            service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(event("Physics"),)), NOW))
                            for _ in range(3):
                                held = service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=()), NOW))
                                row = store.attempt(held.observation_uuid)
                                service.approve(held.observation_uuid, expected_baseline_attempt_no=row["baseline_attempt_no"],
                                                reason="confirmed_empty")
                before = sqlite3.connect(directory / DATABASE)
                checksums = before.execute("SELECT version,checksum FROM schema_migration ORDER BY version").fetchall()
                attempts = before.execute("SELECT * FROM fetch_attempt ORDER BY attempt_no").fetchall()
                before.close()
                self.cli("events", directory=directory, expected=9)
                self.cli("migrate", directory=directory)
                pre_backup = next((directory / "backups").glob("pre-migration-*.sqlite3"))
                self.assertEqual(verify_backup(pre_backup)["schema_version"], version)
                replay = self.cli("sync", directory=directory)
                self.assertEqual(replay["processed_observations"], 0 if version == 1 else 4)
                with Store(directory) as store:
                    db = store._db()
                    self.assertEqual([tuple(row) for row in db.execute("SELECT version,checksum FROM schema_migration ORDER BY version")][:version], checksums)
                    current_attempts = [tuple(row) for row in db.execute("SELECT * FROM fetch_attempt ORDER BY attempt_no")]
                    self.assertEqual([row[:len(old)] for row, old in zip(current_attempts, attempts)], attempts)
                    uid_rows = [tuple(row) for row in db.execute("SELECT event_id,calendar_uid FROM calendar_event")]
                self.assertEqual(read_event_feed(directory).events, ())
                self.assertEqual(read_event_feed(directory).initialized, version != 1)
                restored = self.root / f"restored-old-{version}"
                self.cli("restore", pre_backup, directory=restored)
                self.cli("sync", directory=restored, expected=9)
                self.cli("migrate", directory=restored)
                self.assertEqual(self.cli("sync", directory=restored)["processed_observations"], 0 if version == 1 else 4)
                with Store(restored) as store:
                    self.assertEqual([tuple(row) for row in store._db().execute("SELECT event_id,calendar_uid FROM calendar_event")], uid_rows)
                self.cli("check", directory=restored)

    def test_failed_reconciliation_keeps_old_feed_and_backup_resumes_pending_receipt_without_fetch(self):
        self.capture([event("Physics")])
        first = self.sync_feed()
        second = self.capture([event("Physics", room="Pending update")])
        db = self.store._db()
        db.execute("""CREATE TEMP TRIGGER fail_acceptance_write BEFORE UPDATE ON calendar_event
            BEGIN SELECT RAISE(ABORT,'PRIVATE-INJECTED-FAILURE'); END""")
        try:
            with self.assertRaisesRegex(StorageError, "^storage_constraint_failed$"):
                self.syncer.sync()
        finally:
            db.execute("DROP TRIGGER fail_acceptance_write")
        pending = self.cli("events", private=True)
        self.assertEqual(pending["events"], first["events"])
        self.assertEqual((pending["generation"], pending["pending_eligible_observations"]), (1, 1))
        backup = backup_store(self.directory)
        restored = self.root / "restored-pending"
        restore_backup(self.directory / "backups" / backup["backup_name"], restored)
        self.assertEqual(self.cli("sync", directory=restored)["processed_observations"], 1)
        final = self.cli("events", directory=restored, private=True)
        self.assertEqual((final["events"][0]["uid"], final["events"][0]["room"]),
                         (first["events"][0]["uid"], "Pending update"))
        with Store(restored) as store:
            self.assertEqual(store.latest_attempt_no(), second.attempt_no)
        self.assertEqual(self.cli("events", private=True), pending)
        self.assertEqual(check_store(restored)["sync_generation"], 2)
