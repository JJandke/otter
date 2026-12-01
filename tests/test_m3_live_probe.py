"""Offline tests of the explicitly invoked live gate; no real browser or account."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from argparse import Namespace
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import test_auth_runner as runner
from test_m3_acceptance import PERSONAL, body
from test_m3_sync import NOW, event
from otter.__main__ import main as otter_main
from otter.event_query import read_event_feed
from otter.event_models import EligibleObservation
from otter.ingestion import IngestionService
from otter.m1_adapter import M1Provider
from otter.storage import Store
from otter.models import SnapshotCandidate

spec = importlib.util.spec_from_file_location("m3_live_probe", Path(__file__).resolve().parents[1] / "scripts/check_m3_live.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class LiveProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-g-probe-tests-")
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name).resolve()
        self.directory = self.parent / "otter-m3-live-test"
        self.directory.mkdir(mode=0o700)
        self.credentials = self.parent / "credentials.env"
        self.credentials.write_text("OTTER_USERNAME=synthetic@example.invalid\nOTTER_PASSWORD=SYNTHETIC_TEST_PASSWORD\n")
        self.credentials.chmod(0o600)
        self.args = Namespace(directory=self.directory, credentials_file=self.credentials, decline_passkey=True)

    def invoke(self, *args):
        output = io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output):
                code = probe.main(["--directory", str(self.directory), "--credentials-file", str(self.credentials), *args])
        finally:
            os.umask(previous)
        text = output.getvalue()
        for forbidden in (str(self.parent), "Physics", PERSONAL, "SYNTHETIC_TEST_PASSWORD", "Bearer", "observation_uuid"):
            self.assertNotIn(forbidden, text)
        return code, json.loads(text)

    def fake_live(self, *, changed=False):
        original_command = probe.command
        calls = []

        def command(step, *args, live=False):
            if not live:
                return original_command(step, *args, live=False)
            calls.append(tuple(map(str, args)))
            fresh = step == "fresh_fetch"
            harness = runner.RunnerTests()
            rows = [event("Physics", day=1), event("Physics", day=2)]
            if changed and not fresh:
                rows[0] = replace(rows[0], room="Changed room")
            output = io.StringIO()
            previous = os.umask(0o077)
            try:
                with contextlib.redirect_stdout(output), \
                        patch.dict(os.environ, {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}), \
                        patch("otter.__main__.IngestionService", side_effect=lambda store, **kw:
                              IngestionService(store, clock=lambda: NOW, **kw)), \
                        patch("otter.__main__.M1Provider", side_effect=lambda *a, **kw:
                              M1Provider(*a, clock=lambda: NOW, **kw)):
                    code = harness.invoke([runner.plan(runner.DRY if fresh else runner.WET,
                                                      "DryLogin" if fresh else "WetLogin")],
                                          body=body(rows), operation=lambda: otter_main(list(map(str, args))))
            finally:
                os.umask(previous)
            self.assertEqual(code, 0, output.getvalue())
            harness.context.request.get.assert_called_once()
            return json.loads(output.getvalue())["result"]

        return command, calls

    def test_composed_probe_runs_two_fake_fetches_then_real_sync_queries_backup_and_restore(self):
        command, calls = self.fake_live()
        with patch.object(probe, "command", side_effect=command):
            code, result = self.invoke("--decline-passkey")
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["live_observation_count"], 2)
        self.assertTrue(result["strict_wet_reuse"])
        self.assertTrue(result["shared_content"])
        self.assertEqual(result["unchanged_events_checked"], 2)
        self.assertTrue(result["backup_restore_preserved_feed"])
        self.assertEqual(len(calls), 2)
        self.assertIn("--credentials-file", calls[0])
        self.assertIn("--decline-passkey", calls[0])
        self.assertNotIn("--credentials-file", calls[1])
        self.assertNotIn("--decline-passkey", calls[1])
        self.assertEqual(read_event_feed(self.directory / "data"), read_event_feed(self.directory / "restored"))
        with Store(self.directory / "data") as store:
            self.assertEqual(len(store.eligible_observations()), 2)

    def test_legitimate_location_change_allows_shared_content_false_without_weakening_uid_check(self):
        command, _ = self.fake_live(changed=True)
        with patch.object(probe, "command", side_effect=command):
            code, result = self.invoke("--decline-passkey")
        self.assertEqual(code, 0)
        self.assertFalse(result["shared_content"])
        self.assertEqual(result["unchanged_events_checked"], 2)
        self.assertTrue(result["unchanged_uids_preserved"])

    def test_nonempty_wrong_name_missing_or_symlink_root_is_rejected_before_any_child(self):
        sentinel = self.directory / "preserve.txt"
        sentinel.write_text("preserve")
        with patch.object(probe, "command") as command:
            code, result = self.invoke()
        self.assertEqual((code, result["reason"]), (1, "acceptance_root_not_empty"))
        command.assert_not_called()
        self.assertEqual(sentinel.read_text(), "preserve")
        sentinel.unlink()
        for path in (self.parent / "wrong-name", self.parent / "missing", self.parent / "otter-m3-live-alias"):
            if path.name == "wrong-name":
                path.mkdir(mode=0o700)
            elif path.name.endswith("alias"):
                path.symlink_to(self.directory, target_is_directory=True)
            with patch.object(probe, "command") as command:
                with self.assertRaises((probe.AcceptanceError, probe.StorageError, OSError)):
                    probe.run(replace_args(self.args, directory=path))
            command.assert_not_called()

    def test_failed_or_quarantined_fetch_stops_without_sync_review_retry_or_second_fetch(self):
        calls = []

        def fail(step, *args, **kwargs):
            calls.append(step)
            if step == "initialize":
                return {}
            raise probe.AcceptanceError("acceptance_step_failed", step=step, child_exit_code=5, detail="child_failed")

        with patch.object(probe, "command", side_effect=fail):
            code, result = self.invoke()
        self.assertEqual(code, 1)
        self.assertEqual(result["step"], "fresh_fetch")
        self.assertEqual(calls, ["initialize", "fresh_fetch"])

    def test_missing_or_positive_wet_authentication_evidence_fails_closed(self):
        observation = {"status": "accepted", "origin": "live", "eligible_for_sync": True, "reviewed": False}
        for evidence in ({"direct_api_samples": 1},
                         {"direct_api_samples": 1, "credential_attempted": True, "credential_submission_observed": True}):
            with self.assertRaises(probe.AcceptanceError):
                probe.fetch_result({"observation": observation, "fetch": evidence}, wet=True)

    def test_import_reviewed_or_multiple_api_samples_cannot_satisfy_live_gate(self):
        base = {"observation": {"status": "accepted", "origin": "live", "eligible_for_sync": True, "reviewed": False},
                "fetch": {"direct_api_samples": 1, "credential_attempted": False, "credential_submission_observed": False}}
        for key, value in (("origin", "import"), ("reviewed", True), ("eligible_for_sync", False)):
            item = {**base, "observation": {**base["observation"], key: value}}
            with self.assertRaises(probe.AcceptanceError):
                probe.fetch_result(item, wet=False)
        with self.assertRaises(probe.AcceptanceError):
            probe.fetch_result({**base, "fetch": {**base["fetch"], "direct_api_samples": 2}}, wet=False)

    def test_uid_validator_rejects_reuse_of_receipt_no_common_source_or_changed_uid(self):
        from uuid import uuid4
        first = EligibleObservation(1, str(uuid4()), 0, 1, False, SnapshotCandidate(events=(event("Physics"),)))
        second = replace(first, attempt_no=2, observation_uuid=str(uuid4()))
        row = {"title": "Physics", "start_utc_us": event().start_utc_us, "end_utc_us": event().end_utc_us,
               "uid": "stored-uid", "status": "present"}
        feed = {"events": [row]}
        with self.assertRaisesRegex(probe.AcceptanceError, "^distinct_live_receipts_not_demonstrated$"):
            probe.compare_unchanged([first, first], feed, feed)
        moved = replace(second, candidate=SnapshotCandidate(events=(event("Physics", day=2),)))
        with self.assertRaisesRegex(probe.AcceptanceError, "^no_comparable_unchanged_events$"):
            probe.compare_unchanged([first, moved], feed, feed)
        with self.assertRaisesRegex(probe.AcceptanceError, "^unchanged_event_uid_not_preserved$"):
            probe.compare_unchanged([first, second], feed, {"events": [{**row, "uid": "changed"}]})

    def test_feed_validator_rejects_pending_or_uninitialized_or_wrong_version_output(self):
        base = {"contract_version": 1, "generation": 1, "initialized": True, "caught_up": True,
                "pending_eligible_observations": 0, "events": [], "publishable_event_count": 0}
        for key, value in (("contract_version", 2), ("initialized", False), ("pending_eligible_observations", 1),
                           ("generation", 2), ("caught_up", False)):
            with self.assertRaises(probe.AcceptanceError):
                probe.checked_feed({**base, key: value}, generation=1)

    def test_live_ambiguity_stops_before_backup_and_never_approves_data_to_pass(self):
        command, calls = self.fake_live()
        steps = []

        def ambiguous(step, *args, **kwargs):
            steps.append(step)
            result = command(step, *args, **kwargs)
            if step == "sync_diagnostics":
                result["observations_with_ambiguity"] = 1
            return result

        with patch.object(probe, "command", side_effect=ambiguous):
            code, result = self.invoke("--decline-passkey")
        self.assertEqual((code, result["reason"]), (1, "live_matching_ambiguity"))
        self.assertEqual(len(calls), 2)
        self.assertNotIn("backup", steps)
        self.assertNotIn("review", steps)

    def test_command_is_bounded_redacts_child_failure_and_never_uses_shell(self):
        child = Mock(returncode=9)
        child.communicate.return_value = (json.dumps({"ok": False, "reason": "PRIVATE-CHILD-CANARY"}), None)
        with patch.object(probe.subprocess, "Popen", return_value=child) as popen:
            with self.assertRaises(probe.AcceptanceError) as caught:
                probe.command("fresh_fetch", "fetch", live=True)
        self.assertEqual(caught.exception.detail, "child_failed")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn("shell", popen.call_args.kwargs)
        child.communicate.assert_called_once_with(timeout=probe.FETCH_TIMEOUT)

    def test_timeout_and_interrupt_stop_only_the_owned_child_process_group_without_retry(self):
        for error in (subprocess.TimeoutExpired(["PRIVATE-CANARY"], 1), KeyboardInterrupt()):
            child = Mock()
            child.communicate.side_effect = error
            with patch.object(probe.subprocess, "Popen", return_value=child) as popen, \
                    patch.object(probe, "stop_process_group") as stop:
                with self.assertRaises((probe.AcceptanceError, KeyboardInterrupt)):
                    probe.command("fresh_fetch", "fetch", live=True)
            stop.assert_called_once_with(child)
            popen.assert_called_once()

    def test_malformed_child_output_and_invalid_arguments_never_echo_values(self):
        child = Mock(returncode=0)
        for text in ("PRIVATE-CANARY", "[]", '{"ok":true,"result":[]}'):
            child.communicate.return_value = (text, None)
            with patch.object(probe.subprocess, "Popen", return_value=child):
                with self.assertRaisesRegex(probe.AcceptanceError, "^invalid_acceptance_child_output$"):
                    probe.command("feed", "events")
        code, result = self.invoke("--reset", "PRIVATE-CANARY")
        self.assertEqual((code, result["reason"]), (1, "invalid_acceptance_arguments"))

    def test_unexpected_error_is_fixed_and_interruption_is_nonzero(self):
        for error, expected in ((RuntimeError("PRIVATE-CANARY"), 1), (KeyboardInterrupt(), 130)):
            with patch.object(probe, "run", side_effect=error):
                code, result = self.invoke()
            self.assertEqual(code, expected)
            self.assertFalse(result["ok"])
            self.assertNotIn("PRIVATE-CANARY", json.dumps(result))


def replace_args(args, **changes):
    return Namespace(**{**vars(args), **changes})
