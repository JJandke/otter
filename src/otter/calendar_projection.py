"""Pure schema-4 history projection for M4; no ICS serialization or publication.

Select existing M3 revisions rather than maintaining an export revision counter.
Inputs are detached private values supplied by the read-only export query.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import groupby

from ._store_files import StorageError
from .event_integrity import check_projection
from .event_models import canonical_uuid
from .normalization import EPOCH

MAX_SEQUENCE = 2**31 - 1
SOURCE_FIELDS = ("end_utc_us", "start_offset_seconds", "end_offset_seconds", "building", "room")
HISTORY_KINDS = frozenset({"created", "modified", "cancelled", "absence", "removed", "completed", "restored"})


class CalendarProjectionError(Exception):
    """Fixed reason only; never includes source text, SQL or a caller path."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True, repr=False)
class EventChange:
    attempt_no: int
    received_at_utc_us: int
    kind: str
    before_json: str | None
    after_json: str


@dataclass(frozen=True, slots=True, repr=False)
class PublicationContext:
    uid: str
    current_json: str
    first_attempt_no: int
    first_seen_utc_us: int
    last_applied_attempt_no: int
    last_applied_utc_us: int
    last_modified_utc_us: int


@dataclass(frozen=True, slots=True, repr=False)
class CalendarExportEvent:
    """Only approved event content and deterministic ICS technical properties."""

    uid: str
    summary: str
    start_utc: datetime
    end_utc: datetime
    location: str | None
    sequence: int
    dtstamp: datetime
    last_modified: datetime


def utc_datetime(value: int, *, whole_seconds: bool = True) -> datetime:
    """Exact UTC integer arithmetic; reject, never round, lecture instants.

    With whole_seconds=False this preserves microseconds, for receipt validation.
    The caller explicitly floors receipt metadata using replace(microsecond=0).
    """
    if type(value) is not int:
        raise CalendarProjectionError("invalid_calendar_time")
    if whole_seconds and value % 1_000_000:
        raise CalendarProjectionError("fractional_calendar_time")
    try:
        return EPOCH + timedelta(microseconds=value)
    except (ValueError, OverflowError):
        raise CalendarProjectionError("invalid_calendar_time") from None


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CalendarProjectionError("invalid_calendar_text")
    result = value.replace("\r\n", "\n").replace("\r", "\n")
    if any((ord(char) < 32 and char not in "\t\n") or ord(char) == 127 for char in result):
        raise CalendarProjectionError("invalid_calendar_text")
    try:
        result.encode("utf-8")
    except UnicodeError:
        raise CalendarProjectionError("invalid_calendar_text") from None
    return result


def format_location(building: str | None, room: str | None) -> str | None:
    """Join known normalized fields literally; add no 'Raum' or other labels."""
    values = tuple(_text(value) for value in (building, room) if value is not None)
    return ", ".join(values) if values else None


def _decode(value: str) -> dict:
    try:
        check_projection(value)  # Exact allowlist, duplicate keys and normalized M2 types.
        return json.loads(value)
    except (StorageError, ValueError, TypeError, RecursionError):
        raise CalendarProjectionError("invalid_calendar_history") from None


def _publication_key(state: dict) -> tuple:
    if state["status"] == "removed":
        return (False,)
    title = state["title"]
    if state["status"] == "cancelled":
        title = f"Abgesagt: {title}"
    return (True, _text(title), state["start_utc_us"], state["end_utc_us"],
            format_location(state["building"], state["room"]))


def _check_kinds(before: dict, after: dict, kinds: set[str], source_changed: bool) -> None:
    """Validate recorded change labels, without deriving lifecycle from evidence."""
    if ("modified" in kinds) != source_changed:
        raise CalendarProjectionError("invalid_calendar_history")
    lifecycle = kinds - {"modified"}
    if len(lifecycle) > 1:
        raise CalendarProjectionError("invalid_calendar_history")
    old, new = before["status"], after["status"]
    counts = before["absence_count"], after["absence_count"]
    valid = {
        "cancelled": old == "present" and new == "cancelled" and counts == (0, 1),
        "absence": old == new == "cancelled" and counts == (1, 2),
        "removed": old == "cancelled" and new == "removed" and counts == (2, 3),
        "completed": old in {"present", "completed"} and new == "completed" and counts == (0, 0),
        "restored": new in {"present", "completed"} and (
            old in {"cancelled", "removed"} or old == "completed"),
    }
    if lifecycle:
        if not valid.get(next(iter(lifecycle)), False):
            raise CalendarProjectionError("invalid_calendar_history")
    elif old != new or counts[0] != counts[1]:
        raise CalendarProjectionError("invalid_calendar_history")


def project_calendar_event(context: PublicationContext,
                           changes: tuple[EventChange, ...]) -> CalendarExportEvent | None:
    """Validate a complete recorded chain and select its last relevant M3 revision.

    History must be in attempt order. Repeated kinds in a single observation are
    grouped and must describe the same transition. Removed events are validated
    but return None. No input is changed; no database, clock or allocator is used.
    """
    if not isinstance(context, PublicationContext) or not isinstance(changes, tuple) or not changes:
        raise CalendarProjectionError("invalid_calendar_history")
    try:
        if not isinstance(context.uid, str) or not context.uid.endswith("@otter.invalid"):
            raise ValueError()
        canonical_uuid(context.uid.removesuffix("@otter.invalid"))
        if (type(context.first_attempt_no) is not int or context.first_attempt_no < 1
                or type(context.last_applied_attempt_no) is not int
                or context.last_applied_attempt_no < context.first_attempt_no):
            raise ValueError()
        first_time = utc_datetime(context.first_seen_utc_us, whole_seconds=False)
        applied_time = utc_datetime(context.last_applied_utc_us, whole_seconds=False)
        modified_time = utc_datetime(context.last_modified_utc_us, whole_seconds=False)
        if not first_time <= modified_time <= applied_time:
            raise ValueError()
    except (StorageError, CalendarProjectionError, ValueError, TypeError):
        raise CalendarProjectionError("invalid_calendar_history") from None
    current = _decode(context.current_json)
    for change in changes:
        if (not isinstance(change, EventChange) or type(change.attempt_no) is not int
                or change.attempt_no < context.first_attempt_no
                or change.attempt_no > context.last_applied_attempt_no
                or not isinstance(change.kind, str) or change.kind not in HISTORY_KINDS):
            raise CalendarProjectionError("invalid_calendar_history")

    previous = None
    previous_attempt = 0
    previous_receipt = context.first_seen_utc_us
    m3_modified = context.first_seen_utc_us
    selected_revision, selected_receipt = 1, context.first_seen_utc_us
    for attempt, records in groupby(changes, key=lambda change: change.attempt_no):
        records = tuple(records)
        receipt = records[0].received_at_utc_us
        try:
            utc_datetime(receipt, whole_seconds=False)
        except CalendarProjectionError:
            raise CalendarProjectionError("invalid_calendar_history") from None
        if (attempt <= previous_attempt or receipt < previous_receipt
                or receipt > context.last_applied_utc_us
                or any(record.received_at_utc_us != receipt for record in records)):
            raise CalendarProjectionError("invalid_calendar_history")
        kinds = {record.kind for record in records}
        if len(kinds) != len(records):
            raise CalendarProjectionError("invalid_calendar_history")
        after = _decode(records[0].after_json)
        before = None if records[0].before_json is None else _decode(records[0].before_json)
        if any(_decode(record.after_json) != after or (
                None if record.before_json is None else _decode(record.before_json)) != before
               for record in records[1:]):
            raise CalendarProjectionError("invalid_calendar_history")
        if previous is None:
            if (kinds != {"created"} or before is not None
                    or attempt != context.first_attempt_no or receipt != context.first_seen_utc_us
                    or after["revision"] != 1 or after["status"] not in {"present", "completed"}):
                raise CalendarProjectionError("invalid_calendar_history")
        else:
            if ("created" in kinds or before != previous
                    or any(before[name] != after[name] for name in ("title", "start_utc_us"))):
                raise CalendarProjectionError("invalid_calendar_history")
            source_changed = any(before[name] != after[name] for name in SOURCE_FIELDS)
            revision_changed = source_changed or before["status"] != after["status"]
            if after["revision"] != before["revision"] + int(revision_changed):
                raise CalendarProjectionError("invalid_calendar_history")
            _check_kinds(before, after, kinds, source_changed)
            if revision_changed:
                m3_modified = receipt
            if _publication_key(before) != _publication_key(after):
                selected_revision, selected_receipt = after["revision"], receipt
        previous, previous_attempt, previous_receipt = after, attempt, receipt
    if previous != current or m3_modified != context.last_modified_utc_us:
        raise CalendarProjectionError("invalid_calendar_history")
    key = _publication_key(current)
    if not key[0]:
        return None
    sequence = selected_revision - 1
    if not 0 <= sequence <= MAX_SEQUENCE:
        raise CalendarProjectionError("calendar_sequence_overflow")
    stamp = utc_datetime(selected_receipt, whole_seconds=False).replace(microsecond=0)
    return CalendarExportEvent(context.uid, key[1], utc_datetime(key[2]), utc_datetime(key[3]),
                               key[4], sequence, stamp, stamp)
