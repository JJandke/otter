# M5 deployment and legacy compatibility contract

Issue #27. Baseline: `a427c9543e922bc1dd54cebddc17320d6318507b`;
tree: `59acc598cab547476d2ab55ea5ca2e834b5285ea`.

This documentation increment changes no runtime, dependency, schema, test,
service or production data. The components below are approved requirements,
not an assertion that deployment tooling already exists. Follow the
[Issue map](m5-issues.md) one accepted increment at a time.

## Approvals and audience

| Gate | Owner decision |
| --- | --- |
| 1 - architecture/Issues/migration | Approved 7 December 2026; direct-domain subscriptions only |
| 2 - website | Approved 7 December 2026; revised dark design B and its desktop/mobile states |
| 3 - production cutover | Not approved; separate explicit approval required after staging |

One authenticated university account supplies one common timetable for the
approximately 30 students of **BIN-T25-F-2**. There is no visitor registration,
per-user calendar creation, iCloud publishing or other external publishing
bridge. Share the existing direct-domain URL with the course. This distribution
audience does not impose a technical 30-user access restriction: anyone obtaining
the anonymous URL can fetch it. Do not silently add an incompatible login gate.

The owner permits retiring all old API functionality and removing the legacy
service/installation. That permission is exercised only through Gate 3's reviewed
cutover/removal inventory after validating the replacement and static fallback.
Development and staging leave the legacy installation and unrelated applications
untouched.

## Verified audit (7 December 2026)

The operator supplied read-only SSH command output; this assistant did not
connect to or change the server. These are audit-time observations, not live
monitoring results. Raw diagnostics and private data do not belong in this repo.

| Item | Established fact |
| --- | --- |
| Host | `franz`, Ubuntu 22.04.5 x86-64, kernel 5.15.0-164, systemd 249 |
| Capacity at inspection | About 71 GiB disk and 5.4 GiB memory available; no swap |
| Web server | Nginx 1.18.0, worker user `www-data`, distinct calendar/Overleaf/HedgeDoc/default vhosts |
| Existing runtime | Ubuntu system Python 3.10; separate uv-managed 3.12.14 under the operator's private home |
| Accepted M4 checkout | `~/otter/m4-verify/otter`; clean `main`, commit/tree above, matching remote main |
| M4 environment | Python 3.12.14, SQLite 3.53.1, Playwright 1.62.0, icalendar 7.3.2, vobject 0.9.9 |
| Legacy installation | `/home/ubuntu/provadis_timetable`, Node/Express with a Puppeteer profile |
| Legacy systemd unit | `calendar.service`, user `ubuntu`, inactive and disabled; no port 3000 listener |
| Proxy | Calendar HTTPS vhost proxies all paths to `localhost:3000` |
| Observed responses | Bare-domain root/feed: HTTP 502 with valid TLS; `www` fails certificate hostname verification |
| Certificates | Separate bare and `www` calendar certificates, each covers its own hostname; both expire 24 January 2027 |
| Certificate defect | Existing vhost assigns only the bare certificate to both server names |
| Renewal | Certbot 1.21.0, nginx authenticator/installer, persistent timer; most recent reported `certbot -q renew` exit 0 |
| Cron/user timers | Matching cron output names only certbot; no operator user timers; no OTTER cron scheduler identified |
| Other services | Overleaf proxies to 8085; HedgeDoc to 3080; their existing containers and databases remain out of scope |

A Certbot exit 0 does not prove a renewal occurred. Local Host/SNI probes do not
prove public DNS or outside-network reachability. Existing cached browser
directories do not prove the new service account can launch them.

The installed `browser_flow.js` is identical to `schedule-validation.mjs`: it
contains validation helpers only and cannot fetch or replace timetable data.
The old server would reject such an update because its data-file mtime did not
change. The disabled service was not restarted to demonstrate this diagnosis.

The old `/calendar.ics` handler creates new events for every request without
specifying IDs. Its installed ical-generator 9.0.0 initializes each with
`crypto.randomUUID()`. No persistent legacy UID mapping can be derived from this
installation. Preserve URLs, but do not promise that old random event identities
can be migrated or that every client reconciles the initial transition identically.

One private M2 database was located in `~/otter/m2-verify/otter/.otter-data`.
No durable M3/M4 database or ICS was reported in the bounded locations searched.
Schema, provenance/account and production suitability of that M2 database remain
unverified. Do not publish the small legacy JSON or assume it is a valid seed.

## Route contract

| Route | Approved behavior |
| --- | --- |
| `https://calendar.43d9d19c.ddns.net/calendar.ics` | Direct static ICS, GET/HEAD, exact path retained |
| `https://www.calendar.43d9d19c.ddns.net/calendar.ics` | Same file directly, correct certificate for this hostname |
| HTTP equivalents | Redirect to same-host HTTPS with URI preserved |
| `webcal://<calendar hostname>/calendar.ics` | Retain hostname/path; test actual client transport and launch behavior |
| `/` | New static German website for the one course |
| `/status` | Optional new sanitized static status contract; no old-schema compatibility promise |
| `/nextlesson`, `/update` | Retired; explicit 410 is the default, with no public fetch trigger |
| `/events.json` | No implemented route existed in the examined server; 404 by default |

Use the existing separate certificates in separate calendar-only HTTPS server
blocks. Retain both lineages and renewal scheduling; no reissue or consolidation
is needed simply for this migration. Nginx exposes only exact final public files
and site assets, with directory listing off and private/staging files denied.
Use calendar MIME/charset, an inline filename and revalidation-friendly caching.
Neither HTTP Refresh nor an ICS TTL controls a calendar client's polling schedule.
Do not modify shared TLS/proxy includes, default routing, unrelated vhosts,
containers or databases. Validate candidate configuration before any authorized
graceful reload; do not run Certbot renewal/dry-run in this documentation increment.

## Approved installation layout

All new paths must be checked for collisions during #28; refusal is preferable
to overwriting unknown work. Private data/export paths are physical, with no
symlink ancestors. The executable release selector may be a root-managed symlink.

| Path | Owner/mode and purpose |
| --- | --- |
| `/opt/otter/releases/<commit>/` | Root-owned, service-readable, not service-writable; source and final-path venv |
| `/opt/otter/current` | Root-managed executable release selection |
| `/opt/otter/python/` | Independently provisioned pinned Python; never depend on the operator's private home |
| `/opt/otter/browsers/` | Root-managed browser binaries matching pinned Playwright; explicit runtime search path |
| `/etc/otter/` | Root:otter 0750, nonsecret configuration and named credential file |
| `/etc/otter/credentials.env` | otter:otter 0600; explicit credential loader, outside source/legacy tree |
| `/var/lib/otter/data/` | otter:otter 0700, DB/marker/lock files 0600 |
| `/var/lib/otter/runtime/.m1-state/` | Dedicated private browser state, separate from data; recognized basename |
| `/var/lib/otter/export/` | otter:otter 0700; M4 output stays 0600 |
| `/var/lib/otter/backups/` | Private verified backups; no web-server access |
| `/var/lib/otter/control/` | Stable whole-run lock and private receipts/manifests |
| `/srv/otter/site/<release>/` | Root-managed static assets; service cannot alter site source |
| `/srv/otter/public/` | otter:www-data 02750, final public files 0640 |

The `/var/lib/otter` parent is private and is not itself a marked SQLite store.
Nginx receives no access to that tree or the private group. Test inherited public
group/mode after atomic replacement, which creates a new inode. Do not chmod M4's
private output into a web artifact. Do not relocate/copy a prebuilt venv.

Use a non-login `otter` account and the accepted Python 3.12.14/uv 0.13.9 lock
workflow. Production excludes test groups; validation includes the locked test
group. Keep the current virtual-project/PYTHONPATH model. The development setup
script also configures Git hooks and is not a production installer. Dependency
and browser installation happen in provisioning, not every hourly run.

Staging uses separate `otter-staging` account/config/state/units/public paths.
Only immutable root-managed binaries may be shared. Use synthetic data first,
then private real-data testing via a loopback-only preview and SSH tunnel.
Tunnel-only preview cannot prove a cloud calendar provider can fetch the feed.

## Finite update and publication contract

M5 adds orchestration over the accepted CLI. `fetch` already combines M1 retrieval
with M2 ingestion; do not perform a second independent source fetch.

1. Acquire a stable nonblocking whole-run lock shared by scheduled/manual runs
   and backup/deployment maintenance. Retain the existing store/profile/export
   locks; never remove persistent lock files to force progress.
2. `fetch`: require exit 0, successful structured output, an accepted live receipt
   and `eligible_for_sync:true`. Retain the current receipt/attempt privately.
   No automatic quarantine approval or relaxed assessment thresholds.
3. `sync`: require success, initialized/caught-up state, zero eligible backlog
   and a cursor including this run's accepted receipt. Capture its generation.
4. `ics-export`: use that exact expected generation and the existing private
   exporter. Require validated bytes and a conclusive successful result; handle
   the accepted legitimate empty-calendar exception explicitly.
5. Promote only that verified artifact to the public destination: same-filesystem
   private staging, final readable group/mode, validation/readback, file fsync,
   atomic replacement and directory fsync. Reject link/path substitution.
6. Preserve public inode/mtime for identical bytes while recording a successful
   source check. Reconcile publication and status receipts without falsely
   interpreting an old ready database/export as a newly successful source run.

Failed fetch, held snapshots and failed/incomplete sync must never replace the
last valid public calendar. A process kill or fsync error after public rename
may leave a complete new artifact despite nonzero termination: report uncertainty
and reconcile actual bytes; never claim an already committed rename did not occur.
HTTP readers see complete old or complete new bytes, never partial content.
Backup/status failure after successful publication does not invalidate good ICS.

Use a finite systemd 249-compatible oneshot service and an hourly persistent
calendar timer; no RemainAfterExit or fast Restart=always loop. Set an explicit
timeout (initial candidate 15 minutes), bounded termination and child cleanup.
Keep the browser sandbox; test hardening under the actual account. Do not disable
Chromium sandboxing, blindly block its namespaces or assume the old Node memory
limit is suitable. The whole-run lock also covers direct manual invocations.

Persistent catch-up is one current retrieval, not invented missed observations.
Nginx serves the last calendar while the updater is down. Reboot tests use an
isolated test host first; rebooting shared franz requires a separately approved
maintenance window. Unit restart alone is not evidence of whole-host recovery.

## Operations, seed and rollback requirements

Owner update for #32 (15 December2026): use the existing Uptime Kuma Push
monitor and the separate local private backup folder. Off-host backup/encryption/
restore is out of scope for now; no disaster recovery claim is made. See
[implemented operations contract](m5-operations.md). The off-host recommendations
below remain future requirements before claiming that capability.


Private logs use allowlisted phases/reasons/counts/durations and receipts. No
raw payloads, account/event fields, credentials, cookies, tokens, paths or
exception strings in routine public diagnostics. Public status, if implemented,
contains timestamps and coarse state only; unknown/unavailable is not healthy.
An independent check detects silent updater stoppage as well as explicit errors.
Initial thresholds: stale warning 2.5 hours, critical 6 hours, backup age 30 hours,
certificate expiry warning 21 days, and disk warning below 10 GiB or over 90%.
Tune measurements during staging and verify the actual notification destination.

Daily backups use the existing SQLite backup API, verification and the whole-run
lock, not filesystem copies of an active database. Initial retention: 14 daily
and 8 weekly verified copies plus pre-deployment/pre-migration snapshots. Save
public-byte manifests and a private static fallback. Same-host copies do not
prove disaster recovery; choose an encrypted off-host destination and restore it
before claiming that capability. Do not commit any backup or browser state.

Select a production seed deliberately: prefer a verified authoritative M3/M4
store if one exists; otherwise inspect the reported M2 store and restore/migrate
a verified copy. A fresh stream is an explicit one-time commissioning decision,
never a missing/corrupt-database fallback. Preserve stream/UID/revision history.
Synthetic imports are not live production evidence. Migration is explicit,
backed up and compatible with the selected release; code reversal does not
automatically reverse schema or data changes.

Staging must exercise at least 26 hours unattended operation, overlap/failure
handling, reauthentication, publication crashes, restore, approved reboot checks,
permissions, both hostnames, website and actual client subscription behavior.
The first production cutover requires a frozen release, reviewed exact commands,
verified seed, valid initial feed, fallback, before/after unrelated-service
checks, abort criteria and explicit Gate 3 approval.

Functional rollback serves a previously validated static calendar at the same
URLs. Reverting to the observed broken legacy proxy is not a working fallback.
After replacement/fallback checks pass, execute only the reviewed legacy-removal
inventory. Never delete new OTTER state, shared certificates/runtimes or unrelated
applications. Preserve only approved private rollback evidence; do not archive
plaintext credentials/profile data into broadly readable files.

Backup/alert destinations, seed verification, service-account execution and real
client reconciliation are remaining implementation/acceptance checkpoints, not
unresolved Gate 1/2 approval blockers. See the [website contract](m5-website.md).
