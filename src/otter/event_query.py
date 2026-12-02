"""Read-only M3 contracts and additive M4 projection over committed SQLite state.

Each public read opens/closes its own mode=ro connection and one transaction.
It never uses Store's writer connection, application lock or synchronizer.
"""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import migrations
from ._store_files import (
    BUSY_MS, DATABASE, StorageError, checked_directory, integrity_check, private_file,
    storage_errors,
)
from .calendar_projection import (
    CalendarExportEvent, CalendarProjectionError, EventChange, PublicationContext,
    project_calendar_event,
)
from .event_integrity import check_event_state
from .event_models import canonical_uuid
from .ingestion import ASSESSMENT_REASONS, FAILURE_REASONS
from .storage import _state_check

AMBIGUITY_REASONS = ("competing_claims", "duplicate_source", "multiple_candidates", "unresolved_group")
SOURCE_STATUSES = frozenset({"started", "accepted", "suspicious", "invalid", "failed", "interrupted"})
SOURCE_CATEGORIES = frozenset({"authentication", "network", "service", "bootstrap", "configuration",
                               "storage", "invalid_response", "suspicious_response", "interrupted"})


@dataclass(frozen=True, slots=True, repr=False)
class CalendarEventView:
    """Private calendar data only; no source IDs, counters, receipts or API metadata."""

    uid: str
    title: str
    start_utc_us: int
    end_utc_us: int
    start_offset_seconds: int
    end_offset_seconds: int
    building: str | None
    room: str | None
    status: Literal["present", "cancelled", "completed"]
    revision: int
    last_modified_utc_us: int

    def to_private_dict(self) -> dict:
        """Explicit export for M4/owner inspection, never routine diagnostics."""
        return {"uid": self.uid, "title": self.title, "start_utc_us": self.start_utc_us,
                "end_utc_us": self.end_utc_us, "start_offset_seconds": self.start_offset_seconds,
                "end_offset_seconds": self.end_offset_seconds, "building": self.building,
                "room": self.room, "status": self.status, "revision": self.revision,
                "last_modified_utc_us": self.last_modified_utc_us}


@dataclass(frozen=True, slots=True)
class EventFeed:
    events: tuple[CalendarEventView, ...] = field(repr=False)
    generation: int
    initialized: bool
    pending_eligible_observations: int
    contract_version: int = field(default=1, init=False)

    @property
    def caught_up(self) -> bool:
        """Stored eligible evidence only; not a claim about live source health."""
        return self.pending_eligible_observations == 0

    def safe_summary(self) -> dict:
        return {"contract_version": self.contract_version, "generation": self.generation,
                "initialized": self.initialized, "caught_up": self.caught_up,
                "pending_eligible_observations": self.pending_eligible_observations,
                "publishable_event_count": len(self.events),
                "reason": None if self.initialized else "no_eligible_live_observations"}

    def to_private_dict(self) -> dict:
        return {**self.safe_summary(), "events": [event.to_private_dict() for event in self.events]}


@dataclass(frozen=True, slots=True)
class ICSExportFeed:
    """Ready, caught-up projection from one snapshot; no live-health guarantee."""

    events: tuple[CalendarExportEvent, ...] = field(repr=False)
    generation: int
    contract_version: int = field(default=1, init=False)
    projection_version: int = field(default=1, init=False)

    def safe_summary(self) -> dict:
        return {"contract_version": self.contract_version,
                "projection_version": self.projection_version,
                "generation": self.generation, "initialized": True, "caught_up": True,
                "pending_eligible_observations": 0, "publishable_event_count": len(self.events),
                "empty": not self.events}


@dataclass(frozen=True, slots=True)
class LiveObservationStatus:
    attempt_no: int
    status: str
    received_at_utc_us: int | None
    eligible_for_sync: bool
    reviewed: bool
    category: str | None
    reason: str | None
    assessment_reasons: tuple[str, ...]

    def safe_summary(self) -> dict:
        return {"attempt_no": self.attempt_no, "status": self.status,
                "received_at_utc_us": self.received_at_utc_us, "eligible_for_sync": self.eligible_for_sync,
                "reviewed": self.reviewed, "category": self.category, "reason": self.reason,
                "assessment_reasons": list(self.assessment_reasons)}


@dataclass(frozen=True, slots=True)
class SyncDiagnostics:
    generation: int
    last_processed_attempt_no: int | None
    last_processed_received_at_utc_us: int | None
    pending_eligible_observations: int
    lifecycle_counts: tuple[tuple[str, int], ...]
    latest_processed_ambiguous_rows: int
    latest_processed_ambiguous_groups: int
    latest_processed_deferred_events: int
    latest_processed_ambiguity_reasons: tuple[tuple[str, int], ...]
    observations_with_ambiguity: int
    latest_live_observation: LiveObservationStatus | None
    held_live_observations: int
    started_live_observations: int
    accepted_import_observations: int
    legacy_live_without_receipt: int
    contract_version: int = field(default=1, init=False)

    def safe_summary(self) -> dict:
        counts = dict(self.lifecycle_counts)
        return {"contract_version": self.contract_version, "generation": self.generation,
                "initialized": self.generation > 0,
                "reason": None if self.generation else "no_eligible_live_observations",
                "last_processed_attempt_no": self.last_processed_attempt_no,
                "last_processed_received_at_utc_us": self.last_processed_received_at_utc_us,
                "pending_eligible_observations": self.pending_eligible_observations,
                "caught_up": self.pending_eligible_observations == 0,
                "retained_event_count": sum(counts.values()),
                "publishable_event_count": sum(counts.values()) - counts["removed"],
                "lifecycle_counts": counts,
                "latest_processed_ambiguous_rows": self.latest_processed_ambiguous_rows,
                "latest_processed_ambiguous_groups": self.latest_processed_ambiguous_groups,
                "latest_processed_deferred_events": self.latest_processed_deferred_events,
                "latest_processed_ambiguity_reasons": dict(self.latest_processed_ambiguity_reasons),
                "observations_with_ambiguity": self.observations_with_ambiguity,
                "source": {"latest_live_observation": (self.latest_live_observation.safe_summary()
                            if self.latest_live_observation is not None else None),
                           "held_live_observations": self.held_live_observations,
                           "started_live_observations": self.started_live_observations,
                           "accepted_import_observations": self.accepted_import_observations,
                           "legacy_live_without_receipt": self.legacy_live_without_receipt}}


@contextmanager
def _read_snapshot(directory: Path):
    """Private implementation detail: real read-only live DB, never immutable=1.

    A hot rollback journal requiring recovery must be handled by the existing
    writer/recovery workflow. This connection cannot repair or change it.
    """
    with storage_errors():
        directory = checked_directory(directory)
        path = directory / DATABASE
        private_file(path)
        # SQLite can create WAL shared-memory sidecars even for mode=ro. Reject
        # that unsupported file format BEFORE opening SQLite, then recheck its
        # actual journal configuration in the transaction below.
        with path.open("rb") as file:
            header = file.read(20)
        if header[:16] == b"SQLite format 3\x00" and header[18:20] != b"\x01\x01":
            raise StorageError("unsupported_store_configuration")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            try:
                private_file(sidecar)
            except FileNotFoundError:
                # A conforming writer may unlink its journal at any moment.
                # SQLite decides locking/recovery under the read transaction.
                pass
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, autocommit=True,
                             timeout=BUSY_MS / 1000)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute(f"PRAGMA busy_timeout={BUSY_MS}")
            db.execute("BEGIN")
            if (db.execute("PRAGMA query_only").fetchone()[0] != 1
                    or db.execute("PRAGMA journal_mode").fetchone()[0] != "delete"):
                raise StorageError("unsupported_store_configuration")
            integrity_check(db)
            migrations.check_schema(db)
            _state_check(db)
            try:
                canonical_uuid(db.execute("SELECT stream_uuid FROM store_state WHERE singleton=1").fetchone()[0])
            except StorageError:
                raise StorageError("invalid_store_state") from None
            check_event_state(db, full=True)
            yield db
        finally:
            db.close()  # Rolls back the read transaction; never commits.


def _state_and_pending(db):
    state = db.execute("SELECT generation,last_attempt_no,last_received_at_utc_us FROM sync_state WHERE singleton=1").fetchone()
    pending = db.execute("""SELECT count(*) FROM fetch_attempt WHERE status='accepted' AND origin='live'
        AND capture_digest IS NOT NULL AND attempt_no>?""", (state["last_attempt_no"] or 0,)).fetchone()[0]
    return state, pending


def read_event_feed(directory: Path) -> EventFeed:
    """All committed publishable history, ordered by exact UTC start/end then UID.

    No caller clock, semester/window filtering, synchronization or database writes.
    Return detached frozen values: no connection survives this function.
    """
    with _read_snapshot(directory) as db:
        state, pending = _state_and_pending(db)
        events = tuple(CalendarEventView(
            row["calendar_uid"], f'Abgesagt: {row["source_title"]}' if row["status"] == "cancelled" else row["source_title"],
            *(row[name] for name in ("start_utc_us", "end_utc_us", "start_offset_seconds", "end_offset_seconds",
                                     "building", "room", "status", "revision", "last_modified_utc_us")),
        ) for row in db.execute("""SELECT e.calendar_uid,e.source_title,e.start_utc_us,e.end_utc_us,
            e.start_offset_seconds,e.end_offset_seconds,e.building,e.room,l.status,e.revision,e.last_modified_utc_us
            FROM calendar_event e JOIN event_lifecycle l USING(event_id) WHERE l.status!='removed'
            ORDER BY e.start_utc_us,e.end_utc_us,e.calendar_uid"""))
        return EventFeed(events, state["generation"], state["generation"] > 0, pending)


def read_ics_export_feed(directory: Path, *, expected_generation: int | None = None) -> ICSExportFeed:
    """Additive M4 contract: current events and revision history in ONE snapshot.

    Never calls Store, synchronization, a browser or another public query. The
    v1 event/diagnostic contracts are unchanged. No schema/write/repair is added.
    An initialized, caught-up zero-event generation is valid input for M4's
    explicitly approved empty-feed profile; missing evidence/backlog is not.
    """
    if expected_generation is not None and (
            type(expected_generation) is not int or expected_generation < 1):
        raise CalendarProjectionError("invalid_expected_generation")
    try:
        with _read_snapshot(directory) as db:
            return _ics_export_snapshot(db, expected_generation)
    except RecursionError:
        # The existing M3 integrity reader runs before our pure decoder. Keep
        # pathological JSON failures fixed/safe without changing the v1 reader.
        raise CalendarProjectionError("invalid_calendar_history") from None


def _ics_export_snapshot(db, expected_generation: int | None) -> ICSExportFeed:
    state, pending = _state_and_pending(db)
    if state["generation"] == 0:
        raise CalendarProjectionError("calendar_not_initialized")
    if pending:
        raise CalendarProjectionError("calendar_sync_pending")
    if expected_generation is not None and expected_generation != state["generation"]:
        raise CalendarProjectionError("calendar_generation_mismatch")
    # Two ordered bulk reads share this transaction; no per-history-row SQL.
    history = {}
    for row in db.execute("""SELECT c.*,s.received_at_utc_us FROM event_change c
        JOIN sync_observation s USING(attempt_no) ORDER BY c.event_id,c.attempt_no,c.kind"""):
        history.setdefault(row["event_id"], []).append(EventChange(
            row["attempt_no"], row["received_at_utc_us"], row["kind"],
            row["before_json"], row["after_json"]))
    events = []
    for row in db.execute("""SELECT e.*,l.status,l.absence_count,l.last_applied_attempt_no,
        s.received_at_utc_us AS last_applied_utc_us FROM calendar_event e
        JOIN event_lifecycle l USING(event_id)
        JOIN sync_observation s ON s.attempt_no=l.last_applied_attempt_no
        ORDER BY e.start_utc_us,e.end_utc_us,e.calendar_uid"""):
        current = {"title": row["source_title"], **{name: row[name] for name in (
            "start_utc_us", "end_utc_us", "start_offset_seconds", "end_offset_seconds",
            "building", "room", "status", "absence_count", "revision")}}
        context = PublicationContext(row["calendar_uid"], json.dumps(current, ensure_ascii=False),
            row["first_attempt_no"], row["first_seen_utc_us"], row["last_applied_attempt_no"],
            row["last_applied_utc_us"], row["last_modified_utc_us"])
        projected = project_calendar_event(context, tuple(history.pop(row["event_id"], ())))
        if projected is not None:
            events.append(projected)
    if history:
        raise CalendarProjectionError("invalid_calendar_history")
    return ICSExportFeed(tuple(events), state["generation"])


def _latest_live_status(db) -> LiveObservationStatus | None:
    row = db.execute("""SELECT attempt_no,status,received_at_utc_us,review_method,error_category,reason_code,
        assessment_reasons,(status='accepted' AND capture_digest IS NOT NULL) AS eligible
        FROM fetch_attempt WHERE origin='live' ORDER BY attempt_no DESC LIMIT 1""").fetchone()
    if row is None:
        return None
    try:
        reasons = json.loads(row["assessment_reasons"]) if row["assessment_reasons"] is not None else []
        if (row["status"] not in SOURCE_STATUSES
                or row["error_category"] is not None and row["error_category"] not in SOURCE_CATEGORIES
                or not isinstance(reasons, list)
                or any(not isinstance(value, str) or value not in ASSESSMENT_REASONS for value in reasons)):
            raise ValueError()
    except (ValueError, TypeError):
        raise StorageError("invalid_source_diagnostics") from None
    reason = row["reason_code"]
    if reason is not None and reason not in FAILURE_REASONS | ASSESSMENT_REASONS:
        reason = "unclassified_observation_failure"
    return LiveObservationStatus(row["attempt_no"], row["status"], row["received_at_utc_us"],
        bool(row["eligible"]), row["review_method"] == "operator", row["error_category"], reason, tuple(reasons))


def read_sync_diagnostics(directory: Path) -> SyncDiagnostics:
    """Counts and fixed codes only, in their own single consistent read snapshot.

    Latest-processed ambiguity is separate from pending eligibility and latest
    live fetch status. Calls to this and read_event_feed may see different commits.
    """
    with _read_snapshot(directory) as db:
        state, pending = _state_and_pending(db)
        cursor = state["last_attempt_no"]
        counts = dict(db.execute("SELECT status,count(*) FROM event_lifecycle GROUP BY status"))
        ambiguous = db.execute("SELECT ambiguous_count FROM sync_observation WHERE attempt_no=?", (cursor,)).fetchone()
        groups = db.execute("""SELECT count(*) FROM (SELECT r.title,r.start_utc_us
            FROM event_observation o JOIN sync_observation s USING(attempt_no)
            JOIN snapshot_event r ON r.content_id=s.content_id AND r.ordinal=o.ordinal
            WHERE o.attempt_no=? AND o.outcome='ambiguous' GROUP BY r.title,r.start_utc_us)""", (cursor,)).fetchone()[0]
        reasons = dict(db.execute("""SELECT reason_code,count(*) FROM event_observation
            WHERE attempt_no=? AND outcome='ambiguous' GROUP BY reason_code""", (cursor,)))
        if reasons.keys() - set(AMBIGUITY_REASONS):
            raise StorageError("invalid_source_diagnostics")
        deferred = db.execute("SELECT count(*) FROM event_lifecycle WHERE last_applied_attempt_no<?", (cursor,)).fetchone()[0]
        with_ambiguity = db.execute("SELECT count(*) FROM sync_observation WHERE ambiguous_count>0").fetchone()[0]
        held = db.execute("SELECT count(*) FROM fetch_attempt WHERE origin='live' AND status='suspicious'").fetchone()[0]
        started = db.execute("SELECT count(*) FROM fetch_attempt WHERE origin='live' AND status='started'").fetchone()[0]
        imports = db.execute("SELECT count(*) FROM fetch_attempt WHERE origin='import' AND status='accepted'").fetchone()[0]
        legacy = db.execute("""SELECT count(*) FROM fetch_attempt WHERE origin='live'
            AND status='accepted' AND capture_digest IS NULL""").fetchone()[0]
        return SyncDiagnostics(state["generation"], cursor, state["last_received_at_utc_us"], pending,
            tuple((key, counts.get(key, 0)) for key in ("present", "cancelled", "completed", "removed")),
            ambiguous[0] if ambiguous is not None else 0, groups, deferred,
            tuple((key, reasons.get(key, 0)) for key in AMBIGUITY_REASONS), with_ambiguity,
            _latest_live_status(db), held, started, imports, legacy)
