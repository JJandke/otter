"""M5 one acquisition -> ingestion -> sync -> private export -> public copy.

No initialization, migration, review/approval, scheduling or production cutover.
All ordinary diagnostics use fixed allowlisted phases/reasons, never exceptions.
"""

import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import calendar_export as local
from . import public_calendar as public
from .event_query import read_ics_export_feed, read_sync_diagnostics
from .icalendar_output import serialize_calendar, validate_calendar
from .ingestion import IngestionService
from .m1_adapter import FetchOptions, M1Provider
from .storage import Store
from .synchronization import SynchronizationService

PENDING = "pending-publication.json"
SUCCESS = "last-success.json"
LOCK = "m5-pipeline-v1"
PROTECTED = ("/opt/otter", "/etc/otter", "/srv/otter", "/var/lib/otter",
             "/home/ubuntu/provadis_timetable")
REASONS = frozenset({"pipeline_must_not_run_as_root", "production_or_legacy_path_refused",
    "pipeline_paths_must_be_separate", "credentials_must_be_separate", "invalid_pipeline_options",
    "unsafe_pipeline_directory", "pipeline_busy", "invalid_pipeline_receipt", "pipeline_receipt_changed",
    "pipeline_receipt_generation_mismatch", "pipeline_receipt_content_mismatch", "public_receipt_mismatch",
    "public_reconciliation_required", "current_live_fetch_required", "complete_sync_required",
    "conclusive_private_export_required", "private_export_content_mismatch"})


class PipelineError(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, repr=False)
class PipelineOptions:
    directory: Path
    state_dir: Path
    private_output: Path
    public_directory: Path
    control_directory: Path
    public_gid: int
    credentials_file: Path | None = None
    decline_passkey: bool = False

    def checked(self):
        paths = [local._absolute(p) for p in (self.directory, self.state_dir,
                 self.private_output.parent, self.public_directory, self.control_directory)]
        if os.getuid() == 0:
            raise PipelineError("pipeline_must_not_run_as_root")
        for path in [*paths, *([local._absolute(self.credentials_file)] if self.credentials_file else [])]:
            if any(path.is_relative_to(Path(p)) for p in PROTECTED) or ".git" in path.parts:
                raise PipelineError("production_or_legacy_path_refused")
        for i, left in enumerate(paths):
            for right in paths[i+1:]:
                if left.is_relative_to(right) or right.is_relative_to(left):
                    raise PipelineError("pipeline_paths_must_be_separate")
        if self.credentials_file:
            credential = local._absolute(self.credentials_file)
            if any(credential.is_relative_to(path) for path in paths):
                raise PipelineError("credentials_must_be_separate")
            with local._directory(credential.parent, private=False) as parent:
                stream = os.open(credential.name, local.READ_FLAGS, dir_fd=parent)
                try:
                    local._file(os.fstat(stream), private=True)
                finally:
                    os.close(stream)
        if self.private_output.name != public.NAME or type(self.public_gid) is not int or self.public_gid < 0:
            raise PipelineError("invalid_pipeline_options")
        # All paths preexist. Never create or repair the store/profile/root layout.
        for path in paths[:3] + [paths[4]]:
            with local._directory(path, private=(path != paths[0])) as fd:
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise PipelineError("unsafe_pipeline_directory")
        with public.public_directory(paths[3], self.public_gid):
            pass
        FetchOptions(self.state_dir, self.credentials_file, decline_passkey=self.decline_passkey).validate()


@contextmanager
def pipeline_lock(control_directory):
    """Shared nonblocking maintenance/run lock. Never unlink the persistent inode."""
    with local._directory(local._absolute(control_directory), private=True) as fd:
        try:
            with local._lock(fd, LOCK):
                yield fd
        except local.CalendarExportError as error:
            if error.reason == "calendar_export_busy":
                raise PipelineError("pipeline_busy") from None
            raise


def _record(fd, name):
    try:
        stream = os.open(name, local.READ_FLAGS, dir_fd=fd)
    except FileNotFoundError:
        return None, None
    try:
        info = os.fstat(stream)
        local._file(info, private=True)
        if info.st_size > 16384:
            raise PipelineError("invalid_pipeline_receipt")
        value = json.loads(local._read(stream))
        if local._state(fd, name) != local._version(info):
            raise PipelineError("pipeline_receipt_changed")
    finally:
        os.close(stream)
    if not isinstance(value, dict):
        raise PipelineError("invalid_pipeline_receipt")
    return value, local._version(info)


def _save(fd, name, value):
    """Private atomic receipt. Only delete this invocation's identified temp file."""
    _, before = _record(fd, name)
    temporary = ".receipt-" + uuid4().hex
    stream = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                     0o600, dir_fd=fd)
    inode = local._identity(os.fstat(stream))
    try:
        os.fchmod(stream, 0o600)
        raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
        local._write_bytes(stream, raw)
        os.fsync(stream)
        if _record(fd, name)[1] != before:
            raise PipelineError("pipeline_receipt_changed")
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(stream)
        try:
            info = os.stat(temporary, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if local._identity(info) == inode:
                os.unlink(temporary, dir_fd=fd)


def _remove_pending(fd, state):
    if _record(fd, PENDING)[1] != state:
        raise PipelineError("pipeline_receipt_changed")
    os.unlink(PENDING, dir_fd=fd)
    os.fsync(fd)


def _receipt_gate(store, receipt):
    """Verify persisted accepted evidence, not merely a caller's successful flag."""
    if (not isinstance(receipt, dict) or set(receipt) != {
            "schema", "run_id", "attempt_no", "observation_uuid", "generation",
            "source_received_at_utc_us", "sha256", "byte_count", "event_count", "previous_sha256"}
            or type(receipt["schema"]) is not int or receipt["schema"] != 1
            or any(type(receipt[key]) is not int or receipt[key] < minimum for key, minimum in
                   (("attempt_no", 1), ("generation", 1), ("byte_count", 1), ("event_count", 0)))
            or type(receipt["source_received_at_utc_us"]) is not int
            or any(not isinstance(receipt[key], str) or not re.fullmatch(r"[0-9a-f-]{36}", receipt[key])
                   for key in ("run_id", "observation_uuid"))
            or not isinstance(receipt["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"])
            or receipt["previous_sha256"] is not None and (not isinstance(receipt["previous_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["previous_sha256"]))):
        raise PipelineError("invalid_pipeline_receipt")
    row = store.attempt(receipt["observation_uuid"])
    eligible = store.eligible_observations(after_attempt_no=max(receipt["attempt_no"]-1, 0),
                                         through_attempt_no=receipt["attempt_no"], limit=1)
    diagnostics = read_sync_diagnostics(store.directory)
    if (not row or row["status"] != "accepted" or row["origin"] != "live"
            or not eligible or eligible[0].observation_uuid != receipt["observation_uuid"]
            or row["attempt_no"] != receipt["attempt_no"] or row["review_method"] == "operator"
            or row["received_at_utc_us"] != receipt["source_received_at_utc_us"]
            or diagnostics.generation != receipt["generation"]
            or diagnostics.last_processed_attempt_no != receipt["attempt_no"]
            or diagnostics.pending_eligible_observations != 0):
        raise PipelineError("pipeline_receipt_generation_mismatch")
    feed = read_ics_export_feed(store.directory, expected_generation=receipt["generation"])
    content = serialize_calendar(feed)
    if (public.sha256(content) != receipt["sha256"] or len(content) != receipt["byte_count"]
            or len(feed.events) != receipt["event_count"]):
        raise PipelineError("pipeline_receipt_content_mismatch")
    return content


def _complete(options, fd, receipt, *, reconciled):
    with public.public_directory(options.public_directory, options.public_gid) as parent:
        content, _ = public.existing(parent, options.public_gid)
        if content is None or public.sha256(content) != receipt["sha256"]:
            raise PipelineError("public_receipt_mismatch")
        os.fsync(parent)
        public.bound(options.public_directory, parent, options.public_gid)
    pending_state = _record(fd, PENDING)[1]
    value = {**receipt, "reconciled": reconciled,
             "recorded_at": datetime.now(timezone.utc).isoformat()}
    _save(fd, SUCCESS, value)
    _remove_pending(fd, pending_state)


def _reconcile(options, store, fd):
    pending, pending_state = _record(fd, PENDING)
    if pending is None:
        return "none"
    content = _receipt_gate(store, pending)
    actual, _ = public.snapshot(options.public_directory, options.public_gid)
    if actual == content:
        _complete(options, fd, pending, reconciled=True)
        return "confirmed"
    if (public.sha256(actual) if actual is not None else None) == pending["previous_sha256"]:
        _remove_pending(fd, pending_state)
        return "not_committed"
    raise PipelineError("public_reconciliation_required")


def run_pipeline(options, *, reconcile_only=False):
    """One finite run, no automatic retry/fallback/init. Result never contains paths/events."""
    report = {"ok": False, "command": "pipeline", "run_id": str(uuid4()), "phase": "preflight",
              "attempt_no": None, "generation": None, "reconciliation": "none",
              "receipt_recorded": False,
              "publication": {"published": False, "changed": False, "durability": "not_attempted"}}
    try:
        options.checked()
        with pipeline_lock(options.control_directory) as fd, Store(options.directory) as store, store.exclusive():
            report["phase"] = "reconcile"
            report["reconciliation"] = _reconcile(options, store, fd)
            if reconcile_only:
                report.update(ok=True, phase="complete")
                return report
            report["phase"] = "fetch"
            before = store.latest_attempt_no() or 0
            provider = M1Provider(FetchOptions(options.state_dir, options.credentials_file,
                                  decline_passkey=options.decline_passkey), database_directory=store.directory)
            observation = IngestionService(store).fetch(provider)
            report["attempt_no"] = observation.attempt_no
            report["source_evidence"] = {key: value for key, value in provider.evidence.items()
                if key in {"credential_attempted", "credential_submission_observed"} and type(value) is bool}
            if (observation.status != "accepted" or observation.origin != "live"
                    or observation.eligible_for_sync is not True or observation.reviewed
                    or observation.attempt_no <= before or store.latest_attempt_no() != observation.attempt_no
                    or provider.evidence.get("direct_api_samples") != 1):
                raise PipelineError("current_live_fetch_required")
            report["phase"] = "sync"
            synced = SynchronizationService(store).sync()
            if (synced.generation < 1 or synced.pending_eligible_observations != 0
                    or synced.last_processed_attempt_no != observation.attempt_no
                    or synced.processed_observations < 1):
                raise PipelineError("complete_sync_required")
            report["generation"] = synced.generation
            row = store.attempt(observation.observation_uuid)
            report["phase"] = "private_export"
            exported = local.export_calendar(store.directory, options.private_output,
                                             expected_generation=synced.generation)
            if (type(exported.published) is not bool or type(exported.changed) is not bool
                    or exported.durability not in {"synced", "unchanged"}):
                raise PipelineError("conclusive_private_export_required")
            previous, state = public.snapshot(options.public_directory, options.public_gid)
            receipt = {"schema": 1, "run_id": report["run_id"], "attempt_no": observation.attempt_no,
                       "observation_uuid": observation.observation_uuid, "generation": synced.generation,
                       "source_received_at_utc_us": row["received_at_utc_us"], "sha256": exported.sha256,
                       "byte_count": exported.byte_count, "event_count": exported.event_count,
                       "previous_sha256": public.sha256(previous) if previous is not None else None}
            content = _receipt_gate(store, receipt)
            with local._directory(local._absolute(options.private_output.parent), private=True) as parent:
                private, _ = local._existing(parent, options.private_output.name)
            if private != content:
                raise PipelineError("private_export_content_mismatch")
            validate_calendar(content, allow_empty=exported.event_count == 0)
            report["phase"] = "public_publish"
            _save(fd, PENDING, receipt)  # Durable evidence precedes the public rename.
            report["publication"] = public.publish(options.public_directory, options.public_gid, content,
                expected_state=state, allow_empty=exported.event_count == 0)
            report["phase"] = "receipt"
            _complete(options, fd, receipt, reconciled=False)
            report.update(ok=True, phase="complete", receipt_recorded=True,
                          empty=exported.event_count == 0,
                          warning="empty_calendar_exception" if exported.event_count == 0 else None)
    except public.PublicationError as error:
        if error.result is not None:
            report["publication"] = error.result
        report["reason"] = error.reason if error.reason in {
            "unsafe_public_directory", "unsafe_public_file", "public_directory_changed", "public_output_changed",
            "unsafe_public_staging", "public_staging_mismatch", "public_input_too_large", "public_commit_uncertain"
        } else "public_publication_failed"
    except PipelineError as error:
        report["reason"] = error.reason if error.reason in REASONS else "pipeline_step_failed"
    except KeyboardInterrupt:
        report["reason"] = "pipeline_interrupted"
    except Exception:
        # The phase locates failure; never stringify upstream exceptions or payloads.
        report["reason"] = "pipeline_step_failed"
    return report
