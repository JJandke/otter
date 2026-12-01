"""Offline, resumable synchronization: one atomic transaction per eligible receipt."""

from collections import Counter
from dataclasses import dataclass

from ._store_files import StorageError
from .event_integrity import check_event_state
from .event_lifecycle import LifecycleError, plan_event_lifecycle
from .event_repository import load_lifecycle_states, persist_lifecycle_plan
from .storage import Store


class SynchronizationError(Exception):
    """Fixed synchronization diagnostics, never payloads, SQL or raw failures."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class SyncResult:
    processed_observations: int
    new_count: int
    matched_count: int
    modified_count: int
    ambiguous_count: int
    lifecycle_changes: tuple[tuple[str, int], ...]
    generation: int
    last_processed_attempt_no: int | None
    pending_eligible_observations: int

    def safe_summary(self) -> dict:
        return {"processed_observations": self.processed_observations, "new_count": self.new_count,
                "matched_count": self.matched_count, "modified_count": self.modified_count,
                "ambiguous_count": self.ambiguous_count, "lifecycle_changes": dict(self.lifecycle_changes),
                "generation": self.generation, "last_processed_attempt_no": self.last_processed_attempt_no,
                "pending_eligible_observations": self.pending_eligible_observations,
                "caught_up": self.pending_eligible_observations == 0, "initialized": self.generation > 0,
                "reason": None if self.generation else "no_eligible_live_observations"}


def _sync_status(db) -> tuple[int, int | None, int]:
    state = db.execute("SELECT generation,last_attempt_no FROM sync_state WHERE singleton=1").fetchone()
    pending = db.execute("""SELECT count(*) FROM fetch_attempt WHERE status='accepted' AND origin='live'
        AND capture_digest IS NOT NULL AND attempt_no>?""", (state["last_attempt_no"] or 0,)).fetchone()[0]
    return state["generation"], state["last_attempt_no"], pending


class SynchronizationService:
    def __init__(self, store: Store):
        self.store = store

    def sync(self, *, max_observations: int | None = None) -> SyncResult:
        """Process only existing eligible observations up to this run's watermark.

        The file lock excludes other conforming sync/ingest/backup writers. Each
        observation commits separately; a later failure leaves earlier commits.
        No fetch, import, automatic migration, observation insertion or reset.
        """
        if max_observations is not None and (type(max_observations) is not int or max_observations < 1):
            raise SynchronizationError("invalid_sync_limit")
        processed, totals, history, verified = 0, Counter(), Counter(), set()
        try:
            with self.store.exclusive():
                upper = self.store.latest_attempt_no() or 0
                while max_observations is None or processed < max_observations:
                    with self.store.transaction() as db:
                        check_event_state(db, full=True)
                        cursor = db.execute("SELECT last_attempt_no FROM sync_state WHERE singleton=1").fetchone()[0] or 0
                        # This read is INSIDE the write transaction, never a stale precomputed packet.
                        observations = self.store.eligible_observations(after_attempt_no=cursor,
                                                                       through_attempt_no=upper, limit=1)
                        current = load_lifecycle_states(db, verified_content_ids=verified)
                        if observations:
                            observation = observations[0]
                            verified.add(observation.content_id)  # Repository already verified its full capture/content.
                            if db.execute("SELECT 1 FROM sync_observation WHERE attempt_no=? OR observation_uuid=?",
                                          (observation.attempt_no, observation.observation_uuid)).fetchone():
                                raise StorageError("invalid_sync_state")
                            plan = plan_event_lifecycle(observation, current)
                            generation = db.execute("SELECT generation FROM sync_state WHERE singleton=1").fetchone()[0] + 1
                            persist_lifecycle_plan(db, observation, plan, generation=generation)
                            check_event_state(db, full=True)
                        status = _sync_status(db)
                    # Only count work AFTER COMMIT. Exceptions/kill before this point cannot report success.
                    if not observations:
                        break
                    processed += 1
                    summary = plan.modifications.safe_summary()
                    totals.update({key: summary[key] for key in ("new_count", "matched_count", "modified_count", "ambiguous_count")})
                    history.update(change.kind for update in plan.updates for change in update.history_changes)
                    history["created"] += summary["new_count"]
                return SyncResult(processed, *(totals[key] for key in
                    ("new_count", "matched_count", "modified_count", "ambiguous_count")),
                    tuple(sorted((key, value) for key, value in history.items() if value)), *status)
        except (StorageError, SynchronizationError):
            raise
        except LifecycleError:
            raise SynchronizationError("sync_planning_failed") from None
        except Exception:
            raise SynchronizationError("synchronization_failed") from None
