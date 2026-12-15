# M5 environment and release provisioning - Issue #28

Exact base: `22a4d810a5f8af9798ee99ef33522e8726159773`.
Equivalent accepted #27 tree: `7aff66d12f1bed75e5b61f3eb2f792045167d0d7`.
Prerequisites: accepted M1-M4 and #27. No dependency, schema or application CLI
change. See [the approved contract](m5-deployment.md) and [Issue map](m5-issues.md).

## Implemented scope

`scripts/m5_environment.py` is a Python 3.10+ standard-library bootstrap tool.
Its bundle/inspection/plan commands run on macOS and Ubuntu without credentials.
Its layout/install/check commands target only the audited Ubuntu 22.04 x86-64
staging environment, under root control. Production layout can be printed, but
every production apply/check operation fails before touching its paths.

| Command | Effect |
| --- | --- |
| `plan --environment staging` | Print nonsecret paths/pins; no writes |
| `plan --environment production` | Print future layout; no production implementation/activation |
| `bundle --revision FULL_HASH --output OUT.tar` | Create a deterministic source tar from an explicit Git commit/tree; never copy working-tree/ignored state |
| `inspect-bundle FILE --sha256 HEX` | Verify external digest, structure, file hashes, modes and manifest; no extraction |
| `layout --environment staging --apply` | Root creates a new locked non-login staging account and fresh isolated directories/configuration |
| `install --environment staging --apply --bundle FILE --sha256 HEX` | Root verifies bundle then creates its final-path release/venv, pinned managed Python and matching browser binaries |
| `check --environment staging --release-id ID` | Check root ownership/modes/source/runtime and actual service/Nginx access; no state/store initialization |
| `check ... --browser` | Also create/remove an ephemeral sandboxed browser profile as the staging account; no university access |

No systemd unit/timer, Nginx route, TLS certificate or current-release symlink is
installed or activated. No credential file or SQLite database is created. The
legacy installation and unrelated applications remain unchanged. The site,
pipeline and public-file publisher belong to later Issues.

## Source bundle contract

Require an explicit full Git commit or tree ID, not a mutable branch name. This
supports packaging the exact reviewed/staged patch before the owner commits.
Commit bundles use that commit as release ID; tree bundles use `tree-<tree-hash>`.
Read Git objects, not local file contents.

The manifest records commit/tree, Python 3.12.14, SQLite 3.53.1, uv 0.13.9,
Playwright 1.62.0, icalendar 7.3.2 and every source file's SHA-256/mode. The tar is
deterministic, uncompressed, bounded to 64 MiB with at most 4,096 source entries
and 8 MiB per file. It carries no virtual environment or downloaded browser.

Reject source links/submodules, private runtime/profile/credential paths,
database/calendar captures and recognized secret patterns. This guard does not
replace reviewing the selected Git tree; it is not a comprehensive secret
scanner. Output must be a new nonoperational `.tar` outside the checkout, never
under the legacy installation or system deployment trees. Existing output is
never overwritten. A failed write may leave an incomplete owner-private output;
inspect it and choose a new output name rather than treating it as successful.

The receiver requires SHA-256 supplied separately by the operator. Matching only
the embedded manifest is not source authenticity. Reject duplicate paths,
absolute/parent traversal, symlink/hardlink/special/sparse entries, file-parent
conflicts, unapproved modes and mismatched versions/content before extraction.
The installer does not use `tar.extractall`; it creates new files under a fresh
root-private release. No failed/incomplete release is silently adopted.

## Staging layout and ownership

`layout --apply` first checks all four top-level destinations, their physical
root-owned ancestors and the absence of the staging account/group. Any collision,
even an empty unrelated directory or dangling symlink, stops before account
creation. Existing accounts are not adopted or chmod/chowned into compliance.

| Location | Ownership/mode |
| --- | --- |
| `/opt/otter-staging` and `releases`, `python`, `browsers`, `tools` | root:root 0755 |
| `/opt/otter-staging/admin-home` | root:root 0700; separate uv cache/private install log |
| `/etc/otter-staging` | root:otter-staging 0750 |
| `/etc/otter-staging/environment.json` | root:otter-staging 0640, nonsecret course and path configuration |
| `/var/lib/otter-staging` | otter-staging:otter-staging 0700 |
| `data`, `runtime/.m1-state`, `export`, `backups`, `control`, `cache`, `tmp` below it | Same private owner and 0700 |
| `/srv/otter-staging` and `site` | root:root 0755 |
| `/srv/otter-staging/public` | otter-staging:www-data 02750 |

The account has its own primary group, locked password, `/usr/sbin/nologin`
shell and no supplementary groups. It is not added to www-data. The public
directory's setgid inheritance supports group-readable publication later; private
state is not made readable to Nginx. Exact modes and the recorded UID/GID are
checked, not repaired, on subsequent verification.

The root layout marker contains no credentials. A root-private creating receipt
remains if account/directory creation fails. There is deliberately no broad
automatic delete/userdel rollback: inspect partial state instead of deleting
unknown work. Root/operator actions remain a reviewed trust boundary.

## Reproducible final-path installation

Supply a reviewed root-owned regular uv 0.13.9 executable at
`/opt/otter-staging/tools/uv`, mode 0755. The tool verifies its version and uses
an explicit sanitized environment. It never uses an interpreter, cache or
browser profile from `/home/ubuntu`. No dotenv or caller shell is sourced.

Installation runs:

- `uv python install 3.12.14 --no-bin` into the explicit managed Python prefix.
  No system Python replacement or user-bin link is created.
- A new venv at its final release path, using that managed interpreter.
- `uv sync --locked --no-build --no-default-groups --no-install-project --no-install-workspace`,
  with copying instead of cache hardlinks.
- Chromium installation through the pinned release's Playwright into
  `/opt/otter-staging/browsers/playwright-1.62.0`. Browser GC is disabled for this
  private prefix; unrelated caches are not touched.

No test group/vobject is installed into the deployment venv. Source file digests
are rechecked after synchronization. Code, Python and browser trees must be
root-owned with no group/world-writable files; code symlinks resolve only inside
the managed prefix. No browser sandbox bypass is added.

Issue #30 correction: uv 0.13.9 explicitly generates an empty `.venv/.lock`
with mode 0666, independently of umask. Immediately after successful uv sync,
while the **new** release is still root-private 0700, the installer validates
that exact generated lock's owner/group, regular-file type, single link, empty
contents, safe parent and nonexecutable mode. It takes a nonblocking exclusive
flock and fchmods the same inode to 0644, then fsyncs it. It never unlinks,
truncates or creates a missing lock. A busy/unsafe lock fails closed. The final
read-only audit still rejects every other group/world-writable release entry;
this is not a wildcard exception for lock files. No uv command runs hourly.

An incomplete receipt precedes environment construction. The separate installed
receipt is written only after setup completes; it is not browser acceptance.
A nonblocking root-owned persistent installer lock excludes overlapping installs.
An existing release path is refused, including after failure. Do not move a
completed venv or remove a lock to force progress.

`check`/`check --browser` are read-only: a missing release reports
`release_not_found`; a root-owned 0700 or 0755 release lacking its ready receipt
reports `release_incomplete` before any runtime/browser launch. Malformed ready
metadata reports `invalid_release_receipt`. Checks never normalize permissions
or manufacture readiness. Completed releases still undergo the full mode/digest
audit, including `.venv/.lock`.

Preserve failed releases and their receipts as evidence. Recovery from the uv
lock failure is a fresh bundle/release ID using this corrected installer, at a
new final path. Do not chmod/adopt the old release, edit ready receipts, disable
audits or reuse/move its venv. Use only the newly verified release ID for later
unit rendering/installation. Data/profile/credentials/public-calendar paths and
the existing staging account remain unchanged; do not rerun layout/init.

Install output is captured in root-private
`/opt/otter-staging/admin-home/install.log`; CLI output uses fixed reasons/step
names, not raw network/package failures. Preserve private diagnostics and return
sanitized results. No credentials enter this installer.

## OS dependencies and privileged acceptance

The installer downloads Python/dependency/browser artifacts, but runs no
apt-get, OS upgrade or `playwright install-deps` automatically. With the new
release interpreter, enumerate actual pinned Chromium requirements before
considering OS changes:

```sh
sudo env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin \
  HOME=/opt/otter-staging/admin-home \
  PLAYWRIGHT_BROWSERS_PATH=/opt/otter-staging/browsers/playwright-1.62.0 \
  "/opt/otter-staging/releases/$otter_m5_release/.venv/bin/python" \
  -m playwright install-deps --dry-run chromium
```

In Playwright 1.62 the Linux dry-run simulates dependency installation and can exit
nonzero for missing packages. Keep its exact proposed packages/output for review.
Do not blindly run an OS upgrade or `--with-deps`; return the missing-package
plan if changes need assessing against unrelated services. The host already
passed M4 browser tests, which do not prove the new account's access.

`check --browser` runs the existing M4 smoke under **otter-staging**, using an
ephemeral private profile and `chromium_sandbox=True`. It reports actual
Python/SQLite/package versions, verifies absence of vobject, and checks that
service code is not writable. A separate probe runs as **www-data** to verify it
cannot traverse private state. This tests actual DAC users rather than root's
permission-bypassing `os.access`.

The safe result says `live_university_access:false`; browser launch is not
authentication, an accepted live observation, a production run or a real hosted
calendar-client subscription. Later Issues supply those checks.

## Preparation tests and reversal

`tests/test_m5_environment.py` uses real disposable Git objects, tar archives and
filesystem boundaries. Privileged commands/external downloads are modeled for
installer orchestration/failure checks. Tests cover link/path/manifest/content
attacks, collisions before mutation, environment injection, interrupted setup,
final-path installation and stable nonblocking locks. They do not prove Linux
service-user/OS/browser behavior; owner Ubuntu staging results are required.

Patch reversal restores source only. If staging has been provisioned, leave the
inert tree/account intact pending reviewed inspection; there are no active
services/routes to undo here. Do not delete directories, accounts, private state
or lock files automatically. Production and legacy removal remain behind Gate 3.

Primary references: [uv environment controls](https://docs.astral.sh/uv/reference/environment/),
[Playwright browser management](https://playwright.dev/python/docs/browsers).
Actual option behavior was checked against installed uv 0.13.9 and Playwright 1.62.
