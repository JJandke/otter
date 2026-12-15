"""Render calendar-only candidates and control an independent loopback Nginx.

Production can be rendered for review, never installed/reloaded by this tool.
Bootstrap: Python 3.10+ standard library; use the audited distro Nginx binary.
"""

import json
import os
from pathlib import Path
import re
import socket
import stat

import m5_environment as env

PROJECT = Path(__file__).resolve().parents[1]
HOSTS = ("calendar.43d9d19c.ddns.net", "www.calendar.43d9d19c.ddns.net")
HTTP_PORT, TLS_PORT = 18080, 18443
UNIT = "otter-staging-nginx.service"
UNIT_DIR = Path("/etc/systemd/system")
SEARCH = tuple(map(Path, ("/etc/systemd/system", "/run/systemd/system",
    "/usr/local/lib/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")))
PREFIX = Path("/opt/otter-staging/nginx-preview")
RECEIPT = ".nginx-preview-v1.json"
ASSETS = (("/index.html", "index.html", "text/html"),
          ("/assets/site.css", "assets/site.css", "text/css"),
          ("/assets/site.js", "assets/site.js", "application/javascript"),
          ("/favicon.svg", "favicon.svg", "image/svg+xml"))


def path_text(path):
    value = str(path)
    if not value.startswith("/") or ".." in Path(value).parts or not re.fullmatch(r"[A-Za-z0-9_./ -]+", value):
        env.fail("unsafe_nginx_path")
    return '"' + value + '"'


def substitute(text, values):
    for key, value in values.items():
        text = text.replace("@" + key + "@", value)
    if re.search(r"@[A-Z_]+@", text):
        env.fail("unresolved_nginx_template")
    return text


def servers(environment, *, public=None, site=None, certificates=None, http_port=None,
            tls_port=None, ipv6=True, project=PROJECT):
    if environment not in {"staging", "production", "synthetic"}:
        env.fail("invalid_nginx_environment")
    staging = environment != "production"
    public = public or Path("/srv/otter-staging/public" if staging else "/srv/otter/public")
    site = site or Path("/srv/otter-staging/site/current" if staging else "/srv/otter/site/current")
    site_q = path_text(site)
    site_from = '"from=' + str(site) + '"'
    assets = []
    for uri, name, mime in ASSETS:
        assets.append('''location = %s {
    if ($request_method !~ ^(GET|HEAD)$) { return 405; }
    alias %s;
    disable_symlinks on %s;
    types { }
    default_type %s;
    charset utf-8;
    charset_types %s;
    add_header Cache-Control no-cache always;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy no-referrer always;
}''' % (uri, path_text(site/name), site_from, mime, mime))
    routes = substitute((project/"deploy/nginx/calendar-routes.conf.in").read_text(),
        {"CALENDAR": path_text(public/"calendar.ics"), "SITE": site_q, "SITE_FROM": site_from, "ASSETS": "\n".join(assets)})
    result = []
    for host in HOSTS:
        if staging:
            hp = HTTP_PORT if http_port is None else http_port
            tp = TLS_PORT if tls_port is None else tls_port
            if any(type(p) is not int or not 1024 <= p <= 65535 for p in (hp, tp)) or hp == tp:
                env.fail("invalid_preview_ports")
            http, tls = "listen 127.0.0.1:%d;" % hp, "listen 127.0.0.1:%d ssl;" % tp
            if ipv6:
                http += "\n    listen [::1]:%d;" % hp
                tls += "\n    listen [::1]:%d ssl;" % tp
            authority = host + ":" + str(tp)
        else:
            http, tls = "listen 80;\n    listen [::]:80;", "listen 443 ssl;\n    listen [::]:443 ssl;"
            authority = host
        cert, key = ((Path('/etc/letsencrypt/live')/host/'fullchain.pem',
                      Path('/etc/letsencrypt/live')/host/'privkey.pem') if certificates is None else certificates[host])
        options = ('ssl_protocols TLSv1.2 TLSv1.3; ssl_session_tickets off;' if environment == "synthetic" else
                   'include /etc/letsencrypt/options-ssl-nginx.conf;\n    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;')
        result.append(substitute((project/"deploy/nginx/calendar-server.conf.in").read_text(),
            {"HOST": host, "HTTP_LISTEN": http, "TLS_LISTEN": tls, "REDIRECT_AUTHORITY": authority,
             "CERT": path_text(cert), "KEY": path_text(key), "TLS_OPTIONS": options, "ROUTES": routes}))
    return "\n".join(result).encode()


def full_config(prefix, calendar, worker=False):
    return (("user www-data www-data;\n" if worker else "") +
        'worker_processes 1;\nerror_log /dev/null crit;\npid ' + path_text(prefix/"nginx.pid") + ';\n' +
        'events { worker_connections 128; }\nhttp {\naccess_log off;\nserver_names_hash_bucket_size 128;\n' +
        ''.join(directive + ' ' + path_text(prefix/name) + ';\n' for directive,name in
                (("client_body_temp_path","client_temp"),("proxy_temp_path","proxy_temp"),
                 ("fastcgi_temp_path","fastcgi_temp"),("uwsgi_temp_path","uwsgi_temp"),
                 ("scgi_temp_path","scgi_temp"))) + calendar.decode() + '\n}\n').encode()


def write_new(path, body, mode=0o644):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(body)
        os.fsync(stream.fileno())


def render_output(environment, output):
    output = Path(output).expanduser().absolute()
    env.physical(output)
    if any(output.is_relative_to(Path(p)) for p in ("/etc", "/opt", "/srv", "/var/lib", "/home/ubuntu/provadis_timetable")):
        env.fail("nginx_render_must_be_nonoperational")
    body = servers(environment)
    output.mkdir(mode=0o700)
    write_new(output/"calendar.conf", body, 0o600)
    return {"environment": environment, "rendered": True, "installed": False, "production_activated": False}


def command(layout, args, step):
    return env.command(args, env.clean_environment(layout), step,
                       log=layout.code/"admin-home/nginx-preview.log", timeout=90)


def root(layout):
    env.verify_layout(layout)
    env.root_parent(UNIT_DIR/"placeholder")
    env.node(UNIT_DIR, 0, 0, 0o755)
    command(layout, ["/usr/sbin/nginx", "-v"], "nginx_version")


def check_site_selector(layout):
    """Only a root-managed selector can be skipped by disable_symlinks from=."""
    base = layout.web/"site"
    env.node(base, 0, 0, 0o755)
    current = base/"current"
    if not os.path.lexists(current):
        return  # The frontend is a later increment; absent is a deliberate 404.
    if current.lstat().st_uid != env.ROOT_UID:
        env.fail("unsafe_site_selector")
    target = current.resolve(strict=True)
    if target == base or not target.is_relative_to(base):
        env.fail("site_selector_escapes_site")
    env.physical(target)
    for path in (target, *target.parents):
        if path == base:
            break
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != env.ROOT_UID or info.st_mode & 0o022:
            env.fail("unsafe_site_selector")


def unit_state(layout):
    raw = command(layout, ["/usr/bin/systemctl", "show", UNIT, "--no-pager",
        "--property=LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,SubState,Result,MainPID"], "inspect_preview_unit")
    return dict(line.split("=", 1) for line in raw.decode().splitlines() if "=" in line)


def installed(layout):
    check_site_selector(layout)
    env.node(PREFIX, 0, 0, 0o755)
    if not os.path.lexists(PREFIX/RECEIPT):
        env.fail("preview_preparation_incomplete")
    env.node(PREFIX/RECEIPT, 0, 0, 0o644, False)
    receipt = json.loads(env.regular_bytes(PREFIX/RECEIPT, 16384))
    if (not isinstance(receipt, dict) or set(receipt) != {"schema", "release_id", "files"}
            or type(receipt["schema"]) is not int or receipt["schema"] != 1):
        env.fail("invalid_preview_receipt")
    release = env.release_path(layout, receipt["release_id"])
    env.node(release, 0, 0, 0o755)
    env.audit_code_tree(release, layout.code)
    expected = {"nginx.conf": full_config(PREFIX, servers("staging", project=release), True),
                UNIT: (release/"deploy/nginx/preview.service.in").read_bytes()}
    if receipt["files"] != {name:env.digest(body) for name,body in expected.items()}:
        env.fail("preview_receipt_mismatch")
    for name, body in expected.items():
        path = UNIT_DIR/name if name == UNIT else PREFIX/name
        env.node(path, 0, 0, 0o644, False)
        if env.regular_bytes(path, 256*1024) != body:
            env.fail("preview_configuration_changed")
    state = unit_state(layout)
    if (state.get("LoadState") != "loaded" or state.get("FragmentPath") != str(UNIT_DIR/UNIT)
            or state.get("DropInPaths") or state.get("NeedDaemonReload") != "no"):
        env.fail("preview_override_or_reload_required")
    return receipt, state


def available_ports():
    for family,address in ((socket.AF_INET,"127.0.0.1"),(socket.AF_INET6,"::1")):
        for port in (HTTP_PORT,TLS_PORT):
            with socket.socket(family,socket.SOCK_STREAM) as listener:
                if family==socket.AF_INET6:
                    listener.setsockopt(socket.IPPROTO_IPV6,socket.IPV6_V6ONLY,1)
                listener.bind((address,port))


def prepare(layout, release_id):
    root(layout)
    with env.install_lock(layout):
        env.check_release(layout, release_id)
        env.root_parent(PREFIX)
        if os.path.lexists(PREFIX):
            env.fail("preview_path_already_exists")
        check_site_selector(layout)
        for directory in SEARCH:
            if (os.path.lexists(directory/UNIT) or os.path.lexists(directory/(UNIT+".d"))
                    or any(directory.glob("*.wants/"+UNIT)) or any(directory.glob("*.requires/"+UNIT))):
                env.fail("preview_unit_collision")
        available_ports()
        release = env.release_path(layout,release_id)
        files = {"nginx.conf":full_config(PREFIX,servers("staging",project=release),True),
                 UNIT:(release/"deploy/nginx/preview.service.in").read_bytes()}
        PREFIX.mkdir(mode=0o755)
        PREFIX.chmod(0o755)
        write_new(PREFIX/"nginx.conf",files["nginx.conf"])
        command(layout,["/usr/sbin/nginx","-t","-p",str(PREFIX)+"/","-c",str(PREFIX/"nginx.conf")],"verify_preview_nginx")
        write_new(PREFIX/UNIT,files[UNIT])
        command(layout,["/usr/bin/systemd-analyze","verify",str(PREFIX/UNIT)],"verify_preview_unit")
        write_new(UNIT_DIR/UNIT,files[UNIT])
        env.new_json(PREFIX/RECEIPT,{"schema":1,"release_id":release_id,
            "files":{name:env.digest(body) for name,body in files.items()}},0o644)
        command(layout,["/usr/bin/systemctl","daemon-reload"],"load_preview_unit")
        installed(layout)
    return {"prepared":True,"started":False,"boot_enabled":False,"production_reloaded":False}


def control(layout, action):
    if action not in {"inspect", "start", "stop"}:
        env.fail("invalid_preview_action")
    root(layout)
    with env.install_lock(layout):
        receipt,state = installed(layout)
        if action=="inspect":
            return {"release_id":receipt["release_id"],"unit":UNIT,
                    "state":{k:v for k,v in state.items() if k in {"ActiveState","SubState","Result","MainPID"}}}
        command(layout,["/usr/bin/systemctl",action,UNIT],"preview_"+action)
    return {"action":action,"unit":UNIT,"production_reloaded":False}


def main(argv=None):
    os.umask(0o077)
    try:
        parser = env.Parser(description=__doc__)
        parser.add_argument("action",choices=("render","prepare","start","stop","inspect"))
        parser.add_argument("--environment",choices=("staging","production"),default="staging")
        parser.add_argument("--output",type=Path)
        parser.add_argument("--release-id")
        args = parser.parse_args(argv)
        if args.action=="render":
            if args.output is None:
                env.fail("invalid_arguments")
            result = render_output(args.environment,args.output)
        else:
            if args.environment!="staging":
                env.fail("production_requires_gate3_implementation")
            if args.action=="prepare":
                if not args.release_id:
                    env.fail("invalid_arguments")
                result = prepare(env.Layout("staging"),args.release_id)
            else:
                result = control(env.Layout("staging"),args.action)
        print(json.dumps({"ok":True,"action":args.action,"result":result},sort_keys=True))
        return 0
    except env.ProvisionError as error:
        response = {"ok":False,"reason":error.reason}
        if error.step:
            response["step"] = error.step
    except Exception:
        response = {"ok":False,"reason":"nginx_operation_failed"}
    print(json.dumps(response,sort_keys=True))
    return 13


if __name__=="__main__":
    raise SystemExit(main())
