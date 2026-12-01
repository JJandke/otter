"""Pure source updates after conservative matching; persistence belongs to Issue E."""

import json
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import timedelta

from ._store_files import StorageError
from .event_integrity import check_projection
from .event_matching import MatchingError, MatchPlan, RetainedOccurrence, plan_event_matches
from .event_models import canonical_uuid
from .models import NormalizedEvent, SnapshotCandidate
from .normalization import EPOCH

# Title/start are identity keys, never source updates under matching policy 1.
SOURCE_UPDATE_FIELDS = ("end_utc_us", "start_offset_seconds", "end_offset_seconds", "building", "room")


class ModificationError(Exception):
    """Only a fixed diagnostic code leaves the planner."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class PublicationRevision:
    revision: int
    last_modified_utc_us: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class EventSourceState:
    """Current retained source plus its existing publication projection.

    Status/count are carried unchanged here. D will decide restoration and
    cancellation, and E will combine source/lifecycle changes before committing.
    """

    occurrence: RetainedOccurrence = field(repr=False)
    calendar_uid: str
    publication: PublicationRevision
    last_seen_utc_us: int = field(repr=False)
    absence_count: int = 0


@dataclass(frozen=True, slots=True)
class SourceHistoryChange:
    before_json: str = field(repr=False)
    after_json: str = field(repr=False)
    kind: str = field(default="modified", init=False)


@dataclass(frozen=True, slots=True)
class EventSourceUpdate:
    ordinal: int
    before: EventSourceState = field(repr=False)
    after: EventSourceState = field(repr=False)
    changed_fields: tuple[str, ...]
    signature_end_to_add: int | None = field(repr=False)

    @property
    def event_id(self) -> str:
        return self.before.occurrence.event_id

    @property
    def calendar_uid(self) -> str:
        return self.before.calendar_uid

    @property
    def changed(self) -> bool:
        return bool(self.changed_fields)

    @property
    def history_change(self) -> SourceHistoryChange | None:
        if not self.changed:
            return None
        return SourceHistoryChange(event_history_json(self.before), event_history_json(self.after))


@dataclass(frozen=True, slots=True)
class ModificationPlan:
    matches: MatchPlan = field(repr=False)
    updates: tuple[EventSourceUpdate, ...]
    received_at_utc_us: int = field(repr=False)

    def safe_summary(self) -> dict:
        changed = [update for update in self.updates if update.changed]
        fields = Counter(name for update in changed for name in update.changed_fields)
        return {**self.matches.safe_summary(), "modified_count": len(changed),
                "unchanged_count": len(self.updates) - len(changed),
                "signature_addition_count": sum(u.signature_end_to_add is not None for u in self.updates),
                "changed_fields": dict(sorted(fields.items()))}


def _instant(value: int, reason: str) -> None:
    try:
        if type(value) is not int:
            raise ValueError()
        EPOCH + timedelta(microseconds=value)
    except (TypeError, ValueError, OverflowError):
        raise ModificationError(reason) from None


def _validate_publication(current: PublicationRevision) -> None:
    if (not isinstance(current, PublicationRevision) or type(current.revision) is not int
            or current.revision < 1):
        raise ModificationError("invalid_publication_revision")
    _instant(current.last_modified_utc_us, "invalid_publication_revision")


def revise_publication(current: PublicationRevision, *, received_at_utc_us: int,
                       changed: bool) -> PublicationRevision:
    """Advance once per effective projection change using the ORIGINAL receipt.

    E must pass the combined source-or-lifecycle change flag against the original
    publication revision. Do not chain source and lifecycle increments for the
    same observation. Counter-only changes with identical projection pass False.
    """
    _validate_publication(current)
    _instant(received_at_utc_us, "invalid_modification_time")
    if type(changed) is not bool:
        raise ModificationError("invalid_publication_change")
    if received_at_utc_us < current.last_modified_utc_us:
        raise ModificationError("modification_time_regressed")
    if not changed:
        return current
    return PublicationRevision(current.revision + 1, received_at_utc_us)


def event_history_json(state: EventSourceState) -> str:
    """Allowlisted schema-4 projection, never raw API metadata or display titles."""
    try:
        if (not isinstance(state, EventSourceState) or not isinstance(state.occurrence, RetainedOccurrence)
                or not isinstance(state.occurrence.event, NormalizedEvent)):
            raise ValueError()
        canonical_uuid(state.occurrence.event_id)
        if state.calendar_uid != f"{state.occurrence.event_id}@otter.invalid":
            raise ValueError()
        _validate_publication(state.publication)
        _instant(state.last_seen_utc_us, "invalid_event_source_state")
        event = state.occurrence.event
        projection = {"title": event.title, "start_utc_us": event.start_utc_us, "end_utc_us": event.end_utc_us,
                      "start_offset_seconds": event.start_offset_seconds, "end_offset_seconds": event.end_offset_seconds,
                      "building": event.building, "room": event.room, "status": state.occurrence.status,
                      "absence_count": state.absence_count, "revision": state.publication.revision}
        encoded = json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        check_projection(encoded)
        return encoded
    except (StorageError, ModificationError, TypeError, ValueError):
        raise ModificationError("invalid_event_source_state") from None


def plan_event_modifications(candidate: SnapshotCandidate, current: tuple[EventSourceState, ...],
                             *, received_at_utc_us: int) -> ModificationPlan:
    """Calculate safe source replacements/history without writing any state.

    Unchanged appearances update last-seen in the proposed state only; they do
    not create modification history or publication revisions. New/ambiguous/
    absent events have no source update. This function does not grant eligibility.
    """
    _instant(received_at_utc_us, "invalid_modification_time")
    if not isinstance(current, tuple):
        raise ModificationError("invalid_modification_catalogue")
    for state in current:
        event_history_json(state)  # Validate every existing UID/projection, even if unmatched.
        if received_at_utc_us < max(state.last_seen_utc_us, state.publication.last_modified_utc_us):
            raise ModificationError("modification_time_regressed")
    try:
        matches = plan_event_matches(candidate, tuple(state.occurrence for state in current))
    except MatchingError as error:
        reason = ("invalid_modification_candidate" if error.reason == "invalid_matching_candidate"
                  else "invalid_modification_catalogue")
        raise ModificationError(reason) from None
    indexed = {state.occurrence.event_id: state for state in current}
    updates = []
    for match in matches.rows:
        if match.outcome != "matched":
            continue
        before = indexed[match.event_id]
        old, new = before.occurrence.event, matches.candidate.events[match.ordinal]
        if (old.title, old.start_utc_us) != (new.title, new.start_utc_us):
            raise ModificationError("matching_identity_conflict")
        changed_fields = tuple(name for name in SOURCE_UPDATE_FIELDS if getattr(old, name) != getattr(new, name))
        known_ends = {old.end_utc_us, *before.occurrence.known_ends}
        signature_end = new.end_utc_us if new.end_utc_us not in known_ends else None
        retained_ends = (tuple(sorted(known_ends)) if old.end_utc_us != new.end_utc_us
                         else before.occurrence.known_ends)
        after = replace(before,
            occurrence=replace(before.occurrence, event=new, known_ends=retained_ends),
            publication=revise_publication(before.publication, received_at_utc_us=received_at_utc_us,
                                           changed=bool(changed_fields)),
            last_seen_utc_us=received_at_utc_us)
        updates.append(EventSourceUpdate(match.ordinal, before, after, changed_fields, signature_end))
    return ModificationPlan(matches, tuple(updates), received_at_utc_us)
