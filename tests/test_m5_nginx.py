"""Renderer, fail-closed controller and TLS-client regressions.

Privileged filesystem/systemd actions are modelled; scripts/check_m5_nginx.py
also exercises a real Nginx process with temporary synthetic data.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import unittest
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT/"scripts"))
import m5_nginx as nginx
from check_m5_http import Probes, LocalHTTPS, ProbeFailure

RELEASE = "tree-"+"a"*40


class NginxTests(unittest.TestCase):
    def setUp(self):
        previous = os.umask(0o022)
        self.addCleanup(os.umask,previous)
        self.temp = tempfile.TemporaryDirectory(prefix="otter-nginx-unit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def reason(self, reason, fn, *args, **kwargs):
        with self.assertRaises(nginx.env.ProvisionError) as caught:
            fn(*args,**kwargs)
        self.assertEqual(caught.exception.reason,reason)

    def test_production_four_blocks_both_lineages_and_no_backend(self):
        text = nginx.servers("production").decode()
        self.assertEqual(text.count("server {"),4)
        for host in nginx.HOSTS:
            self.assertIn('ssl_certificate "/etc/letsencrypt/live/'+host+'/fullchain.pem";',text)
            self.assertIn('ssl_certificate_key "/etc/letsencrypt/live/'+host+'/privkey.pem";',text)
            self.assertIn("return 301 https://"+host+"$request_uri;",text)
        self.assertEqual(text.count('alias "/srv/otter/public/calendar.ics";'),2)
        for value in ("proxy_pass","localhost:3000","staging","18443","ssl_reject_handshake","add_header_inherit"):
            self.assertNotIn(value,text)

    def test_preview_only_loopback_high_ports_self_contained(self):
        text = nginx.full_config(nginx.PREFIX,nginx.servers("staging"),True).decode()
        for address,port in (("127.0.0.1",18080),("[::1]",18080),("127.0.0.1",18443),("[::1]",18443)):
            self.assertEqual(text.count("listen "+address+":"+str(port)),2)
        for value in ("listen 80;","listen 443","/etc/nginx/nginx.conf","sites-enabled","overleaf","hedgedoc"):
            self.assertNotIn(value,text)
        self.assertIn("user www-data www-data;",text)
        self.assertIn('pid "/opt/otter-staging/nginx-preview/nginx.pid";',text)

    def test_every_compiled_http_temp_path_is_overridden(self):
        text = nginx.full_config(nginx.PREFIX,nginx.servers("staging"),True).decode()
        for directive in ("client_body_temp_path","proxy_temp_path","fastcgi_temp_path","uwsgi_temp_path","scgi_temp_path"):
            self.assertIn(directive+' "/opt/otter-staging/nginx-preview/',text)
        self.assertNotIn("/var/lib/nginx",text)

    def test_exact_allowlist_reserved_status_and_retired_endpoints(self):
        text = nginx.servers("production").decode()
        routes = ["/calendar.ics","/",*(uri for uri,name,mime in nginx.ASSETS),"/status","/update","/nextlesson"]
        for route in routes:
            self.assertEqual(text.count("location = "+route+" {"),2)
        self.assertEqual(text.count("location / { return 404; }"),2)
        self.assertIn("location = /status { add_header Cache-Control no-store always; return 404; }",text)
        for route in ("/update","/nextlesson"):
            self.assertIn("location = "+route+" { return 410; }",text)
        self.assertNotIn("location ~",text)
        self.assertNotIn("alias /",text)

    def test_cache_permission_and_symlink_policies(self):
        text = nginx.servers("production").decode()
        for value in ("etag off;","if_modified_since off;","open_file_cache off;","max_ranges 0;",
                      "gzip off;","disable_symlinks on;","access_log off;","error_log /dev/null crit;",
                      "default_type text/calendar;","charset_types text/calendar;",
                      "Cache-Control 'no-cache, must-revalidate' always;",
                      "if ($request_method !~ ^(GET|HEAD)$) { return 405; }"):
            self.assertIn(value,text)
        self.assertIn('disable_symlinks on "from=/srv/otter/site/current";',text)
        self.assertNotIn("Refresh",text)

    def test_path_quoting_and_injection_rejected(self):
        text = nginx.servers("synthetic",public=self.root/"with space",site=self.root/"site name").decode()
        self.assertIn('alias "'+str(self.root/'with space/calendar.ics')+'";',text)
        for value in ("/tmp/x; return 200;",'/tmp/x"',"/tmp/$variable","/tmp/a\nb","/tmp/../x","relative"):
            self.reason("unsafe_nginx_path",nginx.path_text,value)
        self.reason("unresolved_nginx_template",nginx.substitute,"@MISSING@",{})

    def test_ports_environment_and_fresh_render_rejected_safely(self):
        for ports in ((0,18443),(80,443),(18080,18080),(True,18443),(65536,18443)):
            self.reason("invalid_preview_ports",nginx.servers,"staging",http_port=ports[0],tls_port=ports[1])
        self.reason("invalid_nginx_environment",nginx.servers,"arbitrary")
        output = self.root/"render"
        nginx.render_output("production",output)
        before = (output/"calendar.conf").read_bytes()
        with self.assertRaises(FileExistsError):
            nginx.render_output("production",output)
        self.assertEqual((output/"calendar.conf").read_bytes(),before)
        self.reason("nginx_render_must_be_nonoperational",nginx.render_output,"production",Path("/etc/otter-test-candidate"))

    def test_production_mutations_refused_before_layout_or_commands(self):
        for action in ("prepare","start","stop","inspect"):
            with mock.patch.object(nginx,"root") as root,contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(nginx.main([action,"--environment","production"]),13)
            self.assertEqual(json.loads(out.getvalue())["reason"],"production_requires_gate3_implementation")
            root.assert_not_called()

    def test_preview_unit_cannot_reload_or_enable_production(self):
        text = (PROJECT/"deploy/nginx/preview.service.in").read_text()
        for value in ("ExecReload=","[Install]","WantedBy=","nginx.service","/run/nginx.pid","User=otter-staging"):
            self.assertNotIn(value,text)
        for value in ("Type=simple","daemon off;","KillSignal=SIGQUIT","KillMode=control-group",
                      "ProtectSystem=strict","ProtectHome=yes","ReadWritePaths=/opt/otter-staging/nginx-preview"):
            self.assertIn(value,text)

    @contextlib.contextmanager
    def host(self, fail_step=None, dropin=False):
        layout = nginx.env.Layout("staging")
        layout.code,layout.web = self.root/"code",self.root/"web"
        (layout.code/"admin-home").mkdir(parents=True,mode=0o700)
        (layout.code/"releases").mkdir(mode=0o755)
        (layout.web/"site").mkdir(parents=True,mode=0o755)
        target = layout.code/"releases"/RELEASE
        (target/"deploy/nginx").mkdir(parents=True)
        for source in (PROJECT/"deploy/nginx").iterdir():
            (target/"deploy/nginx"/source.name).write_bytes(source.read_bytes())
        units,vendor,prefix = self.root/"units",self.root/"vendor",self.root/"preview"
        units.mkdir(mode=0o755)
        vendor.mkdir(mode=0o755)
        calls = []
        original_node,original_json = nginx.env.node,nginx.env.new_json
        def node(path,uid,gid,mode,directory=True):
            return original_node(path,os.getuid(),os.getgid(),mode,directory)
        def save(path,value,mode=0o600,uid=0,gid=0):
            return original_json(path,value,mode,os.getuid(),os.getgid())
        def command(layout,args,step):
            calls.append((args,step))
            if step==fail_step:
                raise nginx.env.ProvisionError("provision_command_failed",step)
            if step=="inspect_preview_unit":
                return ("LoadState=loaded\nFragmentPath="+str(units/nginx.UNIT)+"\nDropInPaths="+
                    ("unexpected.conf" if dropin else "")+"\nNeedDaemonReload=no\nActiveState=inactive\nSubState=dead\nResult=success\nMainPID=0\n").encode()
            return b""
        with mock.patch.object(nginx,"PREFIX",prefix),mock.patch.object(nginx,"UNIT_DIR",units),\
                mock.patch.object(nginx,"SEARCH",(units,vendor)),mock.patch.object(nginx,"root"),\
                mock.patch.object(nginx.env,"ROOT_UID",os.getuid()),mock.patch.object(nginx.env,"node",side_effect=node),\
                mock.patch.object(nginx.env,"new_json",side_effect=save),mock.patch.object(nginx.env,"root_parent"),\
                mock.patch.object(nginx.env,"check_release"),mock.patch.object(nginx,"available_ports"),\
                mock.patch.object(nginx,"command",side_effect=command):
            yield layout,prefix,units,vendor,calls

    def test_prepare_verifies_both_configs_without_starting_or_repinning_updater(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            sentinel = units/"otter-staging-update.service"
            sentinel.write_text("unchanged updater")
            self.assertFalse(nginx.prepare(layout,RELEASE)["started"])
            self.assertTrue((prefix/nginx.RECEIPT).is_file())
            self.assertEqual(sentinel.read_text(),"unchanged updater")
            self.assertEqual([step for args,step in calls], ["verify_preview_nginx","verify_preview_unit","load_preview_unit","inspect_preview_unit"])
            self.assertNotIn("start",str(calls))

    def test_rerun_preserves_existing_preview(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            nginx.prepare(layout,RELEASE)
            before = (prefix/nginx.RECEIPT).read_bytes()
            self.reason("preview_path_already_exists",nginx.prepare,layout,RELEASE)
            self.assertEqual((prefix/nginx.RECEIPT).read_bytes(),before)

    def test_vendor_collision_refused_before_files_written(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            (vendor/(nginx.UNIT+".d")).mkdir()
            self.reason("preview_unit_collision",nginx.prepare,layout,RELEASE)
            self.assertFalse(prefix.exists())
            self.assertEqual(calls,[])

    def test_config_failure_preserves_candidate_without_install_or_start(self):
        with self.host("verify_preview_nginx") as (layout,prefix,units,vendor,calls):
            self.reason("provision_command_failed",nginx.prepare,layout,RELEASE)
            self.assertTrue((prefix/"nginx.conf").is_file())
            self.assertFalse((prefix/nginx.RECEIPT).exists())
            self.assertFalse((units/nginx.UNIT).exists())
            self.assertEqual(len(calls),1)

    def test_verify_unit_failure_preserves_uninstalled_candidate(self):
        with self.host("verify_preview_unit") as (layout,prefix,units,vendor,calls):
            self.reason("provision_command_failed",nginx.prepare,layout,RELEASE)
            self.assertTrue((prefix/nginx.UNIT).is_file())
            self.assertFalse((units/nginx.UNIT).exists())
            self.assertFalse((prefix/nginx.RECEIPT).exists())

    def test_incomplete_receipt_diagnostic_preserves_partial_preview(self):
        with self.host("verify_preview_nginx") as (layout,prefix,units,vendor,calls):
            self.reason("provision_command_failed",nginx.prepare,layout,RELEASE)
            before = (prefix/"nginx.conf").read_bytes()
            self.reason("preview_preparation_incomplete",nginx.control,layout,"inspect")
            self.assertEqual((prefix/"nginx.conf").read_bytes(),before)

    def test_tampered_config_rejects_control_without_signalling_service(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            nginx.prepare(layout,RELEASE)
            (prefix/"nginx.conf").write_text("changed")
            calls.clear()
            self.reason("preview_configuration_changed",nginx.control,layout,"stop")
            self.assertEqual(calls,[])

    def test_control_only_addresses_own_unit(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            nginx.prepare(layout,RELEASE)
            calls.clear()
            for action in ("inspect","start","stop"):
                nginx.control(layout,action)
            controls = [args for args,step in calls if step in {"preview_start","preview_stop"}]
            self.assertEqual(controls,[["/usr/bin/systemctl","start",nginx.UNIT],["/usr/bin/systemctl","stop",nginx.UNIT]])

    def test_dropin_refuses_control(self):
        with self.host(dropin=True) as (layout,prefix,units,vendor,calls):
            self.reason("preview_override_or_reload_required",nginx.prepare,layout,RELEASE)
            calls.clear()
            self.reason("preview_override_or_reload_required",nginx.control,layout,"start")
            self.assertNotIn("preview_start",[step for args,step in calls])

    def test_unsafe_site_selector_refused_before_config_writes(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            (layout.web/"site/current").symlink_to(layout.code)
            self.reason("site_selector_escapes_site",nginx.prepare,layout,RELEASE)
            self.assertFalse(prefix.exists())
            self.assertFalse(calls)

    def test_internal_selector_and_absent_frontend_accepted(self):
        with self.host() as (layout,prefix,units,vendor,calls):
            nginx.check_site_selector(layout)
            release = layout.web/"site/release"
            release.mkdir(mode=0o755)
            (layout.web/"site/current").symlink_to(release)
            nginx.check_site_selector(layout)
            release.chmod(0o775)
            self.reason("unsafe_site_selector",nginx.check_site_selector,layout)

    def test_occupied_port_refused(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            with mock.patch.object(nginx,"HTTP_PORT",sock.getsockname()[1]):
                with self.assertRaises(OSError):
                    nginx.available_ports()

    def test_http_client_cannot_disable_verification_or_contact_production(self):
        probe = Probes()
        self.assertEqual(probe.context.verify_mode,ssl.CERT_REQUIRED)
        self.assertTrue(probe.context.check_hostname)
        for args in ({"address":"8.8.8.8"},{"http_port":80},{"tls_port":443}):
            with self.assertRaises(ProbeFailure):
                Probes(**args)
        with self.assertRaises(ProbeFailure):
            probe.request("unknown.invalid","GET","/")

    def test_sni_uses_subscription_host_while_socket_uses_loopback(self):
        context = mock.Mock()
        connection = LocalHTTPS(nginx.HOSTS[1],18443,"127.0.0.1",context)
        with mock.patch("socket.create_connection") as create:
            connection.connect()
            create.assert_called_once_with(("127.0.0.1",18443),5)
            context.wrap_socket.assert_called_once_with(create.return_value,server_hostname=nginx.HOSTS[1])
        connection.close()

    def test_client_diagnostics_never_dump_exception_or_response_contents(self):
        import check_m5_http as check
        with mock.patch.object(check.Probes,"contract",side_effect=OSError("PRIVATE-CANARY")),contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check.main(["--expected-sha256","a"*64]),1)
        self.assertNotIn("PRIVATE-CANARY",out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["reason"],"loopback_http_or_tls_failed")


if __name__=="__main__":
    unittest.main()
