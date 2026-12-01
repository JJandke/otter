"""Trusted schema-4 reads/writes inside the caller's Store transaction; not M4."""

from collections import defaultdict

from ._store_files import StorageError
from .event_lifecycle import (
    LifecycleError, LifecyclePlan, LifecycleState, ObservationRef, initial_lifecycle,
    observation_ref, validate_lifecycle_state,
)
from .event_matching import RetainedOccurrence
from .event_models import EligibleObservation, allocate_event_identity, canonical_uuid
from .event_modifications import EventSourceState, PublicationRevision, event_history_json
from .models import NormalizedEvent
from .storage import _load_content


def _require_transaction(db) -> None:
    if not db.in_transaction:
        raise StorageError("sync_transaction_required")


def load_lifecycle_states(db, *, verified_content_ids: set[int] | None = None) -> tuple[LifecycleState, ...]:
    """Load every identity/tombstone and signature from one consistent snapshot.

    The hash-verification cache is scoped to one locked synchronization command:
    accepted payloads are immutable. Never reuse it across stores or commands.
    """
    _require_transaction(db)
    try:
        canonical_uuid(db.execute("SELECT stream_uuid FROM store_state WHERE singleton=1").fetchone()[0])
    except StorageError:
        raise StorageError("invalid_store_state") from None
    verified = set() if verified_content_ids is None else verified_content_ids
    receipts = {row["attempt_no"]: row for row in db.execute(
        "SELECT attempt_no,observation_uuid,received_at_utc_us,content_id FROM sync_observation")}
    ends, signature_attempts = defaultdict(set), set()
    for signature in db.execute("SELECT event_id,end_utc_us,first_attempt_no FROM event_signature"):
        ends[signature["event_id"]].add(signature["end_utc_us"])
        signature_attempts.add(signature["first_attempt_no"])

    def receipt(number):
        row = receipts.get(number)
        if row is None:
            raise StorageError("invalid_event_state")
        if row["content_id"] not in verified:
            _load_content(db, row["content_id"])
            verified.add(row["content_id"])
        return ObservationRef(number, row["observation_uuid"], row["received_at_utc_us"])

    for number in signature_attempts:
        receipt(number)
    result = []
    for row in db.execute("""SELECT e.*,l.status,l.absence_count,l.first_cancel_attempt_no,l.first_cancel_utc_us,
        l.last_absence_attempt_no,l.completed_missing_attempt_no,l.last_applied_attempt_no
        FROM calendar_event e JOIN event_lifecycle l USING(event_id) ORDER BY e.event_id"""):
        event = NormalizedEvent(*(row[key] for key in ("source_title", "start_utc_us", "end_utc_us",
                                   "start_offset_seconds", "end_offset_seconds", "building", "room")))
        source = EventSourceState(RetainedOccurrence(row["event_id"], event,
                                    tuple(sorted(ends[row["event_id"]])), row["status"]), row["calendar_uid"],
                                  PublicationRevision(row["revision"], row["last_modified_utc_us"]),
                                  row["last_seen_utc_us"], row["absence_count"])
        receipt(row["first_attempt_no"])
        state = LifecycleState(source, receipt(row["last_seen_attempt_no"]), receipt(row["last_applied_attempt_no"]),
            receipt(row["first_cancel_attempt_no"]) if row["first_cancel_attempt_no"] is not None else None,
            receipt(row["last_absence_attempt_no"]) if row["last_absence_attempt_no"] is not None else None,
            receipt(row["completed_missing_attempt_no"]) if row["completed_missing_attempt_no"] is not None else None)
        if state.first_cancel is not None and state.first_cancel.received_at_utc_us != row["first_cancel_utc_us"]:
            raise StorageError("invalid_event_state")
        try:
            validate_lifecycle_state(state)
        except LifecycleError:
            raise StorageError("invalid_event_state") from None
        result.append(state)
    return tuple(result)


def _lifecycle_values(state: LifecycleState) -> tuple:
    return (state.status, state.absence_count,
            state.first_cancel.attempt_no if state.first_cancel else None,
            state.first_cancel.received_at_utc_us if state.first_cancel else None,
            state.last_absence.attempt_no if state.last_absence else None,
            state.completed_missing.attempt_no if state.completed_missing else None,
            state.last_applied.attempt_no)


def _insert_signature(db, state: LifecycleState, observation: EligibleObservation, ordinal: int) -> None:
    event = state.source.occurrence.event
    db.execute("INSERT INTO event_signature VALUES (?,?,?,?,?,?)", (state.event_id, event.title,
        event.start_utc_us, event.end_utc_us, observation.attempt_no, ordinal))


def persist_lifecycle_plan(db, observation: EligibleObservation, plan: LifecyclePlan, *, generation: int) -> None:
    """Apply a verified plan exactly once; caller commits cursor/state together.

    No upsert/ignore/delete, profile, fetch, import promotion or hidden commit.
    The service rereads observation eligibility and cursor before invoking this.
    """
    _require_transaction(db)
    if plan.observation != observation_ref(observation):
        raise StorageError("invalid_sync_receipt")
    counts = plan.modifications.safe_summary()
    db.execute("""INSERT INTO sync_observation(attempt_no,observation_uuid,received_at_utc_us,content_id,
        generation,matching_policy_version,lifecycle_policy_version,new_count,matched_count,modified_count,ambiguous_count)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (observation.attempt_no, observation.observation_uuid,
            observation.received_at_utc_us, observation.content_id, generation,
            plan.modifications.matches.policy_version, plan.policy_version,
            counts["new_count"], counts["matched_count"], counts["modified_count"], counts["ambiguous_count"]))
    for update in plan.updates:
        if update.outcome == "deferred":
            continue
        if update.outcome == "replayed":
            raise StorageError("invalid_sync_state")  # A new ledger row cannot replay a committed event receipt.
        state, event = update.after, update.after.source.occurrence.event
        affected = db.execute("""UPDATE calendar_event SET end_utc_us=?,start_offset_seconds=?,end_offset_seconds=?,
            building=?,room=?,last_seen_utc_us=?,last_seen_attempt_no=?,revision=?,last_modified_utc_us=? WHERE event_id=?""",
            (event.end_utc_us, event.start_offset_seconds, event.end_offset_seconds, event.building, event.room,
             state.source.last_seen_utc_us, state.last_seen.attempt_no, state.source.publication.revision,
             state.source.publication.last_modified_utc_us, state.event_id)).rowcount
        if affected != 1:
            raise StorageError("invalid_event_state")
        affected = db.execute("""UPDATE event_lifecycle SET status=?,absence_count=?,first_cancel_attempt_no=?,
            first_cancel_utc_us=?,last_absence_attempt_no=?,completed_missing_attempt_no=?,last_applied_attempt_no=?
            WHERE event_id=?""", (*_lifecycle_values(state), state.event_id)).rowcount
        if affected != 1:
            raise StorageError("invalid_event_state")
        if update.source_update is not None and update.source_update.signature_end_to_add is not None:
            _insert_signature(db, state, observation, update.source_update.ordinal)
        for change in update.history_changes:
            db.execute("INSERT INTO event_change VALUES (?,?,?,?,?)", (state.event_id, observation.attempt_no,
                                                                      change.kind, change.before_json, change.after_json))

    stream = db.execute("SELECT stream_uuid FROM store_state WHERE singleton=1").fetchone()[0]
    for row in plan.modifications.matches.rows:
        identity_id = row.event_id
        if row.outcome == "new":
            identity = allocate_event_identity(stream, observation.observation_uuid, row.ordinal)
            event = plan.modifications.matches.candidate.events[row.ordinal]
            state = initial_lifecycle(EventSourceState(RetainedOccurrence(identity.event_id, event),
                identity.calendar_uid, PublicationRevision(1, observation.received_at_utc_us),
                observation.received_at_utc_us), plan.observation)
            db.execute("""INSERT INTO calendar_event(event_id,calendar_uid,first_attempt_no,first_ordinal,
                source_title,start_utc_us,end_utc_us,start_offset_seconds,end_offset_seconds,building,room,
                first_seen_utc_us,last_seen_utc_us,last_seen_attempt_no,revision,last_modified_utc_us)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (state.event_id, state.calendar_uid,
                    observation.attempt_no, row.ordinal, event.title, event.start_utc_us, event.end_utc_us,
                    event.start_offset_seconds, event.end_offset_seconds, event.building, event.room,
                    observation.received_at_utc_us, observation.received_at_utc_us, observation.attempt_no,
                    1, observation.received_at_utc_us))
            db.execute("INSERT INTO event_lifecycle VALUES (?,?,?,?,?,?,?,?)", (state.event_id, *_lifecycle_values(state)))
            _insert_signature(db, state, observation, row.ordinal)
            db.execute("INSERT INTO event_change VALUES (?,?,'created',NULL,?)",
                       (state.event_id, observation.attempt_no, event_history_json(state.source)))
            identity_id = identity.event_id
        db.execute("INSERT INTO event_observation VALUES (?,?,?,?,?)",
                   (observation.attempt_no, row.ordinal, identity_id, row.outcome, row.reason_code))
    db.execute("UPDATE sync_state SET last_attempt_no=?,last_observation_uuid=?,last_received_at_utc_us=?,generation=?",
               (observation.attempt_no, observation.observation_uuid, observation.received_at_utc_us, generation))
