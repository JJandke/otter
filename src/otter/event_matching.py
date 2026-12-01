"""Conservative, observation-wide match planning; no I/O or state changes."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from ._store_files import StorageError
from .event_models import canonical_uuid
from .models import NormalizedEvent, SnapshotCandidate
from .normalization import EPOCH, canonical_snapshot_bytes
from .storage import _validate_candidate

Outcome = Literal["new", "matched", "ambiguous"]
MatchRule = Literal["exact", "duration"]
AmbiguityReason = Literal["duplicate_source", "multiple_candidates", "competing_claims", "unresolved_group"]


class MatchingError(Exception):
    """Fixed diagnostic code, never a title, source value or raw exception."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class RetainedOccurrence:
    """One permanent identity, including completed/removed identities.

    Title/start are immutable under M3's matching policy. known_ends holds
    previous signature end instants for that SAME title/start. The current end
    is always included implicitly. Repeated signatures do not multiply identity
    candidates. Location, lifecycle state and ID ordering never break a tie.
    """

    event_id: str
    event: NormalizedEvent = field(repr=False)
    known_ends: tuple[int, ...] = field(default=(), repr=False)
    status: Literal["present", "cancelled", "removed", "completed"] = "present"


@dataclass(frozen=True, slots=True)
class RowMatch:
    ordinal: int
    outcome: Outcome
    event_id: str | None = None
    match_rule: MatchRule | None = None
    reason_code: AmbiguityReason | None = None


@dataclass(frozen=True, slots=True)
class MatchPlan:
    """Immutable decisions with canonical M2 ordinals; not reconciled state.

    Source rows are canonicalized exactly as M2 persists them, so permutation
    cannot change decisions or first-seen row ordinals. Duplicate copies remain
    separate ambiguous rows. Event details stay out of ordinary repr/summary.
    """

    candidate: SnapshotCandidate = field(repr=False)
    rows: tuple[RowMatch, ...]
    absent_event_ids: tuple[str, ...]
    deferred_event_ids: tuple[str, ...]
    policy_version: int = field(default=1, init=False)

    def safe_summary(self) -> dict:
        outcomes = Counter(row.outcome for row in self.rows)
        reasons = Counter(row.reason_code for row in self.rows if row.reason_code is not None)
        return {"matching_policy_version": self.policy_version,
                "source_row_count": len(self.rows), "new_count": outcomes["new"],
                "matched_count": outcomes["matched"], "ambiguous_count": outcomes["ambiguous"],
                "absent_count": len(self.absent_event_ids),
                "deferred_count": len(self.deferred_event_ids),
                "ambiguity_reasons": dict(sorted(reasons.items()))}


def _validated_rows(candidate: SnapshotCandidate) -> tuple[NormalizedEvent, ...]:
    try:
        _validate_candidate(candidate)  # Reuse M2's pure normalized-field validation.
        rows = json.loads(canonical_snapshot_bytes(candidate))["events"]
        return tuple(NormalizedEvent(*row) for row in rows)
    except (StorageError, TypeError, ValueError, OverflowError):
        raise MatchingError("invalid_matching_candidate") from None


def _validate_targets(retained: tuple[RetainedOccurrence, ...]) -> None:
    if not isinstance(retained, tuple):
        raise MatchingError("invalid_matching_catalogue")
    seen = set()
    for target in retained:
        try:
            if not isinstance(target, RetainedOccurrence):
                raise ValueError()
            canonical_uuid(target.event_id)
            if target.event_id in seen or target.status not in {"present", "cancelled", "removed", "completed"}:
                raise ValueError()
            seen.add(target.event_id)
            _validate_candidate(SnapshotCandidate(events=(target.event,)))
            if not isinstance(target.known_ends, tuple):
                raise ValueError()
            for end in target.known_ends:
                if type(end) is not int or end <= target.event.start_utc_us:
                    raise ValueError()
                EPOCH + timedelta(microseconds=end)  # Reject unrepresentable signature instants.
        except (StorageError, TypeError, ValueError, OverflowError):
            raise MatchingError("invalid_matching_catalogue") from None


def plan_event_matches(candidate: SnapshotCandidate,
                       retained: tuple[RetainedOccurrence, ...]) -> MatchPlan:
    """Plan exact matches, globally unique duration changes, and ambiguities.

    Callers supply verified normalized data and ALL retained identities and
    signatures. This function grants no observation eligibility, allocates no
    identities, mutates no events, and makes no cancellation decision.
    """
    source = _validated_rows(candidate)
    _validate_targets(retained)
    source_groups = defaultdict(list)
    target_groups = defaultdict(list)
    for ordinal, event in enumerate(source):
        source_groups[(event.title, event.start_utc_us)].append((ordinal, event))
    for target in retained:
        target_groups[(target.event.title, target.event.start_utc_us)].append(target)

    decisions = []
    absent, deferred = set(), set()
    for key in sorted(source_groups.keys() | target_groups.keys()):
        observations, targets = source_groups[key], target_groups[key]
        if not observations:
            absent.update(target.event_id for target in targets)
            continue
        if len(observations) == 1 and not targets:
            decisions.append(RowMatch(observations[0][0], "new"))
            continue

        # Build all claims before deciding anything; never greedily remove a target.
        candidates_by_end = defaultdict(set)
        for target in targets:
            for end in {target.event.end_utc_us, *target.known_ends}:
                candidates_by_end[end].add(target.event_id)
        claims = [(ordinal, candidates_by_end[event.end_utc_us]) for ordinal, event in observations]
        claim_counts = Counter(event_id for _, ids in claims for event_id in ids)
        reason = None
        if any(count > 1 for count in Counter(event.end_utc_us for _, event in observations).values()):
            # Same title/start/end is ambiguous even when locations/offsets differ.
            reason = "duplicate_source"
        elif any(len(ids) > 1 for _, ids in claims):
            reason = "multiple_candidates"
        elif any(count > 1 for count in claim_counts.values()):
            reason = "competing_claims"
        elif all(len(ids) == 1 for _, ids in claims):
            for ordinal, ids in claims:
                # Each set has exactly ONE member, never an ordering-based tie break.
                decisions.append(RowMatch(ordinal, "matched", next(iter(ids)), "exact"))
            absent.update(target.event_id for target in targets if target.event_id not in claim_counts)
            continue
        elif len(observations) == 1 and len(targets) == 1:
            decisions.append(RowMatch(observations[0][0], "matched", targets[0].event_id, "duration"))
            continue
        else:
            reason = "multiple_candidates" if len(observations) == 1 and len(targets) > 1 else "unresolved_group"

        # Any conflict freezes the ENTIRE title/start group, including tentative
        # exact matches. Unrelated groups may still produce safe decisions.
        decisions.extend(RowMatch(ordinal, "ambiguous", reason_code=reason) for ordinal, _ in observations)
        deferred.update(target.event_id for target in targets)

    return MatchPlan(SnapshotCandidate(events=source), tuple(sorted(decisions, key=lambda row: row.ordinal)),
                     tuple(sorted(absent)), tuple(sorted(deferred)))
