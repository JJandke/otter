# M5 finite pipeline and atomic public copy — Issue #29

Prerequisites: accepted #27 and #28. Base commit
`548ec3a8eafdeae522df42475f32a8629eae30ea`, tree
`50ce9a93e663f4c79351b250015ab59ae09349a3`. Gate 3 is not approved.

## Runtime contract

`otter pipeline` adds one finite pass using the accepted Python interfaces
underlying `fetch`, `sync` and `ics-export`. Fetch already includes M2 ingestion;
there is exactly one M1 acquisition. No new dependency/schema or lifecycle policy
is introduced. No initialization, migration, quarantine approval, retry loop,
dependency installation, HTTP process or timer is part of this command.

1. Validate existing, separate physical data/profile/export/control/public paths.
   Refuse root execution, canonical production paths and the legacy tree.
2. Take `pipeline_lock(control_directory)` nonblocking, before acquisition or
   opening the store. Retain its persistent inode. Manual/scheduled runs and
   future backup/restore/deployment maintenance share this API/lock. Keep M4's
   output/profile locks and hold `Store.exclusive()` across the entire run.
3. Reconcile any pending publication before acquiring more source data.
4. Fetch through `M1Provider`/`IngestionService`. Require a newly created accepted
   live observation, eligible receipt, no operator approval and direct API
   evidence. An old ready generation, import, held/failed fetch or replayed
   receipt cannot authorize publication.
5. Synchronize and require a positive generation, at least one processed receipt,
   cursor exactly at this fetch and no eligible backlog. A partial committed
   prefix after sync failure remains private until a later complete run.
6. Export privately at that exact expected generation. Require a conclusive M4
   result. Reconstruct the accepted projection and require the file bytes,
   length, event count and digest to agree. Independently validate the bytes.
7. Durably record the candidate's receipt before calling the public publisher.
   Publish a separate validated copy; never chmod or expose the private export.
8. Reconcile public bytes/durability, durably record success, then remove the
   pending receipt. Identical bytes preserve public inode/mtime and ICS metadata
   while a new accepted source receipt advances the source-check timestamp.

All inputs must already exist, including the private `.m1-state` directory.
Credentials use the accepted explicit loader, outside these five runtime trees,
owner-private and single-linked. Headless authentication and the existing fetch
budgets apply; `--decline-passkey` is explicit. No interactive sign-in is added.

The command is a finite job, not an hourly scheduler. #30 adds the outer systemd
deadline, termination of its process group, timer and reboot behavior. Ordinary
manual Ctrl-C invokes existing browser/context cleanup. SIGKILL/power loss cannot
guarantee cleanup; persistent locks release with process exit and private orphan
staging files are never adopted or published. Do not remove lock files.

## CLI

After explicit staging commissioning (not done by applying this patch), invoke
the selected root-managed release as **otter-staging**, never root:

```sh
/opt/otter-staging/releases/RELEASE/.venv/bin/python -m otter pipeline \
  --directory /var/lib/otter-staging/data \
  --state-dir /var/lib/otter-staging/runtime/.m1-state \
  --credentials-file /etc/otter-staging/credentials.env \
  --private-output /var/lib/otter-staging/export/calendar.ics \
  --public-directory /srv/otter-staging/public \
  --control-directory /var/lib/otter-staging/control \
  --public-group www-data
```

Set `PYTHONPATH` to that release's `src` and `PLAYWRIGHT_BROWSERS_PATH` to the
explicit provisioned browser prefix; use the sanitized service environment.
This example intentionally does not initialize a store or provision credentials.
Missing/corrupt/migration-required history fails; it is never replaced with a
fresh stream. Select and verify a seed during later commissioning.

Add `--reconcile-only` to reconcile existing evidence without fetching. It still
checks path/owner boundaries, store integrity and the same locks. No pending
receipt returns `reconciliation:"none"`; this does not assert source freshness.

CLI envelope: `command:"pipeline"`, `ok`, safe result and finish timestamp.
Exit 0 means the requested run/reconciliation completed, 13 means a pipeline
failure (see result phase/fixed reason), 130 means caught interruption. Normal
CLI/configuration errors retain the existing safe codes. Publication results
refer to the **public** calendar, not M4's private rename. No source event,
credential, account, private path or raw exception is printed.

## Public-file boundary

Linux public parent: service:www-data **02750**. Every component is opened via
no-follow directory descriptors. The final name is fixed `calendar.ics`, regular,
single-linked, service-owned, www-data group and **0640**. Reject symlinks,
hardlinks, FIFOs, unsafe modes, wrong group/owner and observed destination changes.

A newly created random staging subdirectory inherits www-data and setgid from
the parent. Its **02700** mode denies group/other access; the staged file begins
0600. Do not reapply setgid with chmod or chown: the service need not be a member
of www-data. Validate/read back the complete file, set 0640, fsync file and stage,
recheck the destination and atomically rename on the same filesystem; fsync the
public parent. Replacements never expose a partial file. Open old handles remain
complete old snapshots.

macOS directory modes may omit setgid; its native parent-group inheritance is
used for development tests. Darwin accepts 0750/02750 public and 0700/02700
staging directories. Linux always requires the setgid modes and checks the
actual file group. Passing macOS does not prove Linux group inheritance.

The whole-run/store locks coordinate legitimate writers. Root or an uncoordinated
process with the same UID can still replace filesystem entries; observed changes
are refused, but POSIX rename is not a compare-and-swap against a hostile owner.
All operational writers must use the control lock. Nginx later exposes only exact
final files, not private staging directories or directory indexes.

## Commit points and reconciliation

| State | Result/recovery |
| --- | --- |
| Upstream/held/sync/private export failure | No public publication; last successful source receipt unchanged |
| Public staging/write/validation/file-fsync failure | Old public file retained; pending evidence may remain |
| Rename failed before committing | `published:false`, nonzero; reconcile checks old digest and abandons pending intent without advancing success |
| Rename succeeded then error/interrupt or parent fsync failed | Nonzero, `published:true` if observed or null if unknown; durability uncertain/unknown, complete bytes may already be visible |
| Durable public rename then receipt failure | Nonzero with truthful public `published:true`/`synced`; keep good ICS and reconcile pending receipt |
| Identical public bytes | No replacement/mtime change; successful current source evidence recorded |

`control/pending-publication.json` stores schema 1, run/observation UUID,
attempt/generation, original `source_received_at_utc_us`, candidate digest/size/
count and previous public digest. It contains no event/credential data and is
0600. `last-success.json` adds reconciliation flag/recording timestamp. Never
use the recording timestamp as the source freshness timestamp.

Reconciliation revalidates the persisted accepted live receipt and exact ready
generation/projection. Matching public bytes are directory-fsynced and recorded
using the **original** source timestamp, with no fetch/rename. If bytes match the
previous digest (or original absence), abandon the uncommitted pending intent;
never auto-promote a candidate. Unexpected bytes, changed generation, invalid
evidence or tampered manifest stop for operator inspection. Do not delete the
receipt/history to make the check pass. A later source failure does not refresh
the previous success timestamp. Status/alerts/backup retention arrive in #32.

## Explicit empty-calendar policy

The publisher supports M4's validated, explicitly opted-in zero-VEVENT profile;
it never invents an event. Every empty **fresh source** snapshot remains suspicious
under accepted M2 policy. The unattended pipeline does not approve it, bypass the
new-live-receipt gate, or publish an old operator-approved empty generation as a
new successful fetch. It retains the last valid public calendar. Explicit empty
commissioning/review is an operator procedure, separate from normal hourly runs.

## Verification and limits

`scripts/check_m5_pipeline.py` runs finite synthetic M1-to-public integration,
real SQLite/lifecycle/ICS/receipt/filesystem checks, overlap, concurrent readers,
injected I/O faults and process-kill recovery. Only M1 transport and clocks are
fake. It creates disposable initialized stores/profiles, never opens the normal
staging data/profile and makes no university requests. Physical power-loss,
real authentication, hourly/reboot operation and hosted-client behavior remain
later acceptance work.

On Ubuntu, the optional `--staging-public-probe` runs only as otter-staging without
membership in www-data. It creates a unique `.otter-m5-probe-<hex>` directory below
the existing staging public parent and runs a real synthetic pipeline into it.
Only a synthetic ICS remains there for the operator's separate www-data read
check. Private test state is cleaned up. Do not advertise this test URL. Source
patch reversal leaves inert staging artifacts/account/history intact.

References: [Linux mkdir/group inheritance](https://man7.org/linux/man-pages/man2/mkdir.2.html),
[Apple filesystem permissions](https://developer.apple.com/library/archive/documentation/FileManagement/Conceptual/FileSystemProgrammingGuide/FileSystemDetails/FileSystemDetails.html).
