"""Explicit private event export and counts-only status; neither can sync or fetch."""

import contextlib
import io
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from unittest.mock import patch

from otter.__main__ import main
from otter._store_files import DATABASE, StorageError
from otter.backups import backup_store
from otter.event_query import read_event_feed
from otter.m1_adapter import FetchOptions, M1Provider

import test_auth_runner as runner
from test_m3_sync import SyncFixture, event


class QueryCLITests(SyncFixture):
    def cli(self, command, *args):
        output, errors = io.StringIO(), io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = main([command, "--directory", str(self.directory), *args])
        finally:
            os.umask(previous)
        self.assertEqual(errors.getvalue(), "")
        return code, json.loads(output.getvalue())

    def test_explicit_events_export_matches_python_contract_and_is_private_json(self):
        self.live([event("PRIVATE-TITLE", room="PRIVATE-ROOM")])
        self.syncer.sync()
        code, result = self.cli("events")
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], read_event_feed(self.directory).to_private_dict())
        self.assertEqual(result["result"]["events"][0]["title"], "PRIVATE-TITLE")
        self.assertEqual(result["result"]["events"][0]["room"], "PRIVATE-ROOM")

    def test_sync_status_contains_counts_not_private_event_or_source_identifiers(self):
        source = self.live([event("PRIVATE-TITLE", room="PRIVATE-ROOM")])
        self.syncer.sync()
        code, result = self.cli("sync-status")
        self.assertEqual(code, 0)
        self.assertEqual(result["result"]["publishable_event_count"], 1)
        text = json.dumps(result)
        for forbidden in ("PRIVATE-TITLE", "PRIVATE-ROOM", source.observation_uuid,
                          read_event_feed(self.directory).events[0].uid, str(self.root), "content_id", "capture_digest"):
            self.assertNotIn(forbidden, text)

    def test_read_commands_never_construct_writer_ingestion_or_authentication(self):
        self.live()
        before = {p.name: p.read_bytes() for p in self.directory.iterdir()}
        with ExitStack() as stack:
            mocks = [stack.enter_context(patch(f"otter.__main__.{name}", side_effect=AssertionError("writer called")))
                     for name in ("Store", "IngestionService", "SynchronizationService", "M1Provider",
                                  "initialize_store", "migrate_store")]
            mocks.append(stack.enter_context(patch("otter.m1_adapter.load_credentials", side_effect=AssertionError("credentials"))))
            for command in ("events", "sync-status"):
                self.assertEqual(self.cli(command)[0], 0)
        for mock in mocks:
            mock.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in self.directory.iterdir()}, before)

    def test_invalid_flags_are_rejected_without_echoing_arguments(self):
        for command in ("events", "sync-status"):
            for args in (("--reset", "PRIVATE-CANARY"), ("--credentials-file", "/PRIVATE-CANARY"),
                         ("--after", "PRIVATE-CANARY"), ("--sync", "PRIVATE-CANARY")):
                with self.subTest(command=command, args=args):
                    code, response = self.cli(command, *args)
                    self.assertEqual(code, 6)
                    self.assertEqual(response["reason"], "invalid_arguments")
                    self.assertNotIn("PRIVATE-CANARY", json.dumps(response))

    def test_missing_store_and_known_or_unknown_read_errors_are_fixed_and_nonzero(self):
        self.store.close()
        (self.directory / DATABASE).unlink()
        for command in ("events", "sync-status"):
            code, response = self.cli(command)
            self.assertEqual(code, 9)
            self.assertEqual(response["reason"], "storage_io_failed")
            self.assertFalse((self.directory / DATABASE).exists())
        for reason, expected in (("storage_busy", "storage_busy"), ("invalid_source_diagnostics", "invalid_source_diagnostics"),
                                 ("PRIVATE-CANARY", "storage_failed")):
            with patch("otter.__main__.read_sync_diagnostics", side_effect=StorageError(reason)):
                code, response = self.cli("sync-status")
            self.assertEqual(code, 9)
            self.assertEqual(response["reason"], expected)
            self.assertNotIn("PRIVATE-CANARY", json.dumps(response))

    def test_unexpected_error_and_interrupt_never_export_partial_events(self):
        for error, code in ((RuntimeError("PRIVATE-CANARY"), 6), (KeyboardInterrupt(), 130)):
            with patch("otter.__main__.read_event_feed", side_effect=error):
                result_code, response = self.cli("events")
            self.assertEqual(result_code, code)
            self.assertNotIn("result", response)
            self.assertNotIn("PRIVATE-CANARY", json.dumps(response))

    def test_independent_cli_processes_return_identical_feed_after_sync_and_no_replay(self):
        self.live()
        self.syncer.sync()
        before = (self.directory / DATABASE).read_bytes()
        results = []
        for _ in range(2):
            process = subprocess.run([sys.executable, "-m", "otter", "events", "--directory", str(self.directory)],
                                     capture_output=True, text=True, timeout=15, check=True)
            self.assertEqual(process.stderr, "")
            results.append(json.loads(process.stdout)["result"])
        self.assertEqual(results[0], results[1])
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)

    def test_cli_and_python_reader_work_with_all_playwright_imports_blocked(self):
        code = '''
import importlib.abc,json,sys
from pathlib import Path
class NoPlaywright(importlib.abc.MetaPathFinder):
    def find_spec(self,fullname,path,target=None):
        if fullname == 'playwright' or fullname.startswith('playwright.'):
            raise RuntimeError('Playwright import attempted')
sys.meta_path.insert(0,NoPlaywright())
from otter.event_query import read_event_feed
assert read_event_feed(Path(sys.argv[1])).contract_version == 1
from otter.__main__ import main
raise SystemExit(main(['sync-status','--directory',sys.argv[1]]))
'''
        process = subprocess.run([sys.executable, "-c", code, str(self.directory)], capture_output=True,
                                 text=True, timeout=15, check=True)
        self.assertEqual(process.stderr, "")
        self.assertEqual(json.loads(process.stdout)["result"]["generation"], 0)

    def test_fake_m1_to_m2_sync_and_read_omit_unrelated_personal_api_metadata(self):
        payload = json.loads(runner.VALID)
        payload["personal_metadata"] = "API-PRIVATE-CANARY"
        for row in payload["data"]:
            row["instructor_email"] = "API-PRIVATE-CANARY"
            row["token"] = "API-PRIVATE-CANARY"
        harness = runner.RunnerTests()
        with patch.dict(os.environ, {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}):
            result = harness.invoke([runner.plan(runner.WET, "WetLogin")], body=json.dumps(payload).encode(),
                                    operation=lambda: self.ingestion.fetch(M1Provider(
                                        FetchOptions(state_dir=self.root / "runtime" / ".m1-state"),
                                        database_directory=self.directory, clock=lambda: self.now)))
        self.assertEqual(result.status, "accepted")
        self.syncer.sync()
        for command in ("events", "sync-status"):
            code, response = self.cli(command)
            self.assertEqual(code, 0)
            self.assertNotIn("API-PRIVATE-CANARY", json.dumps(response))
            self.assertNotIn("instructor_email", json.dumps(response))
            self.assertNotIn("Bearer", json.dumps(response))
        harness.context.request.get.assert_called_once()
        backup = backup_store(self.directory)
        for path in (self.directory / DATABASE, self.directory / "backups" / backup["backup_name"]):
            self.assertNotIn(b"API-PRIVATE-CANARY", path.read_bytes())
