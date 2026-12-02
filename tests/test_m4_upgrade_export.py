"""Issue #25 follow-up: old stores, initialization and preservation of real ICS.

Only old-schema construction and M1 transport/clock are controlled. Migration,
CLI, ingestion, readiness, synchronization, export and parsing are real. Accepted
live-origin test receipts do not prove access to the university or real clients.
"""

import contextlib
import io
import json
import os
from unittest.mock import patch
from uuid import uuid4

import otter.__main__ as cli
import test_auth_runner as runner
from otter import migrations
from otter._store_files import DATABASE
from otter.event_query import ICSExportFeed
from otter.icalendar_output import serialize_calendar
from otter.ingestion import CapturedSnapshot, IngestionService
from otter.m1_adapter import M1Provider
from otter.models import SnapshotCandidate
from otter.storage import Store, initialize_store

from m4_interop_fixtures import lecture
from test_m2_storage import seed_observation
from test_m3_acceptance import PERSONAL, body
from test_m3_sync import NOW, event
from test_m4_export import ExportFixture
from test_m4_interoperability import vobject_values


class UpgradeExportTests(ExportFixture):
    def invoke(self, command, *args, fetch=False):
        directory = [] if command in {"ics-validate", "ics-inspect"} else ["--directory", str(self.legacy)]
        argv = [command, *directory, *map(str, args)]
        output, errors = io.StringIO(), io.StringIO()
        previous = os.umask(0o077)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                if fetch:
                    harness = runner.RunnerTests()
                    with patch.dict(os.environ, {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}), \
                            patch.object(cli, "IngestionService", side_effect=lambda store, **kw:
                                         IngestionService(store, clock=lambda: NOW, **kw)), \
                            patch.object(cli, "M1Provider", side_effect=lambda *a, **kw:
                                         M1Provider(*a, clock=lambda: NOW, **kw)):
                        code = harness.invoke([runner.plan(runner.WET, "WetLogin")],
                            body=body([event("Accepted Übung", room="Raum A101")]),
                            operation=lambda: cli.main(argv))
                    harness.context.request.get.assert_called_once()
                    harness.context.close.assert_called_once()
                else:
                    code = cli.main(argv)
        finally:
            os.umask(previous)
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn(PERSONAL, output.getvalue())
        return code, json.loads(output.getvalue())

    def old_store(self, version, kind):
        checkout = self.root / f"otter-m2-{version}-{kind}"
        checkout.mkdir(mode=0o700)
        self.legacy = checkout / ".otter-data"
        original = migrations.MIGRATIONS
        with patch.object(migrations, "MIGRATIONS", original[:version]):
            initialize_store(self.legacy)
            with Store(self.legacy) as store:
                service = IngestionService(store, clock=lambda: NOW)
                if kind == "legacy-receiptless":
                    seed_observation(store)  # Deliberate pre-receipt schema fixture.
                elif kind == "import":
                    result = service.import_candidate(str(uuid4()), lambda: SnapshotCandidate(events=(event(),)))
                    self.assertEqual(result.status, "accepted")
                elif kind == "eligible-live":
                    result = service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(events=(event(),)), NOW))
                    self.assertTrue(result.eligible_for_sync)

    def seed_last_good(self):
        self.output.write_bytes(serialize_calendar(ICSExportFeed((lecture(summary="Previous valid calendar"),), 1)))
        self.output.chmod(0o600)
        return self.target_state()  # bytes, inode, nanosecond mtime, permissions

    def reject_and_preserve(self, previous, code, reason):
        before_db = (self.legacy / DATABASE).read_bytes()
        actual_code, response = self.invoke("ics-export", "--output", self.output)
        self.assertEqual((actual_code, response["reason"]), (code, reason))
        self.assertEqual(response["result"], {"published": False, "changed": False})
        self.assertEqual(self.target_state(), previous)
        self.assertEqual((self.legacy / DATABASE).read_bytes(), before_db)

    def test_migration_without_eligible_history_preserves_last_good_until_accepted_fetch_and_sync(self):
        for version, kind in ((1, "legacy-receiptless"), (3, "import"), (3, "empty")):
            with self.subTest(version=version, kind=kind):
                self.old_store(version, kind)
                previous = self.seed_last_good()
                self.reject_and_preserve(previous, 9, "schema_migration_required")
                self.assertEqual(self.invoke("migrate")[0], 0)
                self.reject_and_preserve(previous, 12, "calendar_not_initialized")
                code, status = self.invoke("sync-status")
                self.assertEqual(code, 0)
                self.assertEqual(status["result"]["generation"], 0)
                code, synced = self.invoke("sync")
                self.assertEqual(code, 0)
                self.assertFalse(synced["result"]["initialized"])
                self.assertEqual(synced["result"]["processed_observations"], 0)
                self.reject_and_preserve(previous, 12, "calendar_not_initialized")
                state = self.root / f"runtime-{version}-{kind}" / ".m1-state"
                code, fetched = self.invoke("fetch", "--state-dir", state, fetch=True)
                self.assertEqual(code, 0)
                observation = fetched["result"]["observation"]
                self.assertTrue(observation["eligible_for_sync"])
                self.assertEqual((observation["origin"], observation["status"]), ("live", "accepted"))
                self.reject_and_preserve(previous, 12, "calendar_not_initialized")
                code, synced = self.invoke("sync")
                self.assertEqual(code, 0)
                generation = synced["result"]["generation"]
                self.assertEqual(generation, 1)
                self.assertTrue(synced["result"]["caught_up"])
                code, exported = self.invoke("ics-export", "--output", self.output,
                                              "--expected-generation", generation)
                self.assertEqual(code, 0)
                self.assertTrue(exported["result"]["published"])
                self.assertEqual(exported["result"]["generation"], generation)
                self.assertNotEqual(self.output.read_bytes(), previous[0])
                self.assertEqual(vobject_values(self.output.read_bytes())[0][1], "Accepted Übung")
                self.assertNotIn(PERSONAL.encode(), self.output.read_bytes())
                self.assertNotIn(b"987654321", self.output.read_bytes())
                self.assertEqual(self.invoke("ics-validate", self.output)[0], 0)

    def test_retained_eligible_m2_receipts_can_initialize_by_sync_without_new_fetch(self):
        self.old_store(3, "eligible-live")
        previous = self.seed_last_good()
        self.reject_and_preserve(previous, 9, "schema_migration_required")
        self.assertEqual(self.invoke("migrate")[0], 0)
        self.reject_and_preserve(previous, 12, "calendar_not_initialized")
        code, result = self.invoke("sync")
        self.assertEqual(code, 0)
        self.assertTrue(result["result"]["initialized"])
        self.assertEqual(result["result"]["processed_observations"], 1)
        self.assertEqual(self.invoke("ics-export", "--output", self.output)[0], 0)
        self.assertEqual(vobject_values(self.output.read_bytes())[0][1], "Lecture")
