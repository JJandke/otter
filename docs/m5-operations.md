# M5-F — Monitoring, local backups and recovery (#32)

Accepted prerequisites: #27–#31. Gate3 is not approved. Ordinary patch application
activates nothing. New root-managed releases and **four independent staging
units** can be installed explicitly; accepted updater and Nginx units remain
pinned to their existing releases. There is no production installation action.

## Owner decisions

- Alert integration: the owner's existing **Uptime Kuma**, through its HTTPS
  Push-monitor API. Never put its token-bearing URL in Git, command arguments,
  environment variables or logs. Store it separately in the private
  `/etc/otter-staging/uptime-kuma.json` (service-owned0600).
- Backups: a separate local private folder is sufficient for this increment.
  Use the already provisioned `/var/lib/otter-staging/backups` (0700), outside
  the data directory and web tree. Off-host copying/encryption/restore is out
  of scope by owner decision. **No disaster recovery claim is made.**

## Independent monitoring and heartbeat semantics

`monitor.service` runs every five minutes, independently of the hourly updater.
It reads private atomic evidence and uses the original accepted
`source_received_at_utc_us` timestamp, never ICS mtime, backup time or receipt
reconciliation time. Warn at2.5hours; critical at6hours. New failed/held/unfinished
source observations and eligible synchronization backlog warn earlier. Unknown,
missing/malformed receipts, mismatched public bytes, failed DB checks or future
source times are not healthy. It opens diagnostics read-only; it never initializes,
migrates, approves, fetches, repairs SQLite or updates source history.

A busy updater/backup can be in the public-rename/receipt transition. While the
shared pipeline lock is held, the monitor skips mismatch/DB checks and still
ages the last committed source evidence. It therefore detects a stuck job even
while the lock is held. A separate monitor lock serializes monitors; a backup
lock does not block them. Successful skipped daily backups do not refresh dates.

Other private health checks: a verified backup younger than30hours; latest real
backup failure; projection-unready backups; free space across data, public and
backup paths (warning below10GiB or usage>=90%; critical below1GiB or>=98%).
Backup failure does not invalidate good public ICS or update source freshness.
If private paths themselves are unsafe/missing or a process is killed, absence
of successful pushes lets Kuma detect the operations failure externally.

Each completed check sends `status=up` when all checks pass and `status=down`
otherwise, with only fixed issue codes and level in `msg`. HTTP must return200
and JSON `ok:true`; redirect, invalid JSON, rejected or missing acknowledgement
fails the job. No insecure TLS, redirect following, proxy environment or retry
storm is used. Responses are bounded; the scheduled monitor has a45second outer
deadline. Push transport timeout is10seconds. TLS key logging is not enabled.

Heartbeats are **not throttled**: suppressing them would create missed-heartbeat
alarms. Configure notification repeat policy in Kuma: check interval600seconds,
zero retries for this explicit health signal, repeat/resend disabled for
transition-only notifications (or an owner-selected reminder policy), and the
owner's existing notification destination attached. Verify UI behavior against
the installed Kuma version. An API acknowledgement proves receipt, not delivery
to the owner's device. Test down, repeated down/no extra notification, recovery
and stopped-heartbeat alert before acceptance. No remote monitor or notification
configuration is changed automatically.

A failed push does not advance source/backup timestamps. It retries at the next
scheduled check. `last-health.json` stays private and records acknowledgement;
a private endpoint digest binds arming evidence to the current Push configuration.
If the monitor stops, Kuma's no-heartbeat alarm is the independent detector.
A Kuma instance on the same failed machine cannot prove whole-host monitoring;
record its actual deployment topology during final acceptance.

API behavior was verified from the upstream
[Push route source](https://github.com/louislam/uptime-kuma/blob/43ee942d84296e34a64399821987b7abe77d9356/server/routers/api-router.js).
The Push endpoint uses status/msg and acknowledges with ok; repeated-notification
and recovery decisions belong to Kuma. Do not copy its endpoint URL into a curl
command. Keep Kuma/reverse-proxy request logs private or redact its Push path/token.

## Coarse status producer and privacy

`/srv/otter-staging/public/status.json` contains **only**:

```json
{"schema":1,"checked_at":"UTC timestamp","last_successful_sync_at":"UTC timestamp or null","state":"current | stale | degraded | unavailable"}
```

This is a schema illustration, not valid generated timestamps. The actual
producer validates UTC timestamps, exact keys and enum values. It publishes
atomically using a separate private staging directory, inherited web group and
0640 final mode. It never writes the ICS, chmods the private export, exposes the
private DB/group, or follows status symlinks/hardlinks. Errors after rename can
leave the new complete document visible; acknowledgement of status durability
is withheld. Other healthy evidence is retained.

There are no event/credential/account fields, stream IDs, event counts, digests,
private paths, raw exceptions, backup diagnostics or endpoint URLs in public
status. Private health reports use only fixed codes/timestamps. Config filename
and token-bearing configuration contents are excluded by publication/bundle
guards; keep all operational state outside Git regardless of scanner coverage.

The accepted #31 Nginx config deliberately **continues returning404 at /status**.
This increment creates the safe producer, not an upgrade of its immutable preview
configuration. #37 will expose the exact status route and integrate it into the
website. No arbitrary JSON route is added. A future status consumer must treat
an unavailable document or checked_at older than10minutes as unknown, even when
an old document says current. The website/production routes remain later work.

## Verified backup sets and retention

The backup timer tries hourly at UTC minute20. The job creates **one daily set
per UTC day** and returns already_current_day for an existing verified daily set;
this retries busy/failed daily work at the next hour without rewriting a good
set or inventing a later backup timestamp. `pre-deployment` always creates a
protected separate set. The normal updater does not invoke backup as part of
its public commit, so backup failure cannot turn a good feed into a failed fetch.

Creation uses the backup lock and whole-pipeline lock, then the existing SQLite
backup API/store lock. A new private `.creating-<uuid>` directory holds:

- A standalone verified SQLite snapshot from `backup_store`, never a filesystem
  copy of a live DB or its journal/WAL/SHM files.
- Private `calendar.ics`, the last-good public bytes validated against the
  successful source receipt; it is a fallback, not an authentication backup.
- Private `manifest.json`: schema, kind/date, database verification report,
  byte digests, original success receipt and canonical projection digest.

It restores the snapshot into a fresh disposable marked store and checks the
full verification report, stream/history and canonical ICS bytes before the
set is renamed to `set-<UTC timestamp>-<uuid>`. Equality of canonical feed bytes
includes UID, SEQUENCE, DTSTAMP and LAST-MODIFIED. A valid DB with eligible sync
backlog can be preserved too, but projection_verified is false and health warns
backup_projection_pending; it is never advertised as a ready calendar restore.
A new healthy pre-deployment backup can establish a ready projection explicitly.

Keep the newest daily set for each of14UTC dates and newest set for each of8ISO
weeks (the union); pre-deployment sets and an active fallback's set are retained.
Only fully recognized, digest/schema/SQLite-verified sets are eligible for removal.
Verify the full inventory before any deletion, and recheck each removed set.
Unknown files, old standalone M2 backups, `.creating-*`, restore candidates and
incomplete work are preserved. No recursive generic cleanup occurs. Corruption,
foreign entries or interrupted deletion stop retention for operator inspection;
the new complete backup/last-good ICS remain intact. Manual snapshots require
later explicit review before deletion; they are not silently expired.

A crash after directory rename or receipt failure may leave a complete set even
when the job fails. local_backup_committed truthfully records an observed rename;
restore_verified/ok are withheld until subsequent checks/receipt updates complete.
Do not fabricate last-backup.json or adopt partial work to bypass a failure.

## Service lifecycle and acceptance

The #28 layout already provisions the separate private backup directory. No new
account/group or permission widening is needed. The operations installer uses
existing root ownership/audited Ubuntu22.04amd64/systemd249 checks, immutable
release audits, exact unit hashes and loaded-fragment/drop-in checks. It installs
only monitor/backup services and timers. It refuses collisions/partial installs,
validates candidates and daemon-reloads without starting anything. It never
repins the updater/preview, enables production, changes Nginx/Certbot or touches
Overleaf/HedgeDoc. Monitor:45s; backup:20min; stop:15s; no restart loops, capabilities
or broad writable paths beyond staging state/public.

`start` queues one fixed job and reports completed:false. Inspect final unit
state and sanitized JSON. `arm` requires currently healthy measured evidence
and a successful Kuma acknowledgement under10minutes old for the current secret
configuration; it enables only these two staging timers. `disarm` stops only
those timers/jobs and preserves all files/data/other services.

The finite synthetic gate covers real SQLite/ICS/retention/fault handling and
real TLS to a temporary fake Kuma server (strict trust, down/up acknowledgement,
untrusted-chain refusal). No live university or actual Kuma access occurs in
source tests. The optional service-account staging probe checks real web-group
inheritance for both calendar and status under a uniquely named unlisted probe
folder; it leaves synthetic public artifacts and cleans private test state.

Actual host acceptance must establish systemd verification/hardening, private
config, direct www-data status read/private-backup denial, real verified backup/
restore, successful pushes and observed Kuma notification behavior. Reboot and
26hour unattended/final website/public HTTPS acceptance remain #39–#41. Do not
claim live notification delivery or Ubuntu results from source tests alone.

Certificate expiry monitoring belongs in Kuma's **separate HTTPS monitors** for
both public names, with the approved21day warning threshold. Confirm those
monitor settings/delivery during #39/#40 after the public routes/TLS cutover;
the currently broken legacy proxy/www TLS must not be relabelled healthy.
The private OTTER account is not granted access to Certbot keys to implement
an expiry check. This increment's Push monitor covers pipeline/local backups/
disk and monitor liveness, not external public HTTPS reachability/certificate
renewal success. Off-host disaster recovery remains explicitly out of scope.

## Recovery runbook

1. Preserve the last public ICS and all evidence. Disarm only the accepted
   staging updater with its existing controller before live recovery; keep the
   new monitor active to report maintenance/degradation. Take a protected
   pre-deployment snapshot first when the live store is healthy/readable.
2. Select a verified set by its exact ID. `drill` restores only to a disposable
   fresh private destination. `restore --destination backups/restore-<uuid>`
   preserves a fresh candidate and verifies report/projection. Existing or
   out-of-folder destinations are refused. No automatic live DB replacement,
   migration, sync/fetch or stream reset is permitted.
3. For public fallback, `recover-public --backup-id ID --confirm-public-recovery`
   records fallback-active before using the accepted atomic publisher at the
   same public filename. The live DB and success receipt are left unchanged.
   Failed/uncertain publication remains a failure with a maintenance marker.
   Monitor reports degraded or unavailable, never a new synchronization time.
4. Promotion of a DB candidate is a separately reviewed stopped-writer step:
   preserve the old data directory, move the verified candidate into the fixed
   data path, verify schema/stream/ICS, reconcile old private publication evidence
   against the selected backup manifest, and deliberately resume. Do not rename
   a live SQLite file, blindly copy a receipt from a different generation, or
   delete pending evidence. Inspect actual generations/receipts before preparing
   the exact promotion commands; normal recovery never runs init.
5. After a successful normal pipeline restores current matching bytes/history,
   `clear-fallback` verifies the accepted source receipt, generation and public
   bytes, and refuses pending publication before removing the maintenance marker.
   Then verify healthy current source/backup evidence and Kuma recovery. Re-arm
   the existing updater only through its accepted readiness workflow.

The apply/test guide provides exact staging commands and a reversible public
fallback drill. It intentionally provides no blind DB directory swap on shared
franz: a real damaged-store promotion needs a concrete verified candidate and
receipt state. Pipeline/backup/monitor locks are persistent; never delete them.
