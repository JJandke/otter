"""Real Git/tar/filesystem boundary checks; no root, downloads or server changes."""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import fcntl
import shutil
import stat
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "m5_environment", Path(__file__).resolve().parents[1] / "scripts/m5_environment.py")
m5 = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m5)


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m5-b-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "source with spaces"
        self.repo.mkdir()
        self.git("init", "-q")
        for name, body in {
            ".python-version": m5.PYTHON + "\n", "pyproject.toml": "[project]\nname='synthetic'\n",
            "uv.lock": "version = 1\n", "src/otter/__init__.py": "",
            "scripts/otter": "#!/bin/sh\nexit 0\n", "scripts/check_browser.py": "# synthetic\n",
            "README.md": "Synthetic source only.\n",
        }.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        (self.repo / "scripts/otter").chmod(0o755)
        self.git("add", ".")
        self.tree = self.git("write-tree").strip()

    def git(self, *args, input=None):
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_AUTHOR_NAME="OTTER synthetic", GIT_AUTHOR_EMAIL="synthetic@otter.invalid",
                   GIT_COMMITTER_NAME="OTTER synthetic", GIT_COMMITTER_EMAIL="synthetic@otter.invalid")
        return subprocess.run(
            ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
             "-C", str(self.repo), *args], input=input, text=True, capture_output=True,
            env=env, check=True).stdout

    def bundle(self, name="release.tar", revision=None):
        path = self.root / name
        summary = m5.make_bundle(self.repo, revision or self.tree, path)
        return path, summary

    def unpack(self):
        path, summary = self.bundle()
        return m5.parse_bundle(path.read_bytes(), summary["sha256"])

    def archive(self, manifest, entries, extra=None, modes=None):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, body in [(m5.MANIFEST, json.dumps(manifest).encode()), *entries.items()]:
                item = tarfile.TarInfo(name)
                item.mode = (modes or {}).get(name, manifest["files"].get(name, {}).get("mode", 0o644))
                item.size = len(body)
                tar.addfile(item, io.BytesIO(body))
            if extra:
                item, body = extra
                tar.addfile(item, io.BytesIO(body) if body is not None else None)
        return data.getvalue()

    def assert_rejected(self, raw, reason=None):
        with self.assertRaises(m5.ProvisionError) as caught:
            m5.parse_bundle(raw, m5.digest(raw))
        if reason:
            self.assertEqual(caught.exception.reason, reason)

    def cli(self, args):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = m5.main(args)
        return code, json.loads(stream.getvalue())

    @contextlib.contextmanager
    def install_model(self, fail_step=None):
        """Real fresh release filesystem; model only privileged/external operations."""
        layout = m5.Layout("staging")
        for name in ("code", "config", "state", "web"):
            setattr(layout, name, self.root / ("model-" + name))
        layout.browsers = layout.code / "browsers/playwright-1.62.0"
        for path in (layout.code / "releases", layout.code / "tools",
                     layout.code / "admin-home", layout.code / "python", layout.code / "browsers"):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o755)
        uv = layout.code / "tools/uv"
        uv.write_bytes(b"synthetic pinned uv")
        uv.chmod(0o755)
        runtime = layout.code / "python/cpython/bin/python3.12"
        runtime.parent.mkdir(parents=True)
        runtime.write_bytes(b"synthetic interpreter")
        runtime.chmod(0o755)
        calls = []
        original_json, original_node = m5.new_json, m5.node

        def modeled_json(path, value, mode=0o600, uid=0, gid=0):
            return original_json(path, value, mode, os.getuid(), os.getgid())

        def modeled_node(path, uid, gid, mode, directory=True):
            return original_node(path, os.getuid(), os.getgid(), mode, directory)

        def execute(args, env, step, cwd=None, timeout=900, log=None):
            calls.append((args, dict(env), step))
            if step == fail_step:
                raise m5.ProvisionError("provision_command_failed", step)
            if step == "uv_version":
                return ("uv " + m5.UV + "\n").encode()
            if step == "python_find":
                return (str(runtime) + "\n").encode()
            if step == "create_final_path_venv":
                venv = Path(args[-1])
                (venv / "bin").mkdir(parents=True)
                (venv / "bin/python").symlink_to(runtime)
            if step == "locked_runtime_sync":
                # uv explicitly chmods its generated flock, ignoring umask.
                lock = Path(cwd) / ".venv/.lock"
                lock.write_bytes(b"")
                lock.chmod(0o666)
            if step == "install_pinned_chromium":
                (layout.browsers / "browser").write_bytes(b"synthetic browser")
            return b""

        with mock.patch.object(m5, "ROOT_UID", os.getuid()), \
                mock.patch.object(m5, "verify_layout", return_value={"uid": os.getuid()}), \
                mock.patch.object(m5, "new_json", side_effect=modeled_json), \
                mock.patch.object(m5, "node", side_effect=modeled_node), \
                mock.patch.object(m5, "command", side_effect=execute):
            yield layout, calls

    def test_reproducible_real_git_bundle_modes_and_commit_provenance(self):
        commit = self.git("commit-tree", self.tree, input="Synthetic snapshot\n").strip()
        first, a = self.bundle("one.tar", commit)
        second, b = self.bundle("two.tar", commit)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(a, b)
        manifest, entries = m5.parse_bundle(first.read_bytes(), a["sha256"])
        self.assertEqual(manifest["commit"], commit)
        self.assertEqual(manifest["tree"], self.tree)
        self.assertEqual(manifest["release_id"], commit)
        self.assertEqual(manifest["files"]["scripts/otter"]["mode"], 0o755)
        self.assertEqual(entries["README.md"], b"Synthetic source only.\n")

    def test_tree_bundle_ignores_worktree_and_untracked_private_files(self):
        (self.repo / "README.md").write_text("Uncommitted work to preserve")
        (self.repo / ".env").write_text("synthetic private data")
        path, summary = self.bundle()
        manifest, entries = m5.parse_bundle(path.read_bytes(), summary["sha256"])
        self.assertEqual(manifest["release_id"], "tree-" + self.tree)
        self.assertIsNone(manifest["commit"])
        self.assertNotIn(".env", entries)
        self.assertEqual(entries["README.md"], b"Synthetic source only.\n")
        self.assertEqual((self.repo / "README.md").read_text(), "Uncommitted work to preserve")

    def test_untracked_file_cannot_replace_selected_git_object(self):
        (self.repo / "uv.lock").unlink()
        path, summary = self.bundle()
        _, entries = m5.parse_bundle(path.read_bytes(), summary["sha256"])
        self.assertEqual(entries["uv.lock"], b"version = 1\n")

    def test_symlink_git_entry_is_rejected_without_following_it(self):
        (self.repo / "outside").symlink_to(self.root / "absent-private-file")
        self.git("add", "outside")
        with self.assertRaisesRegex(m5.ProvisionError, "source_links_not_allowed"):
            self.bundle(revision=self.git("write-tree").strip())

    def test_tracked_private_path_or_token_is_rejected(self):
        (self.repo / ".env").write_text("synthetic")
        self.git("add", "-f", ".env")
        with self.assertRaisesRegex(m5.ProvisionError, "unsafe_source_entry"):
            self.bundle(revision=self.git("write-tree").strip())
        self.git("rm", "--cached", ".env")
        (self.repo / "secret.txt").write_text("ghp_" + "X" * 36)
        self.git("add", "secret.txt")
        with self.assertRaisesRegex(m5.ProvisionError, "unsafe_source_content"):
            self.bundle(revision=self.git("write-tree").strip())

    def test_bundle_output_refuses_overwrite_inside_checkout_and_symlinked_parent(self):
        target = self.root / "existing.tar"
        target.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            m5.make_bundle(self.repo, self.tree, target)
        self.assertEqual(target.read_bytes(), b"keep")
        with self.assertRaisesRegex(m5.ProvisionError, "outside_checkout"):
            m5.make_bundle(self.repo, self.tree, self.repo / "release.tar")
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(m5.ProvisionError, "unsafe_output_path"):
            m5.make_bundle(self.repo, self.tree, alias / "new.tar")
        self.assertFalse((self.root / "new.tar").exists())

    def test_external_digest_is_checked_before_tar_parsing(self):
        with self.assertRaisesRegex(m5.ProvisionError, "bundle_digest_mismatch"):
            m5.parse_bundle(b"not a tar", "0" * 64)

    def test_bundle_output_cannot_write_into_operational_or_legacy_trees(self):
        for value in ("/etc/otter-staging/release.tar", "/opt/otter/release.tar",
                      "/srv/otter/release.tar", "/var/lib/otter/release.tar",
                      "/home/ubuntu/provadis_timetable/release.tar",
                      str(self.root / ".otter-data/release.tar"), str(self.root / "feed.ics")):
            with self.subTest(value=value), self.assertRaises(m5.ProvisionError):
                m5.make_bundle(self.repo, self.tree, Path(value))

    def test_archive_rejects_all_link_and_special_file_types(self):
        manifest, entries = self.unpack()
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.DIRTYPE):
            with self.subTest(kind=kind):
                item = tarfile.TarInfo("extra")
                item.type, item.mode, item.linkname = kind, 0o644, "../escape"
                raw = self.archive(manifest, entries, (item, None))
                self.assert_rejected(raw, "unsafe_archive_entry")
        self.assertFalse((self.root / "escape").exists())

    def test_archive_rejects_traversal_absolute_and_reserved_source_paths(self):
        manifest, entries = self.unpack()
        for name in ("../escape", "/absolute", "a/../b", ".", ".venv/bin/python",
                     "profiles/data", ".otter-ready-v1.json", "OTTER_RELEASE.json/extra"):
            with self.subTest(name=name):
                item = tarfile.TarInfo(name)
                item.mode, item.size = 0o644, 1
                raw = self.archive(manifest, entries, (item, b"x"))
                self.assert_rejected(raw, "unsafe_source_entry")

    def test_archive_duplicate_missing_and_extra_entries_fail(self):
        manifest, entries = self.unpack()
        item = tarfile.TarInfo("README.md")
        item.mode, item.size = 0o644, 1
        self.assert_rejected(self.archive(manifest, entries, (item, b"x")), "unsafe_archive_entry")
        fewer = dict(entries)
        fewer.pop("README.md")
        self.assert_rejected(self.archive(manifest, fewer), "release_manifest_mismatch")
        self.assert_rejected(self.archive(manifest, dict(entries, extra=b"x")), "release_manifest_mismatch")

    def test_archive_source_bytes_and_modes_are_verified(self):
        manifest, entries = self.unpack()
        tampered = dict(entries, **{"README.md": b"changed"})
        self.assert_rejected(self.archive(manifest, tampered), "release_content_mismatch")
        self.assert_rejected(self.archive(manifest, entries, modes={"README.md": 0o755}),
                             "release_content_mismatch")
        self.assert_rejected(self.archive(manifest, entries, modes={"README.md": 0o777}),
                             "unsafe_archive_entry")

    def test_archive_manifest_pins_release_identity_and_dependency_versions(self):
        manifest, entries = self.unpack()
        for key, value in [("schema", True), ("python", "3.14.0"), ("sqlite", "0.0.0"),
                           ("uv", "newest"), ("packages", {}), ("release_id", "../outside"),
                           ("commit", "not-a-commit")]:
            with self.subTest(key=key):
                bad = dict(manifest, **{key: value})
                self.assert_rejected(self.archive(bad, entries), "release_manifest_mismatch")

    def test_archive_file_parent_conflicts_are_rejected_before_extraction(self):
        manifest, entries = self.unpack()
        entries.update({"folder": b"file", "folder/child": b"child"})
        for name in ("folder", "folder/child"):
            manifest["files"][name] = {"mode": 0o644, "sha256": m5.digest(entries[name])}
        self.assert_rejected(self.archive(manifest, entries), "archive_path_conflict")

    def test_input_hardlinks_are_not_adopted(self):
        path, _ = self.bundle()
        os.link(path, self.root / "hardlink.tar")
        with self.assertRaisesRegex(m5.ProvisionError, "unsafe_input_file"):
            m5.regular_bytes(path)

    def test_production_mutations_and_verification_fail_before_commands_or_io(self):
        for args in [
            ["layout", "--environment", "production", "--apply"],
            ["install", "--environment", "production", "--apply", "--bundle", "/absent", "--sha256", "0"*64],
            ["check", "--environment", "production", "--release-id", "a"*40],
        ]:
            with self.subTest(command=args[0]), mock.patch.object(m5.subprocess, "run") as run:
                code, result = self.cli(args)
                self.assertEqual(code, 6)
                self.assertEqual(result["reason"], "production_requires_gate3_implementation")
                run.assert_not_called()

    def test_plan_is_read_only_for_both_environments(self):
        with mock.patch.object(m5.subprocess, "run") as run:
            for environment, prefix in [("production", "otter"), ("staging", "otter-staging")]:
                code, result = self.cli(["plan", "--environment", environment])
                self.assertEqual(code, 0)
                self.assertEqual(result["result"]["code"], "/opt/" + prefix)
                self.assertFalse(result["result"]["production_apply_supported"])
                self.assertFalse(result["result"]["services_or_routes_installed"])
            run.assert_not_called()

    def test_staging_mutation_requires_explicit_apply_and_root(self):
        code, result = self.cli(["layout"])
        self.assertEqual((code, result["reason"]), (6, "invalid_arguments"))
        with mock.patch.object(m5.os, "geteuid", return_value=1000):
            code, result = self.cli(["layout", "--apply"])
            self.assertEqual((code, result["reason"]), (6, "root_required_for_staging_provisioning"))

    def test_all_top_level_collisions_fail_before_account_creation(self):
        for collision in ("code", "config", "state", "web"):
            with self.subTest(collision=collision):
                layout = m5.Layout("staging")
                for name in ("code", "config", "state", "web"):
                    setattr(layout, name, self.root / (collision + "-" + name))
                getattr(layout, collision).mkdir()
                with mock.patch.object(m5, "staging_root"), mock.patch.object(m5, "root_parent"), \
                        mock.patch.object(m5, "command") as command:
                    with self.assertRaisesRegex(m5.ProvisionError, "staging_path_already_exists"):
                        m5.provision_layout(layout)
                    command.assert_not_called()
                if collision != "code":
                    self.assertFalse(layout.code.exists())

    def test_existing_account_is_not_adopted_or_repaired(self):
        layout = m5.Layout("staging")
        for name in ("code", "config", "state", "web"):
            setattr(layout, name, self.root / name)
        with mock.patch.object(m5, "staging_root"), mock.patch.object(m5, "root_parent"), \
                mock.patch.object(m5.pwd, "getpwnam", return_value=object()), \
                mock.patch.object(m5, "command") as command:
            with self.assertRaisesRegex(m5.ProvisionError, "account_or_group_already_exists"):
                m5.provision_layout(layout)
            command.assert_not_called()
            self.assertFalse(layout.code.exists())

    def test_environment_drops_credentials_proxy_and_python_injection(self):
        with mock.patch.dict(os.environ, {"OTTER_PASSWORD": "synthetic", "PYTHONPATH": "/unsafe",
                                         "LD_PRELOAD": "/unsafe", "HTTPS_PROXY": "secret"}):
            environment = m5.clean_environment(m5.Layout("staging"), service=True)
        for name in ("OTTER_PASSWORD", "PYTHONPATH", "LD_PRELOAD", "HTTPS_PROXY"):
            self.assertNotIn(name, environment)
        self.assertEqual(environment["HOME"], "/var/lib/otter-staging")
        self.assertEqual(environment["PLAYWRIGHT_BROWSERS_PATH"], "/opt/otter-staging/browsers/playwright-1.62.0")

    def test_readonly_code_audit_detects_permissions_without_chmod_repair(self):
        code = self.root / "code"
        code.mkdir(mode=0o755)
        file = code / "main.py"
        file.write_text("synthetic")
        file.chmod(0o644)
        with mock.patch.object(m5, "ROOT_UID", os.getuid()):
            m5.audit_code_tree(code, code)
            file.chmod(0o664)
            with self.assertRaisesRegex(m5.ProvisionError, "runtime_is_writable_or_special"):
                m5.audit_code_tree(code, code)
        self.assertEqual(file.stat().st_mode & 0o777, 0o664)
        self.assertEqual(file.read_text(), "synthetic")

    def test_readonly_code_audit_allows_internal_links_and_refuses_escape(self):
        code = self.root / "code"
        code.mkdir(mode=0o755)
        binary = code / "python"
        binary.write_bytes(b"synthetic")
        binary.chmod(0o755)
        link = code / "link"
        link.symlink_to(binary)
        with mock.patch.object(m5, "ROOT_UID", os.getuid()):
            m5.audit_code_tree(code, code)
            link.unlink()
            link.symlink_to(self.root / "outside")
            with self.assertRaisesRegex(m5.ProvisionError, "runtime_link_escapes"):
                m5.audit_code_tree(code, code)

    def test_release_id_path_injection_is_rejected(self):
        for value in ("../../legacy", "/opt/otter", "HEAD", "a"*40 + "/extra"):
            with self.subTest(value=value), self.assertRaisesRegex(m5.ProvisionError, "invalid_release_id"):
                m5.release_path(m5.Layout("staging"), value)

    def test_cli_errors_do_not_echo_arbitrary_arguments(self):
        code, result = self.cli(["layout", "--password=synthetic-secret"])
        self.assertEqual(code, 6)
        self.assertNotIn("synthetic-secret", json.dumps(result))

    def test_installer_creates_final_path_pinned_environment_without_activation(self):
        path, summary = self.bundle()
        with self.install_model() as (layout, calls):
            result = m5.install_release(layout, path, summary["sha256"])
            target = layout.code / "releases" / summary["release_id"]
            self.assertTrue(result["installed"])
            self.assertFalse(result["production_activated"])
            self.assertEqual(result["browser_smoke"], "not_run")
            self.assertTrue((target / ".otter-ready-v1.json").is_file())
            self.assertEqual((target / ".venv/.lock").stat().st_mode & 0o777, 0o644)
            self.assertEqual((target / ".venv/.lock").read_bytes(), b"")
            self.assertEqual((target / "scripts/otter").stat().st_mode & 0o777, 0o755)
            self.assertEqual((target / "README.md").read_text(), "Synthetic source only.\n")
            self.assertFalse((layout.code / "current").exists())
            self.assertFalse(layout.state.exists())
            by_step = {step: (args, env) for args, env, step in calls}
            sync, env = by_step["locked_runtime_sync"]
            for flag in ("--locked", "--no-build", "--no-default-groups",
                         "--no-install-project", "--no-install-workspace"):
                self.assertIn(flag, sync)
            self.assertIn(str(target / ".venv/bin/python"), sync)
            self.assertEqual(env["UV_LINK_MODE"], "copy")
            self.assertEqual(by_step["python_install"][0][-3:], ["--no-bin", "--install-dir", str(layout.code / "python")])
            self.assertNotIn("systemctl", " ".join(str(args) for args, _, _ in calls))
            self.assertNotIn("apt-get", " ".join(str(args) for args, _, _ in calls))

    def test_failed_install_keeps_private_incomplete_release_and_never_adopts_it(self):
        path, summary = self.bundle()
        with self.install_model("locked_runtime_sync") as (layout, calls):
            with self.assertRaisesRegex(m5.ProvisionError, "provision_command_failed"):
                m5.install_release(layout, path, summary["sha256"])
            target = layout.code / "releases" / summary["release_id"]
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            self.assertTrue((target / m5.RECEIPT).is_file())
            self.assertFalse((target / ".otter-ready-v1.json").exists())
            previous_calls = len(calls)
            with self.assertRaisesRegex(m5.ProvisionError, "release_already_exists"):
                m5.install_release(layout, path, summary["sha256"])
            self.assertEqual(len(calls), previous_calls)
            self.assertEqual((target / "README.md").read_text(), "Synthetic source only.\n")

    def test_invalid_bundle_causes_no_release_or_subprocess(self):
        path, _ = self.bundle()
        with self.install_model() as (layout, calls):
            with self.assertRaisesRegex(m5.ProvisionError, "bundle_digest_mismatch"):
                m5.install_release(layout, path, "0"*64)
            self.assertEqual(calls, [])
            self.assertEqual(list((layout.code / "releases").iterdir()), [])
            self.assertFalse((layout.code / ".install.lock").exists())

    def test_installer_lock_is_nonblocking_and_its_inode_is_retained(self):
        layout = m5.Layout("staging")
        layout.code = self.root / "lock-code"
        layout.code.mkdir()
        with mock.patch.object(m5, "ROOT_UID", os.getuid()):
            with m5.install_lock(layout):
                inode = (layout.code / ".install.lock").stat().st_ino
                with self.assertRaisesRegex(m5.ProvisionError, "staging_installer_busy"):
                    with m5.install_lock(layout):
                        self.fail("overlap acquired")
            with m5.install_lock(layout):
                self.assertEqual((layout.code / ".install.lock").stat().st_ino, inode)

    def new_uv_target(self):
        target = self.root / "fresh-release"
        target.mkdir(mode=0o700)
        (target / ".venv").mkdir(mode=0o755)
        lock = target / ".venv/.lock"
        lock.write_bytes(b"")
        lock.chmod(0o666)
        return target, lock

    def test_uv_lock_normalization_preserves_empty_inode_and_makes_it_readonly_to_service(self):
        target, lock = self.new_uv_target()
        before = lock.stat()
        with mock.patch.object(m5, "ROOT_UID", os.getuid()):
            self.assertTrue(m5.normalize_generated_uv_lock(target))
        after = lock.stat()
        self.assertEqual((after.st_dev, after.st_ino), (before.st_dev, before.st_ino))
        self.assertEqual((after.st_size, after.st_nlink, stat.S_IMODE(after.st_mode)), (0, 1, 0o644))
        self.assertFalse(after.st_mode & 0o022)

    def test_real_pinned_uv_creates_lock_that_is_safely_normalized_offline(self):
        uv = shutil.which("uv")
        self.assertIsNotNone(uv, "This regression needs the already required uv 0.13.9")
        actual = subprocess.check_output([uv, "--version"], text=True).split()[:2]
        self.assertEqual(actual, ["uv", m5.UV])
        target = self.root / "real-uv-release"
        target.mkdir(mode=0o700)
        (target / "pyproject.toml").write_text('[project]\nname="synthetic-uv-lock"\nversion="0.0.0"\nrequires-python=">=3.12,<3.13"\ndependencies=[]\n')
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root), "UV_NO_CONFIG": "1",
               "UV_PYTHON_DOWNLOADS": "never", "UV_CACHE_DIR": str(self.root / "uv-cache"), "UV_LINK_MODE": "copy"}
        for args in ([uv, "venv", "--python", sys.executable, str(target / ".venv")],
                     [uv, "lock", "--offline", "--project", str(target)],
                     [uv, "sync", "--offline", "--locked", "--no-build", "--no-default-groups",
                      "--no-install-project", "--no-install-workspace", "--python", str(target / ".venv/bin/python"),
                      "--project", str(target)]):
            result = subprocess.run(args, cwd=target, env=env, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, "Pinned offline uv regression command failed")
        lock = target / ".venv/.lock"
        before = lock.stat()
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o666)
        with mock.patch.object(m5, "ROOT_UID", os.getuid()):
            self.assertTrue(m5.normalize_generated_uv_lock(target))
        self.assertEqual(lock.stat().st_ino, before.st_ino)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)

    def test_generated_uv_lock_must_be_single_link_regular_empty_and_nonexecutable(self):
        target, lock = self.new_uv_target()
        other = self.root / "unrelated"
        other.write_bytes(b"PRIVATE SYNTHETIC CONTENT")
        other.chmod(0o600)
        for kind in ("symlink", "hardlink", "directory", "fifo", "content", "executable"):
            lock.unlink()
            if kind == "symlink": lock.symlink_to(other)
            elif kind == "hardlink": os.link(other, lock)
            elif kind == "directory": lock.mkdir()
            elif kind == "fifo": os.mkfifo(lock, 0o600)
            else:
                lock.write_bytes(b"unexpected" if kind == "content" else b"")
                lock.chmod(0o777 if kind == "executable" else 0o666)
            with mock.patch.object(m5, "ROOT_UID", os.getuid()), self.assertRaises(m5.ProvisionError):
                m5.normalize_generated_uv_lock(target)
            self.assertEqual(other.read_bytes(), b"PRIVATE SYNTHETIC CONTENT")
            self.assertEqual(stat.S_IMODE(other.stat().st_mode), 0o600)
            if kind == "directory": lock.rmdir(); lock.touch()
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o777)

    def test_busy_uv_lock_is_not_chmodded_or_unlinked(self):
        target, lock = self.new_uv_target()
        before = lock.stat()
        with lock.open("r+b") as holder, mock.patch.object(m5, "ROOT_UID", os.getuid()):
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(m5.ProvisionError, "generated_uv_lock_busy"):
                m5.normalize_generated_uv_lock(target)
        self.assertEqual(lock.stat().st_ino, before.st_ino)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o666)

    def test_missing_uv_lock_is_not_created_and_existing_readable_release_is_not_repaired(self):
        target, lock = self.new_uv_target()
        lock.unlink()
        with mock.patch.object(m5, "ROOT_UID", os.getuid()):
            self.assertFalse(m5.normalize_generated_uv_lock(target))
            self.assertFalse(lock.exists())
            lock.touch(); lock.chmod(0o666); target.chmod(0o755)
            with self.assertRaisesRegex(m5.ProvisionError, "uv_lock_requires_private_new_release"):
                m5.normalize_generated_uv_lock(target)
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o666)

    def test_other_world_writable_generated_file_still_blocks_final_ready_receipt(self):
        path, summary = self.bundle()
        with self.install_model() as (layout, calls):
            original = m5.command
            def additional_file(*args, **kwargs):
                result = original(*args, **kwargs)
                if args[2] == "locked_runtime_sync":
                    extra = Path(kwargs["cwd"]) / ".venv/other.lock"
                    extra.write_bytes(b""); extra.chmod(0o666)
                return result
            with mock.patch.object(m5, "command", additional_file), \
                    self.assertRaisesRegex(m5.ProvisionError, "release_is_not_root_managed"):
                m5.install_release(layout, path, summary["sha256"])
            target = layout.code / "releases" / summary["release_id"]
            self.assertFalse((target / m5.READY).exists())
            self.assertEqual(stat.S_IMODE((target / ".venv/other.lock").stat().st_mode), 0o666)
            self.assertEqual(stat.S_IMODE((target / ".venv/.lock").stat().st_mode), 0o644)

    def test_incomplete_release_check_reports_clear_reason_and_never_launches_browser_or_repairs(self):
        with self.install_model() as (layout, calls):
            target = layout.code / "releases" / ("tree-" + self.tree)
            target.mkdir(mode=0o700)
            (target / m5.RECEIPT).write_text('{"status":"incomplete"}')
            for mode in (0o700, 0o755):
                target.chmod(mode)
                before = target.stat()
                with mock.patch.object(m5, "Layout", return_value=layout), \
                        mock.patch.object(m5, "normalize_generated_uv_lock", side_effect=AssertionError("MUST NOT REPAIR")):
                    code, response = self.cli(["check", "--release-id", target.name, "--browser"])
                self.assertEqual(code, 6)
                self.assertEqual(response, {"ok": False, "reason": "release_incomplete"})
                self.assertEqual(target.stat().st_mode, before.st_mode)
                self.assertEqual(target.stat().st_mtime_ns, before.st_mtime_ns)
                self.assertFalse((target / m5.READY).exists())
            self.assertEqual(calls, [])

    def test_missing_release_and_malformed_ready_receipt_have_fixed_diagnostics(self):
        with self.install_model() as (layout, calls):
            release_id = "tree-" + self.tree
            with self.assertRaisesRegex(m5.ProvisionError, "release_not_found"):
                m5.check_release(layout, release_id, browser=True)
            target = layout.code / "releases" / release_id
            target.mkdir(mode=0o755)
            ready = target / m5.READY
            for value in ("not json", "null", '{"status":"installed"}'):
                ready.write_text(value); ready.chmod(0o644)
                with self.assertRaisesRegex(m5.ProvisionError, "invalid_release_receipt"):
                    m5.check_release(layout, release_id, browser=True)
            self.assertEqual(calls, [])

    def test_complete_release_checks_lock_readonly_and_never_re_normalizes_it(self):
        path, summary = self.bundle()
        with self.install_model() as (layout, calls):
            m5.install_release(layout, path, summary["sha256"])
            original = m5.command
            def probes(*args, **kwargs):
                step = args[2]
                if step == "service_account_runtime_probe":
                    return json.dumps({"python": m5.PYTHON, "sqlite": m5.SQLITE, "packages": m5.PACKAGES,
                        "test_package": False, "uid": os.getuid(), "code_writable": False}).encode()
                if step == "nginx_private_access_probe": return b'{"private_access":false}'
                if step == "service_sandboxed_browser_smoke": return b'{"ok":true,"sandbox_enabled":true}'
                return original(*args, **kwargs)
            with mock.patch.object(m5, "command", probes), \
                    mock.patch.object(m5, "normalize_generated_uv_lock", side_effect=AssertionError("READ ONLY CHECK")):
                self.assertEqual(m5.check_release(layout, summary["release_id"], browser=True)["browser_smoke"], "passed")
                lock = layout.code / "releases" / summary["release_id"] / ".venv/.lock"
                lock.chmod(0o666)
                with self.assertRaisesRegex(m5.ProvisionError, "runtime_is_writable_or_special"):
                    m5.check_release(layout, summary["release_id"])
                self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o666)


if __name__ == "__main__":
    unittest.main()
