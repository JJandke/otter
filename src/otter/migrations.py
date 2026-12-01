"""Ordered, checksummed transactional schema migrations; never executescript."""

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from uuid import uuid4

from ._store_files import StorageError


@dataclass(frozen=True)
class Migration:
    version: int
    statements: tuple[str, ...]

    @property
    def checksum(self) -> str:
        return hashlib.sha256(json.dumps(self.statements, separators=(",", ":")).encode()).hexdigest()


MIGRATIONS = (Migration(1, (
    """CREATE TABLE schema_migration (
        version INTEGER PRIMARY KEY CHECK(version > 0),
        checksum TEXT NOT NULL CHECK(length(checksum)=64),
        applied_at_utc_us INTEGER NOT NULL CHECK(typeof(applied_at_utc_us)='integer'))""",
    """CREATE TABLE snapshot_content (
        content_id INTEGER PRIMARY KEY,
        normalization_version INTEGER NOT NULL CHECK(normalization_version > 0),
        format_version INTEGER NOT NULL CHECK(format_version > 0),
        digest TEXT NOT NULL CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
        event_count INTEGER NOT NULL CHECK(typeof(event_count)='integer' AND event_count >= 0),
        created_at_utc_us INTEGER NOT NULL CHECK(typeof(created_at_utc_us)='integer'),
        UNIQUE(normalization_version, format_version, digest))""",
    """CREATE TABLE snapshot_event (
        content_id INTEGER NOT NULL REFERENCES snapshot_content(content_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal >= 0),
        title TEXT NOT NULL CHECK(typeof(title)='text' AND length(trim(title)) > 0),
        start_utc_us INTEGER NOT NULL CHECK(typeof(start_utc_us)='integer'),
        end_utc_us INTEGER NOT NULL CHECK(typeof(end_utc_us)='integer' AND end_utc_us > start_utc_us),
        start_offset_seconds INTEGER NOT NULL
            CHECK(typeof(start_offset_seconds)='integer' AND abs(start_offset_seconds) < 86400),
        end_offset_seconds INTEGER NOT NULL
            CHECK(typeof(end_offset_seconds)='integer' AND abs(end_offset_seconds) < 86400),
        building TEXT CHECK(building IS NULL OR (typeof(building)='text' AND length(trim(building))>0)),
        room TEXT CHECK(room IS NULL OR (typeof(room)='text' AND length(trim(room))>0)),
        PRIMARY KEY(content_id, ordinal))""",
    """CREATE TABLE fetch_attempt (
        attempt_no INTEGER PRIMARY KEY AUTOINCREMENT,
        observation_uuid TEXT NOT NULL UNIQUE CHECK(length(observation_uuid)=36),
        origin TEXT NOT NULL CHECK(origin IN ('live','import')),
        status TEXT NOT NULL CHECK(status IN
            ('started','accepted','suspicious','invalid','failed','interrupted')),
        started_at_utc_us INTEGER NOT NULL CHECK(typeof(started_at_utc_us)='integer'),
        received_at_utc_us INTEGER CHECK(received_at_utc_us IS NULL OR typeof(received_at_utc_us)='integer'),
        validated_at_utc_us INTEGER CHECK(validated_at_utc_us IS NULL OR typeof(validated_at_utc_us)='integer'),
        finished_at_utc_us INTEGER CHECK(finished_at_utc_us IS NULL OR typeof(finished_at_utc_us)='integer'),
        accepted_at_utc_us INTEGER CHECK(accepted_at_utc_us IS NULL OR typeof(accepted_at_utc_us)='integer'),
        http_status INTEGER CHECK(http_status IS NULL OR
            (typeof(http_status)='integer' AND http_status BETWEEN 100 AND 599)),
        reported_count INTEGER CHECK(reported_count IS NULL OR
            (typeof(reported_count)='integer' AND reported_count >= 0)),
        content_id INTEGER REFERENCES snapshot_content(content_id),
        baseline_attempt_no INTEGER REFERENCES fetch_attempt(attempt_no),
        error_category TEXT CHECK(error_category IS NULL OR error_category IN
            ('authentication','network','service','bootstrap','configuration','storage',
             'invalid_response','suspicious_response','interrupted')),
        reason_code TEXT CHECK(reason_code IS NULL OR
            (length(reason_code) BETWEEN 1 AND 96 AND reason_code NOT GLOB '*[^a-z0-9_]*')),
        policy_version INTEGER CHECK(policy_version IS NULL OR policy_version > 0),
        minimum_future_drop INTEGER CHECK(minimum_future_drop IS NULL OR minimum_future_drop > 0),
        future_drop_percent INTEGER CHECK(future_drop_percent IS NULL OR future_drop_percent BETWEEN 0 AND 100),
        review_method TEXT CHECK(review_method IS NULL OR review_method='operator'),
        CHECK(validated_at_utc_us IS NULL OR received_at_utc_us IS NOT NULL),
        CHECK((status='started' AND finished_at_utc_us IS NULL AND content_id IS NULL
               AND accepted_at_utc_us IS NULL AND received_at_utc_us IS NULL
               AND validated_at_utc_us IS NULL AND reported_count IS NULL)
            OR (status IN ('accepted','suspicious') AND finished_at_utc_us IS NOT NULL
                AND received_at_utc_us IS NOT NULL AND validated_at_utc_us IS NOT NULL
                AND content_id IS NOT NULL AND reported_count IS NOT NULL
                AND ((status='accepted' AND accepted_at_utc_us IS NOT NULL)
                     OR (status='suspicious' AND accepted_at_utc_us IS NULL)))
            OR (status IN ('invalid','failed','interrupted') AND finished_at_utc_us IS NOT NULL
                AND content_id IS NULL AND accepted_at_utc_us IS NULL)))""",
    """CREATE TABLE store_state (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        stream_uuid TEXT NOT NULL CHECK(length(stream_uuid)=36),
        initialized_at_utc_us INTEGER NOT NULL CHECK(typeof(initialized_at_utc_us)='integer'),
        last_accepted_attempt_no INTEGER REFERENCES fetch_attempt(attempt_no))""",
    "CREATE INDEX attempt_status_order ON fetch_attempt(status, attempt_no)",
    "CREATE INDEX attempt_content ON fetch_attempt(content_id)",
    """CREATE TRIGGER accepted_pointer_insert BEFORE INSERT ON store_state
        WHEN NEW.last_accepted_attempt_no IS NOT NULL AND NOT EXISTS
            (SELECT 1 FROM fetch_attempt WHERE attempt_no=NEW.last_accepted_attempt_no AND status='accepted')
        BEGIN SELECT RAISE(ABORT,'invalid_accepted_pointer'); END""",
    """CREATE TRIGGER accepted_pointer_update BEFORE UPDATE OF last_accepted_attempt_no ON store_state
        WHEN (NEW.last_accepted_attempt_no IS NULL AND OLD.last_accepted_attempt_no IS NOT NULL)
          OR (NEW.last_accepted_attempt_no IS NOT NULL AND NOT EXISTS
             (SELECT 1 FROM fetch_attempt WHERE attempt_no=NEW.last_accepted_attempt_no AND status='accepted'))
        BEGIN SELECT RAISE(ABORT,'invalid_accepted_pointer'); END""",
    """CREATE TRIGGER attempt_content_count BEFORE UPDATE ON fetch_attempt
        WHEN NEW.status IN ('accepted','suspicious') AND NEW.reported_count !=
            (SELECT event_count FROM snapshot_content WHERE content_id=NEW.content_id)
        BEGIN SELECT RAISE(ABORT,'content_count_mismatch'); END""",
    """CREATE TRIGGER inserted_attempt_content_count BEFORE INSERT ON fetch_attempt
        WHEN NEW.status IN ('accepted','suspicious') AND NEW.reported_count !=
            (SELECT event_count FROM snapshot_content WHERE content_id=NEW.content_id)
        BEGIN SELECT RAISE(ABORT,'content_count_mismatch'); END""",
    """CREATE TRIGGER event_ordinal_bound BEFORE INSERT ON snapshot_event
        WHEN NEW.ordinal >= (SELECT event_count FROM snapshot_content WHERE content_id=NEW.content_id)
        BEGIN SELECT RAISE(ABORT,'invalid_event_ordinal'); END""",
    """CREATE TRIGGER accepted_attempt_immutable BEFORE UPDATE ON fetch_attempt
        WHEN OLD.status='accepted' BEGIN SELECT RAISE(ABORT,'accepted_attempt_immutable'); END""",
    """CREATE TRIGGER accepted_attempt_retained BEFORE DELETE ON fetch_attempt
        WHEN OLD.status='accepted' BEGIN SELECT RAISE(ABORT,'accepted_attempt_retained'); END""",
)),)

# Do not edit migration 1: existing stores retain its shipped checksum.
MIGRATIONS += (Migration(2, (
    "ALTER TABLE fetch_attempt ADD COLUMN capture_digest TEXT CHECK(capture_digest IS NULL OR (length(capture_digest)=64 AND capture_digest NOT GLOB '*[^0-9a-f]*'))",
    "ALTER TABLE fetch_attempt ADD COLUMN capture_normalization_version INTEGER CHECK(capture_normalization_version IS NULL OR capture_normalization_version > 0)",
    "ALTER TABLE fetch_attempt ADD COLUMN capture_format_version INTEGER CHECK(capture_format_version IS NULL OR capture_format_version > 0)",
    "ALTER TABLE fetch_attempt ADD COLUMN capture_event_count INTEGER CHECK(capture_event_count IS NULL OR (typeof(capture_event_count)='integer' AND capture_event_count >= 0))",
    """ALTER TABLE fetch_attempt ADD COLUMN capture_received_at_utc_us INTEGER CHECK(
        (capture_digest IS NULL AND capture_normalization_version IS NULL
         AND capture_format_version IS NULL AND capture_event_count IS NULL AND capture_received_at_utc_us IS NULL)
        OR (capture_digest IS NOT NULL AND capture_normalization_version IS NOT NULL
            AND capture_format_version IS NOT NULL AND capture_event_count IS NOT NULL
            AND typeof(capture_received_at_utc_us)='integer'))""",
    "ALTER TABLE fetch_attempt ADD COLUMN assessment_reasons TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE fetch_attempt ADD COLUMN assessment_information TEXT NOT NULL DEFAULT '[]'",
    """ALTER TABLE fetch_attempt ADD COLUMN review_reason_code TEXT CHECK(
        review_reason_code IS NULL OR review_reason_code IN
            ('confirmed_empty','confirmed_duplicates','confirmed_change'))""",
    """CREATE TRIGGER captured_receipt_immutable BEFORE UPDATE ON fetch_attempt
        WHEN OLD.capture_digest IS NOT NULL AND (
            NEW.capture_digest IS NOT OLD.capture_digest OR
            NEW.capture_normalization_version IS NOT OLD.capture_normalization_version OR
            NEW.capture_format_version IS NOT OLD.capture_format_version OR
            NEW.capture_event_count IS NOT OLD.capture_event_count OR
            NEW.capture_received_at_utc_us IS NOT OLD.capture_received_at_utc_us OR
            NEW.observation_uuid IS NOT OLD.observation_uuid OR NEW.origin IS NOT OLD.origin OR
            NEW.started_at_utc_us IS NOT OLD.started_at_utc_us OR
            NEW.policy_version IS NOT OLD.policy_version OR
            NEW.minimum_future_drop IS NOT OLD.minimum_future_drop OR
            NEW.future_drop_percent IS NOT OLD.future_drop_percent)
        BEGIN SELECT RAISE(ABORT,'captured_receipt_immutable'); END""",
)),)


# Do not edit migrations 1/2: expiry changes payload availability, not observations.
MIGRATIONS += (Migration(3, (
    """ALTER TABLE snapshot_content ADD COLUMN expired_at_utc_us INTEGER CHECK(
        expired_at_utc_us IS NULL OR typeof(expired_at_utc_us)='integer')""",
    """CREATE TRIGGER quarantine_expiry_guard BEFORE UPDATE OF expired_at_utc_us ON snapshot_content
        WHEN NEW.expired_at_utc_us IS NOT NULL AND (
            EXISTS (SELECT 1 FROM fetch_attempt WHERE content_id=OLD.content_id AND status='accepted')
            OR EXISTS (SELECT 1 FROM snapshot_event WHERE content_id=OLD.content_id))
        BEGIN SELECT RAISE(ABORT,'invalid_content_expiry'); END""",
    """CREATE TRIGGER accepted_payload_delete_guard BEFORE DELETE ON snapshot_event
        WHEN EXISTS (SELECT 1 FROM fetch_attempt WHERE content_id=OLD.content_id AND status='accepted')
        BEGIN SELECT RAISE(ABORT,'accepted_content_retained'); END""",
    """CREATE TRIGGER accepted_payload_update_guard BEFORE UPDATE ON snapshot_event
        WHEN EXISTS (SELECT 1 FROM fetch_attempt WHERE content_id=OLD.content_id AND status='accepted')
        BEGIN SELECT RAISE(ABORT,'accepted_content_retained'); END""",
    """CREATE TRIGGER accepted_expired_insert_guard BEFORE INSERT ON fetch_attempt
        WHEN NEW.status='accepted' AND EXISTS (SELECT 1 FROM snapshot_content
            WHERE content_id=NEW.content_id AND expired_at_utc_us IS NOT NULL)
        BEGIN SELECT RAISE(ABORT,'accepted_content_expired'); END""",
    """CREATE TRIGGER accepted_expired_update_guard BEFORE UPDATE ON fetch_attempt
        WHEN NEW.status='accepted' AND EXISTS (SELECT 1 FROM snapshot_content
            WHERE content_id=NEW.content_id AND expired_at_utc_us IS NOT NULL)
        BEGIN SELECT RAISE(ABORT,'accepted_content_expired'); END""",
)),)


# Append only: migrations 1-3 are shipped M2 contracts.
MIGRATIONS += (Migration(4, (
    """CREATE TABLE sync_observation (
        attempt_no INTEGER PRIMARY KEY REFERENCES fetch_attempt(attempt_no),
        observation_uuid TEXT NOT NULL UNIQUE,
        received_at_utc_us INTEGER NOT NULL CHECK(typeof(received_at_utc_us)='integer'),
        content_id INTEGER NOT NULL REFERENCES snapshot_content(content_id),
        generation INTEGER NOT NULL UNIQUE CHECK(typeof(generation)='integer' AND generation>0),
        matching_policy_version INTEGER NOT NULL CHECK(matching_policy_version>0),
        lifecycle_policy_version INTEGER NOT NULL CHECK(lifecycle_policy_version>0),
        new_count INTEGER NOT NULL DEFAULT 0 CHECK(typeof(new_count)='integer' AND new_count>=0),
        matched_count INTEGER NOT NULL DEFAULT 0 CHECK(typeof(matched_count)='integer' AND matched_count>=0),
        modified_count INTEGER NOT NULL DEFAULT 0 CHECK(typeof(modified_count)='integer' AND modified_count>=0),
        ambiguous_count INTEGER NOT NULL DEFAULT 0 CHECK(typeof(ambiguous_count)='integer' AND ambiguous_count>=0))""",
    """CREATE TABLE calendar_event (
        event_id TEXT PRIMARY KEY NOT NULL CHECK(length(event_id)=36),
        calendar_uid TEXT NOT NULL UNIQUE CHECK(calendar_uid=event_id || '@otter.invalid'),
        first_attempt_no INTEGER NOT NULL REFERENCES sync_observation(attempt_no),
        first_ordinal INTEGER NOT NULL CHECK(typeof(first_ordinal)='integer' AND first_ordinal>=0),
        source_title TEXT NOT NULL CHECK(typeof(source_title)='text' AND length(trim(source_title))>0),
        start_utc_us INTEGER NOT NULL CHECK(typeof(start_utc_us)='integer'),
        end_utc_us INTEGER NOT NULL CHECK(typeof(end_utc_us)='integer' AND end_utc_us>start_utc_us),
        start_offset_seconds INTEGER NOT NULL CHECK(typeof(start_offset_seconds)='integer' AND abs(start_offset_seconds)<86400),
        end_offset_seconds INTEGER NOT NULL CHECK(typeof(end_offset_seconds)='integer' AND abs(end_offset_seconds)<86400),
        building TEXT CHECK(building IS NULL OR (typeof(building)='text' AND length(trim(building))>0)),
        room TEXT CHECK(room IS NULL OR (typeof(room)='text' AND length(trim(room))>0)),
        first_seen_utc_us INTEGER NOT NULL CHECK(typeof(first_seen_utc_us)='integer'),
        last_seen_utc_us INTEGER NOT NULL CHECK(typeof(last_seen_utc_us)='integer' AND last_seen_utc_us>=first_seen_utc_us),
        last_seen_attempt_no INTEGER NOT NULL REFERENCES sync_observation(attempt_no),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=1),
        last_modified_utc_us INTEGER NOT NULL CHECK(typeof(last_modified_utc_us)='integer' AND last_modified_utc_us>=first_seen_utc_us),
        UNIQUE(first_attempt_no,first_ordinal))""",
    """CREATE TABLE event_lifecycle (
        event_id TEXT PRIMARY KEY NOT NULL REFERENCES calendar_event(event_id),
        status TEXT NOT NULL CHECK(status IN ('present','cancelled','removed','completed')),
        absence_count INTEGER NOT NULL CHECK(typeof(absence_count)='integer'),
        first_cancel_attempt_no INTEGER REFERENCES sync_observation(attempt_no),
        first_cancel_utc_us INTEGER,
        last_absence_attempt_no INTEGER REFERENCES sync_observation(attempt_no),
        completed_missing_attempt_no INTEGER REFERENCES sync_observation(attempt_no),
        last_applied_attempt_no INTEGER NOT NULL REFERENCES sync_observation(attempt_no),
        CHECK((status IN ('present','completed') AND absence_count=0
               AND first_cancel_attempt_no IS NULL AND first_cancel_utc_us IS NULL
               AND last_absence_attempt_no IS NULL)
           OR (status IN ('cancelled','removed') AND first_cancel_attempt_no IS NOT NULL
               AND typeof(first_cancel_utc_us)='integer' AND last_absence_attempt_no IS NOT NULL
               AND ((status='cancelled' AND absence_count IN (1,2)) OR (status='removed' AND absence_count=3)))),
        CHECK(completed_missing_attempt_no IS NULL OR status='completed'))""",
    """CREATE TABLE event_signature (
        event_id TEXT NOT NULL REFERENCES calendar_event(event_id),
        title TEXT NOT NULL CHECK(typeof(title)='text' AND length(trim(title))>0),
        start_utc_us INTEGER NOT NULL CHECK(typeof(start_utc_us)='integer'),
        end_utc_us INTEGER NOT NULL CHECK(typeof(end_utc_us)='integer' AND end_utc_us>start_utc_us),
        first_attempt_no INTEGER NOT NULL REFERENCES sync_observation(attempt_no),
        ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
        PRIMARY KEY(event_id,title,start_utc_us,end_utc_us))""",
    """CREATE TABLE event_observation (
        attempt_no INTEGER NOT NULL REFERENCES sync_observation(attempt_no),
        ordinal INTEGER NOT NULL CHECK(typeof(ordinal)='integer' AND ordinal>=0),
        event_id TEXT REFERENCES calendar_event(event_id),
        outcome TEXT NOT NULL CHECK(outcome IN ('new','matched','ambiguous')),
        reason_code TEXT CHECK(reason_code IS NULL OR reason_code IN
            ('duplicate_source','multiple_candidates','competing_claims','unresolved_group')),
        PRIMARY KEY(attempt_no,ordinal),
        CHECK((outcome='ambiguous' AND event_id IS NULL AND reason_code IS NOT NULL)
           OR (outcome IN ('new','matched') AND event_id IS NOT NULL AND reason_code IS NULL)))""",
    """CREATE TABLE event_change (
        event_id TEXT NOT NULL REFERENCES calendar_event(event_id),
        attempt_no INTEGER NOT NULL REFERENCES sync_observation(attempt_no),
        kind TEXT NOT NULL CHECK(kind IN ('created','modified','cancelled','absence','removed','completed','restored')),
        before_json TEXT CHECK(before_json IS NULL OR typeof(before_json)='text'),
        after_json TEXT NOT NULL CHECK(typeof(after_json)='text'),
        PRIMARY KEY(event_id,attempt_no,kind),
        CHECK((kind='created' AND before_json IS NULL) OR (kind!='created' AND before_json IS NOT NULL)))""",
    """CREATE TABLE sync_state (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        last_attempt_no INTEGER REFERENCES sync_observation(attempt_no),
        last_observation_uuid TEXT,
        last_received_at_utc_us INTEGER,
        generation INTEGER NOT NULL CHECK(typeof(generation)='integer' AND generation>=0),
        matching_policy_version INTEGER NOT NULL CHECK(matching_policy_version>0),
        lifecycle_policy_version INTEGER NOT NULL CHECK(lifecycle_policy_version>0),
        CHECK((generation=0 AND last_attempt_no IS NULL AND last_observation_uuid IS NULL AND last_received_at_utc_us IS NULL)
           OR (generation>0 AND last_attempt_no IS NOT NULL AND last_observation_uuid IS NOT NULL
               AND typeof(last_received_at_utc_us)='integer')))""",
    "INSERT INTO sync_state VALUES (1,NULL,NULL,NULL,0,1,1)",
    "CREATE INDEX event_exact_signature ON event_signature(title,start_utc_us,end_utc_us)",
    "CREATE INDEX event_current_start ON calendar_event(start_utc_us,end_utc_us,event_id)",
    "CREATE UNIQUE INDEX event_one_row_per_observation ON event_observation(attempt_no,event_id) WHERE event_id IS NOT NULL",
    "CREATE INDEX event_change_order ON event_change(event_id,attempt_no)",
    """CREATE TRIGGER sync_eligible_receipt BEFORE INSERT ON sync_observation
        WHEN NOT EXISTS (SELECT 1 FROM fetch_attempt a WHERE a.attempt_no=NEW.attempt_no
           AND a.status='accepted' AND a.origin='live' AND a.capture_digest IS NOT NULL
           AND a.observation_uuid=NEW.observation_uuid AND a.content_id=NEW.content_id
           AND a.capture_received_at_utc_us=NEW.received_at_utc_us
           AND a.received_at_utc_us=NEW.received_at_utc_us)
        BEGIN SELECT RAISE(ABORT,'sync_observation_ineligible'); END""",
    """CREATE TRIGGER calendar_identity_immutable BEFORE UPDATE ON calendar_event
        WHEN NEW.event_id IS NOT OLD.event_id OR NEW.calendar_uid IS NOT OLD.calendar_uid
           OR NEW.first_attempt_no IS NOT OLD.first_attempt_no OR NEW.first_ordinal IS NOT OLD.first_ordinal
           OR NEW.first_seen_utc_us IS NOT OLD.first_seen_utc_us
           OR NEW.source_title IS NOT OLD.source_title OR NEW.start_utc_us IS NOT OLD.start_utc_us
        BEGIN SELECT RAISE(ABORT,'event_identity_immutable'); END""",
    """CREATE TRIGGER stream_identity_immutable BEFORE UPDATE OF stream_uuid ON store_state
        WHEN NEW.stream_uuid IS NOT OLD.stream_uuid
        BEGIN SELECT RAISE(ABORT,'stream_identity_immutable'); END""",
    """CREATE TRIGGER sync_cursor_retained BEFORE DELETE ON sync_state
        BEGIN SELECT RAISE(ABORT,'sync_cursor_retained'); END""",
    # REPLACE can otherwise bypass DELETE triggers when recursive_triggers is off.
    *tuple(f"CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table} "
           f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {condition}) "
           "BEGIN SELECT RAISE(ABORT,'event_record_exists'); END"
           for table, condition in (
               ('calendar_event', 'event_id=NEW.event_id OR calendar_uid=NEW.calendar_uid OR (first_attempt_no=NEW.first_attempt_no AND first_ordinal=NEW.first_ordinal)'),
               ('event_lifecycle', 'event_id=NEW.event_id'),
               ('event_signature', 'event_id=NEW.event_id AND title=NEW.title AND start_utc_us=NEW.start_utc_us AND end_utc_us=NEW.end_utc_us'),
               ('event_observation', '(attempt_no=NEW.attempt_no AND ordinal=NEW.ordinal) OR (attempt_no=NEW.attempt_no AND event_id=NEW.event_id)'),
               ('event_change', 'event_id=NEW.event_id AND attempt_no=NEW.attempt_no AND kind=NEW.kind'),
               ('sync_observation', 'attempt_no=NEW.attempt_no OR observation_uuid=NEW.observation_uuid OR generation=NEW.generation'),
               ('sync_state', 'singleton=NEW.singleton'))),
    """CREATE TRIGGER event_progress_monotonic BEFORE UPDATE ON calendar_event
        WHEN NEW.last_seen_utc_us<OLD.last_seen_utc_us OR NEW.last_seen_attempt_no<OLD.last_seen_attempt_no
            OR NEW.revision<OLD.revision OR NEW.last_modified_utc_us<OLD.last_modified_utc_us
        BEGIN SELECT RAISE(ABORT,'event_progress_regressed'); END""",
    *tuple(f"CREATE TRIGGER {table}_retained BEFORE DELETE ON {table} "
           "BEGIN SELECT RAISE(ABORT,'event_history_retained'); END"
           for table in ('calendar_event','event_lifecycle','event_signature',
                         'event_observation','event_change','sync_observation')),
    *tuple(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE ON {table} "
           "BEGIN SELECT RAISE(ABORT,'event_history_immutable'); END"
           for table in ('event_signature','event_observation','event_change','sync_observation')),
)),)


def check_schema(connection: sqlite3.Connection, *, require_current: bool = True) -> int:
    if tuple(m.version for m in MIGRATIONS) != tuple(range(1, len(MIGRATIONS) + 1)):
        raise StorageError("invalid_migration_sequence")
    present = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migration'").fetchone()
    if present is None:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone():
            raise StorageError("unrecognized_store_schema")
        version = 0
    else:
        rows = connection.execute("SELECT version,checksum FROM schema_migration ORDER BY version").fetchall()
        if not rows:
            raise StorageError("invalid_migration_history")
        if rows[-1][0] > len(MIGRATIONS):
            raise StorageError("schema_newer_than_application")
        if [r[0] for r in rows] != list(range(1, len(rows) + 1)):
            raise StorageError("invalid_migration_history")
        if any(row[1] != migration.checksum for row, migration in zip(rows, MIGRATIONS)):
            raise StorageError("schema_checksum_mismatch")
        version = len(rows)
    if require_current and version != len(MIGRATIONS):
        raise StorageError("schema_migration_required")
    return version


def apply_pending(connection: sqlite3.Connection, version: int, applied_at: int) -> None:
    """Caller owns a short SQL transaction and the application lock."""
    for migration in MIGRATIONS[version:]:
        for statement in migration.statements:
            connection.execute(statement)
        connection.execute("INSERT INTO schema_migration VALUES (?,?,?)",
                           (migration.version, migration.checksum, applied_at))
    if version == 0:
        connection.execute("INSERT INTO store_state VALUES (1,?,?,NULL)",
                           (str(uuid4()), applied_at))
