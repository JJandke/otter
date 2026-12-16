"""Fixed coarse status document, separately published from the last-good ICS."""

import json
import os
import secrets
import stat
import sys

from . import calendar_export as local, public_calendar as public
from .operational_backup import OperationsError, timestamp

NAME = "status.json"


def validate(value):
    if (not isinstance(value,dict) or set(value)!={"schema","checked_at","last_successful_sync_at","state"}
            or type(value["schema"]) is not int or value["schema"]!=1
            or value["state"] not in {"current","stale","degraded","unavailable"}):
        raise OperationsError("invalid_public_status")
    timestamp(value["checked_at"])
    if value["last_successful_sync_at"] is not None:timestamp(value["last_successful_sync_at"])


def existing(fd,gid):
    try:stream = os.open(NAME,local.READ_FLAGS,dir_fd=fd)
    except FileNotFoundError:return None
    try:
        info = os.fstat(stream)
        public.public_file(info,gid)
        if info.st_size>4096:raise OperationsError("invalid_public_status")
        local._read(stream)
        return local._version(info)
    finally:os.close(stream)


def publish(path,gid,value):
    validate(value)
    raw = json.dumps(value,sort_keys=True,separators=(",",":")).encode()+b"\n"
    with public.public_directory(path,gid) as parent:
        before = existing(parent,gid)
        name = ".otter-status-stage-"+secrets.token_hex(16)
        os.mkdir(name,0o700,dir_fd=parent)
        stage = os.open(name,local.DIRECTORY_FLAGS,dir_fd=parent)
        inode = None
        try:
            info = os.fstat(stage)
            if (info.st_uid!=os.getuid() or info.st_gid!=gid or stat.S_IMODE(info.st_mode) not in
                    ({0o700,0o2700} if sys.platform=="darwin" else {0o2700})):
                raise OperationsError("unsafe_status_staging")
            # Reuse the private cleanup primitive's fixed staging filename.
            stream = os.open("calendar.ics",os.O_CREAT|os.O_EXCL|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=stage)
            try:
                inode = local._identity(os.fstat(stream))
                local._write_bytes(stream,raw)
                os.lseek(stream,0,os.SEEK_SET)
                if local._read(stream)!=raw:raise OperationsError("status_readback_failed")
                os.fchmod(stream,0o640)
                os.fsync(stream)
                public.public_file(os.fstat(stream),gid)
            finally:os.close(stream)
            os.fsync(stage)
            public.bound(path,parent,gid)
            if existing(parent,gid)!=before:raise OperationsError("status_output_changed")
            os.replace("calendar.ics",NAME,src_dir_fd=stage,dst_dir_fd=parent)
            os.fsync(parent)
            public.bound(path,parent,gid)
        finally:
            local._cleanup(parent,name,stage,inode)
            os.close(stage)
