"""Deterministic, private-field-allowlisted ICS bytes; no DB, files or CLI.

RFC 5545 nonempty calendars and the explicitly approved zero-event exception
are distinguished by validation. Independent interoperability tests belong to E.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from icalendar import Calendar, Event

from .calendar_projection import MAX_SEQUENCE, CalendarExportEvent
from .event_query import ICSExportFeed

PRODID = "-//OTTER//Timetable Calendar 1//DE"
CALENDAR_PROPERTIES = {"VERSION": "2.0", "PRODID": PRODID, "CALSCALE": "GREGORIAN"}
REQUIRED_EVENT_PROPERTIES = frozenset({"UID", "SUMMARY", "DTSTART", "DTEND", "DTSTAMP",
                                       "LAST-MODIFIED", "SEQUENCE"})
EVENT_PROPERTIES = REQUIRED_EVENT_PROPERTIES | {"LOCATION"}


class CalendarSerializationError(Exception):
    """Fixed reason codes only; never includes source data or parser exceptions."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class CalendarValidation:
    events: tuple[CalendarExportEvent, ...] = field(repr=False)
    profile_version: int = field(default=1, init=False)

    @property
    def empty(self) -> bool:
        return not self.events

    @property
    def strict_rfc5545(self) -> bool:
        # RFC 5545 section 3.6 requires at least one calendar component.
        return not self.empty

    def safe_summary(self) -> dict:
        return {"profile_version": self.profile_version, "event_count": len(self.events),
                "empty": self.empty, "strict_rfc5545": self.strict_rfc5545,
                "warning": "empty_calendar_exception" if self.empty else None}


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CalendarSerializationError("invalid_calendar_text")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if any((ord(char) < 32 and char not in "\t\n") or ord(char) == 127 for char in value):
        raise CalendarSerializationError("invalid_calendar_text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise CalendarSerializationError("invalid_calendar_text") from None
    return value


def _utc(value: datetime) -> datetime:
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() != timedelta(0) or value.microsecond):
        raise CalendarSerializationError("invalid_calendar_time")
    return value.astimezone(timezone.utc)


def _event(value: CalendarExportEvent) -> CalendarExportEvent:
    if not isinstance(value, CalendarExportEvent):
        raise CalendarSerializationError("invalid_calendar_event")
    uid, summary = _text(value.uid), _text(value.summary)
    if any(char in uid for char in "\t\n"):
        raise CalendarSerializationError("invalid_calendar_event")
    start, end = _utc(value.start_utc), _utc(value.end_utc)
    stamp, modified = _utc(value.dtstamp), _utc(value.last_modified)
    if (end <= start or stamp != modified or type(value.sequence) is not int
            or not 0 <= value.sequence <= MAX_SEQUENCE):
        raise CalendarSerializationError("invalid_calendar_event")
    location = None if value.location is None else _text(value.location)
    return CalendarExportEvent(uid, summary, start, end, location, value.sequence, stamp, modified)


def _sort_key(event: CalendarExportEvent) -> tuple:
    return event.start_utc, event.end_utc, event.uid


def _events(values: tuple[CalendarExportEvent, ...]) -> tuple[CalendarExportEvent, ...]:
    if not isinstance(values, tuple):
        raise CalendarSerializationError("invalid_calendar_input")
    result = tuple(_event(value) for value in values)
    if len({event.uid for event in result}) != len(result):
        raise CalendarSerializationError("duplicate_calendar_uid")
    return tuple(sorted(result, key=_sort_key))


def _logical_lines(data: bytes) -> list[str]:
    if (not isinstance(data, bytes) or not data or data.startswith(b"\xef\xbb\xbf")
            or not data.endswith(b"\r\n")):
        raise CalendarSerializationError("invalid_calendar_wire")
    result = []
    for physical in data.split(b"\r\n")[:-1]:
        if (not physical or len(physical) > 75 or b"\r" in physical or b"\n" in physical
                or any((byte < 32 and byte != 9) or byte == 127 for byte in physical)):
            raise CalendarSerializationError("invalid_calendar_wire")
        # Validate each physical line too: folding cannot split a UTF-8 character.
        try:
            line = physical.decode("utf-8")
        except UnicodeError:
            raise CalendarSerializationError("invalid_calendar_wire") from None
        if line.startswith((" ", "\t")):
            if not result or result[-1].startswith(("BEGIN:", "END:")):
                raise CalendarSerializationError("invalid_calendar_wire")
            result[-1] += line[1:]
        else:
            result.append(line)
    return result


def _scan(data: bytes) -> tuple[dict, list[dict]]:
    lines = _logical_lines(data)
    if len(lines) < 2 or lines[0] != "BEGIN:VCALENDAR" or lines[-1] != "END:VCALENDAR":
        raise CalendarSerializationError("invalid_calendar_structure")
    calendar, events = {}, []
    current = None
    saw_event = False
    for line in lines[1:-1]:
        if line == "BEGIN:VEVENT":
            if current is not None:
                raise CalendarSerializationError("invalid_calendar_structure")
            current, saw_event = {}, True
        elif line == "END:VEVENT":
            if current is None:
                raise CalendarSerializationError("invalid_calendar_structure")
            events.append(current)
            current = None
        elif line.startswith(("BEGIN:", "END:")):
            raise CalendarSerializationError("invalid_calendar_structure")
        else:
            name, colon, value = line.partition(":")
            target = calendar if current is None else current
            allowed = CALENDAR_PROPERTIES if current is None else EVENT_PROPERTIES
            if (not colon or name not in allowed or name in target
                    or current is None and saw_event):
                raise CalendarSerializationError("invalid_calendar_properties")
            target[name] = value
    if current is not None or calendar != CALENDAR_PROPERTIES:
        raise CalendarSerializationError("invalid_calendar_structure")
    return calendar, events


def _unescape(value: str) -> str:
    result, index = [], 0
    escapes = {"\\": "\\", ",": ",", ";": ";", "n": "\n", "N": "\n"}
    while index < len(value):
        char = value[index]
        if char == "\\":
            index += 1
            if index == len(value) or value[index] not in escapes:
                raise CalendarSerializationError("invalid_calendar_value")
            result.append(escapes[value[index]])
        elif char in ",;":
            raise CalendarSerializationError("invalid_calendar_value")
        else:
            result.append(char)
        index += 1
    return _text("".join(result))


def _date(value: str) -> datetime:
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", value):
        raise CalendarSerializationError("invalid_calendar_value")
    try:
        return datetime(int(value[:4]), int(value[4:6]), int(value[6:8]),
                        int(value[9:11]), int(value[11:13]), int(value[13:15]), tzinfo=timezone.utc)
    except ValueError:
        raise CalendarSerializationError("invalid_calendar_value") from None


def _wire_event(properties: dict) -> CalendarExportEvent:
    if not REQUIRED_EVENT_PROPERTIES <= properties.keys():
        raise CalendarSerializationError("invalid_calendar_properties")
    if not re.fullmatch(r"0|[1-9][0-9]{0,9}", properties["SEQUENCE"]):
        raise CalendarSerializationError("invalid_calendar_value")
    return _event(CalendarExportEvent(
        _unescape(properties["UID"]), _unescape(properties["SUMMARY"]),
        _date(properties["DTSTART"]), _date(properties["DTEND"]),
        _unescape(properties["LOCATION"]) if "LOCATION" in properties else None,
        int(properties["SEQUENCE"]), _date(properties["DTSTAMP"]), _date(properties["LAST-MODIFIED"])))


def validate_calendar(data: bytes, *, allow_empty: bool = False,
                      expected_events: tuple[CalendarExportEvent, ...] | None = None) -> CalendarValidation:
    """Validate OTTER's restricted profile, not arbitrary third-party calendars.

    Check raw wire rules, parse with icalendar and compare semantic values. Empty
    input requires explicit opt-in and reports a standards exception. No I/O.
    """
    try:
        if type(allow_empty) is not bool:
            raise CalendarSerializationError("invalid_calendar_input")
        _, properties = _scan(data)
        events = tuple(_wire_event(value) for value in properties)
        if events != _events(events):
            raise CalendarSerializationError("invalid_calendar_order")
        if not events and not allow_empty:
            raise CalendarSerializationError("calendar_empty_requires_opt_in")
        parsed = Calendar.from_ical(data)
        if (parsed.name != "VCALENDAR" or parsed.errors
                or set(parsed) != set(CALENDAR_PROPERTIES)
                or any(str(parsed[name]) != value for name, value in CALENDAR_PROPERTIES.items())
                or len(parsed.subcomponents) != len(events)):
            raise CalendarSerializationError("calendar_content_mismatch")
        for component, expected in zip(parsed.subcomponents, events, strict=True):
            if (component.name != "VEVENT" or component.errors or component.subcomponents
                    or set(component) != (EVENT_PROPERTIES if expected.location is not None
                                          else REQUIRED_EVENT_PROPERTIES)
                    or any(getattr(value, "params", None) for value in component.values())):
                raise CalendarSerializationError("calendar_content_mismatch")
            actual = CalendarExportEvent(str(component["UID"]), str(component["SUMMARY"]),
                component["DTSTART"].dt, component["DTEND"].dt,
                str(component["LOCATION"]) if "LOCATION" in component else None,
                int(component["SEQUENCE"]), component["DTSTAMP"].dt, component["LAST-MODIFIED"].dt)
            if actual != expected:
                raise CalendarSerializationError("calendar_content_mismatch")
        if expected_events is not None and events != _events(expected_events):
            raise CalendarSerializationError("calendar_content_mismatch")
        return CalendarValidation(events)
    except CalendarSerializationError:
        raise
    except Exception:
        raise CalendarSerializationError("calendar_parse_failed") from None


def serialize_calendar(feed: ICSExportFeed) -> bytes:
    """Generate and validate complete bytes from an explicitly ready B snapshot.

    No automatic UID/clock metadata, database access, filesystem writes or source
    synchronization. M4 D owns publication and preserving last-good files.
    """
    try:
        if (not isinstance(feed, ICSExportFeed) or type(feed.contract_version) is not int
                or feed.contract_version != 1 or type(feed.projection_version) is not int
                or feed.projection_version != 1 or type(feed.generation) is not int
                or feed.generation < 1):
            raise CalendarSerializationError("unsupported_calendar_contract")
        events = _events(feed.events)
        calendar = Calendar()
        for name, value in CALENDAR_PROPERTIES.items():
            calendar.add(name, value)
        for value in events:
            event = Event()
            for name, content in (("UID", value.uid), ("SUMMARY", value.summary),
                    ("DTSTART", value.start_utc), ("DTEND", value.end_utc),
                    ("DTSTAMP", value.dtstamp), ("LAST-MODIFIED", value.last_modified),
                    ("SEQUENCE", value.sequence)):
                event.add(name, content)
            if value.location is not None:
                event.add("LOCATION", value.location)
            calendar.add_component(event)
        data = calendar.to_ical(sorted=True)
        validate_calendar(data, allow_empty=not events, expected_events=events)
        return data
    except CalendarSerializationError:
        raise
    except Exception:
        raise CalendarSerializationError("calendar_serialization_failed") from None
