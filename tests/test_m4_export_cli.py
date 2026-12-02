"""Issue #24: offline CLI, safe diagnostics and publication error state."""

import contextlib
import io
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import otter.__main__ as cli
import otter.calendar_export as export
from otter._store_files import StorageError
from otter.calendar_export import CalendarExportError
from otter.calendar_projection import CalendarProjectionError
from otter.icalendar_output import CalendarSerializationError, validate_calendar

from test_m4_export import ExportFixture


class ExportCLITests(ExportFixture):
    def invoke(self, command, *args):
        output, errors = io.StringIO(), io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = cli.main([command, *map(str, args)])
        finally:
            os.umask(previous)
        self.assertEqual(errors.getvalue(), "")
        return code, json.loads(output.getvalue())

    def export_cli(self, *args):
        return self.invoke("ics-export", "--directory", self.directory, "--output", self.output, *args)

    def test_export_validate_inspect_report_safe_counts_digest_and_generation(self):
        self.live()
        self.syncer.sync()
        code, result = self.export_cli("--expected-generation", 1)
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])
        self.assertTrue(result["result"]["published"])
        self.assertEqual(result["result"]["generation"], 1)
        for command in ("ics-validate", "ics-inspect"):
            code, status = self.invoke(command, self.output)
            self.assertEqual(code, 0)
            self.assertEqual(status["result"]["sha256"], result["result"]["sha256"])
            self.assertEqual(status["result"]["event_count"], 1)
            self.assertNotIn("generation", status["result"])  # Not recoverable from bytes.
        self.assertEqual(self.export_cli()[1]["result"]["durability"], "unchanged")

    def test_empty_export_requires_explicit_validate_opt_in_inspect_reports_exception(self):
        self.empty()
        self.syncer.sync()
        self.assertEqual(self.export_cli()[0], 0)
        code, response = self.invoke("ics-validate", self.output)
        self.assertEqual((code, response["reason"]), (12, "calendar_empty_requires_opt_in"))
        code, response = self.invoke("ics-validate", self.output, "--allow-empty")
        self.assertEqual(code, 0)
        self.assertFalse(response["result"]["strict_rfc5545"])
        code, response = self.invoke("ics-inspect", self.output)
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["warning"], "empty_calendar_exception")
        self.assertIsNone(response["result"]["start_utc_min"])

    def test_commands_never_invoke_writers_authentication_network_or_migrations(self):
        self.baseline()
        with ExitStack() as stack:
            mocks = [stack.enter_context(patch.object(cli, name, side_effect=AssertionError("writer")))
                     for name in ("Store", "IngestionService", "SynchronizationService", "M1Provider",
                                  "initialize_store", "migrate_store")]
            mocks.append(stack.enter_context(patch("socket.create_connection", side_effect=AssertionError("network"))))
            mocks.append(stack.enter_context(patch("provadis_m1.browser.browser_run", side_effect=AssertionError("browser"))))
            self.assertEqual(self.export_cli()[0], 0)
            self.assertEqual(self.invoke("ics-validate", self.output)[0], 0)
            self.assertEqual(self.invoke("ics-inspect", self.output)[0], 0)
        for mock in mocks:
            mock.assert_not_called()

    def test_cli_works_in_another_process_with_playwright_imports_blocked(self):
        self.live()
        self.syncer.sync()
        code = '''
import importlib.abc,socket,sys
class BlockPlaywright(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,path,target=None):
  if fullname=='playwright' or fullname.startswith('playwright.'):
   raise AssertionError('Playwright import attempted')
sys.meta_path.insert(0,BlockPlaywright())
def blocked(*args,**kwargs): raise AssertionError('network')
socket.create_connection=blocked
from otter.__main__ import main
for args in (['ics-export','--directory',sys.argv[1],'--output',sys.argv[2]],
             ['ics-validate',sys.argv[2]],['ics-inspect',sys.argv[2]]):
 result=main(args)
 if result: raise SystemExit(result)
'''
        result = subprocess.run([sys.executable, "-c", code, str(self.directory), str(self.output)],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 3)

    def test_private_events_uids_paths_and_error_messages_are_not_logged(self):
        self.baseline()
        uid = validate_calendar(self.output.read_bytes()).events[0].uid
        for response in (self.export_cli()[1], self.invoke("ics-inspect", self.output)[1]):
            text = json.dumps(response)
            for secret in ("PRIVATE-TITLE", "PRIVATE-ROOM", uid, str(self.root), "content_id", "capture_digest"):
                self.assertNotIn(secret, text)
        with patch.object(cli, "export_calendar", side_effect=CalendarExportError("PRIVATE-ERROR-CANARY")):
            code, response = self.export_cli()
        self.assertEqual((code, response["reason"]), (12, "calendar_export_failed"))
        self.assertNotIn("PRIVATE-ERROR-CANARY", json.dumps(response))

    def test_invalid_flags_and_arguments_are_not_echoed(self):
        self.baseline()
        for args in (("--credentials-file", "PRIVATE-CANARY"), ("--expected-generation", "PRIVATE-CANARY"),
                     ("--fetch",), ("--allow-empty",)):
            with self.subTest(args=args):
                code, response = self.export_cli(*args)
                self.assertEqual((code, response["reason"]), (6, "invalid_arguments"))
                self.assertNotIn("PRIVATE-CANARY", json.dumps(response))

    def test_readiness_and_generation_errors_use_calendar_exit_code_without_publication(self):
        code, response = self.export_cli()
        self.assertEqual((code, response["reason"]), (12, "calendar_not_initialized"))
        self.assertFalse(response["result"]["published"])
        self.assertFalse(self.output.exists())
        self.baseline()
        before = self.target_state()
        for value in (0, 2):
            code, response = self.export_cli("--expected-generation", value)
            self.assertEqual(code, 12)
            self.assertFalse(response["result"]["published"])
            self.assertEqual(self.target_state(), before)

    def test_storage_and_projection_errors_preserve_exit_conventions_and_fixed_codes(self):
        self.baseline()
        cases = ((StorageError("storage_busy"), 9, "storage_busy"),
                 (CalendarProjectionError("PRIVATE-CANARY"), 12, "calendar_projection_failed"),
                 (CalendarSerializationError("PRIVATE-CANARY"), 12, "calendar_validation_failed"))
        for error, expected, reason in cases:
            with patch.object(cli, "export_calendar", side_effect=error):
                code, response = self.export_cli()
            self.assertEqual((code, response["reason"]), (expected, reason))
            self.assertFalse(response["result"]["published"])
            self.assertNotIn("PRIVATE-CANARY", json.dumps(response))

    def test_keyboard_interrupt_before_replacement_is_130_and_keeps_last_file(self):
        before = self.baseline()
        self.update()
        with patch.object(export, "_write_bytes", side_effect=KeyboardInterrupt()):
            code, response = self.export_cli()
        self.assertEqual((code, response["reason"]), (130, "operator_interrupted"))
        self.assertFalse(response["result"]["published"])
        self.assertEqual(self.target_state(), before)

    def test_failure_after_replacement_is_nonzero_but_reports_published_true(self):
        self.baseline()
        self.update()
        original = os.replace
        def after(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt()
        with patch.object(export.os, "replace", side_effect=after):
            code, response = self.export_cli()
        self.assertEqual((code, response["reason"]), (12, "published_durability_uncertain"))
        self.assertTrue(response["result"]["published"])
        self.assertEqual(response["result"]["generation"], 2)
        self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")

    def test_unknown_publication_state_and_busy_are_explicit_safe_results(self):
        self.baseline()
        self.update()
        original = os.replace
        def after(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("after replacement")
        with patch.object(export.os, "replace", side_effect=after), \
                patch.object(export, "_publication_state", return_value=None):
            code, response = self.export_cli()
        self.assertEqual((code, response["reason"]), (12, "calendar_publication_unknown"))
        self.assertIsNone(response["result"]["published"])
        for reason in ("calendar_export_busy", "calendar_io_failed"):
            with patch.object(cli, "export_calendar", side_effect=CalendarExportError(reason)):
                code, response = self.export_cli()
            self.assertEqual((code, response["reason"]), (12, reason))
            self.assertFalse(response["result"]["published"])

    def test_invalid_input_file_fails_without_reading_or_logging_private_content(self):
        self.output.write_bytes(b"PRIVATE-CANARY: invalid ICS")
        self.output.chmod(0o600)
        before = self.output.read_bytes()
        for command in ("ics-validate", "ics-inspect"):
            code, response = self.invoke(command, self.output)
            self.assertEqual(code, 12)
            self.assertNotIn("PRIVATE-CANARY", json.dumps(response))
            self.assertEqual(self.output.read_bytes(), before)
