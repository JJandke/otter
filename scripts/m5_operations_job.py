"""Finite staging operations entry; root-managed release, service account only."""

import contextlib
from datetime import datetime,timezone
import grp
import hashlib
import json
from pathlib import Path
import sys

PROJECT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0,str(PROJECT/"src"))
sys.path.insert(0,str(PROJECT/"scripts"))
import m5_service_job as staging
from otter import operational_backup as backup, operations, kuma_push, pipeline

STATE = Path("/var/lib/otter-staging")
CONFIG = Path("/etc/otter-staging/uptime-kuma.json")
WEB = Path("/srv/otter-staging/public")


def options():
    return backup.OperationsOptions(STATE/"data",STATE/"control",STATE/"backups",WEB,grp.getgrnam("www-data").gr_gid)


def execute(mode,backup_id=None,destination=None,confirmed=False):
    staging.account()
    opts = options()
    if mode=="synthetic":return staging.invoke_script("check_m5_operations.py",["--staging-public-probe"])
    if mode=="backup":return backup.create_backup(opts)
    if mode=="pre-deployment":return backup.create_backup(opts,kind="pre-deployment")
    if mode=="drill":
        with backup.operations_lock(opts),pipeline.pipeline_lock(opts.control):
            return {"ok":True,**backup.drill(opts,backup_id)}
    if mode=="restore":
        if destination is None:raise backup.OperationsError("restore_requires_new_private_destination")
        with backup.operations_lock(opts),pipeline.pipeline_lock(opts.control):
            return {"ok":True,**backup.restore_set(opts,backup_id,destination)}
    if mode=="recover-public":
        if not confirmed:raise backup.OperationsError("explicit_public_recovery_required")
        return backup.recover_public(opts,backup_id)
    if mode=="clear-fallback":return backup.clear_fallback(opts)
    if mode=="inspect":
        with backup.operations_lock(opts,kind="monitor") as fd:
            result,_ = pipeline._record(fd,"last-health.json")
        if result is None:raise backup.OperationsError("health_evidence_missing")
        return {k:v for k,v in result.items() if k!="endpoint_sha256"}
    if mode=="monitor":
        try:endpoint=kuma_push.load_url(CONFIG)
        except Exception:endpoint=None
        return operations.monitor(opts,endpoint=endpoint)
    endpoint = kuma_push.load_url(CONFIG)
    if mode=="test-down":
        kuma_push.push(endpoint,"critical",{"source_critical"})
        return {"ok":True,"test_only":True,"kuma_acknowledged":True}
    if mode=="ready":
        now = datetime.now(timezone.utc)
        with backup.operations_lock(opts,kind="monitor") as fd:
            health,_ = pipeline._record(fd,"last-health.json")
            _,issues = operations.measure(opts,now,fd)
        if (issues or health is None or health.get("ok") is not True or health.get("kuma_acknowledged") is not True
                or health.get("level")!="ok" or health.get("status_published") is not True
                or health.get("endpoint_sha256")!=hashlib.sha256(json.dumps(endpoint,sort_keys=True).encode()).hexdigest()
                or not 0<=(now-backup.timestamp(health["checked_at"])).total_seconds()<600):
            raise backup.OperationsError("operations_not_ready")
        return {"ok":True,"recent_kuma_acknowledged":True,"current_checks_healthy":True}
    raise backup.OperationsError("invalid_operations_action")


def main(argv=None):
    import os
    os.umask(0o077)
    result = {"ok":False,"environment":"staging"}
    try:
        parser = staging.Parser(description=__doc__)
        parser.add_argument("mode",choices=("monitor","backup","pre-deployment","drill","restore","synthetic",
            "recover-public","clear-fallback","inspect","ready","test-down"))
        parser.add_argument("--backup-id")
        parser.add_argument("--destination",type=Path)
        parser.add_argument("--confirm-public-recovery",action="store_true")
        args = parser.parse_args(argv)
        with contextlib.redirect_stdout(staging.Sink()),contextlib.redirect_stderr(staging.Sink()):
            result.update(execute(args.mode,args.backup_id,args.destination,args.confirm_public_recovery))
    except backup.OperationsError as error:
        allowed={"kuma_configuration_invalid","kuma_push_not_acknowledged","invalid_backup_id",
            "restore_requires_new_private_destination","explicit_public_recovery_required",
            "operations_not_ready","health_evidence_missing","backup_digest_mismatch",
            "invalid_backup_manifest","backup_database_mismatch","backup_manifest_missing",
            "restored_projection_mismatch","fallback_reconciliation_required"}
        result["reason"]=error.reason if error.reason in allowed else "operations_job_failed"
    except KeyboardInterrupt:result["reason"]="operations_interrupted"
    except Exception:
        # Never stringify a TLS/network/SQLite/path error or the private Push URL.
        result["reason"]="operations_job_failed"
    print(json.dumps(result,sort_keys=True,separators=(",",":")))
    return 0 if result["ok"] else 13


if __name__=="__main__":raise SystemExit(main())
