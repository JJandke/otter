"""Issue #26: runner cannot hide failures, skips, empty suites or private output."""

import contextlib
import importlib.util
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("m4_acceptance_runner", Path(__file__).resolve().parents[1]/"scripts/check_m4_acceptance.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class AcceptanceRunnerTests(unittest.TestCase):
    def invoke(self, suite=None, args=(), error=None):
        output, stderr = io.StringIO(), io.StringIO()
        with patch.object(probe.unittest.defaultTestLoader, "loadTestsFromNames", return_value=suite,
                          side_effect=error) as loader, \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(stderr):
            code = probe.main(list(args))
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertNotIn("PRIVATE-CANARY", output.getvalue())
        return code, json.loads(output.getvalue()), loader

    def case(self, action):
        class Example(unittest.TestCase):
            def runTest(inner):
                action(inner)
        return Example()

    def test_passes_report_counts_versions_and_capture_all_test_output(self):
        def action(case):
            print("PRIVATE-CANARY")
            import sys
            print("PRIVATE-CANARY", file=sys.stderr)
            case.assertEqual(os.environ["OTTER_BROWSER_TESTS"], "0")
        with patch.dict(os.environ, {"OTTER_BROWSER_TESTS": "1"}):
            code, result, loader = self.invoke(unittest.TestSuite([self.case(action)]))
            self.assertEqual(os.environ["OTTER_BROWSER_TESTS"], "1")
        loader.assert_called_once_with(probe.SUITES)
        self.assertEqual((code, result["tests_run"], result["failures"], result["errors"], result["skipped"]), (0, 1, 0, 0, 0))
        self.assertTrue(result["ok"])
        self.assertFalse(result["live_university_access"])
        self.assertEqual(result["vobject_version"], "0.9.9")

    def test_assertion_failure_is_nonzero_with_safe_test_identifier(self):
        code, result, _ = self.invoke(unittest.TestSuite([self.case(lambda case: case.fail("PRIVATE-CANARY"))]))
        self.assertEqual((code, result["failures"], result["reason"]), (1, 1, "acceptance_tests_failed"))
        self.assertEqual(len(result["failed_tests"]), 1)

    def test_test_errors_are_nonzero_and_never_emit_traceback_or_raw_exception(self):
        def action(_case):
            raise RuntimeError("PRIVATE-CANARY")
        case = self.case(action)
        case.id = lambda: "/PRIVATE-CANARY/private path"
        code, result, _ = self.invoke(unittest.TestSuite([case]))
        self.assertEqual((code, result["errors"], result["failed_tests"]), (1, 1, ["test_identifier_withheld"]))

    def test_skipped_acceptance_is_not_a_pass(self):
        case = self.case(lambda case: case.skipTest("PRIVATE-CANARY"))
        code, result, _ = self.invoke(unittest.TestSuite([case]))
        self.assertEqual((code, result["skipped"], result["reason"]), (1, 1, "unexpected_acceptance_skip"))
        self.assertFalse(result["ok"])

    def test_empty_suite_cannot_claim_acceptance(self):
        code, result, _ = self.invoke(unittest.TestSuite())
        self.assertEqual((code, result["reason"]), (1, "no_acceptance_tests"))

    def test_invalid_cli_arguments_are_not_echoed_and_no_tests_start(self):
        code, result, loader = self.invoke(args=("--credentials-file", "PRIVATE-CANARY"))
        self.assertEqual((code, result["reason"]), (6, "invalid_acceptance_arguments"))
        loader.assert_not_called()

    def test_interrupt_and_loader_failure_are_truthful_fixed_errors(self):
        for error, expected, reason in ((KeyboardInterrupt(), 130, "operator_interrupted"),
                                        (RuntimeError("PRIVATE-CANARY"), 6, "acceptance_runner_failed")):
            with self.subTest(expected=expected):
                code, result, _ = self.invoke(error=error)
                self.assertEqual((code, result["reason"]), (expected, reason))
                self.assertFalse(result["ok"])
