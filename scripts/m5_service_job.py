"""Root-reviewed, staging-only systemd entry point; no shell/environment secrets."""

import argparse
import contextlib
from datetime import datetime, timezone
import grp
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(PROJECT / "src"))
STATE = Path("/var/lib/otter-staging")
CONFIG = Path("/etc/otter-staging")
WEB = Path("/srv/otter-staging/public")


class JobError(Exception):
    pass


class Sink(io.TextIOBase):
    def write(self, text):
        return len(text)  # Discard accidental library diagnostics without buffering secrets.


class Parser(argparse.ArgumentParser):
    def error(self, _message):
        raise JobError("invalid_job_arguments")


def account():
    if sys.platform != "linux" or os.getuid() == 0 or pwd.getpwuid(os.getuid()).pw_name != "otter-staging":
        raise JobError("staging_service_account_required")
    from otter.calendar_export import _directory
    with _directory(STATE, private=True), _directory(STATE / "control", private=True):
        pass


def options(profile=None):
    from otter.pipeline import PipelineOptions
    return PipelineOptions(STATE / "data", profile or STATE / "runtime/.m1-state",
        STATE / "export/calendar.ics", WEB, STATE / "control", grp.getgrnam("www-data").gr_gid,
        CONFIG / "credentials.env", True)


def credential_digest():
    # Private proof binding only; never return it in routine job/journal output.
    from otter.calendar_export import _directory, _existing
    with _directory(CONFIG, private=False) as fd:
        content, _ = _existing(fd, "credentials.env")
    if content is None or len(content) > 16384:
        raise JobError("staging_not_ready")
    return hashlib.sha256(content).hexdigest()


def invoke_script(name, argv=None):
    spec = importlib.util.spec_from_file_location("otter_staging_check", PROJECT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = module.main() if argv is None else module.main(argv)
    result = json.loads(output.getvalue())
    if code != 0 or result.get("ok") is not True:
        raise JobError("staging_check_failed")
    return result


def execute(mode, new_stream=False):
    account()
    from otter.pipeline import pipeline_lock, run_pipeline
    if mode == "run":
        return run_pipeline(options())
    if mode == "fresh-login":
        # A fresh profile proves credential login without signing out, deleting
        # or editing the regular persistent browser profile. Shared data/lock.
        result = None
        try:
            credentials_before = credential_digest()
            with tempfile.TemporaryDirectory(prefix="otter-fresh-", dir=STATE / "tmp") as root:
                profile = Path(root) / ".m1-state"
                profile.mkdir(mode=0o700)
                result = run_pipeline(options(profile))
                evidence = result.get("source_evidence", {})
                if result["ok"] and not (evidence.get("credential_attempted") is True
                                          and evidence.get("credential_submission_observed") is True):
                    result.update(ok=False, reason="fresh_credential_login_not_observed")
            if result["ok"]:
                if credential_digest() != credentials_before:
                    raise JobError("staging_not_ready")
                from otter.pipeline import _save
                with pipeline_lock(STATE / "control") as fd:
                    _save(fd, "fresh-login.json", {"schema": 1, "run_id": result["run_id"],
                          "verified_at": datetime.now(timezone.utc).isoformat(),
                          "credentials_sha256": credentials_before})
        except Exception:
            if result is None:
                raise
            result.update(ok=False, reason="fresh_login_postcheck_failed")
        return {**result, "fresh_profile": True}
    with pipeline_lock(STATE / "control"):
        if mode == "init-staging":
            if not new_stream or any((STATE / "data").iterdir()):
                raise JobError("explicit_empty_staging_commission_required")
            from otter.storage import initialize_store
            initialize_store(STATE / "data")
            return {"ok": True, "fresh_staging_stream_created": True, "production_seed_selected": False}
        if mode == "readiness":
            from otter.pipeline import _record, _receipt_gate, SUCCESS
            from otter.storage import Store
            from otter import public_calendar as public
            options().checked()
            with Store(STATE / "data") as store, store.exclusive():
                from otter.calendar_export import _directory
                with _directory(STATE / "control", private=True) as fd:
                    receipt, _ = _record(fd, SUCCESS)
                    fresh, _ = _record(fd, "fresh-login.json")
                if (receipt is None or fresh is None or fresh.get("schema") != 1
                        or fresh.get("credentials_sha256") != credential_digest()):
                    raise JobError("staging_not_ready")
                content = _receipt_gate(store, {k: v for k, v in receipt.items()
                    if k not in {"reconciled", "recorded_at"}})
                now = datetime.now(timezone.utc)
                age = now.timestamp() - receipt["source_received_at_utc_us"] / 1_000_000
                fresh_age = (now - datetime.fromisoformat(fresh["verified_at"])).total_seconds()
                if not 0 <= age < 9000 or not 0 <= fresh_age < 86400:
                    raise JobError("staging_not_ready")
                from otter.event_query import read_sync_diagnostics
                latest = read_sync_diagnostics(store.directory).latest_live_observation
                if latest is None or latest.attempt_no != receipt["attempt_no"] or latest.status != "accepted":
                    raise JobError("staging_not_ready")
                if public.snapshot(WEB, options().public_gid)[0] != content:
                    raise JobError("staging_not_ready")
            return {"ok": True, "live_source_recent": True, "fresh_credentials_verified": True,
                    "public_receipt_matches": True}
        if mode == "browser-smoke":
            return invoke_script("check_browser.py")
        if mode == "synthetic":
            return invoke_script("check_m5_pipeline.py", ["--staging-public-probe"])
        if mode == "timeout-probe":
            child = subprocess.Popen([sys.executable, "-I", "-c",
                "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('READY',flush=True); time.sleep(120)"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            try:
                if child.stdout.readline().strip() != "READY":
                    raise JobError("timeout_probe_child_failed")
                print(json.dumps({"probe_ready": True, "parent_pid": os.getpid(), "child_pid": child.pid}), flush=True)
                time.sleep(120)  # Unit's short deadline must terminate the cgroup.
                raise JobError("timeout_probe_was_not_stopped")
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                child.stdout.close()
        if mode == "hold-lock":
            print(json.dumps({"probe_ready": True, "lock_held": True}), flush=True)
            time.sleep(30)
            return {"ok": True, "lock_probe_finished": True}
    raise JobError("invalid_job_arguments")


def main(argv=None):
    os.umask(0o077)
    result = {"ok": False, "environment": "staging"}
    try:
        parser = Parser(description=__doc__)
        parser.add_argument("mode", choices=("run", "fresh-login", "browser-smoke", "synthetic",
                                            "timeout-probe", "hold-lock", "init-staging", "readiness"))
        parser.add_argument("--fresh-staging-stream", action="store_true")
        args = parser.parse_args(argv)
        if args.fresh_staging_stream and args.mode != "init-staging":
            raise JobError("invalid_job_arguments")
        result["mode"] = args.mode
        # The timeout probe emits only its fixed ready record; all other library
        # output is discarded. systemd also sends raw child stderr to /dev/null.
        if args.mode in {"timeout-probe", "hold-lock"}:
            result.update(execute(args.mode))
        else:
            with contextlib.redirect_stdout(Sink()), contextlib.redirect_stderr(Sink()):
                result.update(execute(args.mode, args.fresh_staging_stream))
    except JobError as error:
        result["reason"] = str(error) if str(error) in {
            "invalid_job_arguments", "staging_service_account_required", "staging_check_failed",
            "explicit_empty_staging_commission_required", "timeout_probe_child_failed",
            "timeout_probe_was_not_stopped", "staging_not_ready"} else "staging_job_failed"
    except KeyboardInterrupt:
        result["reason"] = "staging_job_interrupted"
    except Exception:
        result["reason"] = "staging_job_failed"
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result["ok"] else 130 if result.get("reason") == "staging_job_interrupted" else 13


if __name__ == "__main__":
    raise SystemExit(main())
