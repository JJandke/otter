# M5 approved website requirements

Related implementation Issues: #33, #34, #35, #36, #37, #38. Gate 2 was explicitly approved by
the owner on **7 December 2026**, for revised **B - Dark Mode**, including its
desktop/mobile layouts and copy/focus/status states. Do not request approval
again for that same scope. Gate 3 production authorization remains separate.

## Function and data boundary

- One common timetable for about 30 students of **BIN-T25-F-2**.
- Exact subtitle: **Für den Studiengang BIN-T25-F-2**.
- Direct-domain calendar subscriptions; no iCloud publishing, visitor login,
  personal-calendar generation, public update trigger or legacy JSON APIs.
- The owner supplied source `groupname: "BIN-T25-F-2"`. The normalized M1/M2
  projection and M4 ICS deliberately omit this field. Use explicit nonsecret
  course metadata populated from that supplied value; do not pretend to read
  groupname from ICS or expose raw timetable JSON. Future cohort changes are
  reviewed site/deployment configuration updates, not automatic detection.
- Show a selectable full HTTPS feed URL and copy action. App-opening webcal
  links are optional and must be tested. Subscription is not a one-time import.

The [deployment contract](m5-deployment.md) defines the audience/access and
unchanged feed paths. A 30-person audience is not a per-user authentication gate.

## Approved appearance

Dark mode by default, with compact developer-tool organization familiar from
Git/GitHub and Jira: slim header, restrained navigation rail, aligned content,
monospace URL/course identifier, thin separators and one clear primary action.
These are style references, not integrations or vendor component dependencies.

Use subtle **🦦 OTTER** header branding. Emoji is decorative and must not be the
only accessible name; platform rendering may vary. No oversized illustration,
gradient hero, repeated card grid, remote fonts or third-party tracking.

| Token | Approved initial value |
| --- | --- |
| Canvas / surface | `#0D1117` / `#161B22` |
| Main / secondary text | `#E6EDF3` / `#ADB7C4` |
| Decorative separators | `#30363D` |
| Links / focus ring | `#79B8FF` / `#A5D6FF` |
| Primary action / text | `#1F6FEB` / `#FFFFFF` |
| Typography | Local system sans-serif; monospace for URL/course code |

The approved mockup text combinations have at least 4.5:1 contrast, including
white on the primary blue (approximately 4.63:1). This is not a claim that the
unimplemented site has passed accessibility acceptance. Interactive boundaries
and focus must remain visible; thin decorative separators are not input borders.

## Navigation and copy

| Section | Required content |
| --- | --- |
| 01 Kalender | Kalender abonnieren; exact course subtitle; URL/copy; optional app-opening link and understated last successful retrieval timestamp |
| 02 Einrichtung | Separately verified Google Calendar, Apple Calendar and Outlook subscription instructions |
| 03 So funktioniert's | Approximately hourly source checks, room changes, conservative absence handling and retained history |
| 04 Hinweise | Unofficial status, source fallibility, client-controlled refresh, audience/access and privacy |

Delete the following paragraph from the subscription/instruction block, without
replacing it there with a paraphrase:

> Die Abo-URL in der Kalender-App hinzufügen. Die Aktualisierung auf dem Gerät
> bestimmt die jeweilige App.

Keep factual source/client refresh limitations in section 03/04. Do not promise
that Google/Apple/Outlook poll once per hour, infer online lectures from blank
locations, or expose unapproved lecturer/account fields.

## Responsive layout and interaction states

Desktop: slim section rail beside a comfortable main column. Mobile: compact
wrapping section links above the same content; full URL wraps and remains
selectable; actions stack. No horizontal scrolling at 320 CSS px or loss of
essential content with zoom/reflow. A theme switch is not required by this scope.

Use semantic static HTML/CSS and minimal local JavaScript. Essential content,
links and provider instructions work with JS disabled. Provider tabs must not
hide all instructions without JS. Keyboard operation, visible focus, contrast,
200% zoom, mobile interaction and actual platform instructions are W3-W5 checks.

Copy states: **URL kopieren**, **URL kopiert**, and a manual-copy fallback if
clipboard access fails. Announce feedback accessibly and do not clear selection.
The PDF approval includes a focus outline and success/error states.

Status states, if included: last-successful-fetch timestamp, stale warning and
unknown/unavailable state. No false green healthy label with missing or
unreconciled evidence. Identical ICS bytes can have a recent retrieval timestamp
and an older public file mtime. Do not put diagnostics, paths, event details,
account identifiers or internal receipts into public status.

## Acceptance boundary

This increment records the approved requirements only: no HTML/CSS/JS, status
producer or browser-test implementation is added. Implement through W3/W4 after
the preceding accepted increments; deployment/client compatibility belongs to
W5 and the separately approved production cutover. Website releases must leave
the public ICS path and private runtime/data permissions intact.
