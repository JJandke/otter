# M5-E — Nginx HTTPS and subscription routes (#31)

Issues #27–#30, including the generated uv-lock fix, are accepted by the owner.
Gate 3 is **not approved**. Patch application and offline checks activate nothing.
This increment renders the production calendar vhost for review and provides
an independent, explicitly started **staging** Nginx preview. It does not install
production configuration, reload `nginx.service`, issue/renew certificates,
remove the legacy installation or change the accepted staging updater units.

## Routes and certificates

The production candidate contains separate HTTP/HTTPS server blocks for each
confirmed hostname. Each HTTPS block uses its **own existing** Certbot lineage:

| Host | Certificate directory | Direct ICS URL after approved cutover |
| --- | --- | --- |
| calendar.43d9d19c.ddns.net | /etc/letsencrypt/live/calendar.43d9d19c.ddns.net/ | https://calendar.43d9d19c.ddns.net/calendar.ics |
| www.calendar.43d9d19c.ddns.net | /etc/letsencrypt/live/www.calendar.43d9d19c.ddns.net/ | https://www.calendar.43d9d19c.ddns.net/calendar.ics |

This fixes the audited candidate's `www` certificate selection; it does not
claim the current production `www` certificate mismatch has already been fixed.
The real lineages must still pass current-date hostname/chain validation in
staging. Keep existing Certbot includes, renewal files and timer unchanged.
The preview reads the existing keys through its root master; neither keys nor
certificates are copied into source, releases or public directories.

| HTTPS request | Intended response |
| --- | --- |
| GET/HEAD /calendar.ics | Direct file, 200; no redirect when present/readable |
| /, /index.html | Static index; 404 until the frontend is installed later |
| /assets/site.css, /assets/site.js, /favicon.svg | Only these named static assets; otherwise 404 |
| /status | 404 with no-store until #32 defines a sanitized producer |
| /update, /nextlesson | 410, including POST; no public update trigger |
| Any other path or unknown Host | 404 |

HTTP preserves the path/query in a literal same-host HTTPS 301. ICS uses
`text/calendar; charset=utf-8`, inline disposition, `nosniff` and
`Cache-Control: no-cache, must-revalidate`. Static files accept GET/HEAD only.
There is no backend proxy, directory listing or general filesystem/asset alias.
Staging/private/backups/configuration cannot be selected through a URI.

Nginx's size/second-resolution file validators can coincide for a changed
calendar. Disable ETag, If-Modified-Since handling, open-file caching, gzip and
range processing in these calendar vhosts. Conditional/range requests receive
complete current 200 bytes. This favors correct updates over saving a small
feed transfer. It does not control calendar-client refresh intervals.

Public feed paths reject symlinks at every component. Frontend paths allow only
the root-managed `site/current` selector prefix; the controller rejects an
escaping, non-root-owned or writable selector target/ancestor. Nginx rejects
symlinks below that prefix, including index/asset links to private files. The
frontend deployment increment must preserve this root-managed layout. No HTML,
CSS, JavaScript application or public status producer is implemented here.

## Independent staging preview

`m5_nginx.py prepare --release-id <verified-installed-release>` is Ubuntu22.04
amd64/root/staging only. It checks the #28 layout, immutable ready release,
ports, site selector and unit-name collisions before preparation. It writes:

- `/opt/otter-staging/nginx-preview/nginx.conf`, plus the candidate unit and receipt;
- `/etc/systemd/system/otter-staging-nginx.service`, root-owned 0644.

It runs **that configuration's** `nginx -t`, `systemd-analyze verify` and systemd
`daemon-reload`, without starting/enabling the preview or reloading any Nginx
process. Existing or partial preparation is retained and refuses replacement.
Control validates source/config/unit hashes and the loaded fragment/drop-ins.
There is no production installation action, reload action or boot enablement.

The preview's own root master and `www-data:www-data` workers use the existing
Nginx binary. Its complete config does not include `/etc/nginx/nginx.conf` or
`sites-enabled`. Only `127.0.0.1` and `::1` ports **18080/18443** are bound.
The PID and all five HTTP module temp paths are explicitly placed under the
preview prefix, overriding distro defaults under `/var/lib/nginx`. They belong
exclusively to this unit. Foreground operation,
cgroup stop and SIGQUIT keep signals scoped to the preview. It does not bind
80/443, replace public routing or add the updater account to the web group.

Nginx 1.18's compiled bootstrap error-log path can be opened before it reads
any supplied config; configuration validation failures may reach that existing
log. After configuration loads, this vhost/preview disables access logging and
discards request error logs so timetable paths/query values are not recorded.
The controller keeps command diagnostics privately in
`/opt/otter-staging/admin-home/nginx-preview.log`. It emits fixed reasons and
allowlisted service state, never feeds, keys or raw exception messages.
Public health/freshness monitoring and its retention are #32 work.

`start`, `inspect`, `stop` target only `otter-staging-nginx.service`. Preparation
and start are distinct. A queued/started process is not proof of correct HTTPS;
run the real probes. This service is for controlled preview sessions, not an
unattended production web server. Stop it after acceptance. Renewal does not
automatically reload this separate daemon; a later preview session explicitly
stops/starts it to load the then-current certificate. Existing production renewal
continues under its existing configuration; production integration is #40/Gate3.

## Tests and remaining evidence

`tests/test_m5_nginx.py` covers the renderer, boundary checks, collisions,
partial failures, receipt/config tampering, drop-ins and exact unit targeting.
Root/systemd operations are modelled; these tests never provision a server.

`check_m5_nginx.py --nginx /path/to/nginx` starts an actual unprivileged Nginx
with new synthetic data, temporary certificates and ephemeral loopback ports.
It checks strict TLS/SNI for both hosts, wrong-host/untrusted-chain rejection,
GET/HEAD, MIME/cache/method/redirect behavior, denied paths, a trusted selector
and blocked file symlinks. Same-length/same-mtime replacement and concurrent
HTTP reads prove clients see complete old/new bytes. Fixtures are not website
implementation. The harness stops only its own child process and cleans its
temporary directory. Run without sudo. It never uses real credentials/data,
production config/certificates or the university. The disposable CI runner now
installs Nginx and runs this gate; this is not a server-install instruction.

`check_m5_http.py --expected-sha256 <public-file-digest> [--address ::1]` is
read-only. It connects only to staging loopback18080/18443, verifies the real
certificates with system trust and subscription-host SNI, compares exact public
bytes without printing them and checks the pre-frontend route contract. It
never follows the redirect into production. Both IPv4 and IPv6 probes must pass.
A feed replacement between digest capture/probes can cause a conservative
mismatch; capture the digest again and retry once, never change the feed to
make the test pass. Do not initialize a missing feed/store or copy a synthetic
feed into the accepted live staging calendar.

Actual franz systemd249, Nginx1.18 Ubuntu build, TLS chains, www-data file access,
loopback binds and unchanged unrelated apps/config require owner host evidence.
A tunnel is an extra operator check, not public/client-cloud fetch acceptance.
Public 80/443 behavior is deliberately unchanged until #40; #39/#40 must test
full combined Nginx configuration, both public names and real subscriptions.
Production fallback, private-status producer, final website and obsolete legacy
removal remain separate planned increments.

## Recovery

Stop a successfully prepared preview through the verified `stop` action before
reversing source or ending the session. Preserve installed releases, receipt,
configuration and inactive unit for later review. The accepted updater, database,
browser profiles and last public ICS do not need recovery for a preview failure.
No preview code path initializes, fetches, migrates or publishes data.

A failed prepare retains all partial work; subsequent prepare refuses it. An
existing prefix with no receipt reports `preview_preparation_incomplete` on
inspection/control. Return the fixed reason/step and unit properties; keep raw
admin logs private. Do not remove/adopt unknown files, use force, delete a lock,
run global `nginx -s ...`, overwrite another unit or reload production to fix it.
Only after the failure and exact files are reviewed should a follow-up archive
or bounded repair be prepared. TLS failures require certificate inspection,
not `-k`, relaxed verification or new certificates issued in this increment.

The owner apply/test guide contains exact application/reversal, private staging
bundle/install, read-only host inventory and preview start/probe/stop commands.
