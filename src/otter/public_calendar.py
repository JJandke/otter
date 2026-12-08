"""M5 atomic public copy; private source/export remains private.

Callers hold the environment's pipeline lock and store.exclusive() until their
receipt is durable. Reuse M4's descriptor/path/read primitives, not its private
destination policy. No privileged operations or HTTP server.
"""

import hashlib
import os
import secrets
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from . import calendar_export as local
from .icalendar_output import validate_calendar

NAME = "calendar.ics"
MAX_BYTES = 64 * 1024 * 1024


class PublicationError(Exception):
    def __init__(self, reason, result=None):
        self.reason, self.result = reason, result
        super().__init__(reason)


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def version(info):
    return local._version(info)


@contextmanager
def public_directory(path, gid):
    with local._directory(Path(path), private=False) as fd:
        info = os.fstat(fd)
        if (info.st_uid != os.getuid() or info.st_gid != gid
                or stat.S_IMODE(info.st_mode) not in ({0o750, 0o2750} if sys.platform == "darwin" else {0o2750})):
            raise PublicationError("unsafe_public_directory")
        yield fd


def bound(path, fd, gid):
    with public_directory(path, gid) as current:
        if local._identity(os.fstat(current)) != local._identity(os.fstat(fd)):
            raise PublicationError("public_directory_changed")


def public_file(info, gid):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_gid != gid or stat.S_IMODE(info.st_mode) != 0o640
            or info.st_nlink != 1 or info.st_size > MAX_BYTES):
        raise PublicationError("unsafe_public_file")


def existing(fd, gid):
    try:
        stream = os.open(NAME, local.READ_FLAGS, dir_fd=fd)
    except FileNotFoundError:
        return None, None
    try:
        info = os.fstat(stream)
        public_file(info, gid)
        content = local._read(stream)
        after = os.stat(NAME, dir_fd=fd, follow_symlinks=False)
        public_file(after, gid)
        if version(info) != version(after):
            raise PublicationError("public_output_changed")
        return content, version(after)
    finally:
        os.close(stream)


def snapshot(path, gid):
    with public_directory(path, gid) as fd:
        return existing(fd, gid)


def _write_bytes(fd, content):
    local._write_bytes(fd, content)


def publish(path, gid, content, *, expected_state, allow_empty):
    """Complete old/new bytes; truthful result across rename/fsync interruptions."""
    progress = {}
    try:
        return _publish(path, gid, content, expected_state=expected_state,
                        allow_empty=allow_empty, progress=progress)
    except BaseException as error:
        if isinstance(error, PublicationError) and error.result is not None:
            raise
        if progress.get("attempted"):
            result = dict(progress["result"])
            result["durability"] = "uncertain" if result["published"] else "unknown"
            raise PublicationError("public_commit_uncertain", result) from None
        raise


def _publish(path, gid, content, *, expected_state, allow_empty, progress):
    if len(content) > MAX_BYTES:
        raise PublicationError("public_input_too_large")
    validate_calendar(content, allow_empty=allow_empty)
    result = {"sha256": sha256(content), "byte_count": len(content),
              "published": False, "changed": False, "durability": "unchanged",
              "cleanup_pending": False}
    progress["result"] = result
    stage_name = stage_fd = staged_inode = None
    attempted = False
    with public_directory(path, gid) as fd:
        previous, before = existing(fd, gid)
        if before != expected_state:
            raise PublicationError("public_output_changed")
        os.fsync(fd)  # Also reconcile durability of a previous uncertain rename.
        if previous == content:
            bound(path, fd, gid)
            return result
        try:
            stage_name = ".otter-public-stage-" + secrets.token_hex(16)
            os.mkdir(stage_name, 0o700, dir_fd=fd)
            stage_fd = os.open(stage_name, local.DIRECTORY_FLAGS, dir_fd=fd)
            # Linux mkdir inherits the setgid bit and web group. Do not chmod
            # that bit back on: the owner need not be a member of www-data.
            # Darwin inherits the parent's group without a directory setgid bit.
            info = os.fstat(stage_fd)
            if (info.st_uid != os.getuid() or info.st_gid != gid
                    or info.st_dev != os.fstat(fd).st_dev
                    or stat.S_IMODE(info.st_mode) not in ({0o700, 0o2700} if sys.platform == "darwin" else {0o2700})):
                raise PublicationError("unsafe_public_staging")
            stream = os.open(NAME, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                             0o600, dir_fd=stage_fd)
            try:
                staged_inode = local._identity(os.fstat(stream))
                if os.fstat(stream).st_gid != gid:
                    raise PublicationError("unsafe_public_staging")
                _write_bytes(stream, content)
                os.lseek(stream, 0, os.SEEK_SET)
                actual = local._read(stream)
                if actual != content:
                    raise PublicationError("public_staging_mismatch")
                validate_calendar(actual, allow_empty=allow_empty)
                os.fchmod(stream, 0o640)
                os.fsync(stream)
                public_file(os.fstat(stream), gid)
            finally:
                os.close(stream)
            os.fsync(stage_fd)
            bound(path, fd, gid)
            if existing(fd, gid)[1] != before:
                raise PublicationError("public_output_changed")
            attempted = True
            progress["attempted"] = True
            os.replace(NAME, NAME, src_dir_fd=stage_fd, dst_dir_fd=fd)
            result.update(published=True, changed=True, durability="uncertain")
            os.fsync(fd)
            bound(path, fd, gid)
            if existing(fd, gid)[0] != content:
                raise PublicationError("public_output_changed")
            result["durability"] = "synced"
        except BaseException:
            if attempted:
                committed = local._publication_state(fd, NAME, staged_inode)
                result.update(published=committed, changed=committed,
                              durability="uncertain" if committed else "unknown" if committed is None else "not_committed")
                raise PublicationError("public_commit_uncertain", result) from None
            raise
        finally:
            try:
                result["cleanup_pending"] = local._cleanup(fd, stage_name, stage_fd, staged_inode)
            finally:
                if stage_fd is not None:
                    os.close(stage_fd)
    return result
