"""Real SQLite failure/kill/lock recovery for synchronization; never live data."""

import select
import sqlite3
import subprocess
import sys
import time
from unittest.mock import Mock, patch

from otter._store_files import DATABASE, StorageError
from otter.backups import backup_store, check_store
from otter.ingestion import IngestionService
from otter.storage import Store
from otter.synchronization import SynchronizationError, SynchronizationService
import otter.synchronization as synchronization

from test_m3_sync import SyncFixture, NOW, event


class SyncRecoveryTests(SyncFixture):
    def test_every_initial_write_stage_rolls_back_identity_history_ledger_and_cursor(self):
        self.live()
        before = self.snapshot()
        stages = (("sync_observation", "INSERT"), ("calendar_event", "INSERT"), ("event_lifecycle", "INSERT"),
                  ("event_signature", "INSERT"), ("event_change", "INSERT"), ("event_observation", "INSERT"),
                  ("sync_state", "UPDATE"))
        for table, operation in stages:
            with self.subTest(table=table):
                with self.store.transaction() as db:
                    db.execute(f"CREATE TEMP TRIGGER injected_sync_failure BEFORE {operation} ON {table} "
                               "BEGIN SELECT RAISE(ABORT,'PRIVATE-FAILURE-CANARY'); END")
                try:
                    with self.assertRaisesRegex(StorageError, "^storage_constraint_failed$"):
                        self.syncer.sync()
                    self.assertEqual(self.snapshot(), before)
                finally:
                    with self.store.transaction() as db:
                        db.execute("DROP TRIGGER injected_sync_failure")
        self.assertEqual(self.syncer.sync().processed_observations, 1)
        check_store(self.directory)

    def test_existing_event_source_history_and_signature_update_roll_back_together(self):
        self.live()
        self.syncer.sync()
        self.live([event(minutes=90, room="Change")])
        before = self.snapshot()
        for table in ("calendar_event", "event_lifecycle", "event_signature", "event_change", "event_observation", "sync_state"):
            operation = "UPDATE" if table in {"calendar_event", "event_lifecycle", "sync_state"} else "INSERT"
            with self.subTest(table=table):
                with self.store.transaction() as db:
                    db.execute(f"CREATE TEMP TRIGGER injected_sync_failure BEFORE {operation} ON {table} "
                               "BEGIN SELECT RAISE(ABORT,'injected'); END")
                try:
                    with self.assertRaises(StorageError):
                        self.syncer.sync()
                    self.assertEqual(self.snapshot(), before)
                finally:
                    with self.store.transaction() as db:
                        db.execute("DROP TRIGGER injected_sync_failure")
        self.assertEqual(self.syncer.sync().modified_count, 1)

    def test_failure_on_second_observation_preserves_first_commit_and_resumes(self):
        self.live()
        self.live()
        self.live()
        original = synchronization.persist_lifecycle_plan
        calls = []

        def fail_second(*args, **kwargs):
            original(*args, **kwargs)
            calls.append(args[1].attempt_no)
            if len(calls) == 2:
                raise RuntimeError("PRIVATE-EXCEPTION-CANARY")

        with patch("otter.synchronization.persist_lifecycle_plan", side_effect=fail_second):
            with self.assertRaisesRegex(SynchronizationError, "^synchronization_failed$"):
                self.syncer.sync()
        self.assertEqual(self.rows("sync_state")[0][4], 1)
        uid = self.states()[0].calendar_uid
        with patch("otter.event_repository.allocate_event_identity", side_effect=AssertionError("reallocated")):
            result = self.syncer.sync()
        self.assertEqual((result.processed_observations, result.generation), (2, 3))
        self.assertEqual(self.states()[0].calendar_uid, uid)
        check_store(self.directory)

    def test_keyboard_interrupt_rolls_back_current_observation_and_releases_lock(self):
        self.live()
        before = self.snapshot()
        original = synchronization.persist_lifecycle_plan

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt()

        with patch("otter.synchronization.persist_lifecycle_plan", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.syncer.sync()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.syncer.sync().processed_observations, 1)

    def test_nested_transaction_cannot_commit_the_callers_transaction(self):
        self.live()
        with self.store.transaction() as db:
            with self.assertRaisesRegex(StorageError, "^nested_store_transaction$"):
                self.syncer.sync()
            self.assertTrue(db.in_transaction)
        self.assertEqual(len(self.rows("calendar_event")), 0)

    def paused_child(self, *, after_commit=False):
        code = '''
from pathlib import Path
from otter.storage import Store
from otter.synchronization import SynchronizationService
import otter.synchronization as sync
import sys
with Store(Path(sys.argv[1])) as store:
    if sys.argv[2] == 'before':
        original = sync.persist_lifecycle_plan
        def paused(*args, **kwargs):
            original(*args, **kwargs)
            print('READY', flush=True)
            sys.stdin.readline()
        sync.persist_lifecycle_plan = paused
        SynchronizationService(store).sync()
    else:
        SynchronizationService(store).sync()
        print('READY', flush=True)
        sys.stdin.readline()
'''
        child = subprocess.Popen([sys.executable, "-c", code, str(self.directory),
                                  "after" if after_commit else "before"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, bufsize=1)

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            for pipe in (child.stdin, child.stdout, child.stderr):
                pipe.close()

        self.addCleanup(cleanup)
        ready, _, _ = select.select([child.stdout], [], [], 15)
        self.assertTrue(ready, "child synchronization checkpoint timeout")
        marker = child.stdout.readline().strip()
        if marker != "READY":
            child.wait(timeout=5)
            self.fail("child failed before checkpoint: " + child.stderr.read())
        return child

    def test_sigkill_before_commit_recovers_without_partial_events_or_cursor(self):
        self.live()
        before = self.snapshot()
        self.store.close()
        child = self.paused_child()
        child.kill()
        child.wait(timeout=5)
        with Store(self.directory) as reopened:
            for table, rows in before.items():
                self.assertEqual([tuple(row) for row in reopened._db().execute(f"SELECT * FROM {table} ORDER BY rowid")], rows)
            self.assertEqual(SynchronizationService(reopened).sync().processed_observations, 1)
        check_store(self.directory)

    def test_sigkill_after_commit_before_output_does_not_process_again(self):
        self.live()
        self.store.close()
        child = self.paused_child(after_commit=True)
        child.kill()
        child.wait(timeout=5)
        with Store(self.directory) as reopened:
            before = reopened._db().execute("SELECT calendar_uid FROM calendar_event").fetchone()[0]
            result = SynchronizationService(reopened).sync()
            self.assertEqual((result.processed_observations, result.generation), (0, 1))
            self.assertEqual(reopened._db().execute("SELECT calendar_uid FROM calendar_event").fetchone()[0], before)

    def test_active_sync_excludes_other_sync_ingest_and_backup_without_provider_call(self):
        self.live()
        child = self.paused_child()
        with Store(self.directory) as other:
            provider = Mock()
            with self.assertRaisesRegex(StorageError, "^store_already_in_use$"):
                SynchronizationService(other).sync()
            with self.assertRaisesRegex(StorageError, "^store_already_in_use$"):
                IngestionService(other, clock=lambda: NOW).fetch(provider)
            provider.assert_not_called()
            with self.assertRaisesRegex(StorageError, "^store_already_in_use$"):
                backup_store(self.directory)
        child.kill()
        child.wait(timeout=5)
        self.assertEqual(self.syncer.sync().processed_observations, 1)

    def test_active_ingestion_store_lock_prevents_sync_from_running(self):
        self.live()
        with Store(self.directory) as other:
            with other.exclusive():
                with self.assertRaisesRegex(StorageError, "^store_already_in_use$"):
                    self.syncer.sync()
        self.assertEqual(self.syncer.sync().processed_observations, 1)

    def test_external_sqlite_writer_has_bounded_busy_failure_without_partial_state(self):
        self.live()
        before = self.snapshot()
        with sqlite3.connect(self.directory / DATABASE, autocommit=True) as external:
            external.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(StorageError, "^storage_busy$"):
                    self.syncer.sync()
            finally:
                external.execute("ROLLBACK")
            self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.syncer.sync().processed_observations, 1)

    def test_store_startup_validation_is_one_read_snapshot_and_leaves_no_open_transaction(self):
        from otter.storage import _state_check
        seen = []

        def inspect(connection):
            seen.append(connection.in_transaction)
            return _state_check(connection)

        with patch("otter.storage._state_check", side_effect=inspect), Store(self.directory) as other:
            self.assertFalse(other._db().in_transaction)
        self.assertEqual(seen, [True])
