"""M3 storage contracts, not matching decisions or publishable calendar views."""

from dataclasses import dataclass, field
from uuid import UUID, uuid5

from ._store_files import StorageError
from .models import SnapshotCandidate


def canonical_uuid(value: str) -> UUID:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError()
        return UUID(value)
    except (ValueError, TypeError, AttributeError):
        raise StorageError("invalid_event_identity_context") from None


@dataclass(frozen=True, slots=True)
class EventIdentity:
    event_id: str
    calendar_uid: str


def allocate_event_identity(stream_uuid: str, observation_uuid: str, ordinal: int) -> EventIdentity:
    """Allocate only for a confirmed NEW row; persist the result once.

    The canonical M2 ordinal selects the first-seen row. It is never a matching
    key. Version this name format rather than silently changing existing UIDs.
    """
    namespace = canonical_uuid(stream_uuid)
    canonical_uuid(observation_uuid)
    if type(ordinal) is not int or ordinal < 0:
        raise StorageError("invalid_event_identity_context")
    event_id = str(uuid5(namespace, f"otter-event-v1:{observation_uuid}:{ordinal}"))
    return EventIdentity(event_id, f"{event_id}@otter.invalid")


@dataclass(frozen=True, slots=True)
class EligibleObservation:
    """One accepted live receipt plus verified content, in canonical row order.

    Multiple instances can share content_id while retaining distinct UUIDs and
    attempt numbers. No capture digest or personal API metadata is exposed.
    Reading this object neither processes the observation nor advances a cursor.
    """

    attempt_no: int
    observation_uuid: str
    received_at_utc_us: int
    content_id: int
    reviewed: bool
    candidate: SnapshotCandidate = field(repr=False)
