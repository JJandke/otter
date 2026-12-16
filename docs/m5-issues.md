# M5 Issue and dependency map

All Issues below are real GitHub Issues in the existing **M5 - Deployment &
Production** milestone (number 5). Gates 1 and 2 were approved on 7 December
2026. Gate 3 has not been approved. Creating a tracking Issue does not establish
implementation, passing host tests or production acceptance.

| Planning label | GitHub Issue | Dependencies | Delivery purpose |
| --- | --- | --- | --- |
| M5-A | [#27](https://github.com/JJandke/otter/issues/27) | Gate 1 (approved) | Audit and legacy compatibility contract |
| M5-B | [#28](https://github.com/JJandke/otter/issues/28) | #27 | Reproducible environment and permissions |
| M5-C | [#29](https://github.com/JJandke/otter/issues/29) | #28 | Finite pipeline and atomic public publication |
| M5-D | [#30](https://github.com/JJandke/otter/issues/30) | #29 | systemd automation and reboot recovery |
| M5-E | [#31](https://github.com/JJandke/otter/issues/31) | #27, #28, #29 | Nginx HTTPS and preserved subscription routes |
| M5-F | [#32](https://github.com/JJandke/otter/issues/32) | #29, #30 | Monitoring backups and recovery |
| M5-W | [#33](https://github.com/JJandke/otter/issues/33) | #27 | Website redesign |
| M5-W1 | [#34](https://github.com/JJandke/otter/issues/34) | #27 | Website requirements and German content |
| M5-W2 | [#35](https://github.com/JJandke/otter/issues/35) | #34 | Dark developer-tool design and approval |
| M5-W3 | [#36](https://github.com/JJandke/otter/issues/36) | #35 | Static accessible frontend implementation |
| M5-W4 | [#37](https://github.com/JJandke/otter/issues/37) | #36, #29, #32 | Calendar links copy and status integration |
| M5-W5 | [#38](https://github.com/JJandke/otter/issues/38) | #37, #31, #28 | Website staging and compatibility testing |
| M5-G | [#39](https://github.com/JJandke/otter/issues/39) | #30, #31, #32, #38 | Staging acceptance and cutover rollback rehearsal |
| M5-H | [#40](https://github.com/JJandke/otter/issues/40) | #39 | Approved production cutover and legacy removal |
| M5-I | [#41](https://github.com/JJandke/otter/issues/41) | #40, #32, #38 | Final M5 acceptance and operational handover |

The website parent #33 has native GitHub sub-Issues #34, #35, #36, #37, #38.
Dependencies are also written into each Issue body. The parent tracks delivery;
it is not a separate frontend implementation increment.

## Implementation order

Backend: #27 -> #28 -> #29 -> #30 -> #31 -> #32 -> #39 -> #40 -> #41.
Website: #34 -> #35 -> #36 -> #37 -> #38.
The website design gate is already satisfied; requirements/design records are
formalized without asking for the same approval again. Interleave website work
only as separately accepted increments; the staging/cutover rehearsal waits
for the completed approved website and required backend operations work.

## Current increment and owner workflow

Issues #27–#31 (including the generated uv-lock fix) are accepted by the owner.
Current delivery: #32, independent Uptime Kuma monitoring, coarse status producer,
verified daily local backup sets/retention and fresh-destination/public fallback
recovery. The owner selected existing Kuma alerts and a separate local backup
folder; off-host copying/encryption/restore is out of scope and unverified.
Source patches activate nothing. Owner host checks must establish actual unit
hardening, Push acknowledgements AND notification/throttling/recovery delivery,
private backup restores and group boundaries. Website status routing is #37;
production routing, external HTTPS monitoring and legacy removal stay behind
Gate3/#39–#40. No prior architecture/design approval is requested again.

For each implementation increment, deliver a git-apply-compatible patch with
exact base/prerequisite changes, real Issue references, Conventional Commit
suggestion, actual tests/results, macOS/PyCharm and Ubuntu verification, and
explicit application, reversal and commit commands. The owner applies/tests
and reports results before the next implementation Issue starts.

Keep Issues open until their acceptance evidence is available. Gate 1/2
approval alone does not close deployment, frontend or final acceptance Issues.
Do not push/merge/deploy or remove the old service as a side effect of patch
preparation. Keep live secrets, profiles, DBs, backups and private reports out
of Git. Never remove lock files or reset identity history to recover.

See [deployment and compatibility](m5-deployment.md) and
[approved website requirements](m5-website.md).
