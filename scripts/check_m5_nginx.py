"""Finite real-Nginx acceptance with temporary synthetic data and certificates.

Never uses production configs/ports/certificates or contacts the university.
Requires existing Nginx and OpenSSL CLIs. Run unprivileged; no installation.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import threading
import subprocess
import tempfile
import time

from check_m5_http import Probes, ProbeFailure
from m5_nginx import HOSTS, servers, full_config

FEED = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//OTTER synthetic probe//DE\r\nX-WR-CALNAME:A\r\nEND:VCALENDAR\r\n"
CANARY = b"SYNTHETIC-PRIVATE-DO-NOT-SERVE"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


def run(nginx):
    if os.geteuid() == 0:
        raise ProbeFailure("run_synthetic_acceptance_as_unprivileged_user")
    nginx, openssl = shutil.which(nginx), shutil.which("openssl")
    if not nginx or not openssl:
        raise ProbeFailure("nginx_and_openssl_required")
    process = None
    with tempfile.TemporaryDirectory(prefix="otter-nginx-acceptance-") as temporary:
        root = Path(temporary).resolve()
        (root/"logs").mkdir()
        public, base = root/"public", root/"site"
        public.mkdir()
        base.mkdir()
        (base/"release").mkdir()
        site = base/"current"
        site.symlink_to(base/"release", target_is_directory=True)
        (site/"assets").mkdir()
        private = root/"private.txt"
        private.write_bytes(CANARY)
        for name in ("index.html","assets/site.css","assets/site.js","favicon.svg"):
            (site/name).write_bytes(b"synthetic-fixture-only")
        (site/"assets/private.txt").write_bytes(CANARY)
        (public/"calendar.ics.bak").write_bytes(CANARY)
        feed = public/"calendar.ics"
        feed.write_bytes(FEED)
        certificates = {}
        for i,host in enumerate(HOSTS):
            cert,key = root/(str(i)+".crt"),root/(str(i)+".key")
            openssl_conf = root/(str(i)+".cnf")
            openssl_conf.write_text("[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
                "[dn]\nCN="+host+"\n[ext]\nsubjectAltName=DNS:"+host+"\nbasicConstraints=critical,CA:TRUE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\nextendedKeyUsage=serverAuth\n")
            subprocess.run([openssl,"req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                "-config",str(openssl_conf),"-keyout",str(key),"-out",str(cert)],
                check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            key.chmod(0o600)
            certificates[host] = (cert,key)
        trust = root/"trust.crt"
        trust.write_bytes(b"\n".join(c.read_bytes() for c,k in certificates.values()))
        hp,tp = free_port(),free_port()
        while hp==tp:
            tp = free_port()
        conf = root/"nginx.conf"
        conf.write_bytes(full_config(root,servers("synthetic",public=public,site=site,certificates=certificates,
                                                http_port=hp,tls_port=tp,ipv6=False)))
        args = [nginx,"-p",str(root)+"/","-c",str(conf)]
        with (root/"native.log").open("wb") as log:
            if subprocess.run([*args,"-t"],stdout=log,stderr=log).returncode:
                raise ProbeFailure("native_nginx_config_or_startup_check_failed")
            version = subprocess.run([nginx,"-v"],check=True,capture_output=True).stderr.decode().strip()
            try:
                process = subprocess.Popen([*args,"-g","daemon off;"],stdout=log,stderr=log,start_new_session=True)
                deadline = time.monotonic()+10
                while True:
                    if process.poll() is not None:
                        raise ProbeFailure("native_nginx_exited")
                    try:
                        with socket.create_connection(("127.0.0.1",tp),timeout=.2):
                            break
                    except OSError:
                        if time.monotonic()>=deadline:
                            raise ProbeFailure("native_nginx_start_timeout")
                        time.sleep(.05)
                probes = Probes(http_port=hp,tls_port=tp,cafile=str(trust))
                result = probes.contract(hashlib.sha256(FEED).hexdigest(),site=True)
                # Wrong-host and untrusted-chain probes must fail during TLS.
                for context,host in ((probes.context,"unlisted.invalid"),
                                     (ssl.create_default_context(),HOSTS[0])):
                    from check_m5_http import LocalHTTPS
                    connection = LocalHTTPS(host,tp,"127.0.0.1",context)
                    try:
                        connection.connect()
                    except ssl.SSLCertVerificationError:
                        probes.require(True,"tls_negative_probe")
                    else:
                        raise ProbeFailure("tls_negative_probe_accepted")
                    finally:
                        connection.close()
                stamp = feed.stat().st_mtime_ns
                changed = FEED.replace(b"CALNAME:A",b"CALNAME:B")
                candidate = public/"candidate"
                candidate.write_bytes(changed)
                os.utime(candidate,ns=(stamp,stamp))
                os.replace(candidate,feed)
                for host in HOSTS:
                    probes.calendar(host,hashlib.sha256(changed).hexdigest())
                first_read = threading.Event()
                def reader():
                    for _ in range(12):
                        code,_,body = probes.request(HOSTS[0],"GET","/calendar.ics")
                        if code!=200 or body not in (FEED,changed):
                            raise ProbeFailure("partial_calendar_read")
                        first_read.set()
                with ThreadPoolExecutor(max_workers=4) as executor:
                    futures = [executor.submit(reader) for _ in range(4)]
                    if not first_read.wait(timeout=5):
                        raise ProbeFailure("atomic_reader_start_timeout")
                    for i in range(30):
                        candidate.write_bytes(FEED if i%2 else changed)
                        os.replace(candidate,feed)
                        time.sleep(.002)
                    for future in futures:
                        future.result()
                feed.unlink()
                feed.symlink_to(private)
                for host in HOSTS:
                    code,_,body = probes.request(host,"GET","/calendar.ics")
                    probes.require(code in (403,404) and CANARY not in body,"calendar_symlink_exposed")
                for name in ("assets/site.css","index.html"):
                    (site/name).unlink()
                    (site/name).symlink_to(private)
                for path in ("/assets/site.css","/","/index.html"):
                    code,_,body = probes.request(HOSTS[0],"GET",path)
                    probes.require(code in (403,404) and CANARY not in body,"site_symlink_exposed")
                result.update(checks=probes.count,synthetic=True,atomic_reads=48,atomic_replacements=30,
                              same_mtime_replacement=True,symlink_denials=True,nginx_version=version,
                              university_contacted=False)
                return result
            finally:
                if process is not None:
                    if process.poll() is None:
                        process.send_signal(signal.SIGQUIT)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid,signal.SIGKILL)
                        process.wait(timeout=5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nginx",default="nginx")
    args = parser.parse_args(argv)
    try:
        result = run(args.nginx)
        print(json.dumps({"ok":True,**result},sort_keys=True))
        return 0
    except ProbeFailure as error:
        reason = str(error)
    except (OSError,subprocess.SubprocessError):
        reason = "native_nginx_or_openssl_failed"
    print(json.dumps({"ok":False,"reason":reason},sort_keys=True))
    return 1


if __name__=="__main__":
    raise SystemExit(main())
