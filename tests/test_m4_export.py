"""Issue #24: atomic local publication, permissions and injected failures."""

import errno
import hashlib
import os
import stat
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import otter.calendar_export as export
from otter._store_files import DATABASE, StorageError
from otter.calendar_export import CalendarExportError, calendar_file_status, export_calendar
from otter.calendar_projection import CalendarProjectionError
from otter.icalendar_output import CalendarSerializationError, validate_calendar
from otter.storage import initialize_store
from provadis_m1.errors import NetworkError

from test_m3_sync import SyncFixture, event


class ExportFixture(SyncFixture):
    def setUp(self):
        super().setUp()
        self.publication = self.root / "publication"
        self.publication.mkdir(mode=0o700)
        self.output = self.publication / "calendar.ics"

    def publish(self, **kwargs):
        return export_calendar(self.directory, self.output, **kwargs)

    def baseline(self):
        self.live([event("PRIVATE-TITLE", room="PRIVATE-ROOM")])
        self.syncer.sync()
        self.publish()
        return self.target_state()

    def update(self):
        self.now += timedelta(seconds=1)
        self.live([event("PRIVATE-TITLE", room="Changed")])
        self.syncer.sync()

    def target_state(self):
        info = self.output.stat()
        return self.output.read_bytes(), info.st_ino, info.st_mtime_ns, stat.S_IMODE(info.st_mode)

    def stages(self):
        return sorted(self.publication.glob(".otter-ics-stage-*"))


class AtomicExportTests(ExportFixture):
    def test_first_export_noop_and_unchanged_new_generation_preserve_file_identity(self):
        self.live()
        self.syncer.sync()
        first = self.publish(expected_generation=1)
        self.assertTrue(first.published)
        self.assertEqual((first.generation, first.event_count, first.durability), (1, 1, "synced"))
        before = self.target_state()
        lock = self.publication / export._lock_name(self.output.name)
        lock_inode = lock.stat().st_ino
        second = self.publish()
        self.assertFalse(second.changed)
        self.assertFalse(second.published)
        self.assertEqual(self.target_state(), before)
        self.now += timedelta(seconds=1)
        self.live()
        self.syncer.sync()
        third = self.publish()
        self.assertEqual(third.generation, 2)
        self.assertFalse(third.changed)
        self.assertEqual(self.target_state(), before)
        self.assertEqual(lock.stat().st_ino, lock_inode)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
        self.assertEqual(self.stages(), [])

    def test_changed_event_replaces_file_with_complete_valid_new_content(self):
        before = self.baseline()
        self.update()
        result = self.publish(expected_generation=2)
        self.assertTrue(result.changed and result.published)
        self.assertNotEqual(self.output.stat().st_ino, before[1])
        self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")
        self.assertEqual(result.byte_count, self.output.stat().st_size)
        self.assertFalse(result.cleanup_pending)

    def test_read_only_database_files_and_contents_are_not_modified(self):
        self.live()
        self.syncer.sync()
        self.store.close()
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.directory.iterdir()}
        self.publish()
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.directory.iterdir()}, before)

    def test_uninitialized_missing_and_pending_store_are_not_empty_calendar(self):
        with self.assertRaisesRegex(CalendarProjectionError, "^calendar_not_initialized$"):
            self.publish()
        self.assertFalse(self.output.exists())
        self.live()
        with self.assertRaisesRegex(CalendarProjectionError, "^calendar_not_initialized$"):
            self.publish()
        self.syncer.sync()
        before = self.target_after_publish()
        self.now += timedelta(seconds=1)
        self.live([event(room="Pending")])
        with self.assertRaisesRegex(CalendarProjectionError, "^calendar_sync_pending$"):
            self.publish()
        self.assertEqual(self.target_state(), before)
        self.store.close()
        (self.directory / DATABASE).unlink()
        with self.assertRaises(StorageError):
            self.publish()
        self.assertFalse((self.directory / DATABASE).exists())
        self.assertEqual(self.target_state(), before)

    def target_after_publish(self):
        self.publish()
        return self.target_state()

    def test_confirmed_empty_is_explicit_valid_exception_after_sync(self):
        self.empty()
        self.syncer.sync()
        result = self.publish(expected_generation=1)
        self.assertEqual((result.event_count, result.generation), (0, 1))
        self.assertEqual(result.safe_summary()["warning"], "empty_calendar_exception")
        with self.assertRaises(CalendarSerializationError):
            calendar_file_status(self.output)
        status = calendar_file_status(self.output, allow_empty=True, inspect=True)
        self.assertFalse(status["strict_rfc5545"])
        self.assertIsNone(status["start_utc_min"])
        self.assertEqual(validate_calendar(self.output.read_bytes(), allow_empty=True).events, ())

    def test_expected_generation_mismatch_and_invalid_values_keep_last_good(self):
        before = self.baseline()
        for value in (0, -1, True, "1", 2):
            with self.subTest(value=value), self.assertRaises(CalendarProjectionError):
                self.publish(expected_generation=value)
            self.assertEqual(self.target_state(), before)

    def test_fractional_lecture_instants_preserve_previous_valid_calendar(self):
        before = self.baseline()
        self.now += timedelta(seconds=1)
        source = event("PRIVATE-TITLE", room="Changed")
        self.live([replace(source, end_utc_us=source.end_utc_us+1)])
        self.syncer.sync()
        with self.assertRaisesRegex(CalendarProjectionError, "^fractional_calendar_time$"):
            self.publish()
        self.assertEqual(self.target_state(), before)

    def test_database_serialization_and_prevalidation_failures_keep_last_good(self):
        before = self.baseline()
        self.update()
        faults = (("read_ics_export_feed", StorageError("store_integrity_failed")),
                  ("serialize_calendar", CalendarSerializationError("calendar_serialization_failed")),
                  ("validate_calendar", CalendarSerializationError("invalid_calendar_wire")))
        for name, error in faults:
            with self.subTest(name=name), patch.object(export, name, side_effect=error):
                with self.assertRaises(type(error)):
                    self.publish()
            self.assertEqual(self.target_state(), before)
            self.assertFalse(self.stages())

    def test_partial_enospc_write_is_private_cleaned_and_keeps_last_good(self):
        before = self.baseline()
        self.update()
        def partial(fd, content):
            os.write(fd, content[:17])
            self.assertEqual(stat.S_IMODE(os.fstat(fd).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.stages()[0].stat().st_mode), 0o700)
            raise OSError(errno.ENOSPC, "PRIVATE-ERROR-CANARY")
        with patch.object(export, "_write_bytes", side_effect=partial):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_io_failed$"):
                self.publish()
        self.assertEqual(self.target_state(), before)
        self.assertFalse(self.stages())

    def test_short_writes_are_completed_and_zero_writes_fail_safely(self):
        before = self.baseline()
        self.update()
        with patch.object(export.os, "write", return_value=0):
            with self.assertRaises(CalendarExportError):
                self.publish()
        self.assertEqual(self.target_state(), before)
        original = os.write
        with patch.object(export.os, "write", side_effect=lambda fd, data: original(fd, data[:13])):
            self.assertTrue(self.publish().published)
        self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")

    def test_staged_readback_mismatch_or_validation_failure_keeps_old_file(self):
        before = self.baseline()
        self.update()
        original = export._write_bytes
        def corrupt(fd, data):
            original(fd, data[:-1])
        with patch.object(export, "_write_bytes", side_effect=corrupt):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_staging_mismatch$"):
                self.publish()
        self.assertEqual(self.target_state(), before)
        validate = export.validate_calendar
        calls = 0
        def failed_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise CalendarSerializationError("calendar_content_mismatch")
            return validate(*args, **kwargs)
        with patch.object(export, "validate_calendar", side_effect=failed_second):
            with self.assertRaises(CalendarSerializationError):
                self.publish()
        self.assertEqual(self.target_state(), before)
        self.assertFalse(self.stages())

    def test_fsync_failures_before_commit_preserve_old_after_commit_report_publication(self):
        before = self.baseline()
        self.update()
        original = os.fsync
        for failure_call in (1, 2, 3, 4):
            calls = 0
            def failing(fd):
                nonlocal calls
                calls += 1
                if calls == failure_call:
                    raise OSError("PRIVATE-FSYNC-CANARY")
                return original(fd)
            with self.subTest(checkpoint=failure_call), patch.object(export.os, "fsync", side_effect=failing):
                with self.assertRaises(CalendarExportError) as raised:
                    self.publish()
            if failure_call < 4:
                self.assertEqual(self.target_state(), before)
            else:
                self.assertEqual(raised.exception.reason, "published_durability_uncertain")
                self.assertTrue(raised.exception.result.published)
                self.assertEqual(raised.exception.result.durability, "uncertain")
                self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")

    def test_rename_failure_before_and_after_actual_replacement_are_distinguished(self):
        before = self.baseline()
        self.update()
        with patch.object(export.os, "replace", side_effect=OSError("PRIVATE-RENAME")):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_io_failed$"):
                self.publish()
        self.assertEqual(self.target_state(), before)
        original = os.replace
        def after(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("PRIVATE-AFTER-RENAME")
        with patch.object(export.os, "replace", side_effect=after):
            with self.assertRaisesRegex(CalendarExportError, "^published_durability_uncertain$") as raised:
                self.publish()
        self.assertTrue(raised.exception.result.published)
        validate_calendar(self.output.read_bytes())

    def test_interruption_before_commit_cleans_staging_and_keeps_old(self):
        before = self.baseline()
        self.update()
        with patch.object(export, "_write_bytes", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.publish()
        self.assertEqual(self.target_state(), before)
        self.assertFalse(self.stages())

    def test_unknown_postrename_observation_is_not_reported_as_old_file_preserved(self):
        self.baseline()
        self.update()
        original = os.replace
        def after(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("after")
        with patch.object(export.os, "replace", side_effect=after), \
                patch.object(export, "_publication_state", return_value=None):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_publication_unknown$") as raised:
                self.publish()
        self.assertIsNone(raised.exception.result.published)
        self.assertIsNone(raised.exception.result.changed)
        validate_calendar(self.output.read_bytes())

    def test_cleanup_failure_retains_private_remnant_without_undoing_publication(self):
        self.baseline()
        self.update()
        with patch.object(export.os, "rmdir", side_effect=OSError("cleanup")):
            result = self.publish()
        self.assertTrue(result.published and result.cleanup_pending)
        self.assertEqual(result.durability, "synced")
        leftover = self.stages()[0]
        self.assertEqual(stat.S_IMODE(leftover.stat().st_mode), 0o700)
        self.assertFalse(self.publish().changed)
        self.assertTrue(leftover.exists())

    def test_changed_destination_before_rename_is_not_silently_overwritten(self):
        self.baseline()
        self.update()
        original = export._write_bytes
        external = b"explicitly changed by another writer"
        def changed(fd, data):
            original(fd, data)
            self.output.write_bytes(external)
        with patch.object(export, "_write_bytes", side_effect=changed):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_output_changed$"):
                self.publish()
        self.assertEqual(self.output.read_bytes(), external)

    def test_permissive_caller_umask_does_not_expose_files(self):
        self.live()
        self.syncer.sync()
        old = os.umask(0)
        try:
            self.publish()
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.publication/export._lock_name(self.output.name)).stat().st_mode), 0o600)

    def test_interruption_during_postcommit_finalization_still_reports_publication(self):
        self.baseline()
        self.update()
        descriptors = set(os.listdir("/dev/fd"))
        with patch.object(export, "_cleanup", side_effect=KeyboardInterrupt()):
            with self.assertRaisesRegex(CalendarExportError, "^published_durability_uncertain$") as raised:
                self.publish()
        self.assertTrue(raised.exception.result.published)
        self.assertTrue(raised.exception.result.cleanup_pending)
        self.assertEqual(validate_calendar(self.output.read_bytes()).events[0].location, "Changed")
        self.assertEqual(set(os.listdir("/dev/fd")), descriptors)

    def test_staged_file_permission_failure_keeps_old_and_removes_own_file(self):
        before = self.baseline()
        self.update()
        original = os.fchmod
        def fail_file(fd, mode):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("permission failure")
            return original(fd, mode)
        with patch.object(export.os, "fchmod", side_effect=fail_file):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_io_failed$"):
                self.publish()
        self.assertEqual(self.target_state(), before)
        self.assertFalse(self.stages())

    def test_failed_or_held_source_does_not_replace_published_calendar_with_empty(self):
        before = self.baseline()
        self.assertEqual(self.live([]).status, "suspicious")
        def failed():
            raise NetworkError("synthetic_failure")
        self.ingestion.fetch(failed)
        self.assertFalse(self.publish().changed)  # Deliberate offline export of existing ready state.
        self.assertEqual(self.target_state(), before)


class ExportPathTests(ExportFixture):
    def test_group_writable_ancestor_is_rejected_even_with_private_final_directory(self):
        self.live()
        self.syncer.sync()
        ancestor = self.root / "untrusted"
        ancestor.mkdir(mode=0o700)
        ancestor.chmod(0o777)
        target = ancestor / "private"
        target.mkdir(mode=0o700)
        with self.assertRaisesRegex(CalendarExportError, "^unsafe_calendar_directory$"):
            export_calendar(self.directory, target/"calendar.ics")
        self.assertEqual(list(target.iterdir()), [])

    def test_missing_or_nonprivate_output_directory_is_not_created_or_repaired(self):
        self.live()
        self.syncer.sync()
        missing = self.root / "absent" / "calendar.ics"
        with self.assertRaises(CalendarExportError):
            export_calendar(self.directory, missing)
        self.assertFalse(missing.parent.exists())
        self.publication.chmod(0o755)
        with self.assertRaisesRegex(CalendarExportError, "^unsafe_calendar_directory$"):
            self.publish()
        self.assertEqual(stat.S_IMODE(self.publication.stat().st_mode), 0o755)

    def test_symlink_file_directory_and_ancestor_are_never_followed(self):
        self.live()
        self.syncer.sync()
        victim = self.root / "victim.ics"
        victim.write_bytes(b"VICTIM")
        self.output.symlink_to(victim)
        with self.assertRaises(CalendarExportError):
            self.publish()
        self.assertEqual(victim.read_bytes(), b"VICTIM")
        alias = self.root / "alias"
        alias.symlink_to(self.publication, target_is_directory=True)
        with self.assertRaises(CalendarExportError):
            export_calendar(self.directory, alias / "new.ics")
        self.assertFalse((self.publication / "new.ics").exists())

    def test_hardlinked_or_nonprivate_target_is_rejected_without_chmod(self):
        before = self.baseline()
        self.update()
        link = self.publication / "linked.ics"
        os.link(self.output, link)
        with self.assertRaisesRegex(CalendarExportError, "^unsafe_calendar_file$"):
            self.publish()
        self.assertEqual(self.output.read_bytes(), before[0])
        link.unlink()
        self.output.chmod(0o644)
        with self.assertRaisesRegex(CalendarExportError, "^unsafe_calendar_file$"):
            self.publish()
        self.assertEqual(stat.S_IMODE(self.output.stat().st_mode), 0o644)

    def test_fifo_target_and_unsafe_lock_do_not_block_or_publish(self):
        self.live()
        self.syncer.sync()
        os.mkfifo(self.output, 0o600)
        with self.assertRaises(CalendarExportError):
            self.publish()
        self.output.unlink()
        lock = self.publication / export._lock_name(self.output.name)
        lock.unlink()
        lock.symlink_to(self.directory / DATABASE)
        before = (self.directory / DATABASE).read_bytes()
        with self.assertRaises(CalendarExportError):
            self.publish()
        self.assertEqual((self.directory / DATABASE).read_bytes(), before)
        self.assertFalse(self.output.exists())

    def test_output_must_be_separate_from_any_store_and_protected_profiles(self):
        self.live()
        self.syncer.sync()
        before = set(self.directory.iterdir())
        for output in (self.directory/"calendar.ics", self.root/"calendar.ics",
                       self.root/"profiles"/"calendar.ics",
                       Path("/home/ubuntu/provadis_timetable/calendar.ics"),
                       self.publication/"wrong.txt", self.publication/".hidden.ics",
                       self.publication/".."/"calendar.ics"):
            with self.subTest(path_kind=output.name), self.assertRaises(CalendarExportError):
                export_calendar(self.directory, output)
        other = self.root / "another-store"
        initialize_store(other)
        entries = set(other.iterdir())
        with self.assertRaises(CalendarExportError):
            export_calendar(self.directory, other/"calendar.ics")
        self.assertEqual(set(other.iterdir()), entries)
        self.assertEqual(set(self.directory.iterdir()), before)

    def test_inspection_is_private_and_accepts_readable_nonwritable_input(self):
        self.baseline()
        self.output.chmod(0o644)
        result = calendar_file_status(self.output, inspect=True)
        self.assertEqual(result["event_count"], 1)
        self.assertIn("+00:00", result["start_utc_min"])
        text = str(result)
        for secret in ("PRIVATE-TITLE", "PRIVATE-ROOM", str(self.root), "@otter.invalid"):
            self.assertNotIn(secret, text)

    def test_input_modified_while_reading_is_rejected(self):
        self.baseline()
        original = os.read
        modified = False
        def changed(fd, size):
            nonlocal modified
            data = original(fd, size)
            if not modified:
                modified = True
                with self.output.open("ab") as file:
                    file.write(b"changed")
            return data
        with patch.object(export.os, "read", side_effect=changed):
            with self.assertRaisesRegex(CalendarExportError, "^calendar_input_changed$"):
                calendar_file_status(self.output)

    def test_inspection_reads_complete_old_inode_during_atomic_replacement(self):
        for checkpoint in ("fstat", "read"):
            with self.subTest(checkpoint=checkpoint):
                before = self.baseline()[0]
                old_inode = export._identity(self.output.stat())
                self.update()
                updated = export.serialize_calendar(export.read_ics_export_feed(self.directory))
                prepared = self.publication / "next.ics"
                prepared.write_bytes(updated)
                prepared.chmod(0o600)
                original, fstat = getattr(os, checkpoint), os.fstat
                swapped = False
                def replacing(fd, *args):
                    nonlocal swapped
                    value = original(fd, *args)
                    if not swapped and export._identity(fstat(fd)) == old_inode:
                        swapped = True
                        os.replace(prepared, self.output)
                        if checkpoint == "fstat":
                            value = fstat(fd)
                    return value
                with patch.object(export.os, checkpoint, side_effect=replacing):
                    result = calendar_file_status(self.output)
                self.assertEqual(result["sha256"], hashlib.sha256(before).hexdigest())
                self.assertEqual(self.output.read_bytes(), updated)
