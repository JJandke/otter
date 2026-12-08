# M5 systemd automation — Issue #30

Base `50fe1fa08ba450441de6babc32ff8de9728968c5`, accepted #29 tree
`93771360929cd513348763d0ecf2ecd0f747f5b5`. #27–#29 are accepted; Gate 3 is not.

## Versioned staging units

`scripts/m5_systemd.py` renders the two templates in `deploy/systemd` into five
service units and one timer. Every command refuses production before I/O.
Only audited Ubuntu 22.04 x86-64/systemd 249 is supported for installation/control.
The service invokes its release-specific final-path interpreter with `-I` and
the reviewed staging entry script; no mutable source or interpreter in a human
home, shell expansion, credential environment variables or EnvironmentFile.

| Unit | Purpose |
| --- | --- |
| `otter-staging-update.service` | One real acquisition -> ingestion -> sync -> export -> public copy |
| `otter-staging-update.timer` | Hourly UTC, 0–60 second jitter, persistent catch-up and 2-minute boot trigger |
| `otter-staging-browser-smoke.service` | Sandboxed Chromium in this unit's actual security context, no portal |
| `otter-staging-synthetic.service` | #29's 33 synthetic checks and web-group publication probe in this context |
| `otter-staging-fresh-login.service` | Real credential login with a new ephemeral profile; original persistent profile untouched |
| `otter-staging-timeout-test.service` | Intentionally exceed 3 seconds with a SIGTERM-ignoring child; verify 2-second stop/SIGKILL cleanup |

Normal units use `Type=oneshot`, `TimeoutStartSec=15min`, `TimeoutStopSec=30s`,
`KillMode=control-group`, final SIGKILL and `Restart=no`. No RemainAfterExit.
systemd coalesces starts of an already active update unit; #29's nonblocking
whole-run lock also excludes separate jobs and ordinary direct CLI runs.
Manual starts use the same installed unit through the controller, not an
alternative background process. During stopping/maintenance, use the controller;
do not bypass it with a raw CLI while its cgroup is being terminated.

The persistent timer performs one current retrieval after downtime. It does not
replay missed observations. A boot trigger also handles first enablement without
a pre-existing timer timestamp. Calendar clients choose their own refresh period.

## Security context

Run as non-login `otter-staging`, primary group only, umask 0077. Root-controlled
code/config and private credentials remain read-only. ProtectSystem=strict,
ProtectHome=yes, private tmp/devices, kernel/control-group protection and empty
capability sets apply. Writable host paths are restricted to private staging
state and its public-file directory; no production/legacy/unrelated app paths.
Use the provisioned browser prefix and a private state TMPDIR. No new dependency
downloads or privileged recurring operation occurs.

Network families allow DNS/HTTPS, Unix sockets and Chromium's netlink needs.
Browser user namespaces, executable JIT memory and ordinary owner permission
operations remain available. No sandbox-disabling Chromium flag, broad browser
namespace restriction or MemoryDenyWriteExecute is added. Candidate limits are
2 GiB and 512 tasks per job, with Nice=10; verify actual browser/live behavior
under them. Do not waive failed host checks or remove sandboxing blindly.

The job suppresses accidental Python library output and raw child stderr;
journald receives fixed JSON results. Source evidence adds only allowlisted
credential-attempt/submission booleans. No username/password/token, event data,
raw exception or diagnostic browser capture enters routine logs. Service failure
remains nonzero; queuing a job is not reporting its successful completion.

## Installation/control contract

`render --release-id ID --output NEW_DIRECTORY` works offline and creates only
fresh nonoperational files. `install` checks the accepted #28 layout and release,
all own unit names across system search paths, masks/drop-ins/enablement links,
and refuses collisions before installation. It verifies candidates with the real
`systemd-analyze verify`, writes root-owned units and a digest manifest, reloads
the manager, checks the loaded fragments, and **does not enable/start** anything.
Root-private install evidence stays below `admin-home`; failed partial installs
are never adopted or overwritten.

`inspect`, `start --mode MODE`, `arm`, `disarm`, `uninstall` verify the receipt,
root ownership/code, exact file bytes, actual loaded fragment, absence of drop-ins
and no pending daemon reload. No global setting, unrelated unit, Docker, Nginx,
certificate or old calendar unit is changed. daemon-reload reads unit files;
it does not restart unrelated services. A changed file/override stops control.

`start` queues the selected fixed staging service and reports `completed:false`.
Inspect the final unit result and its own journal JSON. `arm` first runs readiness
as the service account: valid current schema/store, exact public receipt/generation,
latest accepted live source less than 2.5 hours old, and fresh-login proof under
24 hours old bound to the current credential-file bytes. That digest stays in
the private proof, never routine output. Only then enable/start the staging timer. After arming, future
ordinary source failures do not disable it; the next hourly run retries normally.
Independent staleness alerts belong to #32.

`disarm` disables/stops the timer and stops all five own jobs with their bounded
cleanup. `uninstall` additionally rechecks/removes only matching installed unit
files and archives the manifest. It preserves releases, private history/profile,
credentials, calendars and unrelated units. No force/overwrite/update mode;
a future release switch needs a reviewed maintenance procedure. Partial/changed
installations require inspection, never generic recursive deletion.

## Explicit staging commissioning

No normal job initializes or migrates SQLite. If the staging data directory is
confirmed empty, the service-account-only `init-staging --fresh-staging-stream`
command deliberately creates a separate new staging stream once. It refuses
any existing entry; it is not missing-store recovery and selects no production
seed. Existing history must instead be verified/preserved. Production seed
provenance and backup/migration decisions remain separate checkpoints.

Provision a separate service-owned 0600 credential file at the fixed config path
without putting values in commands, environment or logs. First run browser and
synthetic units. Then real update/fresh-login units. Fresh-login creates and cleans
only a new temporary profile, uses the same canonical store/public/control lock,
and requires observed credential attempt/submission booleans. This exercises
ordinary session loss without deleting or invalidating the persistent profile.
Future provider MFA/policy changes are not disproved by one successful test.

Successful fresh login records a private proof only after its temporary profile
cleanup. Failed post-publication proof/cleanup reports nonzero while preserving
truthful public commit information. Readiness never substitutes a stale success
for a newer failed source observation.

## Acceptance evidence and reboot boundary

Offline tests cover deterministic rendering, unsafe IDs/output paths, collision
and partial-install refusal, exact loaded files/overrides, activation gating,
job privacy, real synthetic pipeline integration, separate fresh profiles,
explicit initialization and real child reaping after interrupt. Privileged and
systemd operations are modeled on macOS; that is not unit verification or Linux
hardening/cgroup evidence.

Owner acceptance on Ubuntu must establish real unit verification, sandboxed
Chromium, synthetic/group checks, timeout/cgroup cleanup, overlapping-job refusal,
headless live update/fresh login, and at least two real hourly activations. Observe
unattended operation for 26 hours during staging/final acceptance, preserving
source receipt timestamps and last-good ICS on failures.

Test persistent catch-up and whole-host reboot on an isolated Ubuntu lab first.
Stopping/starting a timer tests persistent catch-up but is not a reboot. There
is **no reboot command for shared franz** in this increment; that needs its own
maintenance approval because Overleaf/HedgeDoc also run there. Record lab host,
boot IDs before/after, timer enabled/active state, one current successful catch-up
and unchanged stream/event identities. Without such evidence, reboot acceptance
is pending, even if all source tests and normal jobs pass. Do not close #30 on
installation or queueing alone. Production cutover stays behind Gate 3.

Primary references: [systemd 249 service](https://www.freedesktop.org/software/systemd/man/249/systemd.service.html),
[timer](https://www.freedesktop.org/software/systemd/man/249/systemd.timer.html),
[execution context](https://www.freedesktop.org/software/systemd/man/249/systemd.exec.html),
[process cleanup](https://www.freedesktop.org/software/systemd/man/249/systemd.kill.html),
[unit verification](https://www.freedesktop.org/software/systemd/man/249/systemd-analyze.html).
