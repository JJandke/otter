"""Synthetic client fixtures, never university data; optional manual test utility.

Run with PYTHONPATH=src:tests and an existing empty physical 0700 directory.
Not imported by production. Files are created exclusively, never overwritten.
"""

import argparse
import hashlib
import json
import os
import stat
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from otter.calendar_projection import CalendarExportEvent
from otter.event_query import ICSExportFeed
from otter.icalendar_output import serialize_calendar

STAMP = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def lecture(uid="single@otter.invalid", summary="OTTER Test: Übung 🦦", *, start=None,
            location=None, sequence=0):
    start = start or datetime(2027, 1, 15, 9, tzinfo=timezone.utc)
    modified = STAMP + timedelta(seconds=sequence)
    return CalendarExportEvent(uid, summary, start, start + timedelta(hours=1),
                               location, sequence, modified, modified)


def client_feeds():
    events = (
        lecture("history@otter.invalid", "OTTER Test: Historische Vorlesung",
                start=datetime(2023, 10, 1, 8, tzinfo=timezone.utc)),
        lecture("unicode@otter.invalid", "OTTER Test: ÄÖÜ äöü ß, Physik; C:\\Übung\nTeil 2 🦦",
                location="Gebäude B, Raum A101"),
        lecture("building@otter.invalid", "OTTER Test: Nur Gebäude", location="Gebäude C"),
        lecture("room@otter.invalid", "OTTER Test: Nur Raum", location="Raum D202"),
        lecture("online@otter.invalid", "OTTER Test: Ohne bekannte Ortsangabe"),
        lecture("long@otter.invalid", "OTTER Test: " + "Lange Übung 🦦, Teil; \\" * 20,
                location="Gebäude Ä, Raum Ü123"),
        lecture("spring@otter.invalid", "OTTER Test: CET/CEST Übergang",
                start=datetime(2027, 3, 28, 0, 30, tzinfo=timezone.utc)),
        lecture("fall-first@otter.invalid", "OTTER Test: Erstes 02:30",
                start=datetime(2027, 10, 31, 0, 30, tzinfo=timezone.utc)),
        lecture("fall-second@otter.invalid", "OTTER Test: Zweites 02:30",
                start=datetime(2027, 10, 31, 1, 30, tzinfo=timezone.utc)),
    )
    warning = tuple(replace(e, summary="Abgesagt: " + e.summary, sequence=1,
                            dtstamp=STAMP + timedelta(seconds=1),
                            last_modified=STAMP + timedelta(seconds=1))
                    if e.uid == "unicode@otter.invalid" else e for e in events)
    restored = tuple(replace(e, location="Gebäude B, Raum A102", sequence=3,
                             dtstamp=STAMP + timedelta(seconds=3),
                             last_modified=STAMP + timedelta(seconds=3))
                     if e.uid == "unicode@otter.invalid" else e for e in events)
    return {
        "01-baseline.ics": ICSExportFeed(events, 1),
        "02-warning.ics": ICSExportFeed(warning, 2),
        "03-second-warning.ics": ICSExportFeed(warning, 3),
        "04-removed.ics": ICSExportFeed(tuple(e for e in events if e.uid != "unicode@otter.invalid"), 4),
        "05-restored.ics": ICSExportFeed(restored, 5),
        "06-empty-exception.ics": ICSExportFeed((), 6),
    }


def write_fixtures(directory: Path):
    directory = Path(directory).expanduser().absolute()
    info = directory.lstat()
    if (directory.resolve() != directory or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700
            or any(directory.iterdir())):
        raise ValueError("fixture_directory_must_be_empty_private_physical_directory")
    files = {name: serialize_calendar(feed) for name, feed in client_feeds().items()}
    for name, data in files.items():
        fd = os.open(directory / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
    return {name: {"byte_count": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in files.items()}


def main():
    parser = argparse.ArgumentParser(description="Write synthetic OTTER client-import fixtures")
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = write_fixtures(args.directory)
    except (OSError, ValueError):
        parser.exit(1, "fixture_generation_failed; use a new empty physical 0700 directory\n")
    print(json.dumps({"synthetic": True, "files": result}, sort_keys=True))


if __name__ == "__main__":
    main()
