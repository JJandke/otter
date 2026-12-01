"""Explicit offline sync CLI, redacted results, and one composed fake-M1 journey."""

import contextlib
import io
import json
import os
import subprocess
import sys
from unittest.mock import patch

from otter.__main__ import main
from otter.backups import backup_store
from otter._store_files import DATABASE, StorageError
from otter.ingestion import IngestionService
from otter.m1_adapter import M1Provider

import test_auth_runner as runner
from test_m3_sync import SyncFixture, NOW


class SyncCLITests(SyncFixture):
    def cli(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = main(["sync", "--directory", str(self.directory), *args])
        finally:
            os.umask(previous)
        self.assertEqual(errors.getvalue(), "")
        for forbidden in ("Lecture", "PRIVATE-CANARY", "Bearer", str(self.root), "capture_digest"):
            self.assertNotIn(forbidden, output.getvalue())
        return code, json.loads(output.getvalue())

    def test_empty_and_normal_sync_print_only_safe_status_counts(self):
        code, empty = self.cli()
        self.assertEqual(code, 0)
        self.assertFalse(empty["result"]["initialized"])
        self.live()
        code, result = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(result["result"]["new_count"], 1)
        self.assertEqual(result["result"]["processed_observations"], 1)
        self.assertTrue(result["result"]["caught_up"])

    def test_cli_limit_and_repeated_invocation_resume(self):
        self.live()
        self.live()
        code, first = self.cli("--max-observations", "1")
        self.assertEqual(code, 0)
        self.assertEqual(first["result"]["pending_eligible_observations"], 1)
        code, second = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(second["result"]["processed_observations"], 1)

    def test_bad_limits_and_unknown_sensitive_flags_are_redacted(self):
        before = self.snapshot()
        for value in ("0", "-1"):
            code, result = self.cli("--max-observations", value)
            self.assertEqual(code, 11)
            self.assertEqual(result["reason"], "invalid_sync_limit")
        for args in (("--max-observations", "PRIVATE-CANARY"), ("--credentials-file", "PRIVATE-CANARY"),
                     ("--reset",)):
            code, result = self.cli(*args)
            self.assertEqual(code, 6)
            self.assertEqual(result["reason"], "invalid_arguments")
        self.assertEqual(self.snapshot(), before)

    def test_sync_never_initializes_missing_store_or_invokes_provider(self):
        absent = self.root / "missing"
        output = io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), patch("otter.__main__.M1Provider", side_effect=AssertionError("provider")):
                code = main(["sync", "--directory", str(absent)])
        finally:
            os.umask(previous)
        self.assertEqual(code, 9)
        self.assertFalse(absent.exists())
        self.live()
        with patch("otter.__main__.M1Provider", side_effect=AssertionError("provider")), \
                patch("otter.__main__.IngestionService", side_effect=AssertionError("ingestion")):
            self.assertEqual(self.cli()[0], 0)

    def test_unexpected_write_error_is_fixed_and_does_not_refetch(self):
        self.live()
        with patch("otter.synchronization.persist_lifecycle_plan", side_effect=RuntimeError("PRIVATE-CANARY")), \
                patch("otter.__main__.M1Provider", side_effect=AssertionError("refetch")):
            code, result = self.cli()
        self.assertEqual(code, 11)
        self.assertEqual(result["reason"], "synchronization_failed")
        self.assertEqual(len(self.rows("calendar_event")), 0)
        self.assertEqual(self.cli()[0], 0)

    def test_storage_busy_and_interrupt_have_existing_exit_semantics(self):
        self.live()
        for error, expected in ((StorageError("storage_busy"), 9), (KeyboardInterrupt(), 130)):
            with self.subTest(expected=expected), patch("otter.synchronization.persist_lifecycle_plan", side_effect=error):
                code, _ = self.cli()
                self.assertEqual(code, expected)
        self.assertEqual(len(self.rows("calendar_event")), 0)

    def test_separate_python_process_uses_committed_cursor_and_uid(self):
        self.live()
        child = subprocess.run([sys.executable, "-m", "otter", "sync", "--directory", str(self.directory)],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        uid = self.states()[0].calendar_uid
        repeated = subprocess.run([sys.executable, "-m", "otter", "sync", "--directory", str(self.directory)],
                                  capture_output=True, text=True, timeout=15)
        self.assertEqual(repeated.returncode, 0)
        self.assertEqual(json.loads(repeated.stdout)["result"]["processed_observations"], 0)
        self.assertEqual(self.states()[0].calendar_uid, uid)

    def test_actual_fake_m1_fetch_parser_storage_then_sync_without_extra_get(self):
        body = json.dumps({"ok": True, "message": "PRIVATE-CANARY", "count": 1, "data": [{
            "eventtitle": "SYNTHETIC-PRIVATE-LECTURE", "startdate": "2027-01-01T01:00:00+00:00",
            "enddate": "2027-01-01T02:00:00+00:00", "buildingname": None, "roomname": None,
            "email": "PRIVATE-CANARY", "personid": 987654321, "instructorname": "PRIVATE-CANARY"}]}).encode()
        harness, output = runner.RunnerTests(), io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), \
                    patch("otter.__main__.IngestionService", side_effect=lambda store, **kw:
                          IngestionService(store, clock=lambda: NOW, **kw)), \
                    patch("otter.__main__.M1Provider", side_effect=lambda *args, **kw:
                          M1Provider(*args, clock=lambda: NOW, **kw)):
                code = harness.invoke([runner.plan(runner.WET, "WetLogin")], body=body,
                    operation=lambda: main(["fetch", "--directory", str(self.directory),
                                           "--state-dir", str(self.root / "runtime" / ".m1-state")]))
        finally:
            os.umask(previous)
        self.assertEqual(code, 0, output.getvalue())
        harness.context.request.get.assert_called_once()
        harness.context.close.assert_called_once()
        with patch("otter.__main__.M1Provider", side_effect=AssertionError("extra fetch")):
            code, result = self.cli()
            self.assertEqual(code, 0)
            self.assertEqual(result["result"]["new_count"], 1)
        harness.context.request.get.assert_called_once()
        self.assertEqual(self.states()[0].source.occurrence.event.title, "SYNTHETIC-PRIVATE-LECTURE")
        report = backup_store(self.directory)
        backup = self.directory / "backups" / report["backup_name"]
        for forbidden in (b"PRIVATE-CANARY", b"987654321"):
            self.assertNotIn(forbidden, (self.directory / DATABASE).read_bytes())
            self.assertNotIn(forbidden, backup.read_bytes())

    def test_sync_does_not_require_playwright_imports(self):
        self.live()
        code = """
import builtins, sys
original = builtins.__import__
def no_browser(name, *args, **kwargs):
    if name == 'playwright' or name.startswith('playwright.'):
        raise ModuleNotFoundError('synthetic blocked browser dependency')
    return original(name, *args, **kwargs)
builtins.__import__ = no_browser
from otter.__main__ import main
raise SystemExit(main(['sync', '--directory', sys.argv[1]]))
"""
        child = subprocess.run([sys.executable, "-c", code, str(self.directory)],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertEqual(json.loads(child.stdout)["result"]["new_count"], 1)
