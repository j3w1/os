# OM Browser private UI

The private UI is the owner's window onto OM Browser ([BROWSER.md](BROWSER.md)) from their own devices: the
live desktop, control requests and takeover, the browser's files, the Password Manager
([SECRETS.md](../secure/SECRETS.md#password-manager)) and sign-in waits. It is served by the OM Browser controller
and published to the owner's tailnet devices by Tailscale Serve at [the private HTTPS name](#the-private-name),
the configured `web_address`.

| Page | Shows |
|---|---|
| `/` (Dashboard) | Work status and timeline, waiting items, recent releases, and the queue and holds. |
| `/agents` | Agent map on the Workboard shell. |
| `/releases` | Available release observations and machine evidence. |
| `/steps`, `/steps/<id>` | Waiting owner cards, open and settled steps, recent answers, and typed step detail on the renovation template (sign-ins remain on `/passwords`). |
| `/usage` | Provider quota, reset windows, pool holds and daily usage on the renovation template. |
| `/browser` (Browser) | The desktop (noVNC), fitted to the screen and never larger than actual. The top bar shows the current control state and its next action, **Stop**, and **More** for view controls and tools. The row below shows zoom and opens the Passwords drawer. |
| `/phone` | Phone view. Bookmark `/phone/dev-phone` or `/phone/device` to open that device for viewing. Taking control or changing its route requires an action in the view. |
| `/passwords` and `/passwords/sign-ins` | Sign-in waits and the Password Manager. The tabs open Sign-ins, To save, Vault, Certificates and Default. Vault has search, one-click copy, history, notes, Sync to Infisical, TOTP, bulk sync, CSV import and recently removed items. |
| `/passwords?account=ID` | The same page opened on one account, by its id (a UUID, not a secret) |
| `/files` | Two roots: **Downloads** (browser downloads with Save and copy-path links, plus uploads into the downloads folder) and **Evidence** (read-only redacted tree of `~/evidence` and OS reports, newest first, with counts and text preview) |

## The app shell

The private viewer supports phones and desktop browsers.

The Browser page respects device safe areas, and nothing covers the desktop: the screen section sits between the bar
and, on phones, the bottom dock and the key row. The desktop opens at **Fit**: as large as fits, but never larger than
actual, centred, on every screen; a widescreen shows 1600×1000 at 100%. **More →
Actual size** switches; a host-only preference cookie for the viewer's host remembers that choice on this device (Web
Storage stays unused). At actual size, or when a desktop is clipped, drag with a mouse or one finger to pan it while
watching. Drawers overlay the screen without resizing it.

The bar is always one row on desktop. On phones and windows up to 960 px wide it is always pinned: in portrait a top
row holds the switch and a dock at the bottom edge, where the thumb is, holds the toggle, Stop and the tools; in
landscape they share one top row. Every control there is at least 40 px tall and named. Passwords, Keys and More are
icons with their name as a tooltip; only the portrait dock adds tiny captions under them. Nothing is shown twice. The
switch reads **Work · Browser · Phone**. Each has its icon (inline on wide rows,
above the word in a portrait top row), and the tab order is the reading order: **Work**
opens the Workboard in one tap and its **Back to the browser** returns; **Phone** shows the phone's view
(loading on first open, showing **No phone connected** when no phone is connected, and offering explicit recovery if the
Phone view fails to load—reloading the exact Phone route at most once only when a newer UI release is confirmed on an
active visible foreground Phone top document with no retained Workboard frame), and the current instance's
segment returns from it. While the Phone view is open the desktop, the key row and the keyboard proxy are out of reach.

Ordinary app links navigate directly. Back and Forward follow browser history.

Tap the zoom indicator to restore the original scale. While the Phone view is open on desktop and in
landscape, the Phone view's own controls take the place of the viewer's toggle, Stop and tools in the bar once mounted;
until then the toggle and Stop stay. Escape typed in the Phone view goes to it, not to the bar.

Opening **Phone** starts the live picture for the selected phone. You can watch while agents hold control. Taking
control uses the current connection when it is ready. Over VNC, the viewer sends pointer positions throughout a
swipe, and a tap shows a small local ripple while the phone responds. **Stop** and the existing focus hand-back still
control who can send input.

Selecting the VNC phone shows the **LQ · MQ · HQ** picture quality preset buttons (never on dev phone), with **LQ**
pressed by default when no choice has been saved. The preference is stored per phone and read and updated with versioned
compare-and-set on the authenticated main Phone API, surviving reloads and controller restarts; if another change advances
the version first (`409`), the view reloads the current server choice without retrying the rejected write automatically.
The VNC viewer applies the saved preset (LQ saves data; MQ uses an intermediate size; HQ uses the full size, which can
take longer to show the first picture on a slow link) at the next safe lease-free VNC connection, while the ADB viewer
keeps its saved preference for the next VNC connection without switching routes. Real startup refusals keep their error
message and **Try again**. **Sharpen** is offered in the VNC view when the effective quality is LQ or MQ, and shows
one full-size picture before the saved quality resumes. Phone input resumes after a picture from the new mode has loaded.
**Reconnect screen** restarts this tab's phone picture through normal Phone startup and keeps the current selection.
It is available again when the current preset save or restart finishes. **Stop** and navigation remain available.
The agent tools still use screenshots and Android UI text.

The control toggle says what your taps do and does the next step. **Agents** (taps, drags and pinches only move your
view) takes control; **You** (taps and keys reach the desktop, with the presence countdown during warnings, such as
**You 32 s**) gives control back to the agents; **Stopped** resumes them. Its **▾** opens **Hold control** /
**Unpin control**. The red **■** square is **Stop agents**, always one tap. A 2 px frame around the screen is neutral
while viewing and in the warning colour while you control. On desktop the bar also shows **Agent working: who ·
what** or **Browser free** with the ordered waiting list's names, purposes and start times (cut short with the whole
text as a tooltip), and the icon buttons **Pin bar**, **Fit to screen** / **Actual size**, **Full screen** and
**More** (**⋯**). On phones the activity line sits at the top of More. More lists only what works now: an action
you cannot use yet is left out. The toggle's two faces share one place, so the second tap of a double tap (within half
a second) is ignored and never hands control straight back. Names such as
**Coordinator · Browser viewer (os #192)** come from the controller's
[readable identity](BROWSER.md#readable-agent-names); raw control ids appear only in **Connection details**.

On desktop the bar starts pinned. **Unpin bar** shows a small handle. Click or tap that handle to show or hide the bar.
Esc also hides the unpinned bar after dismissing any open menu or prompt. Moving the pointer over the top edge or
handle leaves the bar as it is. On touch-first devices wider than 960 px, an unpinned bar also hides after 4 seconds of
inactivity unless keyboard focus is inside it or a menu or takeover prompt is open. The pin choice is stored in this
device's browser for the viewer's host. **Hold control** keeps your browser control.

An icon button's name follows a mouse pointer, about 12 px off and flipped at the screen edges; keyboard focus shows it
too, and on touch a long press shows it without running the action. Under **More**, **View** includes **Reconnect**,
**Actual size** / **Fit to screen** and **Full screen** on touch devices and windows up to 960 px wide (a desktop with a
mouse has them in the bar, and More does not repeat them), and **Keyboard** on touch devices. **Tools** includes **Files**,
**Connection details** and **Control help**. More closes on Esc, a click outside or a view
action. In Connection details every ID is inline code. One click or Enter copies the exact text and shows a green check
without triggering anything else. Errors, idle warnings with **Keep control**, and **Releasing in N s** appear as
toasts over the viewport. The key row (Esc, Tab, Ctrl, Alt, the arrows, Backspace and ⏎ Enter) docks at the bottom,
above the phone dock.

**Passwords**, in the bar with a square count badge, opens a drawer over the desktop; the badge counts pending sign-in
waits and Default proposals. **Files** opens the same kind of drawer from **More**. Close a drawer with **Close**, Esc or
a click outside it. A drawer is a modal dialog: the desktop and keyboard proxy are inert until it closes, and
Close returns focus to the screen; the bar and request prompt stay actionable above the drawer, within its
accessible scope. `/passwords` and `/files` also remain standalone pages, preserving deep links and the
Default-proposal fallback.

The main site opens Dashboard at `/`. Its top bar links to Work, Browser and Phone. Dashboard shows
waiting cards and open steps, Flow, today's timeline, Shipped per day on wider screens, Sleeping work and Releases.
The paused and queued counts open one Queue and holds panel. Recent answers starts collapsed and displays at most
five answers. The page retains its drawn panels while a refresh is pending. Dashboard row links use `/#row=<item>`.
Owner step links lead to `/steps/<id>`, and Telegram owner-card links highlight the card at `/steps/card-<id>`.
Release rows lead to `/releases/<version>`, including percent-encoded build metadata. Digest install links lead
to `/releases#evidence`. Releases and Steps share the Dashboard's guarded `/api/om?view=board` and
`/api/om?view=answers` read helper, refusal latch and validators.
Plan so far links open and highlight the redacted preview at `/files/evidence/<path>`. A successful open records
a bounded read receipt for the post and file revisions in controller state and refreshes **Needs you**.
Releases shows available release records and machine evidence. A gateway observation cannot prove a release installation.
Steps shows open steps, waiting owner cards, recent answers and settled steps. The **Needs you** drawer links to
uniquely identified cards on Steps, and saved links keep the same target across refreshes. Supplied GitHub sign-in waits
link to Passwords. Each step detail page draws instructions, commands, prompts and typed confirmation words by kind.
Typed words must be entered by hand.
The former Work home paths `/work`, `/work/work`, `/om` and `/om/work`, as well as `/work/agents`, `/om/agents`,
`/work/releases`, `/om/releases` and `/om/steps` return **Not found** (404).
An unknown Phone device opens the default Phone view. A not-found page starts no session.
The browser-tab icon is the Browser segment's red globe; the server draws the PNG sizes from the same shape.

Agents (`/agents` and `/agents/<encoded-id>`) renders the pinned Agent Map engine
(`om-agent-map.js`) with its adapter (`om-page-agents.js`) on the renovation template: Agent Map, then Session log,
then Legend, with no side rail. The Workboard tab strip, top-bar working count (shared predicate across Dashboard,
Agents, Releases and Steps: exact `working` status, excluding the Director and `unknown`),
Needs you inbox, and refusal rule come from the shared Workboard modules (`om-work-read.js` and `om-work-pages.js`);
Agents makes no separate Previews fetch. The node set comes solely from `GET /api/om?view=agents` (refreshed every 30 s
and on stream reconnect). The previous view stays
visible while a refresh is in flight. The board supplies state,
title and route, including fallback and output age. Analyst and Designer titles use the verified `topic_title` when
present. Known states take `since` from a recorded transition, and unknown or unrecognised states show
`state not reported` or `state not recognised`. A fresh typed `seat_absence` record displays a `tab absent` warning
on the Director or Lead. The System tab links to the System view with no count badge.

`GET /api/om/comms/stream?limit=30` delivers the session log and live signals. A roster departure can fence an exact
receiver for the visit, even when its publication and the board observation share the same second. The board still
supplies that receiver's visible state. Receiver evidence can name an exact board ID, a coordinator's verified
`coordinator:<run>` identity, or a single verified dispatch bound to a board node. Contradictory or ambiguous
identity evidence, handle-only endpoints, departed receivers and folded receivers receive no landing. Signals
keep their distinct kinds (`dispatch`, `status`, `PASS`, `FAIL`, `question`, `escalation`, `worker_done`), and accepted
reduced-motion signals still show in the log and as pills.

Selecting a node opens its drawer or sheet at `/agents/<encodeURIComponent(full-board-id)>`. IDs round-trip
exactly within the HTTP request-target limit. Unchanged polls preserve map layout and focus. Leaving closes the
stream. A persisted Back or Forward clears the previous visit's controls and roster evidence until the current
Agents snapshot arrives. A 401 or 403 withdraws actions and closes the stream for that document. The **Reload**
link opens a new document at the current Agents route, including its encoded drawer when selected.
When a Pod launch record names a route dispatch, the drawer shows **Routes skipped** next to its route.
**None** means Pod recorded an empty list. **Not recorded** means there is no usable list.
The legacy `om.html` Workboard shell and `om-generated.json` bundle are retired: every Workboard route serves its
renovation fragment through `renovation/site.html` with direct static ES modules and carried CSS.
**Take control** and **Keyboard** close an open drawer before returning focus to the desktop; Stop, Resume,
Hold and request answers work with the drawer open.

The viewer uses its `/ws/events` stream to update control state and the sign-in wait count. Passwords reads the same
sign-in events on its own page. The viewer and Passwords read `GET /api/pm/pending` at startup, every 30 seconds while
active, and after status messages at most every 10 seconds. The broker does not push proposals. Files shows the last
download list while it reads a refresh, and actions report their result in place.

Browser, Files, Passwords and the not-found page use the shared renovation template and its locally served Source Code Pro face.
The legacy shells use j3w1/theme's dark default profile (PES #149 R17). `kit/browser/ui/static/theme.css` is generated from the
vendored theme by `tools/gen-theme.py` and checked for drift by `tests/run.sh`. `ui.css`
only places things: it holds no colour, no font, no `@import` or `@font-face` and no light palette, so nothing
follows the device's light or dark preference (`tests/test_browser_ui_layout.py` pins that). The viewer publishes
the measured bar offset, the dock and key-row height and the tooltip's position as numeric layout properties.
Scrollbars follow j3w1/theme's scrollbar component (D-046): `theme.css` gives the page and every scroll container
`color-scheme: dark`, `scrollbar-width: thin` and a `#c81a1a` thumb on a `#000000` track, and resets the colour to
`auto` under forced colours. Engines without `scrollbar-color` get the 12px `::-webkit-scrollbar` bar, `#9e231f` on hover and
drag; engines with it keep the rest thumb. No page stylesheet restyles a scrollbar (`tests/test_browser_ui_scrollbar.py`).

The Agent Map serves the approved local Source Code Pro face from `static/fonts/SourceCodeVF-Upright.ttf.woff2`.
The pages use no CDN or inline scripts. A badge or an alert gives each status in words as well as colour.

![Wireframe: desktop viewer with the bar hidden](../images/browser-viewer-desktop.svg)

Wireframe, at Fit on a desktop with the bar unpinned and hidden: the desktop is visible, with the reveal handle at the
top edge. Passwords is in the bar.

![Wireframe: revealed control bar with More open](../images/browser-viewer-more.svg)

Wireframe, at Fit on a desktop: the revealed bar and More overlay the desktop; More stays above a pending request.

The mocked layout measurements below use a synthetic 1920×1080 desktop and zero safe-area insets. On desktop the
95% target measures the screen section's share of the window with the bar unpinned and hidden. Phones keep the bar,
so their screen section is exactly the room between the bar and the dock. The fitted noVNC canvas keeps its aspect
ratio and is never larger than actual, so its share is reported separately; opening Passwords or Files leaves the
screen section unchanged.

| Window | Screen section | Fitted canvas |
|---|---:|---:|
| 360×740 | 85.9% (between bar and dock) | 26.8% |
| 740×360 | 86.7% (below the bar) | 63.3% |
| 1366×900 | 100% | 84.9% |
| 1920×1080 | 100% | 99.3% |

![Wireframe: phone viewer in portrait](../images/browser-viewer-phone.svg)

Wireframe: a phone in portrait, with the switch and state on top, the fitted desktop in its frame, and the dock.

![Wireframe: phone viewer in landscape](../images/browser-viewer-phone-landscape.svg)

Wireframe: a phone in landscape, with one top row and the fitted desktop below it.

### Reproduce the mocked fixture captures

The SVGs are hand-authored wireframes with synthetic labels, not screenshots or measured renders. The Chromium
layout harness produces the measured fixture renders, using production noVNC and UI code with synthetic desktop,
controller and presence responses. Keep those PNGs and `layout-report.json` as evidence outside the repository.
This repository is public. Run checks only in hosted CI, never on the dev host. On a hosted runner with the
harness's Chromium, Node 24 or newer and Playwright dependencies, run the following from the checkout.

```bash
OM_LIVE_TESTS=0 OM_BROWSER_UI_SCREENSHOTS="$HOME/evidence/os/browser-ui-fixtures" python3 tools/run-tests.py --only test_browser_ui_layout --jobs 1
```

Choose a fresh evidence directory for each run. Check that the Chromium tests ran rather than skipped; retain the
command and its mocked result with the captures. The report records section and canvas shares at all four sizes,
plus hit tests for menu items, Stop agents, request answers and takeover headings. This procedure opens only
fixture pages; it does not use the owner's viewer, desktop, accounts or Telegram.

## Turning it on

Use these commands to inspect, plan, enable or disable the viewer mappings. Set up the private
name using the [setup steps](#configure-the-private-name) below.

```bash
omctl host browser viewer status
omctl host browser viewer enable
sudo omctl host browser viewer enable apply
sudo omctl host browser viewer disable apply
```

### Settings

`/etc/om/browser-ui.json`, root's, mode 0644. `enable` writes it; the owner may edit it.

```json
{"schema_version": 1, "owner_login": "owner@example.com", "origin": "https://forge.example.ts.net",
 "port": 443, "frame_ancestors": [],
 "self_addresses": ["192.0.2.1", "2001:db8::1", "127.0.0.1", "::1"],
 "refused_peers": {"ce-edge": ["192.0.2.2", "2001:db8::2"]},
 "names": ["dev.example.com"]}
```

- `owner_login`: the one Tailscale login the UI serves. `enable` fills it from this machine's own Tailscale
  user when it is empty, and keeps it otherwise.
- `origin`: the node's tailnet HTTPS address and port, used by the viewer manager to identify its mapping.
  With unified-only `names`, the UI serves the private name on that port and the tailnet origin is metadata.
- `names`: use the configured `web_address` for the viewer. Each named listener accepts only this hostname.
  A file without `names` describes unnamed Serve mode.
- `frame_ancestors` controls whether the viewer may be embedded. An empty list denies framing.
- `self_addresses`: this machine's own tailnet addresses and loopback, which `enable` records from `tailscale
  status --json`; a request from one of them is refused. The owner may add others. `viewer status` shows them and
  says when the machine has one the file lacks. These are a second line: before it serves a request, the UI also asks
  `tailscale whois` about its source (below).
- `refused_peers`: when the gateway is enabled, `enable` records its configured host name (`ce-edge` in
  this example) and any tailnet addresses it finds. It keeps earlier addresses. The owner may explicitly add
  other refused peers. The UI refuses requests from these addresses and reads the named peers' current addresses
  at startup and every minute after. With the gateway enabled, it serves nothing unless the gateway is named.
  A file from an earlier enable, without this key, makes the UI refuse every request until
  `sudo omctl host browser viewer enable apply` runs again; `viewer status` says so. These are a second line too.

The UI re-reads the file when it changes. It requires a valid root-owned file writable only by root,
a nonempty `owner_login` and `self_addresses`, and a `refused_peers` map that names the gateway when enabled.
`viewer status` identifies any missing requirement.

## The private name

Public DNS answers the configured `web_address` with dev's tailnet IPv4 address. A registered device reaches
the viewer through Tailscale Serve. A device outside the tailnet cannot connect. The certificate name
appears in public Certificate Transparency logs.

### How it is served (name mode)

Serve forwards TCP port 443 to the loopback TLS listener on port 443 with PROXY v2.

Serve still accepts the connection only from the tailnet, and writes the device's real tailnet address in a PROXY v2
header. On `127.0.0.1:443`, the OM Browser TLS terminator listens (`om-browser-tls.socket` and `.service`: root with
no capabilities, a read-only system, no IP sockets of its own, no access to systemd's private bus, tailscaled's socket
and state, SSH host keys or shadow; the socket binds loopback only). It:

- admits a connection only when the kernel names its sender's socket as root's, before reading a byte. It asks the
  kernel for exactly that connection (`NETLINK_SOCK_DIAG`, on eight threads of its own, off the connection loop) and
  requires a live, established socket owned by uid 0. Any other local process could write a header naming the
  owner's phone, so such a connection is closed unread. Root is not only tailscaled: anything that can act as root on
  dev is the owner here, as it is for the UI. Tailscale SSH and a Tailscale operator user must stay off, because their
  port forwards would arrive as root's (`viewer status` flags an operator);
- reads the PROXY header (at most 512 bytes, within 5 seconds) and refuses a source outside Tailscale's ranges;
- presents the certificate for the configured `web_address` on this listener. SNI must name the configured
  host. TLS requires version 1.2 or newer and HTTP/1.1;
- passes the device address and SNI authority to the fixed root-only UI socket for the listener.
  The listener forwards to `/run/om-browser-api/ui-tls.sock`.

Limits bound how many connections each tailnet address can hold, and leave room beyond the kit's own machines:

| Limit | Value |
|---|---|
| Connections through the terminator | 1024 total, at most 32 from one tailnet address |
| PROXY header from tailscaled | 512 bytes, 5 seconds |
| TLS handshake, then connecting to the UI | 10 seconds, 5 seconds |
| A request's head | the first within 10 seconds, each later one within 60 seconds after the previous answer |
| Closing after the UI ends a connection | 5 seconds |
| A request body, the desktop and status WebSockets | no limit: the owner's streams are never cut |

With one IPv4 and one IPv6 tailnet address per kit machine, their four addresses can hold at most 128 of the
1024 connections, leaving at least 896 for
other devices, the owner's included. The terminator and the controller each allow 4096 open files for this. That is
room, not a reservation for the owner: a device still gets at most 32 per address, and many more non-owner addresses
could fill more. Connections still waiting for their uid proof or PROXY header count too, so a fast flood of local
connections can still reset or delay (by up to about half a second) some of the owner's new connections while it
lasts; established streams are unaffected.

On this path the UI also closes a connection at once after any identity refusal: its source cannot change, so no
later request on it could pass.

The viewer and public previews are same-site. Cookies are host-scoped.
The controller selects its cookie and verifies the
session against the exact origin, including the port. State-changing calls and WebSockets must give the
receiving origin in `Origin`, and same-site fetch metadata is refused by the session gate. The APIs
offer no CORS access.

The shared pair lives in `/var/lib/om-browser-tls/dev/`, under a root-only directory. The terminator
picks up a new certificate pair automatically. When `cert_target` is set in `browser-ui.json` to
`/etc/ce-edge/certs/<name>`, renewal checks and installs `fullchain.pem` and `privkey.pem` in that
root-only directory for `gateway-door.socket`, `viewer status` checks `gateway-door.socket` and the
renewal timer, and `viewer enable` and `viewer disable` refuse.

### The private name's certificate

The viewer creates a P-256 key and a request for the one private hostname. The key stays on the
development host. A dedicated gateway grant permits signing only for that name. The client sends
`cert.sign` over the restricted connection and verifies the returned hostname, public key and
certificate chain before installation. Reconcile an interrupted order before trying again.

### Configure the private name

Configure the tailnet-only DNS record and restricted gateway account before enabling the viewer.
Review `omctl host browser viewer status` and the enable plan. The renewal timer checks the
installed certificate. A forced renewal can place a new order.
## Security model

Every request passes these checks, in this order. A refusal is `403 Forbidden` with no detail; through
Tailscale Serve, a request with a repeated identity header is `400`.

The UI has two sockets, one for each way in. Both are made by systemd as root, mode 0600:

- `/run/om-browser-api/ui.sock`, for Tailscale Serve's HTTPS (no private name). Serve sends the device's
  address and login in headers.
- `/run/om-browser-api/ui-tls.sock`, for the TLS terminator once a private name is on
  ([below](#the-private-name)). Each connection starts with a PROXY v2 header carrying the device's tailnet
  address and the name it asked for (its TLS server name). The HTTP after it is the device's own, so a request
  there that carries any `Tailscale-*` or `X-Forwarded-*` header is refused.

1. **The connection comes from root.** Only root can connect to either socket: tailscaled to `ui.sock`, the TLS
   terminator to `ui-tls.sock`. The UI also reads the peer's `SO_PEERCRED` and closes any connection whose uid is
   not 0, without reading it. On `ui-tls.sock` it then reads the PROXY header within 5 seconds: one TCP over IPv4 or
   IPv6 header of at most 512 bytes, with exactly one name. Anything else closes the connection unanswered.
2. **The connection does not come from an address the UI knows is the kit's.** The source address is the one
   value of `X-Forwarded-For` Tailscale Serve writes, after removing any the device sent, or the PROXY header's
   source. A Serve request without exactly one plain address is refused, and so is one from a loopback address,
   `self_addresses`, `refused_peers`, or an address the UI read for them at start or since (every minute).
3. **The person is the owner.** Through Serve, `Tailscale-User-Login` carries the login of the tailnet user whose
   device made the request (Serve removes any such header the device sent). It must equal `owner_login`, and a
   repeated header is refused. Through the terminator, the login is the one `tailscale whois` names for the source
   address (the same answer check 5 uses). Tagged devices carry no login and are refused. Either can be trusted
   only because of check 1.
4. **The address is ours.** Through Serve, `Host`, or `X-Forwarded-Host` when Tailscale sends one, must be the
   tailnet origin's host. Through the terminator, the name in the PROXY header must be the host of a configured
   origin (the tailnet name's or the private name's), and `Host` must be that origin's host, with its port when it
   is not 443. That origin is the request's origin from here on.
5. **The source is one of the owner's own nodes, now.** The UI uses `tailscale whois` to identify the node behind
   the source address. It caches successful lookups for up to 30 seconds and failed lookups for up to 5 seconds
   per address, measured from the start of the lookup. At 256 entries it clears the cache before storing the
   next result. The UI refuses the request when whois fails or takes longer than 5 seconds, and when the node
   is a kit machine, tagged, or another user's. The UI compares the host name and first DNS label against the
   development host and enabled gateway names. Either exact match suffices.
   A re-enrolled gateway with DNS label `ce-edge-1` still matches if its host name matches the configured name.
   Serve names the owner for a connection from any of the owner's untagged nodes. Dev's own node is one of them,
   and an agent on dev reaches the gateway over SSH, so without this an agent on a kit machine would be the owner.
   Through Serve, whois is asked only for a request that passed checks 1 to 4. Through the terminator, check 3
   looks up the address and check 5 uses the same answer. Both paths use the cache described above for pages,
   API calls, downloads and WebSockets, including requests in an existing session.
6. **A session ties the page to its calls.** The page sets `__Host-om-browser`. The cookie is
   session bound to that login and to the request's origin, `Secure; HttpOnly; SameSite=Lax;
   Path=/`, no domain. The page carries the session's CSRF token in a `<meta>` tag. Every `/api/` call needs the
   cookie and the token in `X-OM-CSRF`. Every state-changing call and every WebSocket also needs `Origin` equal to
   the request's origin. A session minted on either port is refused on the other port. An API call, WebSocket or download whose
   `Sec-Fetch-Site` is neither `same-origin` nor `none`
   is refused. A download link needs the cookie. Each browser controller keeps cookie digests and their wall-clock
   issue and last-seen times in its private state, separately for Serve and the TLS terminator. A separate private
   key derives the same CSRF token from the cookie after a restart. Both files have mode 0600. Sessions expire after
   12 hours idle or seven days since issue. These ages are checked on each request, including when a WebSocket
   opens. If the state cannot be read or is invalid, its sessions are refused.
   Tabs already open before the first persistence release need one reload to start a session the controller can keep.
   No token or value ever travels in a URL.
7. **The answer limits what the browser may do with it.** Every answer carries `Content-Security-Policy`
   (`default-src 'self'`, no inline script, configured frame policy),
   `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. Pages and API answers also carry
   `Cache-Control: no-store`. Without frame ancestors, answers also carry `X-Frame-Options: DENY` and
   `Cross-Origin-Opener-Policy: same-origin`. Only the static files, whose addresses carry a digest of their
   content, are cacheable. Answers for the private name also carry `Strict-Transport-Security:
   max-age=31536000`: a browser that has seen it never lets anyone click through a certificate warning for that
   name, which matters on a network where dev's tailnet address belongs to someone else.

Why both the network identity and a session: the network names the owner for every request from the owner's
device (Serve's login header, or whois for the terminator), including one a malicious website in that device's
browser makes to the UI. The cookie can accompany a top-level link from another site. CSRF, exact origin and
fetch metadata checks protect the API, downloads and WebSockets.

What this does not protect against: anyone who can use one of the owner's unlocked tailnet devices is the
owner to the UI, and so is anyone who controls tailscaled or root on this machine. The kit's own machines are
refused (this machine and the enabled gateway), so an agent on dev that reaches them
gains nothing. Any other device of the owner is the owner: a device dev can reach (for example over SSH, such as a
PC that agents copy pastes from) lets an agent on dev be the owner through it. Keep dev's access to the owner's
other devices off, or tag them. The kit's machines are recognised by name: root on the gateway could rename
it before the UI first sees it. The gateway holds a preview certificate whose explicit SAN includes
the configured `web_address` as well as the Namecheap key that can repoint it. Control of the gateway could therefore
let someone impersonate the private name with a trusted certificate. If Tailscale ever names an operator user
(`tailscale up --operator=…` or `tailscale set --operator=…`), every process running as that user can
make Tailscale Serve forward raw connections to the UI
with any identity, and is the owner. Keep the operator unset; `viewer status` flags one. The same holds for anything
that can act as root on dev: the terminator trusts only root-owned connections, as the UI does.

After `sudo omctl host browser viewer enable apply`, check before trusting the viewer:

- from an Orca agent on dev, `curl -sk 'https://<dev>/' -o /dev/null -w '%{http_code}'` gives 403;
- from OM Hermes, the same gives 403;
- A request from another refused machine must return 403.
- the UI logs `ui: refused a request that came from %s (%s): %s` with the machine name (for example, `this machine`
  or the configured gateway name), address key and reason once per key. All loopback addresses (`127.0.0.0/8`
  and `::1`) share the `loopback` key for these refusals. The UI logs only the first 64 distinct keys across
  these refusals, failed whois lookups and proxy refusals combined.
- `omctl host browser viewer status` shows the own addresses, the refused peers and `Tailscale operator none`
  (`tailscale debug prefs` has no `OperatorUser`);
- the UI's journal shows no `tailscale whois could not name the node of …` for the owner's phone;
- the owner's phone still opens the viewer.

A page can start a session on direct or same-origin navigation, on a top-level document request with
`Sec-Fetch-Dest: document` and `Sec-Fetch-Mode: navigate`, or in an allowed same-site iframe.
Telegram links open the Workboard directly and preserve row fragments even when the browser omits
`Sec-Fetch-User`. A top-level GET reuses the Lax cookie when the browser has one.
The earlier tailnet origin uses the configured `frame_ancestors`. Cross-site images, iframes and scripted
fetches to viewer pages receive 403. At 64 sessions, the least recently seen idle session gives way first.
An open viewer WebSocket or authorized activity in the past two minutes protects an unexpired session.
When every session is in use, the page is refused and the journal says so.

## Activate delivered viewer assets

The controller loads UI pages and static assets once, at process start. Installing a release on disk alone does
not activate those bytes. After the reviewed corrected release is installed, the owner executor does the following
at a known quiet point; a source worker performs none of these steps:

1. Tell the owner that the viewer will reconnect. Verify current status has no lease or credential flow, and
   confirm with the coordinator that no agent is mid-action; status alone cannot establish that last fact.
2. Retain the installed commit/tree and controller PID/start time. From an authenticated owner device, record the
   actual served `/static/<digest>/app/viewer.js` URL and SHA-256 of its response bytes, plus the served presence
   module's SHA-256. Do not retain session cookies, CSRF tokens or a raw authenticated page. An installed-disk hash
   is a separate observation, never proof of what the running controller serves.
3. Recheck the quiet conditions immediately before running
   `sudo systemctl try-restart om-browser-controller.service`. This restarts the controller and its engine; the
   persistent browser and its pages stay. Also observe any applicable first-upgrade broker-drain requirement in
   [BROWSER.md](BROWSER.md); a container test cannot prove a live drain.
4. Record the new controller PID/start time, reread the actual served static digest and both response hashes from
   the owner device, and compare with the installed corrected release. Confirm the viewer reconnected and current
   control status is readable. A failed or unknown restart/readback remains unresolved; do not claim activation.
5. Run the owner desktop and phone cases after this readback: screen versus control/view buttons and drawers,
   takeover confirmation and requests, tab/app blur, return before and after 3 seconds, first click/tap/key,
   Android keyboard, Hold/Stop, and the actual
   active-password grace. Retain actual results separately from modeled fixtures. No source-only or mocked PASS
   substitutes for these owner-device checks.

## The desktop and read-only

Opening the viewer, hovering and wheel/trackpad scrolling only watch. When the browser is free, a genuine click,
tap or key on the desktop asks for Take control automatically. The page holds noVNC's translated key/button
operations, including a quick release, until takeover is confirmed and earlier agent input ended, then replays
them. Failed takeover, a newer control change, losing focus/visibility or changing the connection drops the whole
gesture. **Take control** is also available in the bar.
In a clipped actual-size or zoomed view, a mouse or single-finger drag pans locally while watching. A touch starts
panning at 50 CSS pixels of movement. Pinches, two-finger moves and the second tap of a watching double-tap stay on
this device (#526 slice 4): noVNC's gesture handler still receives the touches, but its pinch and two-finger gesture
events are stopped before RFB acts on them, and a double-tap's second tap offers nothing, so none of them reach the
desktop or ask for control. A second touch is a double-tap only when it ends as a tap (one finger, no move past the tap
slop, within the tap time); one that drags, holds or pinches stays that gesture. While an agent works, a touch opens the
takeover prompt only when it ends as a tap. The rule for the wait: only where a double-tap acts (a
zoomed view) does a watching tap's offer (the prompt, or a takeover when the browser is free) wait 300 ms for a second
touch, which cancels it; on Browser at Fit a watching tap offers control at once. A status update during the wait does
not cancel it. A mouse click still asks at once.
The same trusted gesture focuses the canvas before readiness/focus is rechecked. Pointer input asks only after
release; a first touch must finish as a single tap within noVNC's tap time and movement limits. Canceled touches,
touch scrolling/drags and longpresses while watching never ask for control. Compatibility mouse events after a
touch cannot replay its click. Once you have control, the usual touch gestures work; cancellation releases held
input without creating a tap. These local decisions add no input contents to presence reports or diagnostics.
A stale success, refusal or timeout drops the old gesture while keeping the current confirmed owner/Stop input
mode usable. A disconnected viewer needs confirmation again before its next gesture is delivered.

### Taking over while an agent works

An agent is active while it holds a lease (including an unused grant), runs a credential flow, has an attributed
download in progress, or has input in flight or completed within the last 10 seconds. Uploads count as in-flight
input. Downloads use the controller's [conservative attribution rule](BROWSER.md#fair-turns).

While an agent is active, your first screen click, tap or key, or **Take control**, opens an overlay showing
**who is using the browser**, its purpose or tool and since when. That opening gesture is discarded.

- **Take over** (Enter) confirms the interruption and takes control. Neither the opening gesture nor Enter's
  press/release reaches the desktop; make your intended click or key again after takeover.
- **Watch only** closes the overlay and lets you pan a clipped actual-size desktop with a mouse or one finger.
  The chip says **Watching**. Choose the bar's **Take over** to take control directly.
- **Cancel** (Esc) closes the overlay. The next gesture asks again if an agent is still active.
- Tick **Don't ask again for 10 minutes**, then choose **Take over**, to skip the prompt for this open page for
  that period. First gestures then take control and replay through the acknowledged path. A tick set before
  **Watch only** applies when the bar's **Take over** is chosen later. Reloading the page clears this in-memory
  preference.

While the overlay is open, screen keys, pointers and touches cannot reach noVNC; Enter and Esc act only on the
overlay and their releases are consumed too. **Stop agents** is available in one tap from the bar, or inside
the prompt when the bar is collapsed.

The controller enforces the activity check even if the viewer's status is stale. An unconfirmed
`POST /api/control/takeover` or presence `input` is refused with `agent_active`, without changing control or epoch.
The page discards its queued gesture and opens the overlay. Explicit confirmation sends `{"confirm": true}`;
the ten-minute first-gesture path uses `input_confirmed`. The terminal's explicit `control.takeover` is unchanged.

![Wireframe: takeover confirmation over the desktop](../images/browser-viewer-takeover.svg)

Wireframe: a synthetic agent identity and purpose, with explicit takeover, watching and cancel choices.

### Requests for the browser

An agent can call `browser_request_control` with a short purpose while you hold control or have stopped agents.
The viewer shows **who wants the browser to do what**, with buttons that keep screen focus and never answer from
a key press. A request alone changes no control, Hold, Stop, presence or epoch.

| Your answer | What happens |
|---|---|
| **Let it** | Runs the same safe Resume as **Resume agents**, clears Hold/Stop and grants the requester a lease if it is still connected. Other requests end; those agents must ask again. |
| **Not now** | Keeps your control and tells the requester. That session cannot prompt again until agents resume. |
| **In 1 minute** | Keeps control for 60 seconds, then performs the same Resume and grant. The chip shows **Agents resume in N s for who**. Existing presence handoff can still release earlier. |

Hold, Unpin control, Stop agents, Keep control, another request answer or Resume agents cancels a deferred
handoff; Resume simply resumes. Cancellation returns the deferred request to pending, without another Telegram
card. Repeated requests from the same agent session update its purpose under the same request id. At most eight
requests wait; unanswered pending requests expire after 600 seconds or end when their session closes or agents resume.

If no viewer is visible, or the last visible viewer disappears while the request is pending, OS attempts one
Telegram card with **Let it**, **Not now** and **In 1 minute**. Use its buttons; a text reply decides nothing.
Answering in the viewer withdraws the card; answering on Telegram removes the viewer prompt. A relay refusal
leaves the request available in the viewer, marked `telegram: refused`, without a card retry.

Viewer answers post `{"request_id": ID, "answer": "let"|"not_now"|"later"}` to `/api/control/request` under the
existing session, CSRF and origin checks. Semantic refusals carry `{ok:false, code}`; the page words
`unknown_request`, `not_pending` and `invalid` locally. A label never substitutes for that request/session binding.

![Wireframe: request prompt over the desktop](../images/browser-viewer-request.svg)

Wireframe: a synthetic agent request and the owner's three answer buttons below the measured bar.

### Presence and hand-back

Ordinary control stays with the active viewer while its page is visible and focused. The bar, menus, keyboard proxy
and drawers are part of the viewer. Leaving the page or tab, or opening another viewer, starts the hand-back countdown.
Opening a drawer cancels pending desktop input.
Take control focuses the screen before asking to take over. Returning focus alone refreshes status and never takes
over. Resume agents when done;
it also happens automatically through the same Resume: wait for a fill in progress (or its unresponsive engine's
exit), empty the display clipboard and primary selection, and advance the epoch. The page keeps what you entered,
including password fields. **Hold control** pins ordinary control; **Unpin control** ends Hold and restarts its timers.
**Stop agents** stays stopped until **Resume agents**, which also clears Hold. Neither first input nor presence
undoes Stop. While ordinary control is idle, its last 30 seconds show a countdown and **Keep control**: one tap
starts a new idle period. Absence shows **Releasing in N s** above the screen; returning to the viewer
within grace cancels that handoff and its notice. After hand-back, returning or reconnecting promptly reads
current status and shows **Agents have control**, with lease or sign-in details when present. Becoming visible
refreshes status even when focus remains in a drawer. Older status
samples or epochs cannot replace that with obsolete green ownership. A pending first gesture still waits for
its own presence ACK and current epoch; a status refresh never authorizes replay.
Same-epoch status keeps a returning click's press and release together until that ACK. Keys already pressed
on the desktop have their releases sent separately from a reserved gesture, so canceling it cannot discard
those releases. A changed control epoch releases old held keys and keyboard-bar latches before the new
gesture is replayed; a confirmation in the same epoch preserves the latch for its intended key.

Phone keeps control while you use the picture, its toolbar, or the app and route controls. Rotate and Keys keep their
ADB and fresh-picture checks. Switching phones or closing Phone ends that view's presence. A tap on the live Phone picture while agents hold control shows **Agents have control**
at the tap for about two seconds. Switching views dismisses it immediately. The browser's credential observation
applies to browser sessions.


These are fixed trusted viewer/controller timing settings, not keys in `browser-ui.json` and never durations a
page or agent supplies:

| Setting | Seconds | Meaning |
|---|---:|---|
| Heartbeat | 5 | Browser-page presence report, without claiming activity |
| Silent connection expiry | 15 | Since its last report; the connection stops counting |
| Disconnected grace | 10 | After the last viewer closes, pagehides or expires; silent loss normally totals 25 seconds from its last report (135 with password grace) |
| Hidden/blurred grace | 3 | No active viewer page is visible and focused; one present viewer cancels absence |
| Idle | 300 | Since genuine viewport input, ordinary takeover, return or Keep control; heartbeat/hover while watching never takes control |
| Idle warning | 30 | Visible countdown before the idle deadline |
| Password absence grace | 120 | From the start of continuous absence when a typed or filled password is in progress; reason changes do not restart it |

The controller uses the existing `page.typed_password` observation: a boolean, never a password value. An in-flight
owner credential fill in progress or an unavailable/unknown observation receives the same finite 120-second grace.
Using Look or Fill in the viewer's Passwords quick-fill drawer (`POST /api/fill/accounts` and `POST /api/fill`) also selects this grace for the current absence, as observed
by the authenticated server calls. A fill starting or finishing during absence rechecks that episode. Its deadline
stays 120 seconds from absence start; repeated Look or Fill calls never restart it. Until the initial password
check returns, the notice shows the ordinary countdown with a short checking note, while release waits conservatively.
Visiting Passwords or Files alone never selects password grace; an already completed/empty credential form
uses the ordinary absence deadline. This timing governs hand-back; saved-password fills, authentication waits and
Default confirmations keep their own rules. While you hold control, agents' input and page/desktop reads are
refused. After manual or automatic Resume, OM Browser returns page content regardless of passwords in the
page. Values OM Browser filled follow its [masking rules](BROWSER.md#credential-flows-and-masking);
values you typed yourself are not masked.
A close during hidden/blurred grace can shorten that handoff, never extend it or backdate the disconnected grace.
Only returning focus to the remote screen (or its keyboard proxy) on a visible, focused page cancels absence;
a background reconnect does not.

`/ws/presence` has the same owner identity, cookie, exact Origin and fetch-site checks as the other WebSockets.
Each connection has its own server-created handle, without a client-supplied id, duration or timestamp. Reports
carry only `seq`, an event word (`hello`, `heartbeat`, `focus`, `blur`, `visibility`, `pagehide`, `activity`, `input`, `input_confirmed`,
`cancel_idle`), and `visible`/`focused` booleans. Reports from two viewers aggregate in the controller. Passwords
and Files pages do not claim viewer presence. Desktop loss suspends presence until it reconnects. Browser-page
control help and status show the policy, counts, pending reason/time, Hold/Stop/agents and last release reason
(`closed`, `hidden`, `blurred`, `idle`, `button`).
`activity` refreshes existing owner input only, including hover/scroll while owned; only a first click/tap/key uses
the acknowledged `input` takeover (or `input_confirmed` during the ten-minute preference). Neither activity nor
a delayed gesture overrides a manual or request-authorized Resume in progress.
Countdowns run locally from status samples; shared control events announce transitions, including the idle
warning's start/cancellation, rather than every second. Counts appear only in the owner's UI; agent status/events
contain no viewer/visible/focused/present counts, and watching emits no presence event while agents hold control.
If the controller expires a handle before the transport times out, it policy-closes that socket; the page
reconnects through the existing authenticated, origin-bound session and receives a new handle.

`/ws/vnc` connects each viewer to TigerVNC's socket (`/run/om-browser/vnc.sock`, RFB 3.8, security type None,
shared). Several viewers may watch at once, and reconnecting shows the same desktop. The bytes from the server
are relayed unchanged. The bytes from a viewer are parsed message by message. Messages that only shape what
that viewer receives are always forwarded. Messages that act on the desktop are forwarded only while the owner
holds control (`owner_has_control`). The proxy asks again for every such message, so Resume agents (or a controller restart)
stops the owner's input at the next message, even within one WebSocket frame. noVNC's view-only flag only
changes how the page behaves; this check is what enforces it. Before the page gives up control (Resume
agents, or when it learns that control ended), it releases the keyboard bar's latched modifiers and every key
still down, and once control has ended the proxy forwards only the releases of keys this viewer pressed while
it had control, each once, so nothing stays pressed for the agents.

| Client message | Type | Forwarded |
|---|---|---|
| ProtocolVersion | handshake | always; only `RFB 003.007` or `003.008` |
| Security type | handshake | always; only None (1) |
| ClientInit | handshake | always, with the shared flag set to 1 (one viewer can never make the server drop the others), and followed by the proxy's own SetEncodings (Raw and the extended clipboard) and clipboard capabilities, before anything the viewer sends |
| SetPixelFormat | 0 | always |
| SetEncodings | 2 | always, without ExtendedMouseButtons (-316), gii (-305) and QEMU audio (-259), with the extended clipboard (-1063131698) added, and followed by the proxy's clipboard capabilities on the viewer's behalf: text, every action, no unrequested data |
| FramebufferUpdateRequest | 3 | always |
| KeyEvent | 4 | with control; after control ends, only the release of a key this viewer pressed under control |
| PointerEvent | 5 | with control |
| ClientCutText, plain text | 6 | with control |
| ClientCutText, extended: caps | 6 | always, but as the proxy's own capabilities whatever the viewer sent (text, every action, no unrequested data: noVNC's, byte for byte); nothing reaches the desktop |
| ClientCutText, extended: request, peek, notify, provide | 6 | with control: a request or peek asks for the desktop's clipboard, which the viewer writes to your device; notify and provide put yours on the desktop. The server sends the desktop's text only on a request. |
| EnableContinuousUpdates | 150 | always |
| ClientFence | 248 | always (payload at most 64 bytes) |
| xvp | 250 | with control |
| SetDesktopSize | 251 | with control, on OM Browser only, after the viewer's SetEncodings announced ExtendedDesktopSize (-308), clamped to one screen of 500..2560 x 300..1440; otherwise dropped (the viewer stays) |
| QEMU extended key event | 255, subtype 0 | with control; after control ends, only the release of a key this viewer pressed under control |
| anything else | | never: the viewer is closed (code 1008), other viewers continue |

The three pseudo-encodings are removed so that the server never turns on a message whose length depends on
the server's answer: with ExtendedMouseButtons a pointer event is 6 or 7 bytes. Every message length the
proxy reads is then the one the server reads, so no input can be hidden inside another message. Mouse buttons
8 and above (back and forward) are therefore not available. A clipboard message over 4 MiB, a malformed
extended clipboard message and a text WebSocket message also close the viewer.

Phone and touch (#526 slice 4, the design of record): while you hold control a tap clicks, one finger dragged scrolls
the page under it (wheel clicks at the finger, never a held button), a long press is a right-click, a two-finger tap
the right button and a three-finger tap the middle one. A pinch zooms the picture on this device, in every mode; while
you hold control two fingers also move a zoomed view, and a double-tap stays the desktop's double-click. While you
watch, use one finger to pan and two to zoom. Double-tap to return to 100%. A tap offers Take control. A pinch
goes up to 400% of the base view, Fit or Actual size (the chip's 400%, the Show row's 4×). Zoom is a
view change on this device only: it sends no input, it never changes the desktop's size, and the agents never see it.
A desktop double-click while watching does the same as a double-tap, but its first click has already offered control,
so it acts after **Watch only** or when that offer did nothing. **Keys** in the phone dock
(while you hold control) and **More → Keyboard** open the device's on-screen keyboard, with a row for Esc, Tab, Ctrl,
Alt, the arrows, Backspace and ⏎ Enter. The viewer opens at **Fit**, never larger than actual; **More → Actual size**
shows the desktop at its real size from its top-left corner, clipped to the screen, and this device remembers that
choice. Drag with a mouse or one finger to pan a clipped desktop while watching. **Full screen** is offered where available.

The desktop's size (#526, #850): taking control, connecting or reconnecting with the same host window keeps the
desktop's current size so the visible frame and Chromium viewport do not jump. While you hold control on OM Browser,
rotating or resizing the host window resizes the desktop and Chromium to the viewer area half a second after the window
stops changing (at least 500 px wide, at most 2560×1440, which Fit then shows at 1:1), so dragging a window does not
thrash it. While a Passwords or Files panel is open the desktop
keeps its size and Fit scales the picture beside the panel; closing it resizes the desktop once, only if the window
changed meanwhile. Watching, Stop agents and the Phone view never resize it, and when the agents get control back the
controller restores 1600×1000 for them.

Clipboard: while you hold control, your device's clipboard and the desktop's follow each other.

- **A copy in the browser** (Ctrl+C, or Copy in its menu) goes to your device's clipboard. The page writes it
  with the browser's Clipboard API, which needs the viewer tab focused.
  - So does anything a page writes to the clipboard after your click or key, as in any browser, including a page
    an agent opened.
  - The desktop's clipboard reaches the viewer only on the viewer's request, and the server forwards a request
    only while you hold control. Nothing an agent copies after you resume reaches your device.
  - The proxy makes every viewer negotiate so, not only this page. Xvnc would otherwise push its clipboard to a
    viewer that sends no SetEncodings, asks for the plain clipboard or for the extended one without capabilities,
    accepts unrequested text, or leaves notify out of its capabilities (see the table above).
- **A paste on the viewer** (Ctrl+V, Cmd+V on a Mac, Shift+Insert, or Paste in the touch keyboard's field) first
  puts your device's text on the desktop's clipboard, then presses Ctrl+V there.
  - It uses the keys already held: Ctrl you hold, or latched on the keyboard bar, is used as it is.
  - Alt, Meta, AltGr and a Mac's Cmd go up around it and down again after it, each by the scancode it went down
    with. noVNC sends Cmd as the Alt_L keysym with Cmd's scancode, which the desktop applies as Super.
  - A paste lives only in the control period and connection it began in, and runs once.
  - A paste event that comes while the paste key is still held answers that key. After the 300 ms wait below, it
    only gives the desktop your text, so the paste never runs twice. Once the key is up, a paste event (Paste in
    a menu, say) is a paste of its own.
  - If your browser fires no paste event for the viewer (Safari on the desktop canvas, for example), the desktop
    pastes its own clipboard 300 ms later. There is no manual clipboard panel fallback.
  - Without control, nothing crosses.
- **Selecting text copies nothing to your device:** Xvnc sends the CLIPBOARD selection only, not PRIMARY
  (`-SendPrimary=0`).

It handles text only. Without the extended clipboard, text is Latin-1. TigerVNC drops anything over its
`MaxCutText` (256 KiB by default).

There is no audio: Xvnc has none to send.

## Files

Open **More → Files** for the panel, or `/files` for the standalone page. Both use the same Files module (#530):

- **Upload at once.** Tap the dashed area (or drop files on it): each file uploads as soon as it is picked, with a
  line showing its name, how much has gone and a bar. There is no separate Upload button. A finished upload says
  **saved** and goes after a few seconds; a refused or broken one stays, with the reason.
- **Downloads, newest first** (those still downloading on top), one row each: the name in bold, cut in the middle
  when it is long so the end and the extension stay visible, then the size and a short timestamp.
  Show times in the time zone of the owner (setting `time_zone`). Examples include `19:02` today, `Thu 16:05`
  in the last six days and `Nov 17` for older files. **Save** downloads it. The copy icon copies its path on the
  browser's machine (`<home>/Downloads/om-browser/NAME`) and briefly shows a green check. The list is read again on every
  open and after each upload.
- **Where it sits.** On a desktop (961 px and wider) and on a phone in landscape the panel is a side panel on the
  right, 400 px wide (360 px in phone landscape), and the desktop's screen ends where it starts. On a phone in
  portrait it is a sheet between the screen and the bottom dock, and the screen shrinks above it. Nothing covers the
  desktop. The same holds on Browser.
- **Evidence, newest first (read-only).** Beside **Downloads**, the **Evidence** tab lists `~/evidence` and OS
  reports (`<home>/.local/state/om/reports`, bound read-only into the controller unit) through
  `om_evidence.list_files`, `om_evidence.label` and `om_evidence.read_file`. Folders and direct files appear newest
  first (reports first, then evidence projects and loose files interleaved by newest descendant) with truthful
  visible/total counts, short local times, redacted names, opaque file and folder handles, and a numbered redacted text preview.
  On the Files page, Evidence opens the newest visible evidence file. A bookmark such as
  `/files/evidence/PROJECT/TASK/REPORT.md` selects a matching file from the read-only listing.
  There is no write, upload, rename or delete on Evidence, and dropping a file while Evidence is open never uploads
  to Downloads. Oversize (over 1 MiB), binary (NUL or non-UTF-8), symlinked and outside-root files are refused, and
  dev itself receives `403` before any evidence path is read.

The list is the controller's downloads (`downloads()`). A completed one downloads through
`/files/download/NAME`. The name must be a single file name, and the path the controller returns must be a
regular file directly in `<home>/Downloads/om-browser`, never a link. Otherwise the answer is 404. A
download is always sent as `application/octet-stream` with `Content-Disposition: attachment`, under a
sandboxing CSP, so the device saves it and never shows or runs it. Single byte ranges are served, for resumed
downloads.

An upload is streamed: the page sends the file itself as the request body, with its name in a header, and the
controller writes it as it arrives (`accept_upload`: a `.part` file, renamed when complete). The name becomes
one file name: the last path component, with control, format and bidirectional characters replaced, leading
dots removed, and at most 200 bytes. There is no size limit except the disk's free space. An upload larger than
the free space is refused before it starts (507), and the upload line says how much is free. The answer says complete, or
partial with how much arrived. An upload that ends early is never kept. When the name is taken the upload
becomes `name (1).ext`, and a name ending in `.part` is refused. Nothing uploaded is opened or run.

## Password Manager page

The full-width `/passwords` page (linked from **All accounts →** and the count links at the bottom of the Passwords
quick-fill drawer, [below](#the-password-manager-panel)) brings together the full vault and its action queues in one
layout:

- **Sign-in waits** (`/passwords/sign-ins`): active sign-in waits with one-click or inline code submission when an agent is waiting
  for owner input.
- **Logins to save** (`/passwords/to-save`): pending logins the OS extension saw work, in a full-width table with **Update**,
  **Save as Default**, **Save as new account** and **Dismiss**.
- **Default changes waiting for you** (`/passwords/default`): pending Default password proposals with side-by-side comparison
  and **Confirm** / **Decline**.
- **Accounts** (`/passwords/vault`): search, four sync-state filter chips (**Synced**, **Sync pending**, **Sync failed**,
  **Local only**; choosing the active one again shows all), a full-width accounts table with inline **Sync** switches
  and bulk checkboxes, paired with a sticky **Account detail** pane (and **Add account**, **Import CSV**,
  **Recently removed**).
- **Certificates** (`/passwords/certificates`): active private-host certificate warnings (`Accept this certificate`) alongside
  saved certificate exceptions across both partitions with **Revoke**.

Use `/passwords/accounts/ID` to open one account directly. Existing `/passwords?account=ID` links still work. Use `/passwords/sign-ins`, `/passwords/to-save`,
`/passwords/default` and `/passwords/certificates` to jump straight to a section.

The page reads `pm_tree()`: the accounts and their metadata (site, label, username, origins, the history entries'
ids, sources, dates and last logins, the Default and whether it is confirmed, the sync state and its last result,
certificate exceptions, last use), the pending Default proposals, partial-listing reasons and writes whose outcome is
unknown. It never reads a value or a note for a listing.

- **Search** as you type (`POST /api/pm/search`, the query in the body, never in a URL or a log line): label,
  service, site, origins, username, folder and notes, case-insensitive and Unicode-aware. A note is searched, never
  shown: a match says only that the note matched. An older, slower answer never replaces a newer one.
- **The list** shows each account's site, label, username, its Default state (**Default not confirmed** after an
  import with several passwords), its sync state and its last use, with a checkbox for bulk sync.
- **Copy username** copies the username the list already shows. **Copy password** (the Default; in the account view
  also any history entry, and the TOTP seed) fetches the value on the click (`POST /api/pm/value`, `no-store`), hands
  it to the browser's clipboard, and briefly shows a green check. The live region announces **Copied** and the page
  keeps no copy of the value. Where the browser refuses the clipboard, the page says so and Reveal remains.
- **Reveal** shows one value once, with **Copy** and **Hide**, and clears it after 60 seconds, when another account is
  chosen, on back or forward, and when the page is left. Showing it again is another request.
- **Default changes waiting for you** (R4, OD14): at most ten pending cards are shown. The broker admits at most ten
  nonexpired proposals across both partitions and all delivery channels; an older, larger queue remains intact,
  with a clear remaining count. Answer the shown cards to see the next ones. A down relay or a message too long for
  Telegram can leave a proposal on the UI only, within the same cap; a relay `rate_limited` refusal creates no UI
  fallback. For each shown proposal, the card shows the account, which
  agent asked, the old (current Default) and the new (proposed Default) password in plaintext, labelled, and when it
  expires (`POST /api/pm/proposal`, `no-store`). **Confirm** and **Decline** (`POST /api/pm/confirm`) send what the
  card showed (the proposal, the account and the old and new entries); the controller asks the broker for the
  proposal's binding and sends `pm.confirm` with channel `ui` only when it matches. The binding's nonce never reaches
  the page. Answering here is the same as answering OS's Telegram message; whichever comes first decides, once. A
  decided card no longer shows either password. An expired proposal returns no old or new values or confirmation
  binding, even before the next write has recorded its expiry in the store.
  Every successful poll also reads the tree's pending proposal ids and states and refreshes list metadata: a decided
  card is cleared and removed even if another proposal replaced it at the same count. Failed card reads have Retry
  and are retried by the next poll. The selected read-only account view follows these refreshes, including the
  refresh after Confirm, so its Default, Copy, Reveal, history and sync agree. An open note or account form keeps its
  DOM, unsaved input and opening revision until submit or cancel. If its surrounding details change, they are marked
  stale and their value actions are disabled until the form closes and the details refresh. A stale submit shows
  the broker's conflict inline; a poll never attaches a newer revision to the old draft.
  A conflicted form offers **Reload and reapply**: this explicit click reads the account again, shows its current
  revision and metadata, and prepares the retained draft to use that revision. It sends no write; you review and
  submit again yourself. Ordinary Refresh still preserves the opening revision. Password, seed and note fields
  emptied on submit need re-entry; a cleared note cannot accidentally be reapplied as a removal. Saving one form
  keeps another form's unsent draft. Cancel and reopen is also available if you copy the draft first.
- **Each account**: its password history, each entry with its source and date and **Copy**, **Reveal**, **Make
  default** (your own change, no confirmation) and **Remove** (the Default asks which entry becomes the Default while
  others remain); **Add a password** (two password fields, optionally as the Default); the **note** (read only when you
  open it, a no-store read and a POST write); the **Sync to Infisical** switch with **Sync now** and its last result
  (`unchanged`, `added`, `updated` with what changed and the versions before and after, `removed`, or a failure); the
  TOTP seed (copy, reveal, set, remove, and for a synced account its own switch, off at first, that also keeps the seed
  in Infisical); its private-host certificate exceptions (each host with its
  exceptions, the leaf's SHA-256 shortened and in full on demand, Chromium's error, who accepted it and when, and
  **Revoke**, which removes every exception of that host; a tab still let through closes at its next load);
  **Edit details**,
  **Move** and **Remove account**; and its activity: the recent uses and changes from the Password Manager's audit,
  who did them, and through which channel a Default change was confirmed.
- **Across accounts**: **Sync on**, **Sync off** and **Sync now** for the selected accounts (`POST
  /api/pm/sync/bulk`, five accounts per request, so results show as they come; one result per account, and a
  failure neither stops nor undoes the others); **Import CSV** (below); **Recently removed**, the accounts and
  passwords removed in the last 30 days, each with **Restore** (a password comes back into the history, never as the
  Default); **Certificate exceptions**, a management view covering both `prod` and `dev`. Every account's records
  show their partition and have **Revoke**. The controller reads both broker aliases and resolves the stable account
  id to its owning alias before revoking; the page supplies no alias. An unread partition is an error, with Retry.
  Long labels and folders wrap within the management view, including unbroken names at a phone's width.
  Each list read has its own generation: an older success or failure cannot replace a newer list or a revocation's
  refreshed result.
- **Banners** for writes whose outcome is unknown or that were interrupted, for a partial listing (accounts not yet
  adopted from Infisical) and the count of changes not backed up yet.

**CSV import.** Choose (or drop) a CSV file shaped like Microsoft Edge's export (`name,url,username,password,note`;
Chrome's reads the same). **Preview** sends the file itself as the body of `POST /api/pm/import` (`X-OM-Import:
preview`); the controller holds it in memory only, at most 1 MiB (`om_pm_api.MAX_CSV`; a longer file is refused
before its body is read, or as soon as the limit is passed), and passes it to the broker's `pm.import`. It is never
written to a file, not in `~/Downloads/om-browser` and not anywhere else. The preview lists the new accounts, new
passwords, duplicates skipped, notes added, the kinds of sites and the refused rows by row number and reason, never by
content. **Import these** sends the same file again with `X-OM-Preview-SHA256` set to the preview's digest, and the
broker applies it all or nothing only when the file is the one previewed. The page then reminds you to delete the
exported file from your device: OS did not create it and cannot remove it.

Values are handled like this:

- A value or a note you type (a password, a TOTP seed, a note) is read once on submit; the fields are emptied at once;
  the page sends it as base64 of its UTF-8 bytes (the broker's exact-value contract) in a POST body and keeps nothing.
  Each write sends the account's revision the page saw (`expected_version`), so a change made meanwhile is refused as
  a conflict instead of being overwritten.
- **Edit**, **Add** and **Move** send account metadata (`meta`, `add_account`, `move_account`); history and notes use
  `add_entry`, `remove_entry`, `set_default`, `note` and `restore`.
- **Remove a TOTP seed** and **Remove account** need the field name or the account's folder typed exactly. The server
  checks the confirmation against the folder the form showed, separately from the selected account's stable id.
  Removal sends that id through the controller to the broker, so a move and another account at the old folder cannot
  change which account is removed. A removed password or account stays
  restorable for 30 days.
- An unknown or interrupted write is shown in a banner and on the account. The next 4.4-style write to that account
  needs **I checked the earlier unknown write** ticked (`acknowledge_unknown`), and is never replayed by itself.

Values never appear in a log line, a URL, an error answer or the events stream. Only the answers to Copy and Reveal
(`/api/pm/value`, `/api/pm/reveal`), the panel's TOTP code (`/api/pm/code`) and a proposal's card (`/api/pm/proposal`)
carry one, each a POST answered
`no-store`. Every other answer built from the controller's data drops value-shaped keys first (a note too). An error
answer carries only an error word such as `conflict` or `unknown_outcome`, never the error's text. The log records the
action and the field name only, never a search query, a value or a file's content.

A `too_large` refusal is explained for the operation: an import names its 1 MiB and 10,000-record limits; adding a
password to a history already holding 100 says to remove one first; store capacity says the store is full and to
purge removed items with `omctl secrets purge` (syntax in [SECRETS.md](../secure/SECRETS.md#removal-and-restore)). These
messages are fixed UI text, never the broker's error text or a value.

### The Password Manager endpoints

Every one is an `/api/` call through the same route as the others: the session cookie and `X-OM-CSRF`, `Origin` equal
to the configured origin for each POST, `Sec-Fetch-Site` `same-origin` or `none`, after the identity checks above
(requests from this machine, the enabled gateway and other refused nodes are refused with 403). Every answer carries the security
headers and `Cache-Control: no-store`. The controller makes the broker request as `owner_ui` and journals it without a
value (a search and the pending count only when refused, since the page repeats them).

| Endpoint | Does | Answer |
|---|---|---|
| `GET /api/pm/tree` | `pm.tree` | metadata, scrubbed |
| `POST /api/pm/search` `{query}` | `pm.search` | accounts and the fields that matched, scrubbed |
| `POST /api/pm/value` `{account, field, entry?}` | `pm.get` of PASSWORD (the Default or one entry), NOTE or TOTP_SEED | **the value** |
| `POST /api/pm/reveal` `{account, field}` | `pm.get` (the 4.4 form, kept) | **the value** |
| `POST /api/pm/code` `{account}` | `pm.get` of TOTP_SEED (labelled `totp_code`); the controller computes the code and drops the seed; refusals `unknown_account`, `no_totp`, `clock_unsynchronized` | **the code** `{code, remaining, period}`, never the seed |
| `GET /api/pm/pending` | `pm.status`: the production partition's pending proposals | a count |
| `POST /api/pm/proposal` `{proposal}` | one `pm.proposal` with `values`, including a staged new password while pending | **the two values** while pending and the proposal, without its binding |
| `POST /api/pm/confirm` `{proposal, decision, account, old_entry, new_entry}` | `pm.proposal` for the binding, then `pm.confirm` with channel `ui` | the decision's state, scrubbed |
| `POST /api/pm/write` `{action, account, ...}` | `pm.write`, exactly the fields of `om_pm_api.WRITE_FIELDS` | the result, scrubbed |
| `POST /api/pm/sync` `{account, action}` | `pm.sync` on, off, now, seed-on or seed-off | one result, scrubbed |
| `POST /api/pm/sync/bulk` `{accounts, action}` | one `pm.sync` on, off or now per account (at most 100) | one result per account, scrubbed |
| `POST /api/pm/import` (the file as the body) | `pm.import` preview or apply | counts and refused rows, scrubbed |
| `POST /api/pm/audit` `{account?, limit?}` | `pm.audit` | entries, scrubbed |
| `GET /api/pm/removed` | `pm.removed` | items, scrubbed |
| `POST /api/pm/cert/revoke` `{account, host}` | `pm.cert` revoke | the result, scrubbed |
| `GET /api/pm/cert/list` | `pm.tree` from both aliases | exception-bearing accounts with their partition, scrubbed |
| `GET /api/pm/cert/tabs` | the tabs that show a certificate warning (the controller's record of the engine's reports), and for a private host `pm.accounts` of both partitions | hosts, leaf digests, errors and account metadata, scrubbed |
| `POST /api/pm/cert/accept` `{tab, account}` | the tab's warning read again from the browser (`page.certificate`), `pm.cert` accept as `owner_ui`, then the policy window flow (`pm.cert_check`, `pm.cert_window`, `page.cert_proceed`) | host, digest, account, whether the page opened, scrubbed |

A confirmation is accepted only from your authenticated session under these checks: the controller is the only
caller that can record a UI confirmation, and an agent on dev cannot reach the UI.

## The Password Manager panel

The bar's **Passwords** button (with its square badge) opens the Passwords panel (#530), built for quick use. It sits
where the Files panel sits: a side panel on the right on a desktop (400 px) and on a phone in landscape (360 px), with
the screen ending where it starts; a sheet between the screen and the dock on a phone in portrait, with the screen
shrinking above it. Nothing covers the desktop, and it works the same on Browser.

- **Prefilled from the tab.** The panel reads `GET /api/fill/tabs` and uses the active tab, else the only web tab, else
  the newest. Its search is prefilled with the site's main name: the label before a known suffix
  (`ap.www.sample.example.org` → `example`, `shop.example.co.uk` → `example`, `tienda.example.com.au` →
  `example`). The suffixes are a small built-in table of common multi-label ones (`co.uk`, `com.cn`,
  `com.au`, `co.jp`, `com.br`, `com.mx`, `co.nz`, `org.uk` and a few more); the Public Suffix List is not used. An IP
  address or a one-label name is used whole. The search stays editable; clearing it shows every account.
- **Ranked.** The word is matched, case-insensitive, in each account's origins, site, label, service and username
  (not its folder or note). **This site · sample.example.org** lists the matches on the tab's site: the tab's exact origin
  first, then the same site; **Mentions example** lists the other matches; **Other accounts · N ▸** folds the rest.
  Each group puts the most recently used first.
- **One row per account:** the label in bold over the username, **Default** when the account has a confirmed
  Default password, the TOTP code with its countdown when the account has TOTP, then the copy icons for the username
  and Default password and the **Fill** button. The password copy fetches the value on the tap by
  `POST /api/pm/value`. Copy controls have a 44 px touch target on phones. **Fill** looks at the tab (`POST /api/fill/accounts`)
  and fills exactly that look (`POST /api/fill`), only while you hold control; you submit the form. A refusal is
  shown in plain words above the list.
- **TOTP codes** come from the controller (`POST /api/pm/code` with the account id, the same session and CSRF headers
  as the other calls; it answers the code, its seconds remaining and the period, never the seed). The panel asks
  only for the rows it draws, again at each 30-second boundary, and stops when the panel closes. One tap copies the
  code. The page never reads or holds a seed.
- **Keys.** On a desktop the search is focused on open, Enter fills the top match and Esc closes the panel; the
  line at the bottom says so and names the tab it read (`filtered from ap.sample.example.org`). On a phone one tap on
  **Fill** fills.

- **Needs-attention count links and All accounts.** Under the quick-fill list, live count links jump straight to the
  full-width `/passwords` sections: **Sign-in waits** (`/passwords/sign-ins`), **Logins to save** (`/passwords/to-save`)
  and **Certificate warnings** (`/passwords/certificates`), alongside **All accounts →** (`/passwords/vault`). Closing the
  drawer clears the TOTP codes shown and suspends its reads; reopening refreshes it.

![Wireframe: the Passwords quick-fill drawer](../images/browser-viewer-passwords.svg)

Wireframe of the 400 px Passwords quick-fill drawer, with synthetic account labels and no credential values: active-tab
search, ranked matching logins with Copy username, Copy password and Fill, and live count links to `/passwords/sign-ins`,
`/passwords/to-save` and `/passwords/certificates`.

Tabs, logins to save and certificate warnings each distinguish loading, a successful empty list and a failed read
with **Retry**. After a failed refresh, earlier data stays visible with a stale notice and disabled actions until a
read succeeds. A failed tab read also invalidates the earlier Look: after recovery, Look again before filling.

- **Active-tab Fill.** From the quick-fill drawer, **Fill** inspects the active tab (`POST /api/fill/accounts`) for
  login fields and their frame origins (a login form in a frame from another site matches that site's accounts).
  **Fill** is offered only while you hold control (Take control or Stop agents). It sends the tab, the account and the
  control epoch and main-frame document of that look (`POST /api/fill`); the controller fills the username and
  password into the page and answers which it filled, never a value. You submit the form. A change since the look
  (control, the page) is refused with a plain reason and the panel looks again. Agents can read the page after
  hand-back; filled values of four characters or more stay masked in the engine's text output until the filled
  tab and tabs it opened close, plus a short grace, or until the engine restarts. Screenshots, PDFs, desktop
  window titles, the clipboard and files an agent names are not masked ([limits](BROWSER.md#limits)). Masking never refuses a tool.
  Certificate refusals give fixed recovery steps: `certificate_pending` says to wait a moment, Look and Fill again;
  `certificate_unaccepted` says to accept this certificate for the account first or check its exception;
  `certificate_unknown` says to load the login page again, Look and Fill. No broker error text is displayed.
- **Logins to save (`/passwords/to-save`).** The logins you typed that worked, as the OS extension saw them (`GET /api/pm/offers`): site,
  username, **Update** an account (it adds the password to that account's history and never changes its Default; it
  sends the account's revision the page showed, so a change made meanwhile is refused as a conflict), **Save as
  Default** (a separate, explicit choice: the same, and the password becomes the account's Default; `default: true`,
  accepted only with an update), or **Save as new account** (folder and label prefilled, editable; the password
  becomes its Default), and **Dismiss** (`POST /api/pm/offers/save`, `/api/pm/offers/dismiss`). A save writes once;
  one whose outcome is unknown or that the vault refused stays listed, without a value, with what happened. The
  answer to a Save, Update or Dismiss stays on its login (or on its own once the login has gone) for a minute, also
  when the list is read again; on a conflict it says so next to the versions read again.

- **Certificate warnings (`/passwords/certificates`).** The tabs that show a certificate warning (`GET /api/pm/cert/tabs`), each with its host,
  the leaf's SHA-256 (shortened, in full on demand) and the browser's error. For a private host the page offers
  **Accept this certificate** for the account you choose among those whose origins hold the host (`POST
  /api/pm/cert/accept` sends the tab and the account id only: the controller reads the warning again from the
  browser, records exactly that certificate for that account and opens the page through the secrets broker's
  one-host policy window). A public host gets no offer: nobody clicks through its warning. No account on the host
  says to add one first. See [BROWSER.md](BROWSER.md#private-host-certificate-exceptions).
  A private name that resolves outside the private ranges (`address_public`) or cannot be resolved
  (`address_unknown`) gets a plain explanation. If resolution changes after acceptance, the result distinguishes
  the recorded exception from the refused policy window; no arbitrary broker error text is displayed.

These calls are `/api/` calls like the others (session, `X-OM-CSRF`, and `Origin` for the POSTs). Their answers carry
ids, origins, titles, labels, usernames and versions, never a value, and are scrubbed like every facade answer.
`/api/fill/tabs` and `/api/fill/accounts` read the browser; `/api/fill` and `/api/pm/offers/save` act, and are
journaled (`ui.fill`, `ui.offer_save`, `ui.offer_dismiss`) without values. Each tab of `/api/fill/tabs` carries `active`: true for the one tab
whose page reports `document.visibilityState` visible, false for the others, and false for all when none or several
do or a tab cannot be read; a page can misreport it, so it only preselects a tab.

## Sign-in waits

The full-width `/passwords/sign-ins` section lists the controller's sign-in waits, without values; the Passwords drawer's
**Sign-in waits** count link opens that section.
The Passwords handle's badge includes pending sign-in waits and Default proposals. Control requests appear separately
over the viewport. A pending code wait has a private code-entry
form posting to `submit_auth_input`. Answering the Telegram prompt stays the main way. The code is never
echoed back, logged or kept in the page.

## Status events

`/ws/events` pushes a fresh status (`status()`, `owner_has_control()` and the waits, cleaned of value-shaped
keys) when the page connects and after every change event from `subscribe()`. Only the event's type word is
passed on, never its content. The viewer updates the control chip, activity, waiting list, requests and drawers
from its own stream, shared with the shell; standalone pages update their header status. Request and lease events
use the `control` type word. The pending-proposal count is not in it (above: `GET /api/pm/pending`).

## Startup errors and an ended session

The viewer starts the desktop (`/ws/vnc`) and its status stream (`/ws/events`) before any optional part of the page
(#334). A failing optional part (the Password Manager panel, the app shell, presence, the bar and its menus, the
keyboard and gesture handlers, the deep links) shows a banner, "Part of the page failed to start (...)", and is
reported; the rest of the page still starts.

`boot.js`, a classic script the page loads before its module from its own origin (the page's CSP stays
`script-src 'self'`), catches what the module cannot: an import that throws, or any other uncaught error or
unhandled rejection before the viewer has started. It replaces "Connecting to the desktop…" with "The page failed to
start: <message>" and a Reload button, as text. Each error, also after startup, is reported at most three times a
page, with the message only (at most 300 characters, without any query or fragment, never a stack or any page
content), the script's own path on this origin (no query or fragment), a line and a column; an error from another origin ("Script error.") is never
reported.

| Endpoint | Does | Answers |
|---|---|---|
| `POST /api/client-error` `{message, file, line, column}` | logs `ui: client error FILE:LINE:COLUMN MESSAGE` | `{"ok": true}`; `400` for a wrong body, `413` for one over 1 KiB, `429` over the limit |

It goes through the same route as every `/api/` call: the session cookie and `X-OM-CSRF`, `Origin` equal to the
configured origin, `Sec-Fetch-Site` `same-origin` or `none`. The body is exactly those four keys, at most 1 KiB: the
message a string of at most 300 characters, the file a path starting with `/` (no scheme, query or fragment, at most
200 characters), the line and column integers from 0 to 10,000,000. A body that breaks this schema, a type or a bound
is `400`; a body over 1 KiB is `413`. The log line drops every
query and fragment in the message (a `?` or `#` and what follows it up to a space, in an absolute or a relative URL
alike; a `?` that ends a word stays) and every control character. At most 5 reports a minute per session and
30 in all are logged; more get `429`, with one `ui: client errors dropped` line per minute.

A WebSocket refused with `403` shows the page only a close.
So when `/ws/vnc` or `/ws/events` closes without ever having opened, the viewer asks `GET /api/status` once for that
attempt, on its usual reconnect backoff. A `403` there means the session ended: the page reloads once, to the same
path with the fragment `#om-reauth`, which gives it a new session. A page loaded with exactly that fragment removes it
at once (`history.replaceState`, so bookmarks and copies never carry it) and never reloads by itself: if its session
ends again it stops reconnecting and shows "Session expired - Reload", whose button reloads without the fragment.
Any other answer keeps the usual retries. No storage is used; other fragments are unchanged.

## Limits

- One owner login. Every device signed in to the tailnet as the owner is trusted alike.
- Sessions issued by the current controller survive a restart within their idle and lifetime limits. Tabs open
  before the first persistence release need one reload.
- RFB carries no audio, and the clipboard is text only (above).
- The phone keyboard sends characters through a hidden text field. Predictive keyboards and autocorrection
  can send unexpected corrections; complex input methods may need the device's own hardware keyboard.
- **Watch only**, the remember checkbox and request buttons are pointer or touch choices: other keys are dropped
  while the overlay is open, and keys never answer requests; Enter and Esc act on the overlay. OS sends a
  request's Telegram card only while no viewer is visible, so a keyboard-only or screen-reader user answers it on
  Telegram after hiding or leaving the viewer tab.
- The wireframes illustrate the layout; the table reports mocked fixture measurements. Actual size and Fit to screen, touch, the on-screen keyboard,
  clipboard copy and downloads into the device's own folders still need checks on your workstation and the owner's phone;
  these renders prove no installation or native owner acceptance.
- The control bar uses compact 28-pixel minimum-height buttons; a phone's screen keyboard may cover the lower
  part of a long form until it is scrolled.
- Copy writes to the clipboard after the value arrives. A browser that allows clipboard writes only inside the click
  itself gets the value through a `ClipboardItem` made at the click; one that refuses both says so, and Reveal
  remains.
