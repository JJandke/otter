"""Finite offline acceptance over disposable synthetic stores; no live fetch.

Run with the locked test group installed. Detailed unittest commands are in the
runbook. This wrapper emits one safe JSON record and never publishes user data.
It is a test runner, not M5's pipeline/scheduler and not a milestone closer.
"""

import argparse
import contextlib
import io
import json
import os
import platform
import re
import sqlite3
import sys
import unittest
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
SUITES = ("test_m4_acceptance", "test_m4_upgrade_export", "test_m4_export_concurrency")


class InvalidArguments(Exception):
    pass


class SafeParser(argparse.ArgumentParser):
    def error(self, _message):
        raise InvalidArguments()


def package_version(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def safe_test_name(test):
    name = test.id()
    return name if re.fullmatch(r"[A-Za-z0-9_.]{1,200}", name) else "test_identifier_withheld"


def main(argv=None):
    response = {"ok": False, "gate": "m4_offline_acceptance", "synthetic": True,
                "live_university_access": False}
    code = 1
    try:
        SafeParser(description="Finite synthetic M4 acceptance; no browser, university or existing store").parse_args(argv)
        for directory in (PROJECT/"src", PROJECT/"tests"):
            if str(directory) not in sys.path:
                sys.path.insert(0, str(directory))
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured), \
                patch.dict(os.environ, {"OTTER_BROWSER_TESTS": "0"}):
            suite = unittest.defaultTestLoader.loadTestsFromNames(SUITES)
            result = unittest.TextTestRunner(stream=captured, verbosity=0).run(suite)
        ok = result.testsRun > 0 and result.wasSuccessful() and not result.skipped
        reason = (None if ok else "no_acceptance_tests" if result.testsRun == 0 else
                  "unexpected_acceptance_skip" if result.wasSuccessful() and result.skipped else
                  "acceptance_tests_failed")
        response.update(ok=ok, reason=reason, tests_run=result.testsRun,
                        failures=len(result.failures), errors=len(result.errors), skipped=len(result.skipped),
                        failed_tests=[safe_test_name(test) for test, _ in
                                      (result.failures + result.errors + result.skipped)][:20])
        code = 0 if ok else 1
    except InvalidArguments:
        response["reason"], code = "invalid_acceptance_arguments", 6
    except KeyboardInterrupt:
        response["reason"], code = "operator_interrupted", 130
    except Exception:
        response["reason"], code = "acceptance_runner_failed", 6
    response.update(python_version=platform.python_version(), sqlite_version=sqlite3.sqlite_version,
                    os=platform.system(), architecture=platform.machine(),
                    icalendar_version=package_version("icalendar"), vobject_version=package_version("vobject"),
                    playwright_version=package_version("playwright"))
    print(json.dumps(response, separators=(",", ":"), sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
