# OTTER — Organised Timetable Translation and Event Retrieval

## Scope and safety
- Current scope is M5: production deployment, automation and the website.
  M1-M4 are accepted. Gate 1 (architecture) and Gate 2 (dark website design B)
  were approved by the owner on 7 December 2026. Follow the Issue sequence in
  `docs/m5-issues.md` and the patch/test workflow, one increment at a time.
- Gate 3 (production cutover) is not approved. Do not change production Nginx,
  systemd configuration, certificates or the legacy installation before it.
  The owner permits removing `/home/ubuntu/provadis_timetable` and its old unit
  through the separately approved cutover after replacement/fallback checks.
- Preserve the direct-domain ICS subscription routes and unrelated services.
  Never replace missing/corrupt SQLite history by automatically initializing it.
- Keep operational reports and server diagnostics private; commit only the
  sanitized contract. Frontend approval does not authorize deployment.
- Never request or expose passwords, cookies, tokens, OAuth codes, or MFA codes.
- Keep browser profiles and raw personal responses out of Git and deliverables.

## Owner workflow and learning requirements
The owner knows Python and IT administration and is learning Git and automated tests.
For every milestone or implementation increment:
- Explain the Git workflow and why it fits; avoid unnecessary complexity.
- Prefer meaningful Conventional Commit messages and explain their purpose.
- Distinguish actions performed automatically from commands the owner must run.
- Document relevant terminal and PyCharm tests, plus Ubuntu steps where applicable.
- Explain what tests verify, what passing/failing means, and what remains unproven.
- Provide verification before committing, pushing, or deploying.
- Explain recovery/rollback without discarding user work or authentication state.
- Teach concepts when they become relevant, using practical steps.
