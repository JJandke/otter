"""Staging-only installation/control of independent monitoring and backup units."""

import json
import os
from pathlib import Path
import re
from uuid import uuid4

import m5_systemd as units
import m5_environment as env

PROJECT = Path(__file__).resolve().parents[1]
MARKER = ".operations-systemd-v1.json"


def render(release_id,project=PROJECT):
    env.release_path(env.Layout("staging"),release_id)
    result = {}
    for mode in ("monitor","backup"):
        values = {"RELEASE":release_id,"MODE":mode,"TIMEOUT":"45s" if mode=="monitor" else "20min",
                  "CALENDAR":"*-*-* *:0/5:00 UTC" if mode=="monitor" else "*-*-* *:20:00 UTC"}
        for suffix in ("service","timer"):
            text = (project/("deploy/systemd/operations."+suffix+".in")).read_text()
            for k,v in values.items():text = text.replace("@"+k+"@",v)
            if re.search(r"@[A-Z_]+@",text):env.fail("unresolved_operations_template")
            result["otter-staging-"+mode+"."+suffix] = text.encode()
    return result


def installed(layout):
    env.node(layout.code/MARKER,0,0,0o644,False)
    receipt = json.loads(env.regular_bytes(layout.code/MARKER,16384))
    if not isinstance(receipt,dict) or set(receipt)!={"schema","release_id","files"} or type(receipt["schema"]) is not int or receipt["schema"]!=1:
        env.fail("invalid_operations_unit_receipt")
    target = env.release_path(layout,receipt["release_id"])
    env.node(target,0,0,0o755)
    env.audit_code_tree(target,layout.code)
    files = render(receipt["release_id"],target)
    if receipt["files"]!={n:env.digest(b) for n,b in files.items()}:env.fail("operations_unit_receipt_mismatch")
    for name,body in files.items():
        env.node(units.UNIT_DIR/name,0,0,0o644,False)
        if env.regular_bytes(units.UNIT_DIR/name)!=body:env.fail("operations_unit_changed")
        state = units.properties(layout,name)
        if (state.get("LoadState")!="loaded" or state.get("FragmentPath")!=str(units.UNIT_DIR/name)
                or state.get("DropInPaths") or state.get("NeedDaemonReload")!="no"):
            env.fail("operations_unit_override_or_reload_required")
    return receipt


def install(layout,release_id):
    units.root(layout)
    with env.install_lock(layout):
        if os.path.lexists(layout.code/MARKER) or os.path.lexists(layout.code/".operations-creating.json"):
            env.fail("operations_installation_already_exists")
        env.check_release(layout,release_id)
        files = render(release_id,env.release_path(layout,release_id))
        for directory in units.SEARCH:
            for name in files:
                if (os.path.lexists(directory/name) or os.path.lexists(directory/(name+".d"))
                        or any(directory.glob("*.wants/"+name)) or any(directory.glob("*.requires/"+name))):
                    env.fail("operations_unit_collision")
        candidate = layout.code/"admin-home"/("operations-"+uuid4().hex)
        candidate.mkdir(mode=0o700)
        for name,body in files.items():units.write_new(candidate/name,body,0o600)
        units.run(layout,["/usr/bin/systemd-analyze","verify",*[str(candidate/n) for n in files]],"verify_operations_units")
        receipt = {"schema":1,"release_id":release_id,"files":{n:env.digest(b) for n,b in files.items()}}
        env.new_json(layout.code/".operations-creating.json",receipt)
        for name,body in files.items():units.write_new(units.UNIT_DIR/name,body,0o644)
        env.new_json(layout.code/MARKER,receipt,0o644)
        units.run(layout,["/usr/bin/systemctl","daemon-reload"],"load_operations_units")
        installed(layout)
        os.rename(layout.code/".operations-creating.json",candidate/"installed.json")
    return {"installed":True,"started":False,"timers_armed":False,"production_activated":False}


def control(layout,action,job):
    if action not in {"inspect","start","arm","disarm"} or job not in {"monitor","backup"}:
        env.fail("invalid_operations_action")
    units.root(layout)
    with env.install_lock(layout):
        receipt = installed(layout)
        if action=="inspect":
            return {"release_id":receipt["release_id"],"units":{name:{k:v for k,v in units.properties(layout,name).items()
                if k in {"ActiveState","SubState","Result","UnitFileState","ExecMainStatus"}} for name in receipt["files"]}}
        if action=="start":
            units.run(layout,["/usr/bin/systemctl","start","--no-block","otter-staging-"+job+".service"],"queue_operations_job")
            return {"queued":True,"completed":False,"job":job}
        timers = ["otter-staging-"+n+".timer" for n in ("monitor","backup")]
        if action=="arm":
            target = env.release_path(layout,receipt["release_id"])
            units.run(layout,["/usr/sbin/runuser","-u",layout.account,"--",str(target/".venv/bin/python"),
                "-I",str(target/"scripts/m5_operations_job.py"),"ready"],"require_operations_readiness")
            units.run(layout,["/usr/bin/systemctl","enable","--now",*timers],"arm_operations_timers")
            return {"timers_armed":True,"production_activated":False}
        if action=="disarm":
            units.run(layout,["/usr/bin/systemctl","disable","--now",*timers],"disarm_operations_timers")
            units.run(layout,["/usr/bin/systemctl","stop","otter-staging-monitor.service","otter-staging-backup.service"],"stop_operations_jobs")
            return {"timers_armed":False,"state_preserved":True}
    env.fail("invalid_operations_action")


def main(argv=None):
    os.umask(0o077)
    try:
        parser = env.Parser(description=__doc__)
        parser.add_argument("action",choices=("render","install","inspect","start","arm","disarm"))
        parser.add_argument("--environment",choices=("staging","production"),default="staging")
        parser.add_argument("--release-id")
        parser.add_argument("--output",type=Path)
        parser.add_argument("--job",choices=("monitor","backup"),default="monitor")
        args = parser.parse_args(argv)
        if args.environment!="staging":env.fail("production_requires_gate3_implementation")
        layout = env.Layout("staging")
        if args.action=="render":
            if not args.release_id or args.output is None:env.fail("invalid_arguments")
            files = render(args.release_id)
            output = args.output.expanduser().absolute()
            env.physical(output)
            if any(output.is_relative_to(Path(p)) for p in ("/etc","/opt","/srv","/var/lib","/home/ubuntu/provadis_timetable")):env.fail("render_output_must_be_nonoperational")
            output.mkdir(mode=0o700)
            for name,body in files.items():units.write_new(output/name,body,0o600)
            result = {"rendered":True,"activated":False}
        elif args.action=="install":
            if not args.release_id:env.fail("invalid_arguments")
            result = install(layout,args.release_id)
        else:result = control(layout,args.action,args.job)
        print(json.dumps({"ok":True,"result":result},sort_keys=True))
        return 0
    except env.ProvisionError as error:
        result = {"ok":False,"reason":error.reason}
        if error.step:result["step"]=error.step
    except Exception:result = {"ok":False,"reason":"operations_control_failed"}
    print(json.dumps(result,sort_keys=True))
    return 13


if __name__=="__main__":raise SystemExit(main())
