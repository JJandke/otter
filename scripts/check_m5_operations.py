"""Finite synthetic M5 operations acceptance; no live portal, Kuma or existing store.

Optional staging probe leaves ONLY a synthetic public calendar and coarse status in a uniquely
named directory for the operator's separate www-data read check. Never root.
"""

import argparse
import contextlib
import grp
import io
import json
import os
import platform
import pwd
import re
import sqlite3
import sys
import unittest
from pathlib import Path
from uuid import uuid4

PROJECT = Path(__file__).resolve().parents[1]
SUITES = ("test_m5_operations",)


class InvalidArguments(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, _message):
        raise InvalidArguments()


def staging_probe():
    from dataclasses import replace
    from otter import public_calendar as public
    from test_m5_pipeline import PipelineFixture, synthetic, event, NOW
    if sys.platform != "linux" or pwd.getpwuid(os.getuid()).pw_name != "otter-staging":
        raise InvalidArguments()
    parent = Path("/srv/otter-staging/public")
    gid = parent.stat().st_gid
    if gid != grp.getgrnam("www-data").gr_gid or gid == os.getgid() or gid in os.getgroups():
        raise InvalidArguments()  # Actually exercise inherited nonmember group.
    name = ".otter-m5-ops-probe-" + uuid4().hex
    with public.public_directory(parent, gid) as fd:
        previous = os.umask(0o027)
        try:
            os.mkdir(name, 0o750, dir_fd=fd)  # Inherits 02750 and www-data.
        finally:
            os.umask(previous)
    fixture = PipelineFixture()
    try:
        fixture.setUp()
        options = replace(fixture.options, public_directory=parent/name, public_gid=gid)
        result, harness = synthetic(options, [event("OTTER Synthetic Probe", room="Test")], NOW)
        if not result["ok"]:
            raise RuntimeError("probe failed")
        harness.context.request.get.assert_called_once()
        content, _ = public.snapshot(options.public_directory, gid)
        if content is None:
            raise RuntimeError("probe missing")
        from otter import operational_backup as backup, operations
        from datetime import timedelta
        private_backups = fixture.root/"backups"
        private_backups.mkdir(mode=0o700)
        opts = backup.OperationsOptions(fixture.data,options.control_directory,private_backups,
            options.public_directory,gid)
        if not backup.create_backup(opts,now=NOW+timedelta(seconds=1))["ok"]:
            raise RuntimeError("backup probe failed")
        status = operations.monitor(opts,endpoint=("synthetic.invalid",443,"/api/push/synthetic"),
            sender=lambda *args:True,now=NOW+timedelta(seconds=2))
        if not status["status_published"] or not status["ok"]:
            raise RuntimeError("status probe failed")
        return {"synthetic_kuma_only":True,"probe_name": name, "public_group_inherited": True,
                "service_not_in_web_group": True, "public_mode": "0640",
                "sha256": public.sha256(content)}
    finally:
        fixture.doCleanups()


def main(argv=None):
    response = {"ok": False, "gate": "m5_operations_synthetic", "synthetic": True,
                "live_university_access": False}
    code = 1
    try:
        parser = Parser(description=__doc__)
        parser.add_argument("--staging-public-probe", action="store_true")
        args = parser.parse_args(argv)
        if os.getuid() == 0:
            raise InvalidArguments()
        for directory in (PROJECT/"src", PROJECT/"tests"):
            sys.path.insert(0, str(directory))
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture), contextlib.redirect_stderr(capture):
            suite = unittest.defaultTestLoader.loadTestsFromNames(SUITES)
            result = unittest.TextTestRunner(stream=capture, verbosity=0).run(suite)
            ok = result.testsRun > 0 and result.wasSuccessful() and not result.skipped
            probe = staging_probe() if ok and args.staging_public_probe else None
        failed = result.failures + result.errors + result.skipped
        response.update(ok=ok, tests_run=result.testsRun, failures=len(result.failures),
            errors=len(result.errors), skipped=len(result.skipped),
            failed_tests=[test.id() if re.fullmatch(r"[A-Za-z0-9_.]{1,200}", test.id())
                          else "test_identifier_withheld" for test, _ in failed][:20],
            reason=None if ok else "m5_operations_checks_failed", public_probe=probe)
        code = 0 if ok else 1
    except InvalidArguments:
        response["reason"], code = "invalid_acceptance_arguments_or_account", 6
    except KeyboardInterrupt:
        response["reason"], code = "operator_interrupted", 130
    except Exception:
        response["reason"], code = "m5_acceptance_runner_failed", 6
    response.update(python_version=platform.python_version(), sqlite_version=sqlite3.sqlite_version,
                    os=platform.system(), architecture=platform.machine())
    print(json.dumps(response, sort_keys=True, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
