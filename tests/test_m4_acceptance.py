"""Issue #26: disposable M1/M2/M3/M4 acceptance through actual local CLIs.

Only M1 transport and clocks are fake; no university access or existing profiles.
Local CLI invocations use separate processes. Controlled synchronization faults
exercise the existing transaction boundary without changing production behavior.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import otter.__main__ as cli
import otter.synchronization as synchronization
import test_auth_runner as runner
from otter._store_files import DATABASE
from otter.event_query import read_ics_export_feed
from otter.ingestion import IngestionService
from otter.m1_adapter import M1Provider
from otter.storage import Store
from otter.synchronization import SynchronizationError, SynchronizationService

from test_m3_acceptance import PERSONAL, body
from test_m3_sync import NOW, event
from test_m4_interoperability import expected_values, icalendar_values, vobject_values

PROJECT = Path(__file__).resolve().parents[1]


class M4AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m4-acceptance-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.output_dir = self.root / "publication"
        self.output_dir.mkdir(mode=0o700)
        self.output = self.output_dir / "calendar.ics"
        self.now = NOW
        self.local("init")

    def local(self, command, *args, directory=None, expected=0):
        directory = self.data if directory is None else directory
        argv = [command, *map(str, args)]
        if command not in {"ics-validate", "ics-inspect"}:
            argv.extend(("--directory", str(directory)))
        env = {**os.environ, "PYTHONPATH": str(PROJECT/"src"), "OTTER_BROWSER_TESTS": "0",
               "PYTHONDONTWRITEBYTECODE": "1"}
        process = subprocess.run([sys.executable, "-m", "otter", *argv], cwd=PROJECT,
                                 env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
        self.assertEqual(process.stderr, "")
        self.assertNotIn(PERSONAL, process.stdout)
        return json.loads(process.stdout)

    def fetch(self, rows, *, directory=None, status=200, expected=0):
        self.now += timedelta(seconds=1)
        directory = self.data if directory is None else directory
        output, errors = io.StringIO(), io.StringIO()
        harness = runner.RunnerTests()
        argv = ["fetch", "--directory", str(directory), "--state-dir", str(self.root/"runtime"/".m1-state")]
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                    patch.dict(os.environ, {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}), \
                    patch.object(cli, "IngestionService", side_effect=lambda store, **kw:
                                 IngestionService(store, clock=lambda: self.now, **kw)), \
                    patch.object(cli, "M1Provider", side_effect=lambda *a, **kw:
                                 M1Provider(*a, clock=lambda: self.now, **kw)):
                code = harness.invoke([runner.plan(runner.WET, "WetLogin")], statuses=(status,),
                                      body=body(rows), operation=lambda: cli.main(argv))
        finally:
            os.umask(previous)
        self.assertEqual(code, expected, output.getvalue())
        self.assertEqual(errors.getvalue(), "")
        harness.context.request.get.assert_called_once()
        harness.context.close.assert_called_once()
        self.assertNotIn(PERSONAL, output.getvalue())
        result = json.loads(output.getvalue())
        if expected == 0:
            observation = result["result"]["observation"]
            self.assertEqual((observation["status"], observation["origin"]), ("accepted", "live"))
            self.assertTrue(observation["eligible_for_sync"])
            self.assertFalse(observation["reviewed"])
        return result

    def state(self):
        info = self.output.stat()
        return self.output.read_bytes(), info.st_ino, info.st_mtime_ns, info.st_mode & 0o777

    def export(self, *, generation=None, directory=None, output=None, expected=0):
        output = self.output if output is None else output
        args = ["--output", output]
        if generation is not None:
            args.extend(("--expected-generation", generation))
        result = self.local("ics-export", *args, directory=directory, expected=expected)
        if expected == 0:
            data = self.data if directory is None else directory
            feed = read_ics_export_feed(data)
            content = output.read_bytes()
            self.assertEqual(vobject_values(content), expected_values(feed))
            self.assertEqual(icalendar_values(content), expected_values(feed))
            self.assertNotIn(PERSONAL.encode(), content)
            self.assertNotIn(b"987654321", content)
            self.assertEqual(result["result"]["generation"], feed.generation)
            self.assertEqual(result["result"]["event_count"], len(feed.events))
        return result

    def baseline(self, rows=None):
        receipt = self.fetch([event("Übung", room="Raum A101")] if rows is None else rows)
        synced = self.local("sync")["result"]
        self.assertEqual(synced["generation"], 1)
        self.export(generation=1)
        return receipt, self.state()

    def test_pipeline_restart_repeated_receipt_and_noop_preserve_bytes_uid_and_metadata(self):
        first, before = self.baseline()
        original = vobject_values(before[0])
        self.assertEqual(self.local("ics-validate", self.output)["result"]["event_count"], 1)
        inspected = self.local("ics-inspect", self.output)["result"]
        self.assertEqual(inspected["sha256"], self.export(generation=1)["result"]["sha256"])
        second = self.fetch([event("Übung", room="Raum A101")])
        self.assertNotEqual(first["result"]["observation"]["observation_uuid"],
                            second["result"]["observation"]["observation_uuid"])
        self.assertEqual(self.local("sync")["result"]["generation"], 2)
        result = self.export(generation=2)["result"]
        self.assertFalse(result["changed"])
        self.assertEqual(self.state(), before)
        self.assertEqual(vobject_values(self.output.read_bytes()), original)
        db = self.data / DATABASE
        db_before = db.read_bytes(), db.stat().st_mtime_ns
        self.assertEqual(self.local("sync")["result"]["processed_observations"], 0)
        self.export(generation=2)
        self.assertEqual((db.read_bytes(), db.stat().st_mtime_ns), db_before)
        rejected = self.export(generation=1, expected=12)
        self.assertEqual(rejected["reason"], "calendar_generation_mismatch")
        self.assertEqual(self.state(), before)

    def test_backup_restore_and_restart_preserve_ics_bytes_and_revision_history(self):
        self.baseline()
        self.fetch([event("Übung", room="Raum A102", minutes=90)])
        self.local("sync")
        self.export(generation=2)
        before = self.output.read_bytes()
        self.assertEqual(vobject_values(before)[0][5], 1)
        backup = self.local("backup")["result"]
        backup_file = self.data / "backups" / backup["backup_name"]
        self.local("verify-backup", backup_file)
        restored = self.root / "restored"
        self.local("restore", backup_file, directory=restored)
        self.local("check", directory=restored)
        restored_dir = self.root / "restored-publication"
        restored_dir.mkdir(mode=0o700)
        restored_file = restored_dir / "calendar.ics"
        source_before = (restored/DATABASE).read_bytes()
        self.export(generation=2, directory=restored, output=restored_file)
        self.assertEqual(restored_file.read_bytes(), before)
        self.assertEqual((restored/DATABASE).read_bytes(), source_before)
        self.assertEqual(self.local("sync", directory=restored)["result"]["processed_observations"], 0)
        self.assertFalse(self.export(generation=2, directory=restored, output=restored_file)["result"]["changed"])

    def test_failed_fetch_and_held_observation_preserve_existing_calendar_without_empty_export(self):
        rows = [event(f"Lecture {i}", day=i+1) for i in range(14)]
        _, before = self.baseline(rows)
        failed = self.fetch(rows, status=503, expected=7)
        self.assertFalse(failed["ok"])
        self.assertEqual(self.state(), before)
        held = self.fetch(rows[:1], expected=5)
        observation = held["result"]["observation"]
        self.assertEqual(observation["status"], "suspicious")
        self.assertFalse(observation["eligible_for_sync"])
        self.assertIsNotNone(observation["content_id"])
        self.assertEqual(self.state(), before)
        self.assertEqual(self.local("sync")["result"]["processed_observations"], 0)
        # Offline export can still inspect/reuse the last committed ready state.
        # Future M5 must gate a pipeline on the actual upstream result.
        self.assertFalse(self.export(generation=1)["result"]["changed"])
        self.assertEqual(self.state(), before)
        self.assertEqual(len(vobject_values(self.output.read_bytes())), 14)

    def test_limited_sync_blocks_partial_generation_then_restart_exports_final_state(self):
        _, before = self.baseline()
        self.fetch([event("Übung", room="Raum A102")])
        self.fetch([event("Übung", room="Raum A103")])
        partial = self.local("sync", "--max-observations", 1)["result"]
        self.assertEqual((partial["generation"], partial["pending_eligible_observations"]), (2, 1))
        rejected = self.export(generation=2, expected=12)
        self.assertEqual(rejected["reason"], "calendar_sync_pending")
        self.assertEqual(self.state(), before)
        self.assertEqual(self.local("sync")["result"]["generation"], 3)
        self.export(generation=3)
        self.assertEqual(vobject_values(self.output.read_bytes())[0][4:6], ("Raum A103", 2))
        self.assertEqual(vobject_values(before[0])[0][0], vobject_values(self.output.read_bytes())[0][0])

    def test_failed_sync_keeps_committed_prefix_unpublished_until_recovery(self):
        _, before = self.baseline()
        self.fetch([event("Übung", room="Raum A102")])
        self.fetch([event("Übung", room="Raum A103")])
        original = synchronization.persist_lifecycle_plan
        calls = 0
        def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = original(*args, **kwargs)
            if calls == 2:
                raise RuntimeError("SYNTHETIC-ROLLBACK-CANARY")
            return result
        with Store(self.data) as store, patch.object(synchronization, "persist_lifecycle_plan", fail_second):
            with self.assertRaisesRegex(SynchronizationError, "^synchronization_failed$"):
                SynchronizationService(store).sync()
        status = self.local("sync-status")["result"]
        self.assertEqual((status["generation"], status["pending_eligible_observations"]), (2, 1))
        self.assertEqual(self.export(expected=12)["reason"], "calendar_sync_pending")
        self.assertEqual(self.state(), before)
        result = self.local("sync")["result"]
        self.assertEqual((result["generation"], result["processed_observations"]), (3, 1))
        self.export(generation=3)
        self.assertEqual(vobject_values(self.output.read_bytes())[0][4:6], ("Raum A103", 2))

    def test_fractional_event_failure_retains_last_good_and_backup_restores_ready_feed(self):
        _, before = self.baseline()
        backup = self.local("backup")["result"]
        source = event("Übung", room="Raum A101")
        self.fetch([replace(source, end_utc_us=source.end_utc_us+1)])
        self.local("sync")
        error = self.export(expected=12)
        self.assertEqual(error["reason"], "fractional_calendar_time")
        self.assertEqual(error["result"], {"published": False, "changed": False})
        self.assertEqual(self.state(), before)
        restored = self.root / "restored-before-fractional"
        self.local("restore", self.data/"backups"/backup["backup_name"], directory=restored)
        # A separate restored store, never a destructive rollback of the original.
        self.assertFalse(self.export(directory=restored, generation=1)["result"]["changed"])
        self.assertEqual(self.state(), before)

    def test_lifecycle_and_historical_retention_survive_each_export_process(self):
        past = event("Historische Vorlesung", day=-100)
        current = event("Übung", room="Raum A101")
        self.baseline([past, current])
        original = vobject_values(self.output.read_bytes())
        past_row = next(row for row in original if row[1] == past.title)
        current_row = next(row for row in original if row[1] == current.title)
        for absence in range(1, 4):
            self.fetch([past])
            generation = self.local("sync")["result"]["generation"]
            self.export(generation=generation)
            rows = vobject_values(self.output.read_bytes())
            self.assertIn(past_row, rows)
            if absence < 3:
                self.assertEqual(next(row[1] for row in rows if row[0] == current_row[0]), "Abgesagt: Übung")
                if absence == 1:
                    warning = self.output.read_bytes()
                else:
                    self.assertEqual(self.output.read_bytes(), warning)
            else:
                self.assertEqual(rows, (past_row,))
        self.fetch([past, current])
        generation = self.local("sync")["result"]["generation"]
        self.export(generation=generation)
        restored = vobject_values(self.output.read_bytes())
        self.assertEqual(next(row for row in restored if row[0] == current_row[0])[1:6],
                         (current_row[1], current_row[2], current_row[3], current_row[4], 3))
        before_completion = self.output.read_bytes()
        self.now += timedelta(hours=2)
        self.fetch([past])
        generation = self.local("sync")["result"]["generation"]
        self.assertFalse(self.export(generation=generation)["result"]["empty"])
        self.assertEqual(self.output.read_bytes(), before_completion)
