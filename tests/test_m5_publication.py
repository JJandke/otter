"""M5 publisher file attacks, commit points, process kills and HTTP-like readers."""

import errno
import json
import os
import select
import stat
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import otter.pipeline as pipeline
import otter.public_calendar as public
from otter.event_query import read_ics_export_feed
from otter.icalendar_output import serialize_calendar, validate_calendar
from otter.storage import Store
from otter.ingestion import IngestionService
from test_m3_sync import event
from test_m5_pipeline import PipelineFixture, PROJECT

CHILD = r'''
import sys,os,stat,json
from pathlib import Path
from datetime import timedelta
import otter.pipeline as pipeline
import otter.public_calendar as public
from test_m5_pipeline import synthetic,NOW,event
root,checkpoint=Path(sys.argv[1]),sys.argv[2]
options=pipeline.PipelineOptions(root/'data',root/'runtime/.m1-state',root/'export/calendar.ics',
 root/'public',root/'control',os.getgid())
def ready():
 print('READY',flush=True)
 sys.stdin.readline()
if checkpoint=='write':
 original=public._write_bytes
 def paused(fd,content):
  original(fd,content[:len(content)//2]); ready(); original(fd,content[len(content)//2:])
 public._write_bytes=paused
elif checkpoint=='after_replace':
 original=public.os.replace
 def paused(*a,**kw):
  result=original(*a,**kw)
  if a==(public.NAME,public.NAME) and os.fstat(kw['dst_dir_fd']).st_ino==(root/'public').stat().st_ino:
   ready()
  return result
 public.os.replace=paused
elif checkpoint=='receipt':
 original=pipeline._save
 def paused(fd,name,value):
  if name==pipeline.SUCCESS: ready()
  return original(fd,name,value)
 pipeline._save=paused
result,_=synthetic(options,[event('Übung',room='A102')],NOW+timedelta(seconds=10))
print(json.dumps(result),flush=True)
'''


class PublicationTests(PipelineFixture):
    def candidate(self):
        return self.options.private_output.read_bytes()

    def promote(self, content=None, *, state=None, empty=False):
        if state is None:
            state = public.snapshot(self.web, os.getgid())[1]
        return public.publish(self.web, os.getgid(), self.candidate() if content is None else content,
                              expected_state=state, allow_empty=empty)

    def child(self, checkpoint):
        env = dict(os.environ, PYTHONPATH=str(PROJECT/"src")+os.pathsep+str(PROJECT/"tests"),
                   PYTHONDONTWRITEBYTECODE="1")
        process = subprocess.Popen([sys.executable, "-c", CHILD, str(self.root), checkpoint],
            env=env, cwd=PROJECT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1)
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        self.addCleanup(cleanup)
        ready, _, _ = select.select([process.stdout], [], [], 15)
        self.assertTrue(ready, "M5 checkpoint timeout")
        if process.stdout.readline().strip() != "READY":
            process.wait(timeout=5)
            self.fail("M5 child failed before checkpoint: " + process.stderr.read())
        return process

    def finish(self, process):
        out, err = process.communicate("\n", timeout=20)
        self.assertEqual(process.returncode, 0, out + err)
        self.assertEqual(err, "")
        result = json.loads(out)
        self.assertTrue(result["ok"], result)
        return result

    def test_public_symlink_hardlink_fifo_and_wrong_mode_are_never_adopted(self):
        before = self.baseline()
        self.output.unlink()
        target = self.root/"other"
        target.write_bytes(before[0])
        target.chmod(0o640)
        for kind in ("symlink", "hardlink", "fifo", "mode"):
            if kind == "symlink": self.output.symlink_to(target)
            elif kind == "hardlink": os.link(target, self.output)
            elif kind == "fifo": os.mkfifo(self.output, 0o640)
            else:
                self.output.write_bytes(before[0]); self.output.chmod(0o600)
            with self.assertRaises((public.PublicationError, OSError)):
                public.snapshot(self.web, os.getgid())
            self.output.unlink()
        self.assertEqual(target.read_bytes(), before[0])

    def test_public_directory_symlink_and_insecure_mode_are_rejected(self):
        self.baseline()
        link = self.root/"public-link"
        link.symlink_to(self.web)
        with self.assertRaises(Exception):
            public.snapshot(link, os.getgid())
        self.web.chmod(0o2770)
        with self.assertRaises((public.PublicationError, pipeline.local.CalendarExportError)):
            public.snapshot(self.web, os.getgid())

    def test_source_links_and_credential_in_public_directory_fail_before_fetch(self):
        self.baseline()
        source = self.options.private_output
        source.unlink()
        source.symlink_to(self.output)
        result, _ = self.cycle([event("Übung", room="A102")])
        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "private_export")
        result = pipeline.run_pipeline(replace(self.options, credentials_file=self.web/"secrets.env"))
        self.assertEqual(result["reason"], "credentials_must_be_separate")

    def test_public_substitution_between_snapshot_and_publish_is_not_overwritten(self):
        self.baseline()
        expected = public.snapshot(self.web, os.getgid())[1]
        raw = self.output.read_bytes()
        self.output.unlink()
        self.output.write_bytes(raw)
        self.output.chmod(0o640)
        with self.assertRaisesRegex(public.PublicationError, "public_output_changed"):
            self.promote(state=expected)

    def test_stage_validation_and_file_fsync_failure_leave_public_bytes_unchanged(self):
        before = self.baseline()
        content = before[0].replace(b"A101", b"A102")
        original = public.os.fsync
        def fail_file(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.ENOSPC, "synthetic full disk")
            return original(fd)
        for fault in (patch.object(public, "_write_bytes", side_effect=lambda fd, data: os.write(fd, b"bad")),
                      patch.object(public.os, "fsync", fail_file)):
            with fault, self.assertRaises(Exception):
                self.promote(content)
            self.assertEqual(self.state(), before)

    def test_directory_fsync_after_rename_reports_new_bytes_and_uncertainty(self):
        before = self.baseline()
        new = before[0].replace(b"A101", b"A102")
        original = public.os.fsync
        calls = 0
        def fail_parent(fd):
            nonlocal calls
            if os.fstat(fd).st_ino == self.web.stat().st_ino:
                calls += 1
                if calls == 2: raise OSError("SYNTHETIC FSYNC")
            return original(fd)
        with patch.object(public.os, "fsync", fail_parent):
            with self.assertRaises(public.PublicationError) as caught:
                self.promote(new)
        self.assertTrue(caught.exception.result["published"])
        self.assertEqual(caught.exception.result["durability"], "uncertain")
        self.assertEqual(self.output.read_bytes(), new)

    def test_rename_error_before_commit_reports_false_and_keeps_old_bytes(self):
        before = self.baseline()
        with patch.object(public.os, "replace", side_effect=OSError("SYNTHETIC RENAME")):
            with self.assertRaises(public.PublicationError) as caught:
                self.promote(before[0].replace(b"A101", b"A102"))
        self.assertFalse(caught.exception.result["published"])
        self.assertEqual(self.state(), before)

    def test_empty_profile_requires_explicit_opt_in_and_is_not_a_dummy_event(self):
        self.baseline()
        # Obtain the actual accepted M4 empty representation, not a hand-written ICS.
        from otter.ingestion import CapturedSnapshot
        from otter.models import SnapshotCandidate
        self.now += timedelta(seconds=1)
        # A separate explicitly empty store, never an empty-source bypass in
        # the unattended pipeline. M2 still quarantines every empty fetch.
        from otter.storage import initialize_store
        from otter.synchronization import SynchronizationService
        empty = self.root/"empty-data"
        initialize_store(empty)
        with Store(empty) as store:
            service = IngestionService(store, clock=lambda: self.now)
            observation = service.fetch(lambda: CapturedSnapshot(SnapshotCandidate(()), self.now))
            service.approve(observation.observation_uuid, expected_baseline_attempt_no=None, reason="confirmed_empty")
            SynchronizationService(store).sync()
        content = serialize_calendar(read_ics_export_feed(empty))
        self.assertNotIn(b"BEGIN:VEVENT", content)
        with self.assertRaises(Exception): self.promote(content)
        result = self.promote(content, empty=True)
        self.assertTrue(result["published"])
        self.assertEqual(validate_calendar(self.output.read_bytes(), allow_empty=True).events, ())

    def test_partial_staging_is_private_and_readers_see_only_complete_old_or_new(self):
        before = self.baseline()
        child = self.child("write")
        stage = next(self.web.glob(".otter-public-stage-*"))
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode) & 0o777, 0o700)
        self.assertEqual(stat.S_IMODE((stage/public.NAME).stat().st_mode), 0o600)
        self.assertEqual(self.state(), before)
        stop, ready = threading.Event(), threading.Event()
        observed, errors = set(), []
        def reader():
            try:
                while not stop.is_set():
                    observed.add(self.output.read_bytes()); ready.set()
            except BaseException as error:
                errors.append(error); ready.set()
        thread = threading.Thread(target=reader)
        with self.output.open("rb") as old_handle:
            thread.start()
            try:
                self.assertTrue(ready.wait(5))
                self.finish(child)
            finally:
                stop.set(); thread.join(timeout=5)
            self.assertEqual(old_handle.read(), before[0])
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertTrue(observed)
        self.assertTrue(observed <= {before[0], self.output.read_bytes()})
        self.assertNotEqual(before[0], self.output.read_bytes())

    def test_sigkill_before_rename_never_publishes_or_adopts_orphan(self):
        before = self.baseline()
        child = self.child("write")
        orphan = next(self.web.glob(".otter-public-stage-*"))
        partial = (orphan/public.NAME).read_bytes()
        child.kill(); child.wait(timeout=5)
        self.assertEqual(self.state(), before)
        result = self.reconcile()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reconciliation"], "not_committed")
        self.assertEqual((orphan/public.NAME).read_bytes(), partial)
        self.assertEqual(self.state(), before)

    def test_sigkill_after_rename_reconciles_exact_bytes_without_source_refresh(self):
        self.baseline()
        old = self.success()
        child = self.child("after_replace")
        new = self.output.read_bytes()
        source_time = self.pending()["source_received_at_utc_us"]
        child.kill(); child.wait(timeout=5)
        self.assertEqual(self.success(), old)
        result = self.reconcile()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["reconciliation"], "confirmed")
        self.assertEqual(self.success()["source_received_at_utc_us"], source_time)
        self.assertEqual(self.output.read_bytes(), new)

    def test_sigkill_after_durable_publication_before_receipt_is_recoverable(self):
        self.baseline()
        child = self.child("receipt")
        source_time = self.pending()["source_received_at_utc_us"]
        state = self.state()
        child.kill(); child.wait(timeout=5)
        self.assertTrue(self.reconcile()["ok"])
        self.assertEqual(self.state(), state)
        self.assertEqual(self.success()["source_received_at_utc_us"], source_time)

    def test_reconciliation_does_not_overwrite_unrecognized_public_bytes(self):
        self.baseline()
        child = self.child("write")
        child.kill(); child.wait(timeout=5)
        self.output.write_bytes(b"operator changed output")
        actual = self.output.read_bytes()
        result = self.reconcile()
        self.assertEqual(result["reason"], "public_reconciliation_required")
        self.assertEqual(self.output.read_bytes(), actual)
        self.assertTrue((self.options.control_directory/pipeline.PENDING).exists())
