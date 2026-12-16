"""Real SQLite/ICS/retention/status recovery; synthetic transport and clocks only."""

import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import http.server
import threading
import ssl
import sys
import tempfile
import unittest
from unittest import mock

from test_m5_pipeline import PipelineFixture, event
from otter import operational_backup as backup, operations as ops, public_status, kuma_push, pipeline
from otter.calendar_export import CalendarExportError

PROJECT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT/'scripts'))
import m5_operations_job as job
import m5_operations_systemd as controller
import test_m5_systemd as systemd_tests


class OperationsTests(PipelineFixture):
    def setUp(self):
        previous=os.umask(0o022)
        self.addCleanup(os.umask,previous)
        super().setUp()
        self.backups=self.root/'backups'
        self.backups.mkdir(mode=0o700)
        self.opts=backup.OperationsOptions(self.data,self.options.control_directory,self.backups,self.web,os.getgid())
        self.baseline()
        self.endpoint=('localhost',443,'/api/push/'+'SYNTHETIC')

    def create(self,**kwargs):
        result=backup.create_backup(self.opts,now=kwargs.pop('now',self.now),**kwargs)
        self.assertTrue(result['ok'],result)
        return result

    def monitor(self,**kwargs):
        with mock.patch.object(ops.shutil,'disk_usage',return_value=shutil._ntuple_diskusage(100*1024**3,20*1024**3,80*1024**3)):
            return ops.monitor(self.opts,endpoint=self.endpoint,now=kwargs.pop('now',self.now),sender=kwargs.pop('sender',lambda *a:True),**kwargs)

    def test_backup_restore_projection_and_private_modes(self):
        before=self.state()
        result=self.create()
        self.assertTrue(result['restore_verified'])
        self.assertTrue(result['projection_verified'])
        saved=backup.verify_set(self.opts,result['backup_id'])
        self.assertEqual(saved['public_sha256'],saved['projection_sha256'])
        self.assertEqual(saved['receipt'],self.success())
        self.assertTrue(backup.drill(self.opts,result['backup_id'])['history_preserved'])
        self.assertEqual(self.state(),before)
        for path in (self.backups/result['backup_id']).iterdir():
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual((self.backups/result['backup_id']).stat().st_mode & 0o777,0o700)

    def test_repeated_daily_backup_does_not_refresh_timestamp(self):
        first=self.create()
        receipt=(self.opts.control/'last-backup.json').read_bytes()
        second=self.create(now=self.now+timedelta(hours=1))
        self.assertTrue(second['already_current_day'])
        self.assertEqual((self.opts.control/'last-backup.json').read_bytes(),receipt)
        self.assertEqual(len(backup.inventory(self.opts)),1)

    def test_predeployment_backup_is_not_skipped(self):
        self.create()
        result=self.create(kind='pre-deployment')
        self.assertEqual(backup.verify_set(self.opts,result['backup_id'])['kind'],'pre-deployment')
        self.assertEqual(len(backup.inventory(self.opts)),2)

    def test_backup_failure_never_changes_feed_or_success_and_is_monitored(self):
        self.create()
        before=self.state(),self.success()
        with mock.patch.object(backup.backups,'backup_store',side_effect=OSError('SECRET-CANARY')):
            result=backup.create_backup(self.opts,now=self.now+timedelta(days=1))
        self.assertFalse(result['ok'])
        self.assertNotIn('SECRET-CANARY',json.dumps(result))
        self.assertEqual((self.state(),self.success()),before)
        self.assertIn('backup_failed',self.monitor()['issues'])

    def test_failed_fetch_can_be_backed_up_without_erasing_good_feed(self):
        self.cycle(status=503)
        result=self.create()
        self.assertTrue(result['projection_verified'])
        self.assertIn('source_attempt_failed',self.monitor()['issues'])
        self.assertEqual(self.monitor()['level'],'warning')

    def test_incomplete_sync_backup_is_retained_and_never_claims_feed_projection(self):
        with mock.patch.object(pipeline.SynchronizationService,'sync',side_effect=RuntimeError('PRIVATE')):
            result,_=self.cycle([event('Übung',room='B202')])
        self.assertFalse(result['ok'])
        saved=self.create()
        self.assertFalse(saved['projection_verified'])
        self.assertIn('backup_projection_pending',self.monitor()['issues'])
        self.assertTrue(backup.drill(self.opts,saved['backup_id'])['restored'])

    def test_invalid_receipt_during_active_run_is_reported_without_raw_errors(self):
        (self.opts.control/pipeline.SUCCESS).write_text('{"private":"SYNTHETIC_SECRET"}')
        with pipeline.pipeline_lock(self.opts.control):result=self.monitor()
        self.assertIn('source_unavailable',result['issues'])
        self.assertNotIn('SYNTHETIC_SECRET',json.dumps(result))

    def test_corrupt_backup_refuses_drill_and_retention_before_deletion(self):
        result=self.create()
        root=self.backups/result['backup_id']
        (root/'calendar.ics').write_bytes(b'changed')
        with self.assertRaises(backup.OperationsError):backup.drill(self.opts,result['backup_id'])
        with self.assertRaises(backup.OperationsError):backup.retain(self.opts,self.now+timedelta(days=300))
        self.assertTrue(root.exists())
        self.assertIn('backup_invalid',self.monitor()['issues'])

    def test_symlink_hardlink_and_unknown_entry_refused(self):
        result=self.create()
        root=self.backups/result['backup_id']
        (root/'unknown').write_text('private')
        with self.assertRaises(backup.OperationsError):backup.verify_set(self.opts,result['backup_id'])
        (root/'unknown').unlink()
        content=(root/'calendar.ics').read_bytes()
        (root/'calendar.ics').unlink()
        (root/'calendar.ics').symlink_to(self.output)
        with self.assertRaises(Exception):backup.verify_set(self.opts,result['backup_id'])
        (root/'calendar.ics').unlink()
        backup.new_bytes(root/'calendar.ics',content)
        os.link(root/'calendar.ics',self.root/'hardlink')
        with self.assertRaises(Exception):backup.verify_set(self.opts,result['backup_id'])

    def test_restore_refuses_existing_or_outside_destination(self):
        result=self.create()
        for path in (self.data,self.root/'elsewhere',self.backups/result['backup_id']/'nested'):
            with self.assertRaises(backup.OperationsError):backup.restore_set(self.opts,result['backup_id'],path)
        destination=self.backups/('restore-'+'a'*32)
        self.assertTrue(backup.restore_set(self.opts,result['backup_id'],destination)['restored'])
        with self.assertRaises(backup.OperationsError):backup.restore_set(self.opts,result['backup_id'],destination)

    def test_retention_14_daily_8_weekly_and_protected_manual(self):
        start=self.now
        manual=self.create(kind='pre-deployment')['backup_id']
        unknown=self.backups/'operator-notes'
        unknown.mkdir(mode=0o700)
        (unknown/'keep.txt').write_text('keep')
        partial=self.backups/'.creating-unfinished'
        partial.mkdir(mode=0o700)
        for day in range(65):self.create(now=start+timedelta(days=day))
        items=backup.inventory(self.opts)
        self.assertIn(manual,{n for n,m in items})
        daily=[m for n,m in items if m['kind']=='daily']
        self.assertGreaterEqual(len(daily),14)
        self.assertLessEqual(len(daily),22)
        self.assertEqual(len({backup.timestamp(m['created_at']).isocalendar()[:2] for m in daily}),8)
        self.assertTrue((unknown/'keep.txt').exists());self.assertTrue(partial.exists())

    def test_restore_preserves_changed_event_uid_sequence_and_bytes(self):
        self.cycle([event('Übung',room='B202')])
        current=self.state()[0]
        result=self.create()
        destination=self.backups/('restore-'+'a'*32)
        backup.restore_set(self.opts,result['backup_id'],destination)
        from otter.icalendar_output import serialize_calendar
        from otter.event_query import read_ics_export_feed
        self.assertEqual(serialize_calendar(read_ics_export_feed(destination)),current)

    def test_public_fallback_is_truthful_degraded_and_reconciles(self):
        old=self.state()[0]
        saved=self.create()
        self.cycle([event('Übung',room='B202')])
        newer=self.state()[0]
        self.assertNotEqual(old,newer)
        result=backup.recover_public(self.opts,saved['backup_id'])
        self.assertTrue(result['fallback_active'])
        self.assertEqual(self.state()[0],old)
        self.assertIn('fallback_active',self.monitor()['issues'])
        with self.assertRaises(backup.OperationsError):backup.clear_fallback(self.opts)
        self.cycle([event('Übung',room='B202')])
        self.assertEqual(self.state()[0],newer)
        backup.clear_fallback(self.opts)
        self.assertNotIn('fallback_active',self.monitor()['issues'])

    def test_silent_stoppage_warning_critical_and_original_timestamp(self):
        self.create()
        self.assertEqual(self.monitor()['level'],'ok')
        for age,reason in ((9000,'source_stale'),(21600,'source_critical')):
            result=self.monitor(now=self.now+timedelta(seconds=age))
            self.assertIn(reason,result['issues'])
            status=json.loads((self.web/'status.json').read_text())
            self.assertEqual(status['state'],'stale')
            self.assertEqual(status['last_successful_sync_at'],self.now.isoformat())
        self.cycle()
        self.assertEqual(self.monitor()['level'],'ok')

    def test_stale_backup_and_future_source_are_not_healthy(self):
        self.create()
        self.assertIn('backup_stale',self.monitor(now=self.now+timedelta(hours=31))['issues'])
        self.assertIn('source_clock_invalid',self.monitor(now=self.now-timedelta(seconds=1))['issues'])

    def test_updater_holds_lock_but_monitor_still_detects_staleness(self):
        self.create()
        with pipeline.pipeline_lock(self.opts.control):
            result=self.monitor(now=self.now+timedelta(hours=7))
        self.assertIn('source_critical',result['issues'])
        self.assertNotIn('publication_mismatch',result['issues'])

    def test_missing_receipt_and_tampered_public_are_not_healthy(self):
        self.create()
        self.output.write_bytes(b'bad')
        self.assertIn('publication_mismatch',self.monitor()['issues'])
        (self.opts.control/pipeline.SUCCESS).unlink()
        result=self.monitor()
        self.assertIn('source_unavailable',result['issues'])
        self.assertEqual(json.loads((self.web/'status.json').read_text())['state'],'unavailable')

    def test_backup_lock_does_not_block_independent_monitor(self):
        self.create()
        with backup.operations_lock(self.opts):self.assertTrue(self.monitor()['ok'])

    def test_public_status_fixed_schema_permissions_and_ics_unchanged(self):
        before=self.state()
        self.create();self.monitor()
        value=json.loads((self.web/'status.json').read_text())
        self.assertEqual(set(value),{'schema','checked_at','last_successful_sync_at','state'})
        self.assertEqual((self.web/'status.json').stat().st_mode & 0o777,0o640)
        self.assertEqual((self.web/'status.json').stat().st_gid,os.getgid())
        self.assertEqual(self.state(),before)
        for added in ({**value,'run_id':'SECRET'},{**value,'state':'SECRET'}):
            with self.assertRaises(backup.OperationsError):public_status.validate(added)

    def test_status_fsync_failure_reports_failure_without_corrupting_feed(self):
        self.create();before=self.state()
        with mock.patch.object(public_status.os,'fsync',side_effect=OSError('PRIVATE')):
            # Patch is global os.fsync; private receipt save also fails. Either way
            # the valid ICS is retained and no false acknowledged result escapes.
            with self.assertRaises(OSError):self.monitor()
        self.assertEqual(self.state(),before)

    def test_notification_loss_and_recovery_keep_source_time(self):
        self.create()
        failed=self.monitor(sender=mock.Mock(side_effect=RuntimeError('PRIVATE_URL')))
        self.assertFalse(failed['ok']);self.assertFalse(failed['kuma_acknowledged'])
        self.assertNotIn('PRIVATE_URL',json.dumps(failed))
        sent=[]
        self.monitor(sender=lambda *args:sent.append(args) or True)
        self.monitor(sender=lambda *args:sent.append(args) or True)
        self.assertEqual([args[1] for args in sent],['ok','ok'])  # Heartbeats are not throttled.
        self.assertEqual(json.loads((self.web/'status.json').read_text())['last_successful_sync_at'],self.now.isoformat())

    def test_readiness_requires_recent_healthy_ack_and_successful_status(self):
        self.create();self.monitor()
        with mock.patch.object(job.staging,'account'),mock.patch.object(job,'options',return_value=self.opts),                mock.patch.object(job.kuma_push,'load_url',return_value=self.endpoint),mock.patch.object(job,'datetime') as clock:
            clock.now.return_value=self.now
            self.assertTrue(job.execute('ready')['ok'])
            path=self.opts.control/'last-health.json'
            health=json.loads(path.read_text())
            for change in ({'level':'critical'},{'status_published':None},{'kuma_acknowledged':False}):
                path.write_text(json.dumps({**health,**change}))
                with self.assertRaises(backup.OperationsError):job.execute('ready')

    def test_no_root_or_production_and_no_arbitrary_backup_ids(self):
        with mock.patch.object(backup.os,'getuid',return_value=0):
            with self.assertRaises(backup.OperationsError):self.opts.checked()
        from dataclasses import replace
        with self.assertRaises(backup.OperationsError):replace(self.opts,directory=Path('/var/lib/otter/data')).checked()
        for name in ('../outside','/etc/passwd','set-x',None):
            with self.assertRaises(backup.OperationsError):backup.verify_set(self.opts,name)

    def test_no_automatic_init_migration_or_fetch(self):
        with mock.patch('otter.storage.initialize_store',side_effect=AssertionError('init')),\
                mock.patch('otter.storage.migrate_store',side_effect=AssertionError('migration')),\
                mock.patch('otter.m1_adapter.M1Provider',side_effect=AssertionError('fetch')):
            self.create();self.monitor()


class KumaTests(unittest.TestCase):
    def test_configuration_rejects_plain_http_redirect_credentials_and_extra_queries(self):
        for value in ('http://host/api/push/test','https://user:pass@host/api/push/test',
                      'https://host/path','https://host/api/push/test?secret=value','https://host/api/push/test#fragment'):
            with self.assertRaises(backup.OperationsError):kuma_push.parse_url({'push_url':value})
        self.assertEqual(kuma_push.parse_url({'push_url':'https://host/prefix/api/push/test?status=up&msg=OK&ping='}),
                         ('host',443,'/prefix/api/push/test'))

    def test_strict_tls_bounded_ack_and_no_redirects(self):
        endpoint=('host',443,'/api/push/SYNTHETIC')
        for code,body,works in ((200,b'{"ok":true}',True),(200,b'{"ok":false}',False),
                                (302,b'{"ok":true}',False),(200,b'bad',False),(200,b'x'*4097,False)):
            response=mock.Mock(status=code);response.read.return_value=body
            with mock.patch.object(kuma_push.http.client,'HTTPSConnection') as factory:
                connection=factory.return_value;connection.getresponse.return_value=response
                if works:self.assertTrue(kuma_push.push(endpoint,'warning',{'backup_stale'}))
                else:
                    with self.assertRaises(backup.OperationsError):kuma_push.push(endpoint,'warning',{'backup_stale'})
                ctx=factory.call_args.kwargs['context']
                self.assertTrue(ctx.check_hostname);self.assertEqual(ctx.verify_mode,ssl.CERT_REQUIRED)
                self.assertEqual(factory.call_args.kwargs['timeout'],10)
                self.assertIn('status=down',connection.request.call_args.args[1])
                response.read.assert_called_once_with(4097)
                connection.close.assert_called_once()

    def test_unknown_diagnostics_cannot_enter_messages(self):
        with self.assertRaises(backup.OperationsError):kuma_push.push(('host',443,'/api/push/test'),'warning',{'PRIVATE'})

    def test_job_failure_suppresses_private_exception(self):
        with mock.patch.object(job,'execute',side_effect=RuntimeError('SYNTHETIC_SECRET')),\
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(job.main(['monitor']),13)
        self.assertNotIn('SYNTHETIC_SECRET',out.getvalue())


class KumaTLSFixtures(unittest.TestCase):
    def test_real_https_push_ack_down_up_and_no_secret_output(self):
        # Real HTTPS client/server; only Kuma's application is a synthetic fixture.
        with tempfile.TemporaryDirectory(prefix="otter-kuma-tls-") as temporary:
            root=Path(temporary).resolve()
            config=root/'req.cnf';cert=root/'cert.crt';key=root/'private.key'
            config.write_text('[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n'
                '[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:TRUE\n'
                'keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\nextendedKeyUsage=serverAuth\n')
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                '-config',str(config),'-keyout',str(key),'-out',str(cert)],check=True,
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            requests=[]
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    requests.append(self.path)
                    raw=b'{"ok":true}'
                    self.send_response(200);self.send_header('Content-Length',str(len(raw)))
                    self.end_headers();self.wfile.write(raw)
                def log_message(self,*args):pass
            server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
            context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(cert,key)
            server.socket=context.wrap_socket(server.socket,server_side=True)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            endpoint=('localhost',server.server_port,'/api/push/SYNTHETIC_PRIVATE_TOKEN')
            real_load=ssl.SSLContext.load_default_certs
            def trust(context,*args,**kwargs):
                real_load(context,*args,**kwargs);context.load_verify_locations(cafile=str(cert))
            try:
                with mock.patch.object(ssl.SSLContext,'load_default_certs',trust),                        contextlib.redirect_stdout(io.StringIO()) as out,contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertTrue(kuma_push.push(endpoint,'critical',{'source_critical'}))
                    self.assertTrue(kuma_push.push(endpoint,'ok',set()))
                self.assertEqual(len(requests),2)
                self.assertIn('status=down',requests[0]);self.assertIn('status=up',requests[1])
                self.assertEqual(out.getvalue()+err.getvalue(),'')
                with self.assertRaises(backup.OperationsError):kuma_push.push(endpoint,'ok',set())
                self.assertEqual(len(requests),2)  # Untrusted cert failed before HTTP.
            finally:server.shutdown();server.server_close();thread.join(timeout=3)


class OperationsUnitTests(unittest.TestCase):
    def setUp(self):
        previous=os.umask(0o022);self.addCleanup(os.umask,previous)
        self.temp=tempfile.TemporaryDirectory(prefix='otter-ops-units-');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()

    def test_rendered_jobs_and_independent_calendars(self):
        files=controller.render('tree-'+'a'*40)
        self.assertEqual(len(files),4)
        text=b'\n'.join(files.values()).decode()
        self.assertIn('OnCalendar=*-*-* *:0/5:00 UTC',text)
        self.assertIn('OnCalendar=*-*-* *:20:00 UTC',text)
        self.assertIn('TimeoutStartSec=45s',text)
        self.assertIn('TimeoutStartSec=20min',text)
        for token in ('otter-staging-update','nginx.service','EnvironmentFile=','credentials.env'):
            self.assertNotIn(token,text)
        self.assertIn('User=otter-staging',text);self.assertIn('CapabilityBoundingSet=\n',text)

    def test_install_preserves_updater_and_does_not_start(self):
        with systemd_tests.SystemdTests.host(self) as (layout,units,vendor,calls):
            sentinel=units/'otter-staging-update.service';sentinel.write_text('accepted')
            self.assertFalse(controller.install(layout,'tree-'+'a'*40)['started'])
            self.assertEqual(sentinel.read_text(),'accepted')
            self.assertNotIn('enable',str(calls));self.assertNotIn('start',str(calls))
            self.assertTrue((layout.code/controller.MARKER).exists())

    def test_collision_and_partial_install_refused(self):
        with systemd_tests.SystemdTests.host(self) as (layout,units,vendor,calls):
            (vendor/'otter-staging-monitor.service.d').mkdir()
            with self.assertRaises(controller.env.ProvisionError):controller.install(layout,'tree-'+'a'*40)
            self.assertFalse((layout.code/controller.MARKER).exists())

    def test_arm_requires_readiness_and_targets_only_ops_timers(self):
        with systemd_tests.SystemdTests.host(self,fail_step='require_operations_readiness') as (layout,units,vendor,calls):
            controller.install(layout,'tree-'+'a'*40);calls.clear()
            with self.assertRaises(controller.env.ProvisionError):controller.control(layout,'arm','monitor')
            self.assertNotIn('enable',str(calls))

    def test_disarm_preserves_other_units_and_data(self):
        with systemd_tests.SystemdTests.host(self) as (layout,units,vendor,calls):
            controller.install(layout,'tree-'+'a'*40);calls.clear()
            self.assertTrue(controller.control(layout,'disarm','monitor')['state_preserved'])
            self.assertNotIn('otter-staging-update',str(calls));self.assertNotIn('nginx',str(calls))

    def test_arm_only_enables_two_operations_timers_after_readiness(self):
        with systemd_tests.SystemdTests.host(self) as (layout,units,vendor,calls):
            controller.install(layout,'tree-'+'a'*40);calls.clear()
            self.assertTrue(controller.control(layout,'arm','monitor')['timers_armed'])
            commands=[args for args,step in calls if step=='arm_operations_timers']
            self.assertEqual(commands,[['/usr/bin/systemctl','enable','--now',
                'otter-staging-monitor.timer','otter-staging-backup.timer']])

    def test_changed_loaded_unit_is_refused(self):
        with systemd_tests.SystemdTests.host(self,dropin=True) as (layout,units,vendor,calls):
            with self.assertRaises(controller.env.ProvisionError):controller.install(layout,'tree-'+'a'*40)
            self.assertNotIn('enable',str(calls))

    def test_renamed_push_configuration_is_rejected_by_content_guard(self):
        content=json.dumps({'push_url':'https://kuma.invalid/api/push/'+'SYNTHETIC_TOKEN'}).encode()
        with self.assertRaises(controller.env.ProvisionError):controller.env.source_content(content)

    def test_token_configuration_is_excluded_from_bundles(self):
        with self.assertRaises(controller.env.ProvisionError):controller.env.source_name('uptime-kuma.json')

    def test_production_refused_before_any_root_action(self):
        for action in ('install','start','arm','disarm'):
            with mock.patch.object(controller.units,'root') as root,contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(controller.main([action,'--environment','production']),13)
            root.assert_not_called()


if __name__=='__main__':unittest.main()
