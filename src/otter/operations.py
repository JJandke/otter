"""Independent freshness/backup/disk checks and privacy-safe Kuma heartbeats."""

from datetime import datetime,timezone
import shutil
import hashlib
import json

from . import calendar_export as local, pipeline, public_calendar as public, public_status, kuma_push
from .event_query import read_sync_diagnostics
from .operational_backup import (OperationsError, operations_lock, receipt, timestamp, verify_set)

ISSUE_LEVELS = {"source_unavailable":2,"source_clock_invalid":2,"source_stale":1,"source_critical":2,
    "source_attempt_failed":1,"publication_pending":1,"publication_mismatch":2,"database_check_failed":2,
    "backup_missing":1,"backup_stale":1,"backup_projection_pending":1,"backup_failed":1,"backup_invalid":2,"backup_clock_invalid":2,
    "disk_low":1,"disk_critical":2,"disk_check_failed":2,"fallback_active":1,
    "status_publish_failed":2}


def evaluate_source(saved,now,issues):
    if saved is None:
        issues.add("source_unavailable")
        return None,"unavailable"
    try:when = datetime.fromtimestamp(saved["source_received_at_utc_us"]/1e6,timezone.utc)
    except (ValueError,OverflowError,OSError):
        issues.add("source_clock_invalid")
        return None,"unavailable"
    age = (now-when).total_seconds()
    if age<0:
        issues.add("source_clock_invalid")
        return None,"unavailable"
    if age>=21600:
        issues.add("source_critical")
    elif age>=9000:
        issues.add("source_stale")
    return when.isoformat(),"stale" if age>=9000 else "current"


def inspect_source(options,now,issues):
    saved = None
    try:
        with pipeline.pipeline_lock(options.control) as fd:
            saved = receipt(pipeline._record(fd,pipeline.SUCCESS)[0])
            content,_ = public.snapshot(options.public,options.gid)
            fallback,_ = pipeline._record(fd,"fallback-active.json")
            if fallback is not None:
                verified = verify_set(options,fallback["backup_id"])
                if content is None or public.sha256(content)!=verified["public_sha256"]:
                    issues.add("publication_mismatch")
                saved = verified["receipt"]
                issues.add("fallback_active")
            elif content is None or public.sha256(content)!=saved["sha256"]:
                issues.add("publication_mismatch")
            if pipeline._record(fd,pipeline.PENDING)[0] is not None:issues.add("publication_pending")
            try:
                diagnostics = read_sync_diagnostics(options.directory)
                latest = diagnostics.latest_live_observation
                if diagnostics.pending_eligible_observations:issues.add("publication_pending")
                if latest is None or latest.status!="accepted":issues.add("source_attempt_failed")
            except Exception:issues.add("database_check_failed")
    except pipeline.PipelineError as error:
        if error.reason!="pipeline_busy":raise
        # Publication may be between atomic rename and receipt commit. Staleness
        # still advances independently; no transient mismatch alarm during a run.
        try:
            with local._directory(options.control,private=True) as fd:
                saved = receipt(pipeline._record(fd,pipeline.SUCCESS)[0])
                if pipeline._record(fd,"fallback-active.json")[0] is not None:issues.add("fallback_active")
        except Exception:issues.add("source_unavailable")
    except Exception:
        issues.add("source_unavailable")
    last,state = evaluate_source(saved,now,issues)
    if state=="current" and issues.intersection({"source_attempt_failed","publication_pending","fallback_active"}):state="degraded"
    if issues.intersection({"publication_mismatch","database_check_failed"}):state="unavailable"
    return last,state


def measure(options,now,fd):
    issues = set()
    last,state = inspect_source(options,now,issues)
    try:
        latest,_ = pipeline._record(fd,"last-backup.json")
        attempt,_ = pipeline._record(fd,"last-backup-attempt.json")
        if latest is None:
            issues.add("backup_missing")
        else:
            manifest = verify_set(options,latest["backup_id"])
            if latest["created_at"]!=manifest["created_at"]:raise OperationsError("invalid_backup_manifest")
            if manifest["projection_sha256"] is None:issues.add("backup_projection_pending")
            age = (now-timestamp(latest["created_at"])).total_seconds()
            if age<0:issues.add("backup_clock_invalid")
            elif age>=108000:issues.add("backup_stale")
        if attempt is not None and attempt["ok"] is not True and attempt.get("reason")!="pipeline_busy":issues.add("backup_failed")
    except Exception:
        # Atomic receipt update/retention can race this reader. Re-read on the next
        # poll; never invent a newer success or treat unverified files as backups.
        issues.add("backup_invalid")
    try:
        for path in (options.directory,options.backups,options.public):
            disk = shutil.disk_usage(path)
            used = disk.used/disk.total
            if disk.free<1024**3 or used>=.98:issues.add("disk_critical")
            elif disk.free<10*1024**3 or used>=.90:issues.add("disk_low")
    except Exception:issues.add("disk_check_failed")
    return {"schema":1,"checked_at":now.isoformat(),"last_successful_sync_at":last,"state":state},issues


def monitor(options,*,endpoint=None,now=None,sender=kuma_push.push):
    now = now or datetime.now(timezone.utc)
    timestamp(now.isoformat())
    with operations_lock(options,kind="monitor") as fd:
        status,issues = measure(options,now,fd)
        try:public_status.publish(options.public,options.gid,status)
        except Exception:issues.add("status_publish_failed")
        level = ("ok","warning","critical")[max((ISSUE_LEVELS[i] for i in issues),default=0)]
        result = {"ok":True,"checked_at":now.isoformat(),"level":level,"issues":sorted(issues),
                  "kuma_acknowledged":False,"status_published":None if "status_publish_failed" in issues else True}
        if endpoint is not None:
            try:result["kuma_acknowledged"] = sender(endpoint,level,issues) is True
            except Exception:pass
            if not result["kuma_acknowledged"]:result.update(ok=False,reason="kuma_push_not_acknowledged")
        else:result.update(ok=False,reason="kuma_configuration_required")
        pipeline._save(fd,"last-health.json",{**result,"endpoint_sha256":
            hashlib.sha256(json.dumps(endpoint,sort_keys=True).encode()).hexdigest()})
        return result
