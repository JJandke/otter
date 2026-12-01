"""Real-process DELETE-journal snapshots, bounded busy errors and recovery separation."""

import select
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

from otter._store_files import BUSY_MS, DATABASE, StorageError
from otter.event_query import _read_snapshot, _state_and_pending, read_event_feed, read_sync_diagnostics
import otter.event_query as query

from test_m3_sync import SyncFixture, event


class QueryConcurrencyTests(SyncFixture):
    def paused_process(self, code, *args):
        child = subprocess.Popen([sys.executable, "-c", code, str(self.directory), *args],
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
        self.assertTrue(ready, "child checkpoint timeout")
        marker = child.stdout.readline().strip()
        if marker != "READY":
            child.wait(timeout=5)
            self.fail("child failed before checkpoint: " + child.stderr.read())
        return child

    def writer(self):
        return self.paused_process('''
import sys
from pathlib import Path
from otter.storage import Store
from otter.synchronization import SynchronizationService
import otter.synchronization as sync
original = sync.persist_lifecycle_plan
def pause(*args, **kwargs):
    original(*args, **kwargs)
    print('READY',flush=True)
    sys.stdin.readline()
sync.persist_lifecycle_plan = pause
with Store(Path(sys.argv[1])) as store:
    SynchronizationService(store).sync()
''')

    def finish_writer(self, child):
        output, errors = child.communicate("\n", timeout=15)
        self.assertEqual(child.returncode, 0, errors)
        self.assertEqual(output, "")
        self.assertEqual(errors, "")

    def prepare_update(self):
        self.live([event(room="Before")])
        self.syncer.sync()
        before = read_event_feed(self.directory)
        self.live([event(room="After")])
        self.store.close()
        return before

    def test_uncommitted_sync_is_invisible_to_events_and_diagnostics_without_application_lock(self):
        before = self.prepare_update()
        child = self.writer()
        during = read_event_feed(self.directory)
        status = read_sync_diagnostics(self.directory)
        self.assertEqual(during.events, before.events)
        self.assertEqual((during.generation, during.pending_eligible_observations), (1, 1))
        self.assertEqual((status.generation, status.pending_eligible_observations), (1, 1))
        self.finish_writer(child)
        after = read_event_feed(self.directory)
        self.assertEqual((after.generation, after.pending_eligible_observations), (2, 0))
        self.assertEqual(after.events[0].room, "After")
        self.assertEqual(after.events[0].uid, before.events[0].uid)

    def test_feed_state_and_events_remain_one_snapshot_when_writer_starts_between_selects(self):
        before = self.prepare_update()
        children = []

        def interleave(db):
            state = _state_and_pending(db)
            children.append(self.writer())
            return state

        with patch.object(query, "_state_and_pending", side_effect=interleave):
            during = read_event_feed(self.directory)
        self.assertEqual(during.events, before.events)
        self.assertEqual((during.generation, during.pending_eligible_observations), (1, 1))
        self.finish_writer(children[0])
        self.assertEqual(read_event_feed(self.directory).generation, 2)

    def test_diagnostics_metadata_and_counts_remain_one_snapshot_across_writer_start(self):
        self.prepare_update()
        children = []

        def interleave(db):
            state = _state_and_pending(db)
            children.append(self.writer())
            return state

        with patch.object(query, "_state_and_pending", side_effect=interleave):
            status = read_sync_diagnostics(self.directory).safe_summary()
        self.assertEqual(status["last_processed_attempt_no"], 1)
        self.assertEqual((status["generation"], status["pending_eligible_observations"]), (1, 1))
        self.assertEqual(status["lifecycle_counts"]["present"], 1)
        self.finish_writer(children[0])
        self.assertEqual(read_sync_diagnostics(self.directory).generation, 2)

    def test_open_reader_blocks_writer_commit_until_snapshot_is_closed(self):
        before = self.prepare_update()
        with _read_snapshot(self.directory) as db:
            child = self.writer()
            child.stdin.write("\n")
            child.stdin.flush()
            state, pending = _state_and_pending(db)
            self.assertEqual((state["generation"], pending), (1, 1))
            self.assertEqual(db.execute("SELECT room FROM calendar_event").fetchone()[0], "Before")
            self.assertIsNone(child.poll())  # Commit cannot finish while this SHARED lock exists.
        output, errors = child.communicate(timeout=15)
        self.assertEqual((child.returncode, output, errors), (0, "", ""))
        self.assertEqual(read_event_feed(self.directory).events[0].uid, before.events[0].uid)
        self.assertEqual(read_event_feed(self.directory).generation, 2)

    def test_reader_ignores_whole_ingestion_application_lock_without_creating_lock_file(self):
        self.live()
        self.syncer.sync()
        with self.store.exclusive():
            self.assertEqual(len(read_event_feed(self.directory).events), 1)
            self.assertEqual(read_sync_diagnostics(self.directory).generation, 1)

    def test_external_exclusive_writer_yields_bounded_fixed_busy_error_and_no_mutation(self):
        self.live()
        self.syncer.sync()
        self.store.close()
        child = self.paused_process('''
import sqlite3,sys
from pathlib import Path
db=sqlite3.connect(Path(sys.argv[1])/'otter.sqlite3',autocommit=True)
db.execute('BEGIN EXCLUSIVE')
print('READY',flush=True)
sys.stdin.readline()
db.execute('ROLLBACK')
db.close()
''')
        before = (self.directory / DATABASE).read_bytes()
        for reader in (read_event_feed, read_sync_diagnostics):
            started = time.monotonic()
            with self.assertRaisesRegex(StorageError, "^storage_busy$"):
                reader(self.directory)
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, BUSY_MS / 1000 - 0.5)
            self.assertLess(elapsed, 15)
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.finish_writer(child)

    def test_interrupted_read_closes_connection_releases_shared_lock_and_keeps_data(self):
        self.live()
        self.syncer.sync()
        before = (self.directory / DATABASE).read_bytes()
        with patch.object(query, "_state_and_pending", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                read_event_feed(self.directory)
        with self.store.transaction():
            pass  # Would block if the reader leaked its SHARED lock.
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.assertEqual(read_event_feed(self.directory).generation, 1)

    def test_hot_journal_requires_writer_recovery_reader_never_repairs_or_replaces_it(self):
        self.live([event(f"Lecture {number}") for number in range(80)])
        self.syncer.sync()
        self.store.close()
        child = self.paused_process('''
import sqlite3,sys
from pathlib import Path
db=sqlite3.connect(Path(sys.argv[1])/'otter.sqlite3',autocommit=True)
db.execute('PRAGMA cache_size=1')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE calendar_event SET room=?',('UNCOMMITTED-'*500,))
print('READY',flush=True)
sys.stdin.readline()
''')
        child.kill()
        child.wait(timeout=5)
        journal = self.directory / (DATABASE + "-journal")
        self.assertTrue(journal.exists())
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.directory.iterdir()}
        for reader in (read_event_feed, read_sync_diagnostics):
            with self.assertRaisesRegex(StorageError, "^storage_sql_failed$"):
                reader(self.directory)
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.directory.iterdir()}, before)
        # A separate writable SQLite open performs recovery in this disposable
        # test only. The reader itself cannot do so, even after a crash.
        db = sqlite3.connect(self.directory / DATABASE, autocommit=True)
        db.execute("SELECT count(*) FROM calendar_event").fetchone()
        db.close()
        self.assertEqual(len(read_event_feed(self.directory).events), 80)
