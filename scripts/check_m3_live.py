"""Explicit finite M1->M2->M3 live acceptance on an empty private test root.

Run only deliberately: two real fetch commands, fresh credentials then strict
wet reuse. Never reuse an existing store/profile or override quarantine. Child
event JSON stays in memory; stdout contains counts/booleans/fixed reasons only.
"""

import argparse
import json
import os
import platform
import sqlite3
import subprocess
import sys
from collections import Counter
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from otter.__main__ import CONFIG_REASONS, INGESTION_REASONS, STORAGE_REASONS
from otter._store_files import StorageError, private_directory
from otter.ingestion import FAILURE_REASONS
from otter.storage import Store
from provadis_m1.acceptance import stop_process_group

PROJECT = Path(__file__).resolve().parents[1]
FETCH_TIMEOUT = 420
LOCAL_TIMEOUT = 120
SAFE_REASONS = CONFIG_REASONS | INGESTION_REASONS | STORAGE_REASONS | FAILURE_REASONS | {
    "invalid_sync_limit", "sync_planning_failed", "synchronization_failed",
    "unclassified_observation_failure", "operation_failed", "storage_failed", "unexpected_local_error",
}


class AcceptanceError(Exception):
    def __init__(self, reason, *, step=None, child_exit_code=None, detail=None):
        self.reason, self.step, self.child_exit_code, self.detail = reason, step, child_exit_code, detail
        super().__init__(reason)


class SafeParser(argparse.ArgumentParser):
    def error(self, _message):
        raise AcceptanceError("invalid_acceptance_arguments")


def require(condition, reason):
    if not condition:
        raise AcceptanceError(reason)


def command(step, *args, live=False):
    env = {**os.environ, "PYTHONPATH": str(PROJECT / "src")}
    child = subprocess.Popen([sys.executable, "-m", "otter", *map(str, args)], cwd=PROJECT,
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, start_new_session=True)
    try:
        output, _ = child.communicate(timeout=FETCH_TIMEOUT if live else LOCAL_TIMEOUT)
    except subprocess.TimeoutExpired:
        stop_process_group(child)
        # No retry: a timed-out child may have committed; preserve this test root.
        raise AcceptanceError("acceptance_step_timeout", step=step) from None
    except BaseException:
        stop_process_group(child)
        raise
    try:
        response = json.loads(output)
        require(isinstance(response, dict), "invalid_acceptance_child_output")
    except (ValueError, TypeError):
        raise AcceptanceError("invalid_acceptance_child_output", step=step) from None
    if child.returncode != 0 or response.get("ok") is not True:
        detail = response.get("reason")
        raise AcceptanceError("acceptance_step_failed", step=step, child_exit_code=child.returncode,
                              detail=detail if isinstance(detail, str) and detail in SAFE_REASONS else "child_failed")
    result = response.get("result")
    require(isinstance(result, dict), "invalid_acceptance_child_output")
    return result


def fetch_result(result, *, wet):
    observation, evidence = result.get("observation", {}), result.get("fetch", {})
    require(observation.get("status") == "accepted" and observation.get("origin") == "live"
            and observation.get("eligible_for_sync") is True and observation.get("reviewed") is False,
            "live_observation_not_accepted")
    require(type(evidence.get("direct_api_samples")) is int and evidence["direct_api_samples"] == 1,
            "single_api_sample_not_demonstrated")
    for key in ("credential_attempted", "credential_submission_observed"):
        require(type(evidence.get(key)) is bool, "authentication_evidence_missing")
        if wet:
            require(evidence[key] is False, "strict_wet_reuse_not_demonstrated")
    return observation, evidence


def checked_feed(result, *, generation):
    require(result.get("contract_version") == 1 and result.get("generation") == generation
            and result.get("initialized") is True and result.get("caught_up") is True
            and result.get("pending_eligible_observations") == 0 and isinstance(result.get("events"), list),
            "event_feed_not_caught_up")
    require(result["publishable_event_count"] == len(result["events"]), "event_feed_count_mismatch")
    return result


def compare_unchanged(receipts, before, after):
    """Use actual M2 source evidence; do not guess identity from retained output."""
    require(len(receipts) == 2, "distinct_live_receipts_not_demonstrated")
    require(receipts[0].observation_uuid != receipts[1].observation_uuid,
            "distinct_live_receipts_not_demonstrated")
    source = [receipt.candidate.events for receipt in receipts]
    groups = [Counter((event.title, event.start_utc_us) for event in rows) for rows in source]
    exact = [{(event.title, event.start_utc_us, event.end_utc_us) for event in rows} for rows in source]
    common = {key for key in exact[0] & exact[1] if all(group[key[:2]] == 1 for group in groups)}
    require(bool(common), "no_comparable_unchanged_events")

    def uids(feed):
        return {(row["title"], row["start_utc_us"], row["end_utc_us"]): row["uid"]
                for row in feed["events"] if row["status"] in {"present", "completed"}}

    first, second = uids(before), uids(after)
    require(all(key in first and key in second and first[key] == second[key] for key in common),
            "unchanged_event_uid_not_preserved")
    return len(common)


def run(args):
    # Validate before init/fetch. No mkdir, removal, reset, migration or repair.
    root = args.directory.expanduser().absolute()
    private_directory(root)
    require(root.name.startswith("otter-m3-live-"), "dedicated_acceptance_root_required")
    require(not any(root.iterdir()), "acceptance_root_not_empty")
    data, state = root / "data", root / ".m1-state"
    command("initialize", "init", "--directory", data)
    credentials = args.credentials_file.expanduser().absolute()
    fresh_args = ["fetch", "--directory", data, "--state-dir", state, "--credentials-file", credentials,
                  "--bootstrap-seconds", "180"]
    if args.decline_passkey:
        fresh_args.append("--decline-passkey")
    fresh, fresh_auth = fetch_result(command("fresh_fetch", *fresh_args, live=True), wet=False)
    first_sync = command("first_sync", "sync", "--directory", data)
    require(first_sync.get("processed_observations") == 1 and first_sync.get("generation") == 1,
            "first_observation_not_synchronized")
    first = checked_feed(command("first_feed", "events", "--directory", data), generation=1)
    wet, _ = fetch_result(command("wet_fetch", "fetch", "--directory", data, "--state-dir", state,
                                  "--bootstrap-seconds", "180", live=True), wet=True)
    require(fresh.get("observation_uuid") != wet.get("observation_uuid"), "distinct_live_receipts_not_demonstrated")
    second_sync = command("second_sync", "sync", "--directory", data)
    require(second_sync.get("processed_observations") == 1 and second_sync.get("generation") == 2,
            "second_observation_not_synchronized")
    second = checked_feed(command("second_feed", "events", "--directory", data), generation=2)
    status = command("sync_diagnostics", "sync-status", "--directory", data)
    require(status.get("latest_processed_ambiguous_rows") == 0 and status.get("observations_with_ambiguity") == 0,
            "live_matching_ambiguity")
    with Store(data) as store:
        receipts = store.eligible_observations()
    common_count = compare_unchanged(receipts, first, second)
    require([receipt.observation_uuid for receipt in receipts] ==
            [fresh.get("observation_uuid"), wet.get("observation_uuid")], "live_receipt_output_mismatch")
    repeated = command("repeat_sync", "sync", "--directory", data)
    require(repeated.get("processed_observations") == 0 and repeated.get("generation") == 2,
            "sync_not_idempotent")
    require(command("repeated_feed", "events", "--directory", data) == second, "repeated_feed_changed")
    command("integrity_check", "check", "--directory", data)
    backup = command("backup", "backup", "--directory", data)
    backup_name = backup["backup_name"]
    require(isinstance(backup_name, str) and Path(backup_name).name == backup_name
            and backup_name.startswith("snapshot-") and backup_name.endswith(".sqlite3"), "invalid_backup_result")
    backup_file = data / "backups" / backup_name
    command("verify_backup", "verify-backup", backup_file)
    restored = root / "restored"
    command("restore", "restore", backup_file, "--directory", restored)
    require(command("restored_feed", "events", "--directory", restored) == second, "restored_feed_changed")
    restored_sync = command("restored_sync", "sync", "--directory", restored)
    require(restored_sync.get("processed_observations") == 0 and restored_sync.get("generation") == 2,
            "restored_cursor_changed")
    command("restored_check", "check", "--directory", restored)
    return {"ok": True, "gate": "m3_live_fresh_wet", "live_observation_count": 2,
            "distinct_receipts": True, "strict_wet_reuse": True,
            "fresh_credential_attempted": fresh_auth["credential_attempted"],
            "fresh_credential_submission_observed": fresh_auth["credential_submission_observed"],
            "shared_content": receipts[0].content_id == receipts[1].content_id,
            "unchanged_events_checked": common_count, "unchanged_uids_preserved": True,
            "generation": second["generation"], "publishable_event_count": len(second["events"]),
            "repeated_sync_noop": True, "backup_restore_preserved_feed": True}


def main(argv=None):
    os.umask(0o077)
    try:
        cli = SafeParser(description=__doc__)
        cli.add_argument("--directory", type=Path, required=True, help="Existing empty private otter-m3-live-* directory")
        cli.add_argument("--credentials-file", type=Path, required=True)
        cli.add_argument("--decline-passkey", action="store_true")
        result = run(cli.parse_args(argv))
        code = 0
    except AcceptanceError as error:
        result = {"ok": False, "gate": "m3_live_fresh_wet", "reason": error.reason,
                  "step": error.step, "child_exit_code": error.child_exit_code, "detail": error.detail}
        code = 1
    except StorageError as error:
        result = {"ok": False, "gate": "m3_live_fresh_wet",
                  "reason": error.reason if error.reason in STORAGE_REASONS else "acceptance_storage_failed"}
        code = 1
    except KeyboardInterrupt:
        result = {"ok": False, "gate": "m3_live_fresh_wet", "reason": "operator_interrupted"}
        code = 130
    except Exception:
        result = {"ok": False, "gate": "m3_live_fresh_wet", "reason": "unexpected_acceptance_error"}
        code = 1
    result["python_version"] = sys.version.split()[0]
    result["sqlite_version"] = sqlite3.sqlite_version
    result["os"] = platform.system()
    result["architecture"] = platform.machine()
    try:
        result["playwright_version"] = version("playwright")
    except PackageNotFoundError:
        result["playwright_version"] = "not_installed"
    print(json.dumps(result, separators=(",", ":")))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
