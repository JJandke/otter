"""Owner-private local ICS publication on macOS/Linux; no orchestration/hosting."""

import fcntl
import hashlib
import os
import secrets
import stat
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from ._store_files import FORBIDDEN
from .event_query import read_ics_export_feed
from .icalendar_output import serialize_calendar, validate_calendar

EXPORT_REASONS = frozenset({"unsafe_calendar_path", "unsafe_calendar_directory",
    "unsafe_calendar_file", "calendar_export_busy", "calendar_io_failed",
    "calendar_input_changed", "calendar_output_changed", "calendar_staging_mismatch",
    "published_durability_uncertain", "calendar_publication_unknown"})
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class CalendarExportError(Exception):
    """Fixed reason with optional safe publication result, never caller data."""

    def __init__(self, reason: str, result=None):
        self.reason, self.result = reason, result
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class CalendarExportResult:
    generation: int
    event_count: int
    byte_count: int
    sha256: str
    changed: bool | None = False
    published: bool | None = False
    durability: str = "unchanged"
    cleanup_pending: bool = False

    def safe_summary(self) -> dict:
        return {"generation": self.generation, "contract_version": 1,
                "projection_version": 1, "profile_version": 1,
                "event_count": self.event_count, "byte_count": self.byte_count,
                "sha256": self.sha256, "changed": self.changed, "published": self.published,
                "durability": self.durability, "cleanup_pending": self.cleanup_pending,
                "empty": self.event_count == 0, "strict_rfc5545": self.event_count != 0,
                "warning": "empty_calendar_exception" if self.event_count == 0 else None}


def _absolute(path: Path) -> Path:
    path = Path(path).expanduser()
    if ".." in path.parts or "\x00" in str(path):
        raise CalendarExportError("unsafe_calendar_path")
    return path.absolute()


def _protected(path: Path) -> None:
    if (set(path.parts) & (FORBIDDEN | {".otter-data", ".otter-backups"})
            or Path("/home/ubuntu/provadis_timetable") in (path, *path.parents)):
        raise CalendarExportError("unsafe_calendar_path")


@contextmanager
def _directory(path: Path, *, private: bool):
    """Anchor every component with a no-follow directory descriptor."""
    fd = os.open("/", DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            next_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            # Standard root-owned sticky temporary ancestors are allowed.
            if (info.st_uid not in {0, os.getuid()}
                    or mode & 0o022 and not (info.st_uid == 0 and mode & stat.S_ISVTX)):
                raise CalendarExportError("unsafe_calendar_directory")
            if private:
                for marker in (".owner", "otter.sqlite3"):
                    try:
                        os.stat(marker, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise CalendarExportError("unsafe_calendar_directory")
        info = os.fstat(fd)
        if private and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700):
            raise CalendarExportError("unsafe_calendar_directory")
        yield fd
    finally:
        os.close(fd)


def _file(info, *, private: bool) -> None:
    mode = stat.S_IMODE(info.st_mode)
    links = {1} if private else {0, 1}  # An opened input inode may be atomically unlinked.
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink not in links
            or (mode not in {0o400, 0o600} if private else mode & ~0o644 != 0)):
        raise CalendarExportError("unsafe_calendar_file")


def _identity(info) -> tuple:
    return info.st_dev, info.st_ino


def _version(info) -> tuple:
    return (*_identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _state(directory_fd: int, name: str):
    try:
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _file(info, private=True)
    return _version(info)


def _read(fd: int) -> bytes:
    before = os.fstat(fd)
    chunks, remaining = [], before.st_size + 1
    while remaining:
        block = os.read(fd, min(1024 * 1024, remaining))
        if not block:
            break
        chunks.append(block)
        remaining -= len(block)
    content = b"".join(chunks)
    after = os.fstat(fd)
    # Unlinking an open old inode during atomic replacement changes ctime/link
    # count, not its contents. Such a reader still owns a complete old snapshot.
    if (len(content) != before.st_size or _identity(before) != _identity(after)
            or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
        raise CalendarExportError("calendar_input_changed")
    return content


def _existing(directory_fd: int, name: str):
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=directory_fd)
    except FileNotFoundError:
        return None, None
    try:
        info = os.fstat(fd)
        _file(info, private=True)
        content = _read(fd)
        state = _version(info)
        if _state(directory_fd, name) != state:
            raise CalendarExportError("calendar_output_changed")
        return content, state
    finally:
        os.close(fd)


def _lock_name(name: str) -> str:
    return ".otter-ics-" + hashlib.sha256(name.encode("utf-8")).hexdigest() + ".lock"


@contextmanager
def _lock(directory_fd: int, name: str):
    lock_name = _lock_name(name)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    created = False
    try:
        fd = os.open(lock_name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory_fd)
    except FileExistsError:
        fd = os.open(lock_name, flags, dir_fd=directory_fd)
    else:
        created = True
    try:
        if created:
            os.fchmod(fd, 0o600)
        info = os.fstat(fd)
        _file(info, private=True)
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise CalendarExportError("unsafe_calendar_file")
        if _identity(info) != _identity(os.stat(lock_name, dir_fd=directory_fd, follow_symlinks=False)):
            raise CalendarExportError("unsafe_calendar_file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CalendarExportError("calendar_export_busy") from None
        yield
    finally:
        os.close(fd)  # Releases flock, never unlinks the shared lock inode.


def _write_bytes(fd: int, content: bytes) -> None:
    remaining = memoryview(content)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError("short local calendar write")
        remaining = remaining[written:]


def _stage(directory_fd: int) -> tuple[str, int]:
    for _ in range(10):
        name = ".otter-ics-stage-" + secrets.token_hex(16)
        try:
            os.mkdir(name, 0o700, dir_fd=directory_fd)
        except FileExistsError:
            continue
        fd = os.open(name, DIRECTORY_FLAGS, dir_fd=directory_fd)
        try:
            os.fchmod(fd, 0o700)
        except BaseException:
            os.close(fd)
            raise
        return name, fd
    raise OSError("calendar staging unavailable")


def _cleanup(directory_fd: int, name: str | None, stage_fd: int | None, inode) -> bool:
    """Remove only this invocation's identified entries. Unknown entries stay."""
    if stage_fd is None:
        return False
    pending = False
    try:
        if inode is not None:
            try:
                info = os.stat("calendar.ics", dir_fd=stage_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass  # Successful rename removed the source name.
            else:
                if _identity(info) != inode:
                    raise OSError("staging changed")
                os.unlink("calendar.ics", dir_fd=stage_fd)
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if _identity(info) != _identity(os.fstat(stage_fd)):
            raise OSError("staging changed")
        os.rmdir(name, dir_fd=directory_fd)
    except (OSError, KeyboardInterrupt):
        pending = True  # Private remnants are never adopted or auto-published.
    return pending


def _publication_state(directory_fd: int, name: str, staged_inode) -> bool | None:
    try:
        return _identity(os.stat(name, dir_fd=directory_fd, follow_symlinks=False)) == staged_inode
    except FileNotFoundError:
        return False
    except (OSError, KeyboardInterrupt):
        return None


def _publish(feed, directory_fd: int, name: str, progress: dict) -> CalendarExportResult:
    content = serialize_calendar(feed)
    validate_calendar(content, allow_empty=not feed.events, expected_events=feed.events)
    result = CalendarExportResult(feed.generation, len(feed.events), len(content), hashlib.sha256(content).hexdigest())
    progress["result"] = result
    previous, previous_state = _existing(directory_fd, name)
    if previous == content:
        return result
    stage_name = stage_fd = staged_inode = None
    attempted = False
    try:
        stage_name, stage_fd = _stage(directory_fd)
        fd = os.open("calendar.ics", os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=stage_fd)
        try:
            staged_inode = _identity(os.fstat(fd))
            os.fchmod(fd, 0o600)
            if os.fstat(fd).st_dev != os.fstat(directory_fd).st_dev:
                raise CalendarExportError("unsafe_calendar_directory")
            _write_bytes(fd, content)
            os.fsync(fd)
            os.lseek(fd, 0, os.SEEK_SET)
            staged = _read(fd)
            if staged != content:
                raise CalendarExportError("calendar_staging_mismatch")
            validate_calendar(staged, allow_empty=not feed.events, expected_events=feed.events)
        finally:
            os.close(fd)
        os.fsync(stage_fd)
        if _state(directory_fd, name) != previous_state:
            raise CalendarExportError("calendar_output_changed")
        attempted = True
        os.replace("calendar.ics", name, src_dir_fd=stage_fd, dst_dir_fd=directory_fd)
        progress["published"] = True
        os.fsync(directory_fd)
        result = replace(result, changed=True, published=True, durability="synced")
    except BaseException:
        if attempted:
            published = True if progress["published"] else _publication_state(directory_fd, name, staged_inode)
            if published is not False:
                reason = "published_durability_uncertain" if published else "calendar_publication_unknown"
                report = replace(result, changed=published, published=published,
                                 durability="uncertain" if published else "unknown")
                raise CalendarExportError(reason, report) from None
        raise
    finally:
        progress["cleanup_pending"] = True
        try:
            pending = _cleanup(directory_fd, stage_name, stage_fd, staged_inode)
        finally:
            if stage_fd is not None:
                os.close(stage_fd)
        progress["cleanup_pending"] = pending
    return replace(result, cleanup_pending=pending)


def export_calendar(directory: Path, output: Path, *, expected_generation: int | None = None) -> CalendarExportResult:
    """Lock before snapshot; publish one ready generation, never sync or fetch."""
    progress = {"published": False}
    try:
        output, source = _absolute(output), _absolute(directory)
        _protected(output)
        if (output.name.startswith(".") or output.suffix.lower() != ".ics"
                or source in (output.parent, *output.parent.parents)
                or output.parent in source.parents):
            raise CalendarExportError("unsafe_calendar_path")
        with _directory(output.parent, private=True) as fd, _lock(fd, output.name):
            os.fsync(fd)  # Preflight directory durability before publication.
            feed = read_ics_export_feed(directory, expected_generation=expected_generation)
            result = _publish(feed, fd, output.name, progress)
        return result
    except BaseException as error:
        if isinstance(error, CalendarExportError) and error.result is not None:
            if progress.get("cleanup_pending"):
                error.result = replace(error.result, cleanup_pending=True)
            raise
        if progress["published"]:
            raise CalendarExportError("published_durability_uncertain",
                replace(progress["result"], changed=True, published=True, durability="uncertain",
                        cleanup_pending=progress.get("cleanup_pending", False))) from None
        if isinstance(error, OSError):
            raise CalendarExportError("calendar_io_failed") from None
        raise


def calendar_file_status(path: Path, *, allow_empty: bool = False, inspect: bool = False) -> dict:
    """Consistent read of one file inode; status never includes private events."""
    try:
        path = _absolute(path)
        _protected(path)
        with _directory(path.parent, private=False) as parent:
            fd = os.open(path.name, READ_FLAGS, dir_fd=parent)
            try:
                _file(os.fstat(fd), private=False)
                content = _read(fd)
            finally:
                os.close(fd)
        validation = validate_calendar(content, allow_empty=allow_empty)
        result = {**validation.safe_summary(), "byte_count": len(content),
                  "sha256": hashlib.sha256(content).hexdigest()}
        if inspect:
            result.update(start_utc_min=min((event.start_utc for event in validation.events), default=None),
                          end_utc_max=max((event.end_utc for event in validation.events), default=None))
            for name in ("start_utc_min", "end_utc_max"):
                result[name] = result[name].isoformat() if result[name] is not None else None
        return result
    except OSError:
        raise CalendarExportError("calendar_io_failed") from None
