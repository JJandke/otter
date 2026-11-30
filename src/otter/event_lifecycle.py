"""Pure lifecycle planning from eligible receipts; SQL reconciliation belongs to E."""

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Literal

from ._store_files import StorageError
from .event_modifications import (
    EventSourceState, EventSourceUpdate, ModificationError, ModificationPlan,
    event_history_json, plan_event_modifications, revise_publication,
)
from .event_models import EligibleObservation, canonical_uuid
from .models import SnapshotCandidate
from .normalization import EPOCH


class LifecycleError(Exception):
    """Fixed codes only; no source values, payloads or provider exceptions."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class ObservationRef:
    attempt_no: int
    observation_uuid: str
    received_at_utc_us: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class LifecycleState:
    """Source/publication state plus receipt references matching schema 4.

    E resolves referenced attempt numbers through the existing receipt ledger.
    A deferred group keeps this WHOLE value, including last_applied, unchanged.
    """

    source: EventSourceState = field(repr=False)
    last_seen: ObservationRef = field(repr=False)
    last_applied: ObservationRef = field(repr=False)
    first_cancel: ObservationRef | None = field(default=None, repr=False)
    last_absence: ObservationRef | None = field(default=None, repr=False)
    completed_missing: ObservationRef | None = field(default=None, repr=False)

    @property
    def event_id(self) -> str:
        return self.source.occurrence.event_id

    @property
    def calendar_uid(self) -> str:
        return self.source.calendar_uid

    @property
    def status(self) -> str:
        return self.source.occurrence.status

    @property
    def absence_count(self) -> int:
        return self.source.absence_count

    @property
    def effective_title(self) -> str:
        original = self.source.occurrence.event.title
        return f"Abgesagt: {original}" if self.status == "cancelled" else original

    @property
    def publishable(self) -> bool:
        return self.status != "removed"


@dataclass(frozen=True, slots=True)
class LifecycleHistoryChange:
    kind: Literal["modified", "cancelled", "absence", "removed", "completed", "restored"]
    before_json: str = field(repr=False)
    after_json: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class LifecycleUpdate:
    event_id: str
    outcome: Literal["matched", "absent", "deferred", "replayed"]
    before: LifecycleState = field(repr=False)
    after: LifecycleState = field(repr=False)
    source_update: EventSourceUpdate | None = field(default=None, repr=False)
    history_changes: tuple[LifecycleHistoryChange, ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class LifecyclePlan:
    observation: ObservationRef = field(repr=False)
    modifications: ModificationPlan = field(repr=False)
    updates: tuple[LifecycleUpdate, ...]
    policy_version: int = field(default=1, init=False)

    def safe_summary(self) -> dict:
        outcomes = Counter(update.outcome for update in self.updates)
        changes = Counter(change.kind for update in self.updates for change in update.history_changes)
        return {**self.modifications.safe_summary(), "lifecycle_policy_version": self.policy_version,
                "replayed_count": outcomes["replayed"], "lifecycle_changes": dict(sorted(changes.items())),
                "retained_publishable_count": sum(u.after.publishable for u in self.updates)}


def _validate_ref(reference: ObservationRef) -> None:
    try:
        if (not isinstance(reference, ObservationRef) or type(reference.attempt_no) is not int
                or reference.attempt_no < 1 or type(reference.received_at_utc_us) is not int):
            raise ValueError()
        canonical_uuid(reference.observation_uuid)
        EPOCH + timedelta(microseconds=reference.received_at_utc_us)
    except (StorageError, ValueError, TypeError, OverflowError):
        raise LifecycleError("invalid_lifecycle_observation") from None


def observation_ref(observation: EligibleObservation) -> ObservationRef:
    """Only the verified accepted-live projection is a supported input type.

    This trusted local type is not cryptographic proof of a fetch. E must obtain
    it from Store.eligible_observations under its transaction, not relabel input.
    """
    if (not isinstance(observation, EligibleObservation) or type(observation.content_id) is not int
            or observation.content_id < 1 or type(observation.reviewed) is not bool
            or not isinstance(observation.candidate, SnapshotCandidate)):
        raise LifecycleError("invalid_lifecycle_observation")
    reference = ObservationRef(observation.attempt_no, observation.observation_uuid,
                               observation.received_at_utc_us)
    _validate_ref(reference)
    return reference


def validate_lifecycle_state(state: LifecycleState) -> None:
    """Validate source/state/receipt invariants without a clock or database."""
    try:
        if not isinstance(state, LifecycleState):
            raise ValueError()
        event_history_json(state.source)
        references = (state.last_seen, state.last_applied, state.first_cancel,
                      state.last_absence, state.completed_missing)
        attempts, uuids = {}, {}
        for reference in references:
            if reference is None:
                continue
            _validate_ref(reference)
            if (reference.attempt_no in attempts and attempts[reference.attempt_no] != reference
                    or reference.observation_uuid in uuids and uuids[reference.observation_uuid] != reference):
                raise ValueError()
            attempts[reference.attempt_no] = reference
            uuids[reference.observation_uuid] = reference
        if not isinstance(state.last_seen, ObservationRef) or not isinstance(state.last_applied, ObservationRef):
            raise ValueError()
        times = [attempts[number].received_at_utc_us for number in sorted(attempts)]
        if times != sorted(times):
            raise ValueError()
        if (state.source.last_seen_utc_us != state.last_seen.received_at_utc_us
                or state.last_seen.attempt_no > state.last_applied.attempt_no
                or max(attempts) != state.last_applied.attempt_no
                or state.source.publication.last_modified_utc_us > state.last_applied.received_at_utc_us):
            raise ValueError()
        end = state.source.occurrence.event.end_utc_us
        if state.status in {"cancelled", "removed"}:
            if (state.first_cancel is None or state.last_absence is None or state.completed_missing is not None
                    or state.first_cancel.received_at_utc_us >= end
                    or not state.last_seen.attempt_no < state.first_cancel.attempt_no
                    <= state.last_absence.attempt_no <= state.last_applied.attempt_no
                    or (state.absence_count == 1 and state.first_cancel != state.last_absence)
                    or (state.absence_count > 1 and state.first_cancel.attempt_no == state.last_absence.attempt_no)
                    or (state.status == "cancelled" and state.last_absence != state.last_applied)):
                raise ValueError()
        elif state.first_cancel is not None or state.last_absence is not None:
            raise ValueError()
        if state.status == "present" and end <= state.last_applied.received_at_utc_us:
            raise ValueError()
        if state.status == "completed" and end > state.last_applied.received_at_utc_us:
            raise ValueError()
        if state.completed_missing is not None and (state.status != "completed"
                or state.completed_missing.received_at_utc_us < end
                or not state.last_seen.attempt_no < state.completed_missing.attempt_no <= state.last_applied.attempt_no):
            raise ValueError()
    except (LifecycleError, ModificationError, ValueError, TypeError):
        raise LifecycleError("invalid_lifecycle_state") from None


def initial_lifecycle(source: EventSourceState, reference: ObservationRef) -> LifecycleState:
    """Classify an already allocated NEW identity; never allocate/reset a UID."""
    _validate_ref(reference)
    try:
        event_history_json(source)
        if (source.absence_count != 0 or source.occurrence.status not in {"present", "completed"}
                or source.publication.revision != 1 or source.publication.last_modified_utc_us != reference.received_at_utc_us
                or source.last_seen_utc_us != reference.received_at_utc_us or source.occurrence.known_ends != ()):
            raise ValueError()
        status = "completed" if source.occurrence.event.end_utc_us <= reference.received_at_utc_us else "present"
        state = LifecycleState(replace(source, occurrence=replace(source.occurrence, status=status)), reference, reference)
        validate_lifecycle_state(state)
        return state
    except (ModificationError, ValueError, TypeError):
        raise LifecycleError("invalid_initial_lifecycle") from None


def _final_source(before: EventSourceState, proposed: EventSourceState, *, reference: ObservationRef,
                  status: str, count: int, source_changed: bool = False) -> EventSourceState:
    # Compute from BEFORE, not C's provisional revision: source+status increments once.
    publication = revise_publication(before.publication, received_at_utc_us=reference.received_at_utc_us,
                                      changed=source_changed or before.occurrence.status != status)
    return replace(proposed, occurrence=replace(proposed.occurrence, status=status),
                   absence_count=count, publication=publication)


def plan_event_lifecycle(observation: EligibleObservation,
                         current: tuple[LifecycleState, ...]) -> LifecyclePlan:
    """Plan one eligible observation, protecting latest-receipt replay.

    Older applied observations fail closed; E's durable ledger will skip them
    before invoking D. Deferred groups are unchanged, including last_applied.
    No database, observation creation, identity allocation or fetching occurs.
    """
    reference = observation_ref(observation)
    if not isinstance(current, tuple):
        raise LifecycleError("invalid_lifecycle_catalogue")
    known_attempts, known_uuids = {}, {}
    for state in current:
        validate_lifecycle_state(state)
        for known in (state.last_seen, state.last_applied, state.first_cancel, state.last_absence, state.completed_missing):
            if known is None:
                continue
            if (known.attempt_no in known_attempts and known_attempts[known.attempt_no] != known
                    or known.observation_uuid in known_uuids and known_uuids[known.observation_uuid] != known):
                raise LifecycleError("invalid_lifecycle_catalogue")
            known_attempts[known.attempt_no] = known
            known_uuids[known.observation_uuid] = known
        for known in (state.last_seen, state.last_applied, state.first_cancel, state.last_absence, state.completed_missing):
            if known is not None and (known.attempt_no == reference.attempt_no
                    or known.observation_uuid == reference.observation_uuid) and known != reference:
                raise LifecycleError("lifecycle_observation_conflict")
        if reference.attempt_no < state.last_applied.attempt_no:
            raise LifecycleError("stale_lifecycle_observation")
        if reference.received_at_utc_us < state.last_applied.received_at_utc_us:
            raise LifecycleError("lifecycle_time_regressed")
    try:
        modifications = plan_event_modifications(observation.candidate, tuple(s.source for s in current),
                                                 received_at_utc_us=reference.received_at_utc_us)
    except ModificationError:
        raise LifecycleError("invalid_lifecycle_input") from None
    matched = {update.event_id: update for update in modifications.updates}
    deferred = set(modifications.matches.deferred_event_ids)
    updates = []
    for before in sorted(current, key=lambda state: state.event_id):
        source_update = matched.get(before.event_id)
        kinds = []
        if before.last_applied == reference:
            if (before.event_id in deferred or (before.last_seen == reference) != (source_update is not None)
                    or source_update is not None and source_update.changed):
                raise LifecycleError("lifecycle_observation_conflict")
            updates.append(LifecycleUpdate(before.event_id, "replayed", before, before))
            continue
        if before.event_id in deferred:
            updates.append(LifecycleUpdate(before.event_id, "deferred", before, before))
            continue
        if source_update is not None:
            status = ("completed" if source_update.after.occurrence.event.end_utc_us <= reference.received_at_utc_us
                      else "present")
            source = _final_source(before.source, source_update.after, reference=reference, status=status,
                                   count=0, source_changed=source_update.changed)
            after = LifecycleState(source, reference, reference)
            if source_update.changed:
                kinds.append("modified")
            if (before.status in {"cancelled", "removed"} or before.completed_missing is not None
                    or before.status == "completed" and status == "present"):
                kinds.append("restored")
            elif before.status != "completed" and status == "completed":
                kinds.append("completed")
            outcome = "matched"
        else:
            outcome = "absent"
            first, last, missing = before.first_cancel, before.last_absence, before.completed_missing
            status, count = before.status, before.absence_count
            if status == "cancelled":
                count += 1
                status = "removed" if count == 3 else "cancelled"
                last = reference
                kinds.append("removed" if count == 3 else "absence")
            elif status == "present":
                if reference.received_at_utc_us >= before.source.occurrence.event.end_utc_us:
                    status, missing = "completed", reference
                    kinds.append("completed")
                else:
                    status, count, first, last = "cancelled", 1, reference, reference
                    kinds.append("cancelled")
            elif status == "completed" and missing is None:
                missing = reference
                kinds.append("completed")
            source = _final_source(before.source, before.source, reference=reference, status=status, count=count)
            after = LifecycleState(source, before.last_seen, reference, first, last, missing)
        validate_lifecycle_state(after)
        changes = (tuple(LifecycleHistoryChange(kind, event_history_json(before.source), event_history_json(after.source))
                         for kind in kinds) if kinds else ())
        updates.append(LifecycleUpdate(before.event_id, outcome, before, after, source_update, changes))
    return LifecyclePlan(reference, modifications, tuple(updates))
