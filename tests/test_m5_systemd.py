"""Real rendering/filesystem failures; model only privileged/systemd operations."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "scripts"))
import m5_systemd as systemd
import m5_service_job as job

RELEASE = "tree-" + "a"*40
CANARY = "SYNTHETIC-PRIVATE-ERROR-CANARY"


class SystemdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="otter-m5-d-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    @contextlib.contextmanager
    def host(self, fail_step=None, dropin=False):
        layout = systemd.env.Layout("staging")
        layout.code = self.root / "code"
        (layout.code / "admin-home").mkdir(parents=True, mode=0o700)
        target = layout.code / "releases" / RELEASE
        (target / "deploy/systemd").mkdir(parents=True)
        target.chmod(0o755)
        for path in (PROJECT / "deploy/systemd").iterdir():
            (target / "deploy/systemd" / path.name).write_bytes(path.read_bytes())
        unit_dir = self.root/"units"
        unit_dir.mkdir()
        vendor = self.root/"vendor"
        vendor.mkdir()
        calls = []
        original_node, original_json = systemd.env.node, systemd.env.new_json
        def node(path, uid, gid, mode, directory=True):
            return original_node(path, os.getuid(), os.getgid(), mode, directory)
        def save(path, value, mode=0o600, uid=0, gid=0):
            return original_json(path, value, mode, os.getuid(), os.getgid())
        def run(layout, args, step):
            calls.append((args, step))
            if step == fail_step:
                raise systemd.env.ProvisionError("provision_command_failed", step)
            if step == "inspect_staging_unit":
                return ("LoadState=loaded\nFragmentPath=" + str(unit_dir/args[2]) +
                    "\nDropInPaths=" + ("unexpected.conf" if dropin else "") +
                    "\nNeedDaemonReload=no\nActiveState=inactive\nSubState=dead\nResult=success\nUnitFileState=disabled\n").encode()
            return b""
        with mock.patch.object(systemd, "UNIT_DIR", unit_dir), \
                mock.patch.object(systemd, "SEARCH", (unit_dir, vendor)), \
                mock.patch.object(systemd, "root"), \
                mock.patch.object(systemd.env, "ROOT_UID", os.getuid()), \
                mock.patch.object(systemd.env, "node", side_effect=node), \
                mock.patch.object(systemd.env, "new_json", side_effect=save), \
                mock.patch.object(systemd.env, "check_release"), \
                mock.patch.object(systemd, "run", side_effect=run):
            yield layout, unit_dir, vendor, calls

    def test_strict_release_identity_prevents_exec_and_path_injection(self):
        for value in ("main", "../release", "a"*40+"; reboot", "a"*39, "/opt/otter/current"):
            with self.assertRaises(systemd.env.ProvisionError): systemd.render(value)

    def test_rendered_jobs_share_restricted_identity_deadline_and_browser_compatible_hardening(self):
        files = systemd.render(RELEASE)
        self.assertEqual(len(files), 6)
        for name, body in files.items():
            self.assertTrue(name.startswith("otter-staging-"))
            text = body.decode()
            if name.endswith(".service"):
                for directive in ("Type=oneshot", "User=otter-staging", "Group=otter-staging",
                    "KillMode=control-group", "SendSIGKILL=yes", "Restart=no", "NoNewPrivileges=yes",
                    "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes", "StandardError=null",
                    "ReadWritePaths=/var/lib/otter-staging /srv/otter-staging/public"):
                    self.assertIn(directive, text)
                self.assertNotIn("RemainAfterExit=", text)
                self.assertNotIn("--no-sandbox", text)
                self.assertNotIn("RestrictNamespaces=", text)
                self.assertNotIn("MemoryDenyWriteExecute=", text)
                self.assertIn("/releases/"+RELEASE+"/.venv/bin/python -I ", text)
                self.assertNotIn("EnvironmentFile=", text)
                self.assertNotIn("/home/ubuntu", text)
        self.assertIn("TimeoutStartSec=3s", files[systemd.unit("timeout-probe")].decode())
        self.assertIn("TimeoutStartSec=15min", files[systemd.unit("run")].decode())
        timer = files[systemd.TIMER].decode()
        for text in ("OnCalendar=*-*-* *:00:00 UTC", "OnBootSec=2min", "Persistent=yes", "WantedBy=timers.target"):
            self.assertIn(text, timer)

    def test_render_is_deterministic_nonoperational_and_refuses_overwrite_or_links(self):
        path = self.root/"rendered"
        systemd.render_output(RELEASE, path)
        self.assertEqual({p.name:p.read_bytes() for p in path.iterdir()}, systemd.render(RELEASE))
        with self.assertRaises(FileExistsError): systemd.render_output(RELEASE, path)
        link = self.root/"link"; link.symlink_to(path)
        with self.assertRaises(systemd.env.ProvisionError): systemd.render_output(RELEASE, link/"child")
        with self.assertRaises(systemd.env.ProvisionError):
            systemd.render_output(RELEASE, Path("/etc/otter-test-units"))

    def test_every_production_command_fails_before_io_or_subprocess(self):
        for action in ("render", "install", "inspect", "start", "arm", "disarm", "uninstall"):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream), mock.patch.object(systemd, "root") as root, \
                    mock.patch.object(systemd, "render") as render:
                code = systemd.main([action, "--environment", "production"])
            self.assertEqual(code, 13)
            self.assertEqual(json.loads(stream.getvalue())["reason"], "production_requires_gate3_implementation")
            root.assert_not_called(); render.assert_not_called()

    def test_install_verifies_candidate_and_installs_only_own_files_without_activation(self):
        with self.host() as (layout, directory, vendor, calls):
            unrelated = directory/"nginx.service"; unrelated.write_bytes(b"UNRELATED")
            result = systemd.install(layout, RELEASE)
            self.assertFalse(result["timer_enabled"])
            self.assertFalse(result["service_started"])
            self.assertEqual(unrelated.read_bytes(), b"UNRELATED")
            self.assertEqual(set(p.name for p in directory.iterdir()), {*systemd.render(RELEASE), "nginx.service"})
            self.assertTrue((layout.code/systemd.MARKER).exists())
            self.assertTrue(any(step=="verify_staging_units" for _,step in calls))
            self.assertFalse(any("enable" in args or "start" in args for args,_ in calls))

    def test_vendor_mask_dropin_and_enable_links_collide_before_first_install_write(self):
        for kind in ("file", "mask", "dropin", "enabled"):
            with self.subTest(kind=kind), self.host() as (layout, directory, vendor, calls):
                name = systemd.unit("run")
                if kind=="file": (vendor/name).write_bytes(b"EXISTING")
                elif kind=="mask": (vendor/name).symlink_to('/dev/null')
                elif kind=="dropin": (vendor/(name+".d")).mkdir()
                else:
                    (vendor/"timers.target.wants").mkdir()
                    (vendor/"timers.target.wants"/name).symlink_to('/missing')
                with self.assertRaisesRegex(systemd.env.ProvisionError, "staging_unit_collision"):
                    systemd.install(layout, RELEASE)
                self.assertFalse(list(directory.iterdir()))
                self.assertFalse((layout.code/systemd.MARKER).exists())
            # Each subtest needs a distinct fresh modeled filesystem.
            self.temp.cleanup()
            self.temp = tempfile.TemporaryDirectory(prefix="otter-m5-d-")
            self.addCleanup(self.temp.cleanup); self.root = Path(self.temp.name).resolve()

    def test_verifier_failure_creates_no_installed_unit_or_install_marker(self):
        with self.host("verify_staging_units") as (layout, directory, _, calls):
            with self.assertRaises(systemd.env.ProvisionError): systemd.install(layout, RELEASE)
            self.assertFalse(list(directory.iterdir()))
            self.assertFalse((layout.code/systemd.MARKER).exists())

    def test_partial_install_is_never_silently_adopted(self):
        with self.host() as (layout, directory, _, calls):
            original = systemd.write_new
            def partial(path, body, mode):
                if path.parent==directory and path.name==systemd.unit("synthetic"):
                    raise OSError(CANARY)
                return original(path, body, mode)
            with mock.patch.object(systemd, "write_new", partial), self.assertRaises(OSError):
                systemd.install(layout, RELEASE)
            before = {p.name:p.read_bytes() for p in directory.iterdir()}
            with self.assertRaisesRegex(systemd.env.ProvisionError, "systemd_installation_already_exists"):
                systemd.install(layout, RELEASE)
            self.assertEqual({p.name:p.read_bytes() for p in directory.iterdir()}, before)

    def test_changed_files_block_control_before_start_or_enable(self):
        with self.host() as (layout, directory, _, calls):
            systemd.install(layout, RELEASE); calls.clear()
            (directory/systemd.unit("run")).write_bytes(b"CHANGED")
            with self.assertRaises(systemd.env.ProvisionError): systemd.control(layout, "start", "run")
            self.assertFalse(any(step=="queue_staging_job" for _,step in calls))

    def test_runtime_dropin_blocks_control(self):
        with self.host() as (layout, directory, _, calls):
            systemd.install(layout, RELEASE)
            with mock.patch.object(systemd, "properties", return_value={"LoadState":"loaded",
                    "FragmentPath":str(directory/systemd.unit("run")),"DropInPaths":"override.conf","NeedDaemonReload":"no"}):
                with self.assertRaises(systemd.env.ProvisionError): systemd.control(layout, "arm", "run")

    def test_arm_requires_successful_live_readiness_before_enabling_timer(self):
        with self.host() as (layout, _, _, calls):
            systemd.install(layout, RELEASE)
            original = systemd.run
            def not_ready(layout, args, step):
                if step=="require_recent_live_staging_success":
                    raise systemd.env.ProvisionError("provision_command_failed", step)
                return original(layout,args,step)
            calls.clear()
            with mock.patch.object(systemd, "run", not_ready), self.assertRaises(systemd.env.ProvisionError):
                systemd.control(layout, "arm", "run")
            self.assertFalse(any(step=="arm_staging_timer" for _,step in calls))
            self.assertTrue(systemd.control(layout,"arm","run")["timer_armed"])

    def test_control_queues_exact_unit_and_never_uses_shell_or_restarts_unrelated_services(self):
        with self.host() as (layout, _, _, calls):
            systemd.install(layout, RELEASE); calls.clear()
            result = systemd.control(layout,"start","fresh-login")
            self.assertFalse(result["completed"])
            self.assertIn((["/usr/bin/systemctl","start","--no-block",systemd.unit("fresh-login")],"queue_staging_job"),calls)
            systemd.control(layout,"disarm","run")
            for args,_ in calls:
                self.assertNotIn("nginx", " ".join(args)); self.assertNotIn("reboot",args)

    def test_uninstall_rechecks_owned_files_and_retains_data_releases_and_unrelated_unit(self):
        with self.host() as (layout, directory, _, calls):
            systemd.install(layout, RELEASE)
            unrelated=directory/"hedgedoc.service"; unrelated.write_bytes(b"KEEP")
            result=systemd.control(layout,"uninstall","run")
            self.assertTrue(result["uninstalled"])
            self.assertEqual(list(directory.iterdir()),[unrelated])
            self.assertTrue((layout.code/"releases"/RELEASE).is_dir())

    def test_cli_errors_do_not_echo_arbitrary_text(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=systemd.main([CANARY])
        self.assertEqual(code,13); self.assertNotIn(CANARY,out.getvalue())


class JobTests(unittest.TestCase):
    def setUp(self):
        stub=mock.patch.object(job,'credential_digest',return_value='0'*64)
        stub.start(); self.addCleanup(stub.stop)

    def test_unattended_entry_refuses_nonservice_account_before_opening_state(self):
        with mock.patch.object(job.os,"getuid",return_value=0):
            with self.assertRaisesRegex(job.JobError,"staging_service_account_required"): job.account()

    def test_job_prints_only_fixed_json_and_discards_library_output(self):
        def noisy(*args):
            print(CANARY); raise RuntimeError(CANARY)
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err),mock.patch.object(job,"execute",noisy):
            code=job.main(["run"])
        self.assertEqual(code,13); self.assertEqual(err.getvalue(),"")
        self.assertEqual(json.loads(out.getvalue())["reason"],"staging_job_failed")
        self.assertNotIn(CANARY,out.getvalue())

    def test_unrecognized_arguments_never_echo_private_input(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out): code=job.main([CANARY])
        self.assertEqual(code,13); self.assertNotIn(CANARY,out.getvalue())

    def test_false_pipeline_success_is_not_rewritten_into_a_successful_service(self):
        with mock.patch.object(job,"execute",return_value={"ok":False,"phase":"fetch","reason":"current_live_fetch_required"}):
            with contextlib.redirect_stdout(io.StringIO()): self.assertEqual(job.main(["run"]),13)

    def test_options_are_fixed_staging_with_explicit_credentials_and_passkey_decline(self):
        with mock.patch.object(job.grp,"getgrnam",return_value=type("Group",(),{"gr_gid":33})()):
            options=job.options()
        self.assertTrue(options.decline_passkey)
        self.assertEqual(options.credentials_file,Path('/etc/otter-staging/credentials.env'))
        self.assertEqual(options.directory,Path('/var/lib/otter-staging/data'))
        self.assertEqual(options.public_gid,33)

    def test_explicit_new_staging_commission_creates_once_and_never_replaces_history(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root).resolve()
            for name in ("data","control"): (root/name).mkdir(mode=0o700)
            with mock.patch.object(job,"account"),mock.patch.object(job,"STATE",root):
                with self.assertRaises(job.JobError): job.execute("init-staging")
                self.assertTrue(job.execute("init-staging",True)["fresh_staging_stream_created"])
                before=(root/'data/otter.sqlite3').read_bytes()
                with self.assertRaises(job.JobError): job.execute("init-staging",True)
                self.assertEqual((root/'data/otter.sqlite3').read_bytes(),before)

    def test_fresh_profile_is_separate_and_postpublication_error_keeps_truthful_result(self):
        from otter import pipeline
        result={"ok":True,"run_id":"a"*36,"publication":{"published":True,"durability":"synced"},
                "source_evidence":{"credential_attempted":True,"credential_submission_observed":True}}
        with tempfile.TemporaryDirectory() as root:
            root=Path(root).resolve()
            for name in ("tmp","control","runtime","runtime/.m1-state"): (root/name).mkdir(mode=0o700)
            marker=root/'runtime/.m1-state/keep'; marker.write_bytes(b"KEEP")
            with mock.patch.object(job,"account"),mock.patch.object(job,"STATE",root), \
                    mock.patch.object(job.grp,"getgrnam",return_value=type("Group",(),{"gr_gid":os.getgid()})()), \
                    mock.patch.object(pipeline,"run_pipeline",return_value=result) as run, \
                    mock.patch.object(pipeline,"_save",side_effect=OSError(CANARY)):
                value=job.execute("fresh-login")
            self.assertFalse(value["ok"]); self.assertTrue(value["publication"]["published"])
            self.assertEqual(marker.read_bytes(),b"KEEP")
            self.assertNotEqual(run.call_args.args[0].state_dir,root/'runtime/.m1-state')
            self.assertFalse(run.call_args.args[0].state_dir.exists())
            self.assertNotIn(CANARY,json.dumps(value))

    def test_fresh_login_requires_both_observed_credential_flags(self):
        from otter import pipeline
        with tempfile.TemporaryDirectory() as root:
            root=Path(root).resolve(); (root/'tmp').mkdir(mode=0o700)
            with mock.patch.object(job,"account"),mock.patch.object(job,"STATE",root), \
                    mock.patch.object(job.grp,"getgrnam",return_value=type("Group",(),{"gr_gid":os.getgid()})()), \
                    mock.patch.object(pipeline,"run_pipeline",return_value={"ok":True,"publication":{"published":True}}):
                value=job.execute("fresh-login")
            self.assertFalse(value['ok']); self.assertEqual(value['reason'],'fresh_credential_login_not_observed')

    def test_timeout_probe_reaps_real_child_on_keyboard_interrupt(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root:
            root=Path(root).resolve(); (root/'control').mkdir(mode=0o700)
            out=io.StringIO()
            with mock.patch.object(job,"account"),mock.patch.object(job,"STATE",root), \
                    mock.patch.object(job,"time",SimpleNamespace(sleep=mock.Mock(side_effect=KeyboardInterrupt))), \
                    contextlib.redirect_stdout(out),self.assertRaises(KeyboardInterrupt):
                job.execute("timeout-probe")
            pid=json.loads(out.getvalue())['child_pid']
            with self.assertRaises(ProcessLookupError): os.kill(pid,0)

    def test_failed_fresh_profile_cleanup_records_no_new_login_proof(self):
        from otter import pipeline
        original=tempfile.TemporaryDirectory
        @contextlib.contextmanager
        def cleanup_failure(*args,**kwargs):
            with original(*args,**kwargs) as name: yield name
            raise OSError(CANARY)
        with original() as root:
            root=Path(root).resolve(); (root/'tmp').mkdir(mode=0o700)
            result={'ok':True,'run_id':'a'*36,'publication':{'published':True},
                    'source_evidence':{'credential_attempted':True,'credential_submission_observed':True}}
            with mock.patch.object(job,'account'),mock.patch.object(job,'STATE',root), \
                    mock.patch.object(job.grp,'getgrnam',return_value=type('Group',(),{'gr_gid':os.getgid()})()), \
                    mock.patch.object(pipeline,'run_pipeline',return_value=result), \
                    mock.patch.object(pipeline,'_save') as save, \
                    mock.patch.object(job.tempfile,'TemporaryDirectory',cleanup_failure):
                value=job.execute('fresh-login')
            save.assert_not_called()
            self.assertFalse(value['ok']); self.assertTrue(value['publication']['published'])


from test_m5_pipeline import PipelineFixture, synthetic, NOW, event
from datetime import datetime, timedelta
from otter import pipeline


class JobPipelineTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        config=self.root/'config'; config.mkdir(mode=0o700)
        credentials=config/'credentials.env'
        credentials.write_text("OTTER_USERNAME='synthetic@example.invalid'\nOTTER_PASSWORD='synthetic-only'\n")
        credentials.chmod(0o600)
        for item in (mock.patch.object(job,"account"),mock.patch.object(job,"STATE",self.root),
                     mock.patch.object(job,"CONFIG",config),mock.patch.object(job,"WEB",self.web),
                     mock.patch.object(job.grp,"getgrnam",return_value=type("Group",(),{"gr_gid":os.getgid()})())):
            item.start(); self.addCleanup(item.stop)

    def run_job(self, status=200):
        result,_=synthetic(self.options,[event("Test")],NOW,status,
                            operation=lambda:job.execute("run"))
        return result

    def fresh_marker(self, verified=NOW):
        with pipeline.pipeline_lock(self.root/'control') as fd:
            pipeline._save(fd,'fresh-login.json',{'schema':1,'run_id':'a'*36,'verified_at':verified.isoformat(),
                'credentials_sha256':job.credential_digest()})

    def readiness(self):
        with mock.patch.object(job,"datetime") as clock:
            clock.now.return_value=NOW+timedelta(seconds=30)
            clock.fromisoformat.side_effect=datetime.fromisoformat
            return job.execute("readiness")

    def test_real_synthetic_pipeline_through_service_entry_preserves_privacy(self):
        result=self.run_job()
        self.assertTrue(result['ok'],result)
        self.assertEqual(self.output.read_bytes(),self.options.private_output.read_bytes())
        self.assertNotIn('synthetic@example.invalid',json.dumps(result))
        self.assertNotIn('synthetic-only',json.dumps(result))

    def test_readiness_requires_recent_fresh_login_and_exact_public_receipt(self):
        self.assertTrue(self.run_job()['ok'])
        with self.assertRaises(job.JobError): self.readiness()
        self.fresh_marker()
        self.assertTrue(self.readiness()['ok'])
        self.fresh_marker(NOW-timedelta(days=2))
        with self.assertRaises(job.JobError): self.readiness()
        self.fresh_marker()
        self.output.write_bytes(b'changed externally')
        with self.assertRaises(job.JobError): self.readiness()

    def test_latest_failed_source_blocks_timer_readiness_even_with_old_valid_calendar(self):
        self.assertTrue(self.run_job()['ok'])
        self.fresh_marker()
        self.assertFalse(self.run_job(status=503)['ok'])
        with self.assertRaises(job.JobError): self.readiness()

    def test_changed_credentials_invalidate_previous_fresh_login_proof(self):
        self.assertTrue(self.run_job()['ok'])
        self.fresh_marker()
        self.assertTrue(self.readiness()['ok'])
        (job.CONFIG/'credentials.env').write_text("OTTER_USERNAME='synthetic@example.invalid'\nOTTER_PASSWORD='changed-synthetic'\n")
        with self.assertRaises(job.JobError): self.readiness()
