"""Verified private backup sets, bounded retention and fresh-destination restores.

Uses the accepted SQLite backup/restore APIs and the shared pipeline lock.
Never replaces a live DB, touches credentials/profiles or resets event history.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from uuid import uuid4

from . import backups, calendar_export as local, pipeline, public_calendar as public
from .calendar_projection import CalendarProjectionError
from .event_query import read_ics_export_feed
from .icalendar_output import serialize_calendar, validate_calendar

SET = re.compile(r"set-\d{8}T\d{12}Z-[0-9a-f]{32}")
SNAPSHOT = re.compile(r"snapshot-\d{8}T\d{12}Z-[0-9a-f]{32}\.sqlite3")
SUCCESS_KEYS = {"schema", "run_id", "attempt_no", "observation_uuid", "generation",
    "source_received_at_utc_us", "sha256", "byte_count", "event_count", "previous_sha256",
    "reconciled", "recorded_at"}


class OperationsError(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def fail(reason):
    raise OperationsError(reason)


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
        fail("invalid_operations_timestamp")
    return parsed


def receipt(value):
    if (not isinstance(value, dict) or set(value) != SUCCESS_KEYS or value["schema"] != 1
            or type(value["schema"]) is not int or type(value["reconciled"]) is not bool
            or any(type(value[k]) is not int or value[k] < minimum for k,minimum in
                (("attempt_no",1),("generation",1),("byte_count",1),("event_count",0),("source_received_at_utc_us",1)))
            or any(not isinstance(value[k],str) or not re.fullmatch(r"[0-9a-f-]{36}",value[k])
                   for k in ("run_id","observation_uuid"))
            or not isinstance(value["sha256"],str) or not re.fullmatch(r"[0-9a-f]{64}",value["sha256"])
            or value["previous_sha256"] is not None and not re.fullmatch(r"[0-9a-f]{64}",value["previous_sha256"])):
        fail("invalid_success_receipt")
    timestamp(value["recorded_at"])
    return value


@dataclass(frozen=True)
class OperationsOptions:
    directory: Path
    control: Path
    backups: Path
    public: Path
    gid: int

    def checked(self):
        if os.getuid() == 0:
            fail("operations_must_not_run_as_root")
        paths = [local._absolute(p) for p in (self.directory,self.control,self.backups,self.public)]
        if type(self.gid) is not int or self.gid < 0:
            fail("invalid_operations_options")
        for path in paths:
            if any(path.is_relative_to(Path(p)) for p in pipeline.PROTECTED) or ".git" in path.parts:
                fail("production_or_legacy_path_refused")
        for i,left in enumerate(paths):
            for right in paths[i+1:]:
                if left.is_relative_to(right) or right.is_relative_to(left):
                    fail("operations_paths_must_be_separate")
        for path in paths[:3]:
            with local._directory(path,private=path!=paths[0]) as fd:
                info=os.fstat(fd)
                if info.st_uid!=os.getuid() or stat.S_IMODE(info.st_mode)!=0o700:
                    fail("unsafe_operations_directory")
        with public.public_directory(self.public,self.gid):pass


@contextmanager
def operations_lock(options,kind="backup"):
    if kind not in {"backup","monitor"}:fail("invalid_operations_lock")
    options.checked()
    with local._directory(options.control,private=True) as fd, local._lock(fd,"m5-"+kind+"-v1"):
        yield fd


def read_json(path):
    with local._directory(path.parent,private=True) as fd:
        value,_ = pipeline._record(fd,path.name)
    if value is None:fail("backup_manifest_missing")
    return value


def new_bytes(path,content):
    fd = os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,"wb") as stream:
        os.fchmod(stream.fileno(),0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def file_digest(path):
    with local._directory(path.parent,private=True) as parent:
        fd = os.open(path.name,local.READ_FLAGS,dir_fd=parent)
        try:
            before = os.fstat(fd)
            local._file(before,private=True)
            digest = hashlib.sha256()
            while block := os.read(fd,1024*1024):digest.update(block)
            if local._version(before) != local._state(parent,path.name):fail("backup_file_changed")
            return digest.hexdigest()
        finally:os.close(fd)


def projection(directory):
    try:
        return public.sha256(serialize_calendar(read_ics_export_feed(directory)))
    except CalendarProjectionError as error:
        if error.reason not in {"calendar_not_initialized","calendar_sync_pending"}:raise
        return None  # A valid incomplete history is still worth backing up.


def verify_set(options,backup_id):
    if not isinstance(backup_id,str) or not SET.fullmatch(backup_id):fail("invalid_backup_id")
    root = options.backups/backup_id
    with local._directory(root,private=True):pass
    manifest = read_json(root/"manifest.json")
    if (set(manifest) != {"schema","kind","created_at","snapshot","database","public_sha256",
                          "projection_sha256","receipt"}
            or type(manifest["schema"]) is not int or manifest["schema"] != 1
            or manifest["kind"] not in {"daily","pre-deployment"}
            or not isinstance(manifest["snapshot"],dict) or set(manifest["snapshot"]) != {"name","sha256"}
            or not SNAPSHOT.fullmatch(manifest["snapshot"]["name"])):
        fail("invalid_backup_manifest")
    timestamp(manifest["created_at"])
    saved = receipt(manifest["receipt"])
    expected = {"manifest.json","calendar.ics",manifest["snapshot"]["name"]}
    if {p.name for p in root.iterdir()} != expected:fail("unrecognized_backup_entries")
    for name in expected:
        with local._directory(root,private=True) as fd:
            stream = os.open(name,local.READ_FLAGS,dir_fd=fd)
            try:local._file(os.fstat(stream),private=True)
            finally:os.close(stream)
    if (file_digest(root/manifest["snapshot"]["name"]) != manifest["snapshot"]["sha256"]
            or file_digest(root/"calendar.ics") != manifest["public_sha256"]
            or saved["sha256"] != manifest["public_sha256"]):
        fail("backup_digest_mismatch")
    with local._directory(root,private=True) as fd:
        content,_ = local._existing(fd,"calendar.ics")
    validate_calendar(content,allow_empty=saved["event_count"]==0)
    if len(content) != saved["byte_count"]:fail("backup_digest_mismatch")
    if backups.verify_backup(root/manifest["snapshot"]["name"]) != manifest["database"]:
        fail("backup_database_mismatch")
    return manifest


def restore_set(options,backup_id,destination):
    manifest = verify_set(options,backup_id)
    destination = local._absolute(destination)
    if (os.path.lexists(destination) or not (destination.parent==options.backups and re.fullmatch(r"restore-[0-9a-f]{32}",destination.name) or
            destination.parent.parent==options.backups and destination.parent.name.startswith(".restore-drill-"))):fail("restore_requires_new_private_destination")
    report = backups.restore_backup(options.backups/backup_id/manifest["snapshot"]["name"],destination)
    if ({k:v for k,v in report.items() if k != "migration_required"} != manifest["database"]
            or report["migration_required"] or projection(destination) != manifest["projection_sha256"]):
        fail("restored_projection_mismatch")
    return {"restored":True,"history_preserved":True,"projection_verified":manifest["projection_sha256"] is not None,
            "live_database_replaced":False}


def drill(options,backup_id):
    # Deliberately isolated path; the restored DB is never promoted over data/.
    with tempfile.TemporaryDirectory(prefix=".restore-drill-",dir=options.backups) as root:
        return restore_set(options,backup_id,Path(root)/"data")


def inventory(options):
    result = []
    for path in sorted(options.backups.iterdir()):
        if not SET.fullmatch(path.name):continue  # Unknown/manual/partial work is retained.
        manifest = verify_set(options,path.name)
        result.append((path.name,manifest))
    return result


def retain(options,now):
    sets = inventory(options)  # Verify ALL sets before deleting any.
    if any(timestamp(m["created_at"]) > now for _,m in sets):fail("backup_clock_invalid")
    keep = {name for name,m in sets if m["kind"] == "pre-deployment"}
    daily,weekly = {},{}
    for name,m in sorted(sets,key=lambda row:row[1]["created_at"],reverse=True):
        when = timestamp(m["created_at"])
        if m["kind"] == "daily":
            daily.setdefault(when.date(),name)
            weekly.setdefault(when.isocalendar()[:2],name)
    keep.update(list(daily.values())[:14])
    keep.update(list(weekly.values())[:8])
    with local._directory(options.control,private=True) as fd:
        fallback,_ = pipeline._record(fd,"fallback-active.json")
    if fallback is not None:
        if set(fallback) != {"schema","backup_id"} or not SET.fullmatch(fallback["backup_id"]):fail("invalid_fallback_marker")
        keep.add(fallback["backup_id"])
    removed = 0
    for name,m in sets:
        if name in keep:continue
        root = options.backups/name
        # Revalidate immediately before deleting only the three known files.
        verify_set(options,name)
        for child in ("calendar.ics",m["snapshot"]["name"],"manifest.json"):(root/child).unlink()
        root.rmdir()
        removed += 1
    backups.sync_directory(options.backups)
    return removed


def create_backup(options,*,kind="daily",now=None):
    now = now or datetime.now(timezone.utc)
    if kind not in {"daily","pre-deployment"}:fail("invalid_backup_kind")
    timestamp(now.isoformat())
    result = {"ok":False,"local_backup_committed":False,"restore_verified":False,"reason":None,"phase":"receipt"}
    with operations_lock(options) as opfd:
        try:
            last,_ = pipeline._record(opfd,"last-backup.json")
            if kind=="daily" and last is not None:
                manifest = verify_set(options,last["backup_id"])
                when = timestamp(manifest["created_at"])
                if when>now:fail("backup_clock_invalid")
                if manifest["kind"]=="daily" and when.date()==now.date():
                    result.update(ok=True,already_current_day=True,restore_verified=True,
                                  projection_verified=manifest["projection_sha256"] is not None)
                    return result  # Do not refresh the original backup timestamp.
            with pipeline.pipeline_lock(options.control) as fd:
                saved = receipt(pipeline._record(fd,pipeline.SUCCESS)[0])
                content,_ = public.snapshot(options.public,options.gid)
                if content is None or public.sha256(content) != saved["sha256"]:fail("backup_public_receipt_mismatch")
                validate_calendar(content,allow_empty=saved["event_count"]==0)
                result["phase"]="snapshot"
                expected_projection = projection(options.directory)
                stage = options.backups/(".creating-"+uuid4().hex)
                stage.mkdir(mode=0o700)
                report = backups.backup_store(options.directory,backup_directory=stage)
                name = report.pop("backup_name")
                new_bytes(stage/"calendar.ics",content)
                manifest = {"schema":1,"kind":kind,"created_at":now.isoformat(),
                    "snapshot":{"name":name,"sha256":file_digest(stage/name)},"database":report,
                    "public_sha256":public.sha256(content),"projection_sha256":expected_projection,"receipt":saved}
                new_bytes(stage/"manifest.json",json.dumps(manifest,sort_keys=True).encode()+b"\n")
                backup_id = "set-"+now.strftime("%Y%m%dT%H%M%S%fZ")+"-"+uuid4().hex
                result["phase"]="restore"
                # Fresh restore is verified BEFORE the set becomes retention-eligible.
                with tempfile.TemporaryDirectory(prefix=".drill-",dir=stage) as temporary:
                    restored = Path(temporary)/"data"
                    restored_report = backups.restore_backup(stage/name,restored)
                    if (projection(restored) != expected_projection
                            or {k:v for k,v in restored_report.items() if k != "migration_required"} != report
                            or restored_report["migration_required"]):fail("restored_projection_mismatch")
                backups.sync_directory(stage)
                if os.path.lexists(options.backups/backup_id):fail("backup_id_collision")
                result["phase"]="commit"
                os.rename(stage,options.backups/backup_id)
                result.update(local_backup_committed=True,backup_id=backup_id)
                backups.sync_directory(options.backups)
                verify_set(options,backup_id)
                result.update(restore_verified=True,projection_verified=expected_projection is not None)
                pipeline._save(opfd,"last-backup.json",{"schema":1,"backup_id":backup_id,"created_at":now.isoformat()})
                result["phase"]="retention"
                result["removed_sets"] = retain(options,now)
                result["phase"]="complete"
                result["ok"] = True
        except pipeline.PipelineError as error:
            result["reason"] = "pipeline_busy" if error.reason == "pipeline_busy" else "backup_failed"
        except Exception:
            result["reason"] = "backup_failed"
        pipeline._save(opfd,"last-backup-attempt.json",{"schema":1,"checked_at":now.isoformat(),
            "ok":result["ok"],"local_backup_committed":result["local_backup_committed"],"reason":result["reason"]})
    return result


def recover_public(options,backup_id):
    with operations_lock(options) as opfd,pipeline.pipeline_lock(options.control):
        manifest = verify_set(options,backup_id)
        with local._directory(options.backups/backup_id,private=True) as fd:
            content,_ = local._existing(fd,"calendar.ics")
        current,state = public.snapshot(options.public,options.gid)
        # Mark maintenance BEFORE publishing, so a crash cannot look healthy.
        pipeline._save(opfd,"fallback-active.json",{"schema":1,"backup_id":backup_id})
        publication = public.publish(options.public,options.gid,content,expected_state=state,
                                     allow_empty=manifest["receipt"]["event_count"]==0)
        return {"ok":True,"fallback_active":True,"publication":publication,"live_database_replaced":False}


def clear_fallback(options):
    from .storage import Store
    with operations_lock(options) as opfd,pipeline.pipeline_lock(options.control):
        saved = receipt(pipeline._record(opfd,pipeline.SUCCESS)[0])
        if pipeline._record(opfd,pipeline.PENDING)[0] is not None:fail("fallback_reconciliation_required")
        with Store(options.directory) as store,store.exclusive():
            content = pipeline._receipt_gate(store,{k:v for k,v in saved.items() if k not in {"reconciled","recorded_at"}})
        if public.snapshot(options.public,options.gid)[0] != content:fail("fallback_reconciliation_required")
        _,state = pipeline._record(opfd,"fallback-active.json")
        if state is not None:
            os.unlink("fallback-active.json",dir_fd=opfd)
            os.fsync(opfd)
        return {"ok":True,"fallback_active":False}
