"""Issue #29: real synthetic M1/M2/M3/M4, public copy and durable run evidence.

Only the existing M1 transport and clocks are fake; no university access.
"""

import contextlib
import grp
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_auth_runner as auth
import otter.__main__ as cli
import otter.pipeline as pipeline
import otter.public_calendar as public
from otter.calendar_export import export_calendar
from otter.event_query import read_sync_diagnostics
from otter.ingestion import IngestionService
from otter.m1_adapter import M1Provider
from otter.storage import Store, initialize_store
from otter.synchronization import SynchronizationService
from test_m3_acceptance import PERSONAL, body
from test_m3_sync import NOW, event
PROJECT = Path(__file__).resolve().parents[1]


def synthetic(options, rows, now, status=200, operation=None):
    harness = auth.RunnerTests()
    with patch.dict(os.environ, {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}), \
            patch.object(pipeline, "IngestionService", side_effect=lambda store:
                         IngestionService(store, clock=lambda: now)), \
            patch.object(pipeline, "M1Provider", side_effect=lambda *a, **kw:
                         M1Provider(*a, clock=lambda: now, **kw)):
        result = harness.invoke([auth.plan(auth.WET, "WetLogin")], statuses=(status,),
            body=body(rows), operation=operation or (lambda: pipeline.run_pipeline(options)))
    return result, harness


class PipelineFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m5-c-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.data = self.root / "data"
        initialize_store(self.data)
        for name in ("runtime", "runtime/.m1-state", "export", "control", "public"):
            (self.root / name).mkdir(mode=0o700)
        self.web = self.root / "public"
        self.web.chmod(0o2750)
        self.output = self.web / "calendar.ics"
        self.options = pipeline.PipelineOptions(self.data, self.root/"runtime/.m1-state",
            self.root/"export/calendar.ics", self.web, self.root/"control", os.getgid())
        self.now = NOW

    def cycle(self, rows=None, status=200):
        self.now += timedelta(seconds=1)
        result, harness = synthetic(self.options, [event("Übung", room="A101")] if rows is None else rows,
                                    self.now, status)
        self.assertNotIn(PERSONAL, json.dumps(result))
        self.assertNotIn(str(self.root), json.dumps(result))
        return result, harness

    def baseline(self, rows=None):
        result, harness = self.cycle(rows)
        self.assertTrue(result["ok"], result)
        harness.context.request.get.assert_called_once()
        harness.context.close.assert_called_once()
        return self.state()

    def state(self):
        info = self.output.stat()
        return self.output.read_bytes(), info.st_ino, info.st_mtime_ns, stat.S_IMODE(info.st_mode), info.st_gid

    def success(self):
        return json.loads((self.options.control_directory/pipeline.SUCCESS).read_text())

    def pending(self):
        return json.loads((self.options.control_directory/pipeline.PENDING).read_text())

    def reconcile(self):
        return pipeline.run_pipeline(self.options, reconcile_only=True)


class PipelineTests(PipelineFixture):
    def test_real_transport_ingestion_sync_export_copy_and_private_receipt(self):
        self.baseline()
        self.assertEqual(self.state()[3:], (0o640, os.getgid()))
        self.assertEqual(self.output.read_bytes(), self.options.private_output.read_bytes())
        self.assertEqual(stat.S_IMODE(self.options.private_output.stat().st_mode), 0o600)
        self.assertEqual(self.success()["generation"], 1)
        self.assertEqual(self.success()["attempt_no"], 1)
        self.assertFalse((self.options.control_directory/pipeline.PENDING).exists())
        self.assertEqual(stat.S_IMODE((self.options.control_directory/pipeline.SUCCESS).stat().st_mode), 0o600)
        self.assertNotIn(PERSONAL.encode(), self.output.read_bytes())
        self.assertNotIn(b"987654321", self.output.read_bytes())

    def test_distinct_unchanged_fetch_advances_receipt_not_public_inode_mtime_or_ics_metadata(self):
        before = self.baseline()
        first = self.success()
        result, harness = self.cycle()
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["publication"]["changed"])
        self.assertFalse(result["publication"]["published"])
        self.assertEqual(self.state(), before)
        self.assertNotEqual(first["observation_uuid"], self.success()["observation_uuid"])
        self.assertGreater(self.success()["source_received_at_utc_us"], first["source_received_at_utc_us"])
        self.assertEqual(self.success()["generation"], 2)
        harness.context.request.get.assert_called_once()

    def test_network_failure_does_not_export_publish_or_advance_success(self):
        before = self.baseline()
        previous = self.success()
        with patch.object(pipeline.local, "export_calendar", side_effect=AssertionError("MUST NOT EXPORT")):
            result, _ = self.cycle(status=503)
        self.assertFalse(result["ok"])
        self.assertEqual((result["phase"], result["reason"]), ("fetch", "current_live_fetch_required"))
        self.assertEqual(self.state(), before)
        self.assertEqual(self.success(), previous)

    def test_quarantined_drop_and_empty_never_replace_ready_feed(self):
        rows = [event(str(i), day=i+1) for i in range(14)]
        before = self.baseline(rows)
        previous = self.success()
        for held in (rows[:1], []):
            result, _ = self.cycle(held)
            self.assertFalse(result["ok"])
            self.assertEqual(result["phase"], "fetch")
            self.assertEqual(self.state(), before)
            self.assertEqual(self.success(), previous)
        diagnostics = read_sync_diagnostics(self.data)
        self.assertEqual(diagnostics.held_live_observations, 2)

    def test_existing_ready_store_is_not_a_current_fetch_and_import_result_is_refused(self):
        before = self.baseline()
        with Store(self.data) as store:
            prior = IngestionService(store).result(self.success()["observation_uuid"])
        for fake in (prior, replace(prior, origin="import"), replace(prior, reviewed=True)):
            with patch.object(pipeline.IngestionService, "fetch", return_value=fake):
                result, _ = self.cycle()
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "current_live_fetch_required")
            self.assertEqual(self.state(), before)

    def test_failed_or_incomplete_sync_does_not_export_or_publish(self):
        before = self.baseline()
        for mode in ("error", "incomplete"):
            original = SynchronizationService.sync
            def partial(service):
                result = original(service, max_observations=1)
                return replace(result, pending_eligible_observations=1)
            with patch.object(pipeline.SynchronizationService, "sync",
                    side_effect=RuntimeError(PERSONAL)) if mode == "error" else \
                    patch.object(pipeline.SynchronizationService, "sync", partial):
                result, _ = self.cycle([event("Übung", room=mode)])
            self.assertFalse(result["ok"])
            self.assertEqual(result["phase"], "sync")
            self.assertEqual(self.state(), before)
        recovered, _ = self.cycle()
        self.assertTrue(recovered["ok"], recovered)

    def test_private_export_fractional_time_failure_retains_last_public_calendar(self):
        before = self.baseline()
        row = event("Übung", room="A101")
        result, _ = self.cycle([replace(row, end_utc_us=row.end_utc_us+1)])
        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "private_export")
        self.assertFalse(result["publication"]["published"])
        self.assertEqual(self.state(), before)

    def test_tampered_private_export_is_not_copied(self):
        before = self.baseline()
        def altered(*a, **kw):
            result = export_calendar(*a, **kw)
            self.options.private_output.write_bytes(b"not a calendar")
            return result
        with patch.object(pipeline.local, "export_calendar", altered):
            result, _ = self.cycle([event("Übung", room="A102")])
        self.assertEqual(result["reason"], "private_export_content_mismatch")
        self.assertEqual(self.state(), before)

    def test_missing_database_does_not_create_new_history_or_fetch(self):
        (self.data/"otter.sqlite3").unlink()
        with patch.object(pipeline, "M1Provider", side_effect=AssertionError("MUST NOT FETCH")):
            result = pipeline.run_pipeline(self.options)
        self.assertFalse(result["ok"])
        self.assertFalse((self.data/"otter.sqlite3").exists())
        self.assertFalse(self.output.exists())

    def test_in_process_overlap_rejected_before_provider_or_database(self):
        with pipeline.pipeline_lock(self.options.control_directory):
            with patch.object(pipeline, "M1Provider", side_effect=AssertionError("NO FETCH")), \
                    patch.object(pipeline, "Store", side_effect=AssertionError("NO STORE")):
                result = pipeline.run_pipeline(self.options)
        self.assertEqual(result["reason"], "pipeline_busy")

    def test_cross_process_cli_overlap_and_stable_lock_inode(self):
        lock = self.options.control_directory / pipeline.local._lock_name(pipeline.LOCK)
        group = grp.getgrgid(os.getgid()).gr_name
        args = [sys.executable, "-m", "otter", "pipeline", "--directory", str(self.data),
                "--state-dir", str(self.options.state_dir), "--private-output", str(self.options.private_output),
                "--control-directory", str(self.options.control_directory), "--public-directory", str(self.web),
                "--public-group", group]
        with pipeline.pipeline_lock(self.options.control_directory):
            inode = lock.stat().st_ino
            child = subprocess.run(args, capture_output=True, text=True, timeout=15, cwd=PROJECT,
                env=dict(os.environ, PYTHONPATH=str(PROJECT/"src"), PYTHONDONTWRITEBYTECODE="1"))
        self.assertEqual(child.returncode, 13, child.stdout + child.stderr)
        self.assertEqual(child.stderr, "")
        self.assertEqual(json.loads(child.stdout)["result"]["reason"], "pipeline_busy")
        self.baseline()
        self.assertEqual(lock.stat().st_ino, inode)

    def test_rename_succeeded_then_error_reports_committed_and_reconciles_original_source_time(self):
        self.baseline()
        previous = self.success()
        original = public.os.replace
        def committed(*a, **kw):
            result = original(*a, **kw)
            if (a == (public.NAME, public.NAME)
                    and os.fstat(kw["dst_dir_fd"]).st_ino == self.web.stat().st_ino):
                raise OSError(PERSONAL)
            return result
        with patch.object(public.os, "replace", committed):
            result, _ = self.cycle([event("Übung", room="A102")])
        self.assertFalse(result["ok"])
        self.assertTrue(result["publication"]["published"])
        self.assertEqual(result["publication"]["durability"], "uncertain")
        self.assertEqual(self.success(), previous)
        source_time = self.pending()["source_received_at_utc_us"]
        state = self.state()
        with patch.object(pipeline, "M1Provider", side_effect=AssertionError("NO FETCH")):
            reconciled = self.reconcile()
        self.assertTrue(reconciled["ok"], reconciled)
        self.assertEqual(reconciled["reconciliation"], "confirmed")
        self.assertEqual(self.success()["source_received_at_utc_us"], source_time)
        self.assertTrue(self.success()["reconciled"])
        self.assertEqual(self.state(), state)

    def test_pre_rename_failure_reconciliation_never_claims_success_or_promotes_candidate(self):
        before = self.baseline()
        previous = self.success()
        with patch.object(public, "_write_bytes", side_effect=OSError(PERSONAL)):
            result, _ = self.cycle([event("Übung", room="A102")])
        self.assertFalse(result["ok"])
        self.assertEqual(self.state(), before)
        self.assertTrue((self.options.control_directory/pipeline.PENDING).exists())
        reconciled = self.reconcile()
        self.assertEqual(reconciled["reconciliation"], "not_committed")
        self.assertEqual(self.success(), previous)
        self.assertEqual(self.state(), before)

    def test_receipt_write_failure_after_publication_keeps_good_ics_and_truthful_result(self):
        self.baseline()
        original = pipeline._save
        def fail_success(fd, name, value):
            if name == pipeline.SUCCESS:
                raise OSError(PERSONAL)
            return original(fd, name, value)
        with patch.object(pipeline, "_save", fail_success):
            result, _ = self.cycle([event("Übung", room="A102")])
        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "receipt")
        self.assertTrue(result["publication"]["published"])
        self.assertEqual(result["publication"]["durability"], "synced")
        self.assertTrue(self.reconcile()["ok"])

    def test_changed_generation_blocks_reconciliation_without_guessing_history(self):
        self.baseline()
        with patch.object(public, "_write_bytes", side_effect=OSError("FAIL")):
            result, _ = self.cycle([event("Übung", room="A102")])
        self.assertFalse(result["ok"])
        # A direct operator fetch/sync outside the pipeline changes the expected generation.
        self.now += timedelta(seconds=1)
        provider = lambda: None
        with Store(self.data) as store:
            from otter.ingestion import CapturedSnapshot
            from otter.models import SnapshotCandidate
            provider = lambda: CapturedSnapshot(SnapshotCandidate((event("Other"),)), self.now)
            IngestionService(store, clock=lambda: self.now).fetch(provider)
            SynchronizationService(store).sync()
        result = self.reconcile()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "pipeline_receipt_generation_mismatch")
        self.assertTrue((self.options.control_directory/pipeline.PENDING).exists())

    def test_root_production_legacy_overlap_and_symlink_paths_fail_before_fetch(self):
        for options in (replace(self.options, directory=Path("/var/lib/otter/data")),
                        replace(self.options, directory=Path("/home/ubuntu/provadis_timetable/data")),
                        replace(self.options, control_directory=self.web)):
            with patch.object(pipeline, "M1Provider", side_effect=AssertionError("NO FETCH")):
                self.assertFalse(pipeline.run_pipeline(options)["ok"])
        with patch.object(pipeline.os, "getuid", return_value=0):
            self.assertEqual(pipeline.run_pipeline(self.options)["reason"], "pipeline_must_not_run_as_root")
        linked = self.root/"link"
        linked.symlink_to(self.options.control_directory)
        self.assertFalse(pipeline.run_pipeline(replace(self.options, control_directory=linked))["ok"])

    def test_cli_pipeline_result_has_fixed_failure_and_no_private_diagnostics(self):
        output = io.StringIO()
        group = grp.getgrgid(os.getgid()).gr_name
        with contextlib.redirect_stdout(output):
            code = cli.main(["pipeline", "--directory", str(self.data), "--state-dir", str(self.options.state_dir),
                "--private-output", str(self.options.private_output), "--public-directory", str(self.web),
                "--control-directory", str(self.options.control_directory), "--public-group", group,
                "--reconcile-only"])
        self.assertEqual(code, 0, output.getvalue())
        self.assertTrue(json.loads(output.getvalue())["ok"])
        self.assertNotIn(str(self.root), output.getvalue())

    def test_upstream_exception_and_unrecognized_reason_are_never_printed(self):
        for error in (RuntimeError(PERSONAL), pipeline.PipelineError(PERSONAL)):
            with patch.object(pipeline, "M1Provider", side_effect=error):
                result = pipeline.run_pipeline(self.options)
            self.assertEqual(result["reason"], "pipeline_step_failed")
            self.assertNotIn(PERSONAL, json.dumps(result))

    def test_reconciliation_never_trusts_tampered_receipt_digest_or_source_identity(self):
        self.baseline()
        with patch.object(public, "_write_bytes", side_effect=OSError("FAIL")):
            result, _ = self.cycle([event("Übung", room="A102")])
        self.assertFalse(result["ok"])
        saved = self.pending()
        pending = self.options.control_directory/pipeline.PENDING
        for field, value in (("sha256", "0"*64), ("observation_uuid", "00000000-0000-0000-0000-000000000000")):
            pending.write_text(json.dumps({**saved, field: value}))
            result = self.reconcile()
            self.assertFalse(result["ok"])
            self.assertTrue(pending.exists())
        pending.write_text(json.dumps(saved))
        self.assertTrue(self.reconcile()["ok"])

    def test_invalid_pending_metadata_is_not_adopted_or_overwritten(self):
        self.baseline()
        with patch.object(public, "_write_bytes", side_effect=OSError("FAIL")):
            self.cycle([event("Übung", room="A102")])
        pending = self.options.control_directory/pipeline.PENDING
        saved = self.pending()
        for value in (None, [], {**saved, "schema": True}, {**saved, "event_count": False},
                      {**saved, "previous_sha256": "INVALID"}):
            raw = json.dumps(value)
            pending.write_text(raw)
            result = self.reconcile()
            self.assertEqual(result["reason"], "invalid_pipeline_receipt")
            self.assertEqual(pending.read_text(), raw)
        pending.write_text(json.dumps(saved))
        self.assertTrue(self.reconcile()["ok"])
