"""Issue #24: real-process locks, readers, SIGKILL and publication checkpoints.

These are process-crash tests, not claims about physical power-loss testing.
All data/output/profile locations are disposable and owner-private.
"""

import hashlib
import json
import os
import select
import stat
import subprocess
import sys
import threading
from datetime import timedelta
from unittest.mock import patch

import otter.calendar_export as export
from otter.calendar_export import CalendarExportError
from otter.event_query import read_ics_export_feed
from otter.icalendar_output import serialize_calendar, validate_calendar

from test_m3_sync import event
from test_m4_export import ExportFixture

CHILD = '''
import json,os,stat,sys
from pathlib import Path
import otter.calendar_export as export
directory,output=Path(sys.argv[1]),Path(sys.argv[2])
checkpoint=sys.argv[3]
def ready():
 print('READY',flush=True)
 sys.stdin.readline()
if checkpoint=='query':
 original=export.read_ics_export_feed
 def paused(*args,**kwargs):
  ready()
  return original(*args,**kwargs)
 export.read_ics_export_feed=paused
elif checkpoint=='write':
 original=export._write_bytes
 def paused(fd,data):
  middle=len(data)//2
  original(fd,data[:middle])
  ready()
  original(fd,data[middle:])
 export._write_bytes=paused
elif checkpoint=='replace':
 original=export.os.replace
 def paused(*args,**kwargs):
  ready()
  return original(*args,**kwargs)
 export.os.replace=paused
elif checkpoint=='after_replace':
 original=export.os.fsync
 parent=output.parent.stat()
 calls=0
 def paused(fd):
  global calls
  info=os.fstat(fd)
  if stat.S_ISDIR(info.st_mode) and (info.st_dev,info.st_ino)==(parent.st_dev,parent.st_ino):
   calls+=1
   if calls==2: ready()
  return original(fd)
 export.os.fsync=paused
result=export.export_calendar(directory,output)
print(json.dumps(result.safe_summary()),flush=True)
'''


class ExportConcurrencyTests(ExportFixture):
    def child(self, checkpoint, *, output=None):
        process = subprocess.Popen([sys.executable, "-c", CHILD, str(self.directory),
                                    str(self.output if output is None else output), checkpoint],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, bufsize=1)
        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                pipe.close()
        self.addCleanup(cleanup)
        readable, _, _ = select.select([process.stdout], [], [], 15)
        self.assertTrue(readable, "exporter checkpoint timed out")
        marker = process.stdout.readline().strip()
        if marker != "READY":
            process.wait(timeout=5)
            self.fail("exporter failed before checkpoint: " + process.stderr.read())
        return process

    def finish(self, process):
        output, errors = process.communicate("\n", timeout=20)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(errors, "")
        return json.loads(output)

    def test_lock_is_taken_before_snapshot_and_competing_export_cannot_read_database(self):
        before = self.baseline()
        child = self.child("query")
        # A newer generation commits while the first exporter holds the output
        # lock but has not read its snapshot. It must export this newer state.
        self.update()
        with patch.object(export, "read_ics_export_feed", side_effect=AssertionError("read before lock")):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_export_busy$"):
                self.publish()
        command = [sys.executable, "-m", "otter", "ics-export", "--directory", str(self.directory),
                   "--output", str(self.output)]
        busy = subprocess.run(command, capture_output=True, text=True, timeout=15)
        self.assertEqual(busy.returncode, 12, busy.stdout + busy.stderr)
        response = json.loads(busy.stdout)
        self.assertEqual(response["reason"], "calendar_export_busy")
        self.assertFalse(response["result"]["published"])
        self.assertEqual(self.target_state(), before)
        result = self.finish(child)
        self.assertEqual(result["generation"], 2)
        self.assertTrue(result["published"])
        self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")
        self.assertFalse(self.publish().changed)

    def test_different_destinations_can_export_independently(self):
        self.baseline()
        child = self.child("query")
        other = self.publication / "other.ics"
        result = export.export_calendar(self.directory, other)
        self.assertTrue(result.published)
        self.assertEqual(other.read_bytes(), self.output.read_bytes())
        self.assertFalse(self.finish(child)["changed"])

    def test_readers_see_only_complete_files_during_partial_staging_and_replacement(self):
        self.baseline()
        old = self.output.read_bytes()
        self.now += timedelta(seconds=1)
        self.live([event("PRIVATE-TITLE", room="Changed"),
                   *[event("Long Übung 🦦"*20, day=day) for day in range(1, 50)]])
        self.syncer.sync()
        new = serialize_calendar(read_ics_export_feed(self.directory))
        child = self.child("write")
        stage = self.stages()[0]
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((stage/"calendar.ics").stat().st_mode), 0o600)
        self.assertLess((stage/"calendar.ics").stat().st_size, len(new))
        self.assertEqual(self.output.read_bytes(), old)
        stop, read_ready = threading.Event(), threading.Event()
        observed, errors = set(), []
        def reader():
            try:
                while not stop.is_set():
                    observed.add(hashlib.sha256(self.output.read_bytes()).hexdigest())
                    read_ready.set()
            except BaseException as error:
                errors.append(error)
                read_ready.set()
        thread = threading.Thread(target=reader)
        with self.output.open("rb") as old_handle:
            thread.start()
            try:
                self.assertTrue(read_ready.wait(5))
                result = self.finish(child)
            finally:
                stop.set()
                thread.join(timeout=5)
            self.assertEqual(old_handle.read(), old)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertTrue(observed)
        self.assertTrue(observed <= {hashlib.sha256(old).hexdigest(), hashlib.sha256(new).hexdigest()})
        self.assertEqual(self.output.read_bytes(), new)
        self.assertEqual(result["event_count"], 50)

    def test_kill_before_rename_preserves_last_good_and_never_adopts_partial_remnants(self):
        before = self.baseline()
        self.update()
        child = self.child("write")
        orphan = self.stages()[0]
        partial = (orphan/"calendar.ics").read_bytes()
        child.kill()
        child.wait(timeout=5)
        self.assertEqual(self.target_state(), before)
        self.assertEqual(stat.S_IMODE(orphan.stat().st_mode), 0o700)
        result = self.publish()
        self.assertTrue(result.published)
        self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")
        self.assertEqual((orphan/"calendar.ics").read_bytes(), partial)
        self.assertNotEqual(self.output.read_bytes(), partial)

    def test_kill_after_rename_leaves_valid_complete_new_calendar_and_restart_is_noop(self):
        self.baseline()
        self.update()
        child = self.child("after_replace")
        value = validate_calendar(self.output.read_bytes())
        self.assertEqual(value.events[0].location, "Changed")
        child.kill()
        child.wait(timeout=5)
        before = self.target_state()
        result = self.publish()
        self.assertFalse(result.changed)
        self.assertEqual(self.target_state(), before)

    def test_kill_releases_persistent_lock_inode_without_unlinking_it(self):
        self.baseline()
        lock = self.publication / export._lock_name(self.output.name)
        inode = lock.stat().st_ino
        child = self.child("query")
        child.kill()
        child.wait(timeout=5)
        self.assertFalse(self.publish().changed)
        self.assertEqual(lock.stat().st_ino, inode)
