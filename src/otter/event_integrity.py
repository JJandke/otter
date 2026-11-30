"""M3 invariants shared by transaction checks and full backup verification."""

import json

from ._store_files import StorageError
from .event_models import allocate_event_identity
from .models import NormalizedEvent, SnapshotCandidate

PROJECTION_KEYS = frozenset({"title", "start_utc_us", "end_utc_us", "start_offset_seconds",
                             "end_offset_seconds", "building", "room", "status",
                             "absence_count", "revision"})


def check_projection(value: str) -> None:
    """Validate only normalized public fields; do not store arbitrary API JSON."""
    from .storage import _validate_candidate

    try:
        pairs = json.loads(value, object_pairs_hook=lambda pairs: pairs)
        if not isinstance(pairs, list) or any(not isinstance(p, tuple) for p in pairs):
            raise ValueError()
        projection = dict(pairs)
        if len(pairs) != len(projection) or projection.keys() != PROJECTION_KEYS:
            raise ValueError()
        _validate_candidate(SnapshotCandidate(events=(NormalizedEvent(
            *(projection[k] for k in ("title", "start_utc_us", "end_utc_us",
                                      "start_offset_seconds", "end_offset_seconds", "building", "room")),
        ),)))
        status, count = projection["status"], projection["absence_count"]
        if (type(count) is not int or (status, count) not in
                {("present", 0), ("completed", 0), ("cancelled", 1), ("cancelled", 2), ("removed", 3)}
                or type(projection["revision"]) is not int or projection["revision"] < 1):
            raise ValueError()
    except (ValueError, TypeError, KeyError, StorageError):
        raise StorageError("invalid_event_history") from None


def check_event_state(connection, *, full: bool = False) -> None:
    """Caller has checked schema >=4 and owns a consistent transaction/snapshot."""
    rows = connection.execute("SELECT * FROM sync_state").fetchall()
    if len(rows) != 1 or rows[0]["singleton"] != 1:
        raise StorageError("invalid_sync_state")
    state = rows[0]
    if (state["matching_policy_version"], state["lifecycle_policy_version"]) != (1, 1):
        raise StorageError("unsupported_sync_policy")
    count, generation = connection.execute(
        "SELECT count(*),coalesce(max(generation),0) FROM sync_observation").fetchone()
    last = connection.execute("SELECT * FROM sync_observation ORDER BY attempt_no DESC LIMIT 1").fetchone()
    expected = ((last["attempt_no"], last["observation_uuid"], last["received_at_utc_us"])
                if last else (None, None, None))
    actual = tuple(state[k] for k in ("last_attempt_no", "last_observation_uuid", "last_received_at_utc_us"))
    if count != generation or generation != state["generation"] or actual != expected:
        raise StorageError("invalid_sync_state")
    if last and last["generation"] != generation:
        raise StorageError("invalid_sync_state")
    if connection.execute("""SELECT 1 FROM sync_observation s JOIN fetch_attempt a USING(attempt_no)
        JOIN snapshot_content c ON c.content_id=s.content_id WHERE a.status!='accepted' OR a.origin!='live'
        OR a.capture_digest IS NULL OR s.observation_uuid IS NOT a.observation_uuid
        OR s.received_at_utc_us IS NOT a.received_at_utc_us
        OR s.received_at_utc_us IS NOT a.capture_received_at_utc_us
        OR s.content_id IS NOT a.content_id OR a.capture_digest IS NOT c.digest
        OR a.capture_normalization_version IS NOT c.normalization_version
        OR a.capture_format_version IS NOT c.format_version OR a.capture_event_count IS NOT c.event_count
        OR c.expired_at_utc_us IS NOT NULL LIMIT 1""").fetchone():
        raise StorageError("invalid_sync_receipt")
    if connection.execute("""SELECT 1 FROM calendar_event e LEFT JOIN event_lifecycle l USING(event_id)
        WHERE l.event_id IS NULL OR l.last_applied_attempt_no < e.last_seen_attempt_no
        OR e.last_seen_attempt_no < e.first_attempt_no LIMIT 1""").fetchone():
        raise StorageError("invalid_event_state")
    if state["last_attempt_no"] is not None and connection.execute("""SELECT 1 FROM fetch_attempt a
        WHERE a.attempt_no<=? AND a.status='accepted' AND a.origin='live' AND a.capture_digest IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM sync_observation s WHERE s.attempt_no=a.attempt_no) LIMIT 1""",
        (state["last_attempt_no"],)).fetchone():
        raise StorageError("invalid_sync_state")
    if not full:
        return
    previous_time = None
    for index, receipt in enumerate(connection.execute("SELECT * FROM sync_observation ORDER BY attempt_no"), 1):
        if (receipt["matching_policy_version"], receipt["lifecycle_policy_version"]) != (1, 1):
            raise StorageError("unsupported_sync_policy")
        if (receipt["generation"] != index or (previous_time is not None
                and receipt["received_at_utc_us"] < previous_time)):
            raise StorageError("invalid_sync_state")
        previous_time = receipt["received_at_utc_us"]
        outcomes = {row[0]: row[1] for row in connection.execute(
            "SELECT outcome,count(*) FROM event_observation WHERE attempt_no=? GROUP BY outcome",
            (receipt["attempt_no"],))}
        total = connection.execute("SELECT event_count FROM snapshot_content WHERE content_id=?",
                                   (receipt["content_id"],)).fetchone()[0]
        if (sum(outcomes.values()) != total or any(outcomes.get(key, 0) != receipt[column]
                for key, column in (("new", "new_count"), ("matched", "matched_count"),
                                    ("ambiguous", "ambiguous_count")))
                or receipt["modified_count"] > receipt["matched_count"]):
            raise StorageError("invalid_sync_receipt")
    stream = connection.execute("SELECT stream_uuid FROM store_state WHERE singleton=1").fetchone()[0]
    from .storage import _validate_candidate

    for event in connection.execute("SELECT * FROM calendar_event"):
        observation = connection.execute("SELECT * FROM sync_observation WHERE attempt_no=?",
                                         (event["first_attempt_no"],)).fetchone()
        identity = allocate_event_identity(stream, observation["observation_uuid"], event["first_ordinal"])
        if (event["event_id"], event["calendar_uid"]) != (identity.event_id, identity.calendar_uid):
            raise StorageError("invalid_event_identity")
        original = connection.execute("""SELECT r.* FROM event_observation o JOIN sync_observation s USING(attempt_no)
            JOIN snapshot_event r ON r.content_id=s.content_id AND r.ordinal=o.ordinal
            WHERE o.attempt_no=? AND o.ordinal=? AND o.event_id=? AND o.outcome='new'""",
            (event["first_attempt_no"], event["first_ordinal"], event["event_id"])).fetchone()
        seen = connection.execute("""SELECT r.*,s.received_at_utc_us FROM event_observation o
            JOIN sync_observation s USING(attempt_no)
            JOIN snapshot_event r ON r.content_id=s.content_id AND r.ordinal=o.ordinal
            WHERE o.attempt_no=? AND o.event_id=?""",
            (event["last_seen_attempt_no"], event["event_id"])).fetchone()
        names = ("start_utc_us", "end_utc_us", "start_offset_seconds", "end_offset_seconds", "building", "room")
        if (original is None or seen is None or original["title"] != event["source_title"]
                or original["start_utc_us"] != event["start_utc_us"]
                or event["first_seen_utc_us"] != observation["received_at_utc_us"]
                or event["last_seen_utc_us"] != seen["received_at_utc_us"]
                or event["source_title"] != seen["title"]
                or any(event[name] != seen[name] for name in names)):
            raise StorageError("invalid_event_state")
        _validate_candidate(SnapshotCandidate(events=(NormalizedEvent(event["source_title"],
                                                                      *(event[n] for n in names)),)))
        lifecycle = connection.execute("SELECT * FROM event_lifecycle WHERE event_id=?", (event["event_id"],)).fetchone()
        applied_at = connection.execute("SELECT received_at_utc_us FROM sync_observation WHERE attempt_no=?",
                                        (lifecycle["last_applied_attempt_no"],)).fetchone()[0]
        if (event["last_modified_utc_us"] > applied_at or event["last_seen_utc_us"] > applied_at
                or not connection.execute("SELECT 1 FROM event_change WHERE event_id=? AND attempt_no=? AND kind='created'",
                                          (event["event_id"], event["first_attempt_no"])).fetchone()):
            raise StorageError("invalid_event_history")
        if ((lifecycle["status"] == "completed" and event["end_utc_us"] > applied_at)
                or (lifecycle["status"] == "present" and event["end_utc_us"] <= applied_at)):
            raise StorageError("invalid_event_state")
        if lifecycle["first_cancel_attempt_no"] is not None:
            first = connection.execute("SELECT received_at_utc_us FROM sync_observation WHERE attempt_no=?",
                                       (lifecycle["first_cancel_attempt_no"],)).fetchone()[0]
            if (first != lifecycle["first_cancel_utc_us"] or first >= event["end_utc_us"]
                    or not event["first_attempt_no"] <= lifecycle["first_cancel_attempt_no"]
                    <= lifecycle["last_absence_attempt_no"] <= lifecycle["last_applied_attempt_no"]):
                raise StorageError("invalid_event_state")
        if lifecycle["completed_missing_attempt_no"] is not None:
            completed = connection.execute("SELECT received_at_utc_us FROM sync_observation WHERE attempt_no=?",
                                           (lifecycle["completed_missing_attempt_no"],)).fetchone()[0]
            if completed < event["end_utc_us"]:
                raise StorageError("invalid_event_state")
        if not connection.execute("""SELECT 1 FROM event_signature WHERE event_id=? AND title=?
            AND start_utc_us=? AND end_utc_us=?""", (event["event_id"], event["source_title"],
                                                    event["start_utc_us"], event["end_utc_us"])).fetchone():
            raise StorageError("invalid_event_signature")
    if connection.execute("""SELECT 1 FROM event_observation o JOIN sync_observation s USING(attempt_no)
        LEFT JOIN snapshot_event r ON r.content_id=s.content_id AND r.ordinal=o.ordinal
        LEFT JOIN calendar_event e ON e.event_id=o.event_id
        WHERE r.ordinal IS NULL OR (o.outcome='new' AND
            (o.attempt_no!=e.first_attempt_no OR o.ordinal!=e.first_ordinal))
        OR (o.outcome='matched' AND o.attempt_no<=e.first_attempt_no) LIMIT 1""").fetchone():
        raise StorageError("invalid_event_state")
    if connection.execute("""SELECT 1 FROM event_signature g JOIN calendar_event e USING(event_id)
        JOIN sync_observation s ON s.attempt_no=g.first_attempt_no
        LEFT JOIN event_observation o ON o.attempt_no=g.first_attempt_no AND o.ordinal=g.ordinal AND o.event_id=g.event_id
        LEFT JOIN snapshot_event r ON r.content_id=s.content_id AND r.ordinal=g.ordinal
        WHERE o.event_id IS NULL OR r.title IS NOT g.title OR r.start_utc_us IS NOT g.start_utc_us
        OR r.end_utc_us IS NOT g.end_utc_us OR g.title IS NOT e.source_title
        OR g.start_utc_us IS NOT e.start_utc_us LIMIT 1""").fetchone():
        raise StorageError("invalid_event_signature")
    for change in connection.execute("SELECT before_json,after_json FROM event_change"):
        for value in change:
            if value is not None:
                check_projection(value)
