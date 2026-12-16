"""M5 reviewed-source bundles and staging-only environment provisioning.

Bootstrap uses Python >=3.10 stdlib. No credentials, source fetch, database,
systemd, Nginx, certificate, production activation or automatic OS package install.
"""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import grp
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import pwd
import re
import stat
import subprocess
import sys
import tarfile

PYTHON = "3.12.14"
SQLITE = "3.53.1"
UV = "0.13.9"
PACKAGES = {"playwright": "1.62.0", "icalendar": "7.3.2"}
MAX_BUNDLE = 64 * 1024 * 1024
MAX_FILE = 8 * 1024 * 1024
MANIFEST = "OTTER_RELEASE.json"
MARKER = ".otter-layout-v1.json"
RECEIPT = ".otter-install-v1.json"
READY = ".otter-ready-v1.json"
ROOT_UID = 0
BAD_PARTS = {".git", ".venv", "__pycache__", "profile", "profiles", ".auth",
             ".otter-data", ".otter-runtime", ".otter-backups", ".m1-state",
             ".provadis-m1", ".m1-acceptance", ".m1-login-tests", ".m1-gui", ".m1-browsers"}
BAD_SUFFIXES = {".har", ".pem", ".key", ".passwd", ".sqlite", ".db", ".ics", ".jsonl"}
SECRET_PATTERNS = [
    re.compile(rb'"push_url"\s*:\s*"https://[^"\s]+/api/push/[A-Za-z0-9_-]{8,}'),
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(rb"eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}"),
    re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{50,})"),
    re.compile(rb'"(?:access_token|refresh_token|id_token)"\s*:\s*"[^"\s]{20,}"'),
]
REQUIRED = {".python-version", "pyproject.toml", "uv.lock", "scripts/otter",
            "scripts/check_browser.py", "src/otter/__init__.py"}


class ProvisionError(Exception):
    def __init__(self, reason, step=None):
        self.reason, self.step = reason, step
        super().__init__(reason)


def fail(reason):
    raise ProvisionError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def hex_value(value, length=40):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{" + str(length) + "}", value)


def source_name(name):
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_./-]+", name)
            or str(PurePosixPath(name)) != name or not PurePosixPath(name).parts or name.startswith("/")
            or ".." in PurePosixPath(name).parts or BAD_PARTS.intersection(PurePosixPath(name).parts)
            or PurePosixPath(name).name == "uptime-kuma.json"
            or PurePosixPath(name).name.startswith(".env")
            or {MANIFEST, MARKER, RECEIPT, ".otter-ready-v1.json"}.intersection(PurePosixPath(name).parts)
            or PurePosixPath(name).suffix in BAD_SUFFIXES
            or ".sqlite" in name.lower() or re.search(r"\.db(?:$|[-.])", name, re.I)):
        fail("unsafe_source_entry")
    return name


def source_content(data):
    if (len(data) > MAX_FILE or data.startswith(b"SQLite format 3\x00")
            or any(pattern.search(data) for pattern in SECRET_PATTERNS)):
        fail("unsafe_source_content")


def regular_bytes(path, limit=MAX_BUNDLE):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            fail("unsafe_input_file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            fail("input_too_large")
        return data


def git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    if result.returncode:
        fail("git_source_unavailable")
    return result.stdout


def make_bundle(repo, revision, output):
    """Only indexed Git objects are read; ignored/untracked state is never copied."""
    if not hex_value(revision):
        fail("full_git_object_required")
    kind = git(repo, "cat-file", "-t", revision).strip()
    if kind not in {b"commit", b"tree"}:
        fail("unsupported_git_object")
    tree = git(repo, "rev-parse", revision + "^{tree}").decode().strip()
    commit = revision if kind == b"commit" else None
    files, bodies = {}, {}
    for row in git(repo, "ls-tree", "-r", "-z", tree).split(b"\0"):
        if not row:
            continue
        metadata, raw_name = row.split(b"\t", 1)
        mode, object_kind, object_id = metadata.split()
        if object_kind != b"blob" or mode not in {b"100644", b"100755"}:
            fail("source_links_not_allowed")
        name = source_name(raw_name.decode("utf-8"))
        body = git(repo, "cat-file", "blob", object_id.decode())
        source_content(body)
        if len(files) >= 4096:
            fail("too_many_source_files")
        files[name] = {"mode": 0o755 if mode == b"100755" else 0o644, "sha256": digest(body)}
        bodies[name] = body
        if sum(map(len, bodies.values())) > MAX_BUNDLE:
            fail("bundle_too_large")
    if not REQUIRED.issubset(files) or bodies[".python-version"].strip() != PYTHON.encode():
        fail("source_runtime_contract_mismatch")
    manifest = {"schema": 1, "tree": tree, "commit": commit,
                "release_id": commit or "tree-" + tree, "python": PYTHON, "sqlite": SQLITE,
                "uv": UV, "packages": PACKAGES, "files": files}
    memory = io.BytesIO()
    with tarfile.open(fileobj=memory, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        entries = {MANIFEST: (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode(),
                   **bodies}
        for name in sorted(entries):
            entry = tarfile.TarInfo(name)
            entry.mode = files[name]["mode"] if name != MANIFEST else 0o644
            entry.size = len(entries[name])
            entry.mtime = 0
            archive.addfile(entry, io.BytesIO(entries[name]))
    raw = memory.getvalue()
    if len(raw) > MAX_BUNDLE:
        fail("bundle_too_large")
    # Validate exactly the bytes to be delivered before creating a new output.
    parse_bundle(raw, digest(raw))
    output = Path(output).expanduser().absolute()
    if ".." in output.parts or any(p.is_symlink() for p in (output.parent, *output.parents)):
        fail("unsafe_output_path")
    protected = ("/etc", "/opt", "/srv", "/var/lib", "/home/ubuntu/provadis_timetable")
    if (output.suffix != ".tar" or BAD_PARTS.intersection(output.parts)
            or any(output.is_relative_to(Path(parent)) for parent in protected)):
        fail("bundle_output_must_be_nonoperational_tar")
    if output.is_relative_to(Path(repo).resolve()):
        fail("bundle_must_be_outside_checkout")
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return {"release_id": manifest["release_id"], "tree": tree, "commit": commit,
            "sha256": digest(raw), "files": len(files), "bytes": len(raw)}


def parse_bundle(raw, expected):
    if not hex_value(expected, 64) or len(raw) > MAX_BUNDLE or digest(raw) != expected:
        fail("bundle_digest_mismatch")
    entries, modes = {}, {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for entry in archive:
            if (not entry.isreg() or entry.issym() or entry.islnk() or entry.sparse
                    or entry.pax_headers or entry.name in entries or entry.size > MAX_FILE
                    or entry.size < 0 or entry.mode not in {0o644, 0o755}
                    or len(entries) >= 4097):
                fail("unsafe_archive_entry")
            if entry.name != MANIFEST:
                source_name(entry.name)
            content = archive.extractfile(entry).read(MAX_FILE + 1)
            if len(content) != entry.size:
                fail("archive_size_mismatch")
            entries[entry.name], modes[entry.name] = content, entry.mode
    try:
        manifest = json.loads(entries.pop(MANIFEST))
        modes.pop(MANIFEST)
    except (KeyError, ValueError, UnicodeError):
        fail("invalid_release_manifest")
    if (not isinstance(manifest, dict)
            or set(manifest) != {"schema", "tree", "commit", "release_id", "python", "sqlite", "uv", "packages", "files"}
            or type(manifest["schema"]) is not int or manifest["schema"] != 1
            or not hex_value(manifest["tree"]) or manifest["python"] != PYTHON or manifest["sqlite"] != SQLITE
            or manifest["uv"] != UV or manifest["packages"] != PACKAGES
            or manifest["commit"] is not None and not hex_value(manifest["commit"])
            or manifest["release_id"] != (manifest["commit"] or "tree-" + manifest["tree"])
            or not isinstance(manifest["files"], dict) or set(manifest["files"]) != set(entries)
            or not REQUIRED.issubset(entries) or entries[".python-version"].strip() != PYTHON.encode()):
        fail("release_manifest_mismatch")
    for name, body in entries.items():
        if any(str(parent) in entries for parent in PurePosixPath(name).parents):
            fail("archive_path_conflict")
        source_content(body)
        if manifest["files"][name] != {"mode": modes[name], "sha256": digest(body)}:
            fail("release_content_mismatch")
    return manifest, entries


class Layout:
    def __init__(self, environment):
        if environment not in {"staging", "production"}:
            fail("invalid_environment")
        self.environment = environment
        self.account = "otter-staging" if environment == "staging" else "otter"
        self.code = Path("/opt") / self.account
        self.config = Path("/etc") / self.account
        self.state = Path("/var/lib") / self.account
        self.web = Path("/srv") / self.account
        self.browsers = self.code / "browsers" / ("playwright-" + PACKAGES["playwright"])

    def plan(self):
        return {"environment": self.environment, "account": self.account,
                "code": str(self.code), "config": str(self.config), "state": str(self.state),
                "web": str(self.web), "python": PYTHON, "sqlite": SQLITE, "uv": UV, "packages": PACKAGES,
                "production_apply_supported": False, "services_or_routes_installed": False}

    def directories(self, uid, gid, web_gid):
        root = (ROOT_UID, 0, 0o755)
        private = (uid, gid, 0o700)
        return {
            self.code: root, self.code / "releases": root, self.code / "python": root,
            self.code / "browsers": root, self.code / "tools": root,
            self.code / "admin-home": (ROOT_UID, 0, 0o700),
            self.config: (ROOT_UID, gid, 0o750),
            self.state: private, **{self.state / name: private for name in
                ("data", "runtime", "runtime/.m1-state", "export", "backups", "control", "cache", "tmp")},
            self.web: root, self.web / "site": root,
            self.web / "public": (uid, web_gid, 0o2750),
        }


def staging_root(layout):
    if layout.environment != "staging":
        fail("production_requires_gate3_implementation")
    if os.geteuid() != 0:
        fail("root_required_for_staging_provisioning")
    values = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value.strip('"')
    if (sys.platform != "linux" or values.get("ID") != "ubuntu"
            or values.get("VERSION_ID") != "22.04" or platform.machine() != "x86_64"):
        fail("staging_requires_audited_ubuntu2204_x86_64")


def physical(path):
    if ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        fail("symlink_or_parent_traversal")


def root_parent(path):
    physical(path)
    for parent in path.parents:
        info = parent.stat()
        if info.st_uid != ROOT_UID or stat.S_IMODE(info.st_mode) & 0o022:
            fail("unsafe_staging_ancestor")


def node(path, uid, gid, mode, directory=True):
    physical(path)
    info = path.lstat()
    if ((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)) is False
            or info.st_uid != uid or info.st_gid != gid
            or stat.S_IMODE(info.st_mode) != mode or not directory and info.st_nlink != 1):
        fail("staging_owner_or_mode_mismatch")


def new_json(path, value, mode=0o600, uid=0, gid=0):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), mode)
        os.fchown(stream.fileno(), uid, gid)
        stream.write(json.dumps(value, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def clean_environment(layout, service=False):
    return {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
        "HOME": str(layout.state if service else layout.code / "admin-home"),
        "TMPDIR": str(layout.state / "tmp" if service else layout.code / "admin-home"),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "UV_PYTHON_INSTALL_DIR": str(layout.code / "python"),
        "UV_CACHE_DIR": str(layout.code / "admin-home" / "uv-cache"),
        "UV_NO_PROGRESS": "1", "UV_NO_CONFIG": "1", "UV_LINK_MODE": "copy",
        "UV_PYTHON_DOWNLOADS": "never",
        "PLAYWRIGHT_BROWSERS_PATH": str(layout.browsers),
        "PLAYWRIGHT_SKIP_BROWSER_GC": "1",
    }


def command(args, env, step, cwd=None, timeout=900, log=None):
    try:
        result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise ProvisionError("provision_command_unavailable_or_timed_out", step) from None
    if log is not None:
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_uid != ROOT_UID or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                fail("unsafe_install_log")
            os.fchmod(stream.fileno(), 0o600)
            stream.write(step.encode() + b"\n" + result.stdout + result.stderr + b"\n")
    if result.returncode:
        raise ProvisionError("provision_command_failed", step)
    return result.stdout


def provision_layout(layout):
    staging_root(layout)
    # Complete collision/ancestor checks BEFORE creating any account/directory.
    for path in (layout.code, layout.config, layout.state, layout.web):
        root_parent(path)
        if os.path.lexists(path):
            fail("staging_path_already_exists")
    for lookup in (pwd.getpwnam, grp.getgrnam):
        try:
            lookup(layout.account)
        except KeyError:
            continue
        fail("staging_account_or_group_already_exists")
    web_group = grp.getgrnam("www-data").gr_gid
    layout.code.mkdir(mode=0o700)
    # Root-private receipt remains if account creation or a later step fails.
    new_json(layout.code / ".creating.json", layout.plan())
    command(["/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
             "--home-dir", str(layout.state), "--shell", "/usr/sbin/nologin",
             "--password", "!", layout.account], clean_environment(layout), "create_staging_account")
    account = pwd.getpwnam(layout.account)
    if account.pw_uid == 0 or account.pw_gid == 0:
        fail("unsafe_staging_account")
    for path, (uid, gid, mode) in layout.directories(account.pw_uid, account.pw_gid, web_group).items():
        if path != layout.code:
            path.mkdir(mode=mode)
        os.chown(path, uid, gid)
        os.chmod(path, mode)
    new_json(layout.config / "environment.json", {
        "schema": 1, "environment": "staging", "course_label": "BIN-T25-F-2",
        "credentials_file": str(layout.config / "credentials.env"),
        "data": str(layout.state / "data"), "state_dir": str(layout.state / "runtime/.m1-state"),
        "private_export": str(layout.state / "export/calendar.ics"),
        "public": str(layout.web / "public"), "browser_path": str(layout.browsers),
    }, 0o640, ROOT_UID, account.pw_gid)
    new_json(layout.code / MARKER, {"schema": 1, "environment": "staging",
             "uid": account.pw_uid, "gid": account.pw_gid, "web_gid": web_group}, 0o644)
    return {"environment": "staging", "layout_created": True,
            "credentials_created": False, "database_initialized": False}


def verify_layout(layout):
    staging_root(layout)
    root_parent(layout.code)
    node(layout.code / MARKER, ROOT_UID, 0, 0o644, False)
    marker = json.loads(regular_bytes(layout.code / MARKER, 16384))
    account = pwd.getpwnam(layout.account)
    group = grp.getgrnam(layout.account)
    web_group = grp.getgrnam("www-data")
    expected = {"schema": 1, "environment": "staging", "uid": account.pw_uid,
                "gid": account.pw_gid, "web_gid": web_group.gr_gid}
    if (marker != expected or account.pw_uid == 0 or account.pw_gid == 0
            or account.pw_gid != group.gr_gid or account.pw_dir != str(layout.state)
            or account.pw_shell != "/usr/sbin/nologin" or layout.account in web_group.gr_mem
            or set(os.getgrouplist(layout.account, account.pw_gid)) != {account.pw_gid}):
        fail("staging_account_changed")
    for path, values in layout.directories(account.pw_uid, account.pw_gid, web_group.gr_gid).items():
        node(path, *values)
    node(layout.config / "environment.json", ROOT_UID, account.pw_gid, 0o640, False)
    return marker


@contextmanager
def install_lock(layout):
    path = layout.code / ".install.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            fail("unsafe_installer_lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail("staging_installer_busy")
        yield


def release_path(layout, release_id):
    if not re.fullmatch(r"(?:tree-)?[0-9a-f]{40}", release_id):
        fail("invalid_release_id")
    return layout.code / "releases" / release_id


def readable_code_tree(root):
    """Only fresh managed code/runtime trees; never called on state or old installs."""
    for parent, directories, files in os.walk(root, followlinks=False):
        for path in [Path(parent), *(Path(parent) / x for x in directories + files)]:
            info = path.lstat()
            if info.st_uid != ROOT_UID:
                fail("runtime_not_root_owned")
            if path.is_symlink():
                target = path.resolve()
                if not target.is_relative_to(root.resolve()):
                    fail("runtime_link_escapes_managed_tree")
                continue
            if stat.S_ISDIR(info.st_mode):
                path.chmod(0o755)
            elif stat.S_ISREG(info.st_mode):
                path.chmod(0o755 if info.st_mode & 0o111 else 0o644)
            else:
                fail("unexpected_runtime_file_type")


def audit_code_tree(root, allowed_prefix):
    """Read-only check; never repairs modes or follows directory symlinks."""
    for parent, directories, files in os.walk(root, followlinks=False):
        for path in [Path(parent), *(Path(parent) / x for x in directories + files)]:
            info = path.lstat()
            if info.st_uid != ROOT_UID:
                fail("runtime_not_root_owned")
            if path.is_symlink():
                if not path.resolve().is_relative_to(allowed_prefix):
                    fail("runtime_link_escapes_managed_tree")
            elif (not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                  or info.st_mode & 0o022):
                fail("runtime_is_writable_or_special")


def normalize_generated_uv_lock(target):
    """Narrow uv's empty flock inode while this NEW release is still private.

    uv 0.13.9 explicitly creates .venv/.lock with mode 0666. Keep the inode;
    never unlink, truncate, create a missing lock, or repair an existing release.
    This is not an exception to the final read-only audit.
    """
    try:
        physical(target)
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            parent = os.open(target, flags)
            stack.callback(os.close, parent)
            owner = os.fstat(parent)
            if owner.st_uid != ROOT_UID or stat.S_IMODE(owner.st_mode) != 0o700:
                fail("uv_lock_requires_private_new_release")
            venv = os.open(".venv", flags, dir_fd=parent)
            stack.callback(os.close, venv)
            info = os.fstat(venv)
            if info.st_uid != ROOT_UID or info.st_gid != owner.st_gid or info.st_mode & 0o022:
                fail("unsafe_generated_uv_lock")
            try:
                fd = os.open(".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=venv)
            except FileNotFoundError:
                return False
            stack.callback(os.close, fd)
            def validate():
                info = os.fstat(fd)
                current = os.stat(".lock", dir_fd=venv, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID
                        or info.st_gid != owner.st_gid or info.st_nlink != 1 or info.st_size != 0
                        or stat.S_IMODE(info.st_mode) not in {0o600, 0o644, 0o666}
                        or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino)):
                    fail("unsafe_generated_uv_lock")
            validate()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fail("generated_uv_lock_busy")
            validate()
            os.fchmod(fd, 0o644)
            os.fsync(fd)
            validate()
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o644:
                fail("uv_lock_normalization_failed")
            # Detect observed parent/path substitutions; root-controlled writers
            # must still use the existing installer lock.
            for name, anchor, opened in ((".venv", parent, venv), (".lock", venv, fd)):
                current = os.stat(name, dir_fd=anchor, follow_symlinks=False)
                original = os.fstat(opened)
                if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                    fail("unsafe_generated_uv_lock")
            return True
    except ProvisionError:
        raise
    except OSError:
        raise ProvisionError("unsafe_generated_uv_lock", "normalize_generated_uv_lock") from None


def require_release_ready(target):
    """Read-only diagnostics before requiring a final 0755 release directory."""
    physical(target)
    try:
        info = target.lstat()
    except FileNotFoundError:
        fail("release_not_found")
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or stat.S_IMODE(info.st_mode) not in {0o700, 0o755}:
        fail("unsafe_release_directory")
    try:
        (target / READY).lstat()
    except FileNotFoundError:
        # This includes a late audit failure after some directory modes changed.
        # Never construct a ready receipt or launch any runtime/browser here.
        fail("release_incomplete")
    node(target / READY, ROOT_UID, 0, 0o644, False)
    try:
        ready = json.loads(regular_bytes(target / READY, 16384))
    except (ValueError, UnicodeError):
        fail("invalid_release_receipt")
    if (not isinstance(ready, dict) or set(ready) != {"schema", "status", "release_id", "bundle_sha256"}
            or type(ready["schema"]) is not int or ready["schema"] != 1
            or ready["status"] != "installed" or ready["release_id"] != target.name
            or not hex_value(ready["bundle_sha256"], 64)):
        fail("invalid_release_receipt")
    return ready


def install_release(layout, bundle, expected):
    verify_layout(layout)
    manifest, entries = parse_bundle(regular_bytes(bundle), expected)
    target = release_path(layout, manifest["release_id"])
    with install_lock(layout):
        if os.path.lexists(target):
            fail("release_already_exists")
        uv = layout.code / "tools/uv"
        node(uv, ROOT_UID, 0, 0o755, False)
        env = clean_environment(layout)
        if command([str(uv), "--version"], env, "uv_version").split()[:2] != [b"uv", UV.encode()]:
            fail("uv_version_mismatch")
        target.mkdir(mode=0o700)
        new_json(target / RECEIPT, {"schema": 1, "status": "incomplete",
                 "bundle_sha256": expected, "release_id": manifest["release_id"]}, 0o644)
        # No tar extraction API: directories/files are newly created under a root-private release.
        for name, body in entries.items():
            path = target / name
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
                os.fchmod(stream.fileno(), manifest["files"][name]["mode"])
        new_json(target / MANIFEST, manifest, 0o644)
        log = layout.code / "admin-home/install.log"
        install_env = dict(env, UV_PYTHON_DOWNLOADS="manual")
        command([str(uv), "python", "install", PYTHON, "--no-bin",
                 "--install-dir", str(layout.code / "python")], install_env, "python_install", log=log)
        python = command([str(uv), "python", "find", PYTHON, "--managed-python"],
                         env, "python_find").decode().strip()
        physical(Path(python).resolve())
        if not Path(python).resolve().is_relative_to(layout.code / "python"):
            fail("python_outside_managed_installation")
        command([str(uv), "venv", "--python", python, str(target / ".venv")],
                env, "create_final_path_venv", cwd=target, log=log)
        command([str(uv), "sync", "--locked", "--no-build", "--no-default-groups",
                 "--no-install-project", "--no-install-workspace", "--python",
                 str(target / ".venv/bin/python"), "--project", str(target)],
                env, "locked_runtime_sync", cwd=target, log=log)
        normalize_generated_uv_lock(target)
        # venv executables may link into the separately managed Python tree.
        for name, detail in manifest["files"].items():
            if digest(regular_bytes(target / name, MAX_FILE)) != detail["sha256"]:
                fail("installed_source_changed")
        layout.browsers.mkdir(mode=0o755, exist_ok=True)
        command([str(target / ".venv/bin/python"), "-m", "playwright", "install", "chromium"],
                env, "install_pinned_chromium", cwd=target, log=log)
        readable_code_tree(layout.code / "python")
        readable_code_tree(layout.code / "browsers")
        # Check file ownership/modes throughout the release. Interpreter symlinks are
        # allowed only into this root-managed code prefix (never /home/ubuntu).
        for parent, directories, files in os.walk(target, followlinks=False):
            for path in [Path(parent), *(Path(parent) / x for x in directories + files)]:
                info = path.lstat()
                if info.st_uid != ROOT_UID or not path.is_symlink() and info.st_mode & 0o022:
                    fail("release_is_not_root_managed")
                if path.is_symlink() and not path.resolve().is_relative_to(layout.code):
                    fail("release_link_outside_managed_prefix")
                if not path.is_symlink():
                    path.chmod(0o755 if path.is_dir() or info.st_mode & 0o111 else 0o644)
        # Complete receipt is created separately; incomplete receipts are never silently reused.
        new_json(target / READY, {"schema": 1, "status": "installed",
                 "release_id": manifest["release_id"], "bundle_sha256": expected}, 0o644)
    return {"environment": "staging", "release_id": manifest["release_id"],
            "installed": True, "browser_smoke": "not_run", "production_activated": False}


PROBE = r"""
import importlib.metadata as m,json,os,sqlite3,sys
from pathlib import Path
expected=json.loads(sys.argv[1])
packages={name:m.version(name) for name in expected}
try:
 m.version('vobject'); test_package=True
except m.PackageNotFoundError:
 test_package=False
print(json.dumps({'python':'.'.join(map(str,sys.version_info[:3])),
 'sqlite':sqlite3.sqlite_version,'packages':packages,'test_package':test_package,
 'uid':os.getuid(),'code_writable':os.access(sys.argv[2],os.W_OK)}))
"""


def check_release(layout, release_id, browser=False):
    marker = verify_layout(layout)
    target = release_path(layout, release_id)
    ready = require_release_ready(target)
    node(target, ROOT_UID, 0, 0o755)
    node(target / MANIFEST, ROOT_UID, 0, 0o644, False)
    manifest = json.loads(regular_bytes(target / MANIFEST, MAX_FILE))
    if (not isinstance(manifest, dict) or manifest.get("release_id") != release_id
            or manifest.get("python") != PYTHON or manifest.get("sqlite") != SQLITE
            or manifest.get("uv") != UV or manifest.get("packages") != PACKAGES
            or ready.get("release_id") != release_id or ready.get("status") != "installed"):
        fail("release_not_ready")
    for name, detail in manifest["files"].items():
        source_name(name)
        if not isinstance(detail, dict) or detail.get("mode") not in {0o644, 0o755}:
            fail("release_manifest_mismatch")
        node(target / name, ROOT_UID, 0, detail["mode"], False)
        if digest(regular_bytes(target / name, MAX_FILE)) != detail["sha256"]:
            fail("installed_source_changed")
    python = target / ".venv/bin/python"
    if not python.resolve().is_relative_to(layout.code / "python"):
        fail("python_outside_managed_installation")
    for root in (target, layout.code / "python", layout.code / "browsers"):
        audit_code_tree(root, layout.code)
    env = clean_environment(layout, service=True)
    result = json.loads(command(["/usr/sbin/runuser", "-u", layout.account, "--",
         str(python), "-I", "-c", PROBE, json.dumps(PACKAGES), str(target)],
         env, "service_account_runtime_probe", cwd="/"))
    if (result["python"] != PYTHON or result["sqlite"] != SQLITE
            or result["packages"] != PACKAGES or result["test_package"]
            or result["uid"] != marker["uid"] or result["code_writable"]):
        fail("service_runtime_contract_failed")
    # Real DAC check as www-data, not root's os.access(), which would bypass permissions.
    nginx = command(["/usr/sbin/runuser", "-u", "www-data", "--", str(python), "-I", "-c",
        "import os,json,sys; print(json.dumps({'private_access':os.access(sys.argv[1],os.X_OK)}))",
        str(layout.state)], env, "nginx_private_access_probe", cwd="/")
    if json.loads(nginx)["private_access"]:
        fail("nginx_can_traverse_private_state")
    if browser:
        smoke = json.loads(command(["/usr/sbin/runuser", "-u", layout.account, "--",
            str(python), str(target / "scripts/check_browser.py")],
            env, "service_sandboxed_browser_smoke", cwd="/", timeout=90))
        if smoke.get("ok") is not True or smoke.get("sandbox_enabled") is not True:
            fail("service_browser_smoke_failed")
    return {"environment": "staging", "release_id": release_id,
            "runtime": {k: result[k] for k in ("python", "sqlite", "packages")},
            "service_account": True, "code_readonly": True, "private_state_denied_to_nginx": True,
            "browser_smoke": "passed" if browser else "not_run", "live_university_access": False}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        fail("invalid_arguments")


def main(argv=None):
    os.umask(0o077)
    try:
        cli = Parser(description=__doc__)
        commands = cli.add_subparsers(dest="command", required=True, parser_class=Parser)
        plan = commands.add_parser("plan")
        plan.add_argument("--environment", choices=("staging", "production"), default="staging")
        bundle = commands.add_parser("bundle")
        bundle.add_argument("--repo", type=Path, default=Path.cwd())
        bundle.add_argument("--revision", required=True)
        bundle.add_argument("--output", type=Path, required=True)
        inspect = commands.add_parser("inspect-bundle")
        inspect.add_argument("file", type=Path)
        inspect.add_argument("--sha256", required=True)
        for name in ("layout", "install", "check"):
            parser = commands.add_parser(name)
            parser.add_argument("--environment", choices=("staging", "production"), default="staging")
            if name in {"layout", "install"}:
                parser.add_argument("--apply", action="store_true", required=True)
            if name == "install":
                parser.add_argument("--bundle", type=Path, required=True)
                parser.add_argument("--sha256", required=True)
            if name == "check":
                parser.add_argument("--release-id", required=True)
                parser.add_argument("--browser", action="store_true")
        args = cli.parse_args(argv)
        if args.command == "plan":
            result = Layout(args.environment).plan()
        elif args.command == "bundle":
            result = make_bundle(args.repo, args.revision, args.output)
        elif args.command == "inspect-bundle":
            manifest, entries = parse_bundle(regular_bytes(args.file), args.sha256)
            result = {k: manifest[k] for k in ("release_id", "tree", "commit", "python", "sqlite", "uv", "packages")}
            result["files"] = len(entries)
        else:
            layout = Layout(args.environment)
            if args.command == "layout":
                result = provision_layout(layout)
            elif args.command == "install":
                result = install_release(layout, args.bundle, args.sha256)
            else:
                result = check_release(layout, args.release_id, args.browser)
        print(json.dumps({"ok": True, "command": args.command, "result": result}, sort_keys=True))
        return 0
    except ProvisionError as error:
        result = {"ok": False, "reason": error.reason}
        if error.step:
            result["step"] = error.step
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, UnicodeError):
        result = {"ok": False, "reason": "environment_io_or_metadata_failed"}
    except Exception:
        result = {"ok": False, "reason": "unexpected_environment_error"}
    print(json.dumps(result, sort_keys=True))
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
