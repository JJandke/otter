"""Render/review, install and control only OTTER staging units on audited Ubuntu.

No production implementation, implicit activation, credentials, data/schema or
unrelated service changes. Bootstrap: Python 3.10+ standard library.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

import m5_environment as env

PROJECT = Path(__file__).resolve().parents[1]
UNIT_DIR = Path("/etc/systemd/system")
SEARCH = tuple(map(Path, ("/etc/systemd/system", "/run/systemd/system", "/usr/local/lib/systemd/system",
                          "/usr/lib/systemd/system", "/lib/systemd/system")))
TIMER = "otter-staging-update.timer"
MODES = {"run": "update", "browser-smoke": "browser-smoke", "synthetic": "synthetic",
         "fresh-login": "fresh-login", "timeout-probe": "timeout-test"}
MARKER = ".systemd-v1.json"


def unit(mode):
    return "otter-staging-" + MODES[mode] + ".service"


def render(release_id, project=PROJECT):
    env.release_path(env.Layout("staging"), release_id)  # Strict ID/path validation.
    source = (project / "deploy/systemd/staging.service.in").read_text()
    result = {}
    for mode in MODES:
        text = source
        values = {"RELEASE": release_id, "MODE": mode, "DESCRIPTION": MODES[mode],
                  "START_TIMEOUT": "3s" if mode == "timeout-probe" else "15min",
                  "STOP_TIMEOUT": "2s" if mode == "timeout-probe" else "30s"}
        for key, value in values.items():
            text = text.replace("@" + key + "@", value)
        if re.search(r"@[A-Z_]+@", text):
            env.fail("unresolved_unit_template")
        result[unit(mode)] = text.encode()
    result[TIMER] = (project / "deploy/systemd/staging.timer.in").read_bytes()
    return result


def render_output(release_id, output):
    files = render(release_id)
    output = Path(output).expanduser().absolute()
    env.physical(output)
    if any(output.is_relative_to(Path(p)) for p in
           ("/etc", "/opt", "/srv", "/var/lib", "/home/ubuntu/provadis_timetable")):
        env.fail("render_output_must_be_nonoperational")
    output.mkdir(mode=0o700)  # Fresh directory only; never overwrite source or units.
    for name, body in files.items():
        write_new(output / name, body, 0o600)
    return {"rendered": True, "files": sorted(files), "activated": False}


def write_new(path, body, mode):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(body)
        os.fsync(stream.fileno())


def run(layout, args, step):
    return env.command(args, env.clean_environment(layout), step,
                       log=layout.code / "admin-home/systemd.log")


def properties(layout, name):
    raw = run(layout, ["/usr/bin/systemctl", "show", name, "--no-pager",
        "--property=LoadState,ActiveState,SubState,Result,UnitFileState,FragmentPath,DropInPaths,NeedDaemonReload,ControlGroup,ExecMainStatus"], "inspect_staging_unit")
    return dict(line.split("=", 1) for line in raw.decode().splitlines() if "=" in line)


def root(layout):
    env.verify_layout(layout)  # Reject production before commands or I/O.
    info = run(layout, ["/usr/bin/systemctl", "--version"], "systemd_version").split()
    if info[:2] != [b"systemd", b"249"]:
        env.fail("systemd249_required")
    env.root_parent(UNIT_DIR / "placeholder")
    env.node(UNIT_DIR, 0, 0, 0o755)


def installed(layout):
    env.node(layout.code / MARKER, 0, 0, 0o644, False)
    receipt = json.loads(env.regular_bytes(layout.code / MARKER, 16384))
    if (not isinstance(receipt, dict) or set(receipt) != {"schema", "release_id", "files"}
            or type(receipt["schema"]) is not int or receipt["schema"] != 1):
        env.fail("invalid_systemd_receipt")
    target = env.release_path(layout, receipt["release_id"])
    env.node(target, 0, 0, 0o755)
    env.audit_code_tree(target, layout.code)
    expected = render(receipt["release_id"], target)
    if receipt["files"] != {name: env.digest(body) for name, body in expected.items()}:
        env.fail("systemd_receipt_mismatch")
    for name, body in expected.items():
        env.node(UNIT_DIR / name, 0, 0, 0o644, False)
        if env.regular_bytes(UNIT_DIR / name, 65536) != body:
            env.fail("staging_unit_changed")
        state = properties(layout, name)
        if (state.get("LoadState") != "loaded" or state.get("FragmentPath") != str(UNIT_DIR / name)
                or state.get("DropInPaths") or state.get("NeedDaemonReload") != "no"):
            env.fail("staging_unit_override_or_reload_required")
    return receipt


def install(layout, release_id):
    root(layout)
    with env.install_lock(layout):
        if os.path.lexists(layout.code / MARKER) or os.path.lexists(layout.code / ".systemd-creating.json"):
            env.fail("systemd_installation_already_exists")
        env.check_release(layout, release_id)
        files = render(release_id, env.release_path(layout, release_id))
        # All collision checks precede the first installation write.
        for directory in SEARCH:
            for name in files:
                if (os.path.lexists(directory / name) or os.path.lexists(directory / (name + ".d"))
                        or any(directory.glob("*.wants/" + name)) or any(directory.glob("*.requires/" + name))):
                    env.fail("staging_unit_collision")
        receipt = {"schema": 1, "release_id": release_id,
                   "files": {name: env.digest(body) for name, body in files.items()}}
        candidate = layout.code / "admin-home" / ("systemd-" + uuid4().hex)
        candidate.mkdir(mode=0o700)
        for name, body in files.items():
            write_new(candidate / name, body, 0o600)
        run(layout, ["/usr/bin/systemd-analyze", "verify", *map(str, (candidate / n for n in files))],
            "verify_staging_units")
        env.new_json(layout.code / ".systemd-creating.json", receipt)
        for name, body in files.items():
            write_new(UNIT_DIR / name, body, 0o644)
        env.new_json(layout.code / MARKER, receipt, 0o644)
        run(layout, ["/usr/bin/systemctl", "daemon-reload"], "load_staging_units")
        installed(layout)
        os.rename(layout.code / ".systemd-creating.json",
                  layout.code / "admin-home" / ("systemd-installed-" + uuid4().hex + ".json"))
    return {"installed": True, "timer_enabled": False, "service_started": False, "production_activated": False}


def control(layout, action, mode):
    root(layout)
    with env.install_lock(layout):
        receipt = installed(layout)
        if action == "inspect":
            return {"release_id": receipt["release_id"], "units": {name: {k: v for k, v in properties(layout, name).items() if k in {
                "ActiveState", "SubState", "Result", "UnitFileState", "ExecMainStatus", "ControlGroup"}}
                for name in receipt["files"]}}
        if action == "start":
            run(layout, ["/usr/bin/systemctl", "start", "--no-block", unit(mode)], "queue_staging_job")
            return {"queued": True, "completed": False, "unit": unit(mode)}
        if action == "arm":
            target = env.release_path(layout, receipt["release_id"])
            run(layout, ["/usr/sbin/runuser", "-u", layout.account, "--",
                str(target / ".venv/bin/python"), "-I", str(target / "scripts/m5_service_job.py"), "readiness"],
                "require_recent_live_staging_success")
            run(layout, ["/usr/bin/systemctl", "enable", "--now", TIMER], "arm_staging_timer")
            return {"timer_armed": True, "production_activated": False}
        if action == "disarm":
            run(layout, ["/usr/bin/systemctl", "disable", "--now", TIMER], "disarm_staging_timer")
            run(layout, ["/usr/bin/systemctl", "stop", *map(unit, MODES)], "stop_staging_jobs")
            return {"timer_armed": False, "staging_jobs_stopped": True}
        if action == "uninstall":
            run(layout, ["/usr/bin/systemctl", "disable", "--now", TIMER], "disarm_staging_timer")
            run(layout, ["/usr/bin/systemctl", "stop", *map(unit, MODES)], "stop_staging_jobs")
            # Recheck exact loaded files after stopping; never remove unknown work.
            installed(layout)
            for name in receipt["files"]:
                (UNIT_DIR / name).unlink()
            archive = layout.code / "admin-home" / ("systemd-removed-" + uuid4().hex + ".json")
            os.rename(layout.code / MARKER, archive)
            run(layout, ["/usr/bin/systemctl", "daemon-reload"], "unload_staging_units")
            return {"uninstalled": True, "private_state_removed": False, "releases_removed": False}
    env.fail("invalid_systemd_action")


def main(argv=None):
    os.umask(0o077)
    try:
        parser = env.Parser(description=__doc__)
        parser.add_argument("action", choices=("render", "install", "inspect", "start", "arm", "disarm", "uninstall"))
        parser.add_argument("--environment", choices=("staging", "production"), default="staging")
        parser.add_argument("--release-id")
        parser.add_argument("--output", type=Path)
        parser.add_argument("--mode", choices=tuple(MODES), default="run")
        args = parser.parse_args(argv)
        if args.environment != "staging":
            env.fail("production_requires_gate3_implementation")
        if args.action == "render":
            if not args.release_id or args.output is None:
                env.fail("invalid_arguments")
            result = render_output(args.release_id, args.output)
        elif args.action == "install":
            if not args.release_id:
                env.fail("invalid_arguments")
            result = install(env.Layout("staging"), args.release_id)
        else:
            result = control(env.Layout("staging"), args.action, args.mode)
        print(json.dumps({"ok": True, "action": args.action, "result": result}, sort_keys=True))
        return 0
    except env.ProvisionError as error:
        result = {"ok": False, "reason": error.reason}
        if error.step:
            result["step"] = error.step
    except Exception:
        result = {"ok": False, "reason": "systemd_operation_failed"}
    print(json.dumps(result, sort_keys=True))
    return 13


if __name__ == "__main__":
    raise SystemExit(main())
