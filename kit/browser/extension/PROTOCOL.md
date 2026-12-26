# OS Password Manager: native-messaging protocol

The OS Password Manager extension offers to save a login the person at OM Browser typed, once the login worked.
It reaches the controller only through its native-messaging host:

```text
content script (one per frame) ──runtime message──> service worker ──native port──> ce-browser-native
                                                                                    │ one connection
                                                                                    v per request
                                                       /run/ce-browser-api/control.sock (controller)
```

**The extension receives no value from the vault.** No reply carries a password, a username from the vault or an
account. It does read the password a page submits: each frame's content script passes it to the extension's
own service worker, which offers it to the controller. Code running as the extension would therefore see every
password submitted in any http(s) frame, so the extension has no page of its own (no popup) and OM Browser's
policy blocks its `chrome-extension://` pages and `chrome://serviceworker-internals`: DevTools, which stays (the
owner's decision), cannot run code in its worker or in a page of it. The owner fills a login and saves or
dismisses an offer in the private viewer's Password Manager panel, through the controller
([BROWSER-UI.md](../../../docs/site/BROWSER-UI.md)), never through the extension. Agents log in through `browser_login`.

An offer is taken only while the owner holds control of OM Browser (the viewer's Take control, or Stop
agents: the modes in which no agent can send input). The admitting control epoch must still hold after every wait.
An open save offer adds no restriction to agents after control returns to them.

## Parts and identities

| Part | What it is |
|---|---|
| Extension | Manifest V3, unpacked from `/usr/local/lib/ce-dev/browser/extension` with `--load-extension`; id `mknacpmbegbabgjfeficomijcpacbidb`, fixed by the manifest `key` |
| Native host | `com.example.ce_browser`: `/usr/local/lib/ce-dev/bin/ce-browser-native` (`python3 -I`), manifest `/etc/chromium/native-messaging-hosts/com.example.ce_browser.json` (root, 0644), `allowed_origins` the extension alone |
| Controller | `/run/ce-browser-api/control.sock`; serves the host as peer class `CE BROWSER` (the `ce-browser.service` cgroup, NoNewPrivileges, uid j3w1) |

Chromium starts the host as a child of the browser, so it runs in the browser unit's cgroup and
sandbox. The host holds nothing, reads no file and never talks to the vault.

## Extension to host

Chrome's framing: a 32-bit unsigned length in native byte order (little-endian here), then that many
bytes of UTF-8 JSON. The host reads at most 1 MiB per message and writes at most 1 MiB, the most
Chrome accepts from a host. Each message is an object:

```json
{"id": 7, "op": "native.login_result", "offer_id": "Zt3…", "outcome": "success", "signal": "navigated"}
```

`id` is an integer from 0 to 2^53 − 1 chosen by the service worker; the reply carries it back. The
host answers every message once, in order, and exits when stdin closes. A message the host cannot
frame (a partial header or body, or a length over 1 MiB) ends it with exit 1.

## Host to controller

One newline-terminated JSON request per connection; the host then shuts down its sending side and
reads one JSON reply (newline optional) of at most 1 MiB, the same convention as the relay's
`auth.deliver`:

```json
{"v": 1, "op": "native.login_result", "offer_id": "Zt3…", "outcome": "success", "signal": "navigated"}
```

The host first checks the server with `SO_PEERCRED`: the socket must be served by uid 0 (systemd
creates it by socket activation) or by the host's own uid (the owner, j3w1). Anything else is
`unavailable` and nothing is sent. The host forwards exactly the fields listed below, adds `"v": 1`,
and passes back exactly the reply fields listed below. `CE_BROWSER_CONTROLLER_SOCKET` names another
socket for tests; the launcher builds Chromium's environment from nothing, so it is never set in
the service.

Timeout: 10 seconds.

## Operations

Origins are canonical: `scheme://host[:port]`, lowercase, `http` or `https`, default ports omitted,
no path. The extension takes every frame origin from Chrome's sender information (`sender.origin`,
`sender.frameId`, `sender.tab.id`), never from a page or a content script.

| Op | Request fields | Reply fields when `ok` | Owner control |
|---|---|---|---|
| `native.hello` | `extension_version` | `controller_version`, `owner_has_control`, `epoch` | no |
| `native.save_offer` | `frame_origin`, `username`, `password`, `form_signature` | `offer_id`, `expires_in` | **yes** |
| `native.login_result` | `offer_id`, `outcome` (`success`, `failure`, `unknown`), `signal` | none | no |
| `native.dismiss` | `offer_id` | none | no |

Nothing else is an op: the host refuses any other (`native.credential`, `native.accounts`, `native.save_confirm`,
`native.fill_open` and `native.fill_close` were removed with the owner's redesign) without asking the controller,
and the controller refuses it too.

A refusal is `{"ok": false, "code": CODE, "message": TEXT}` with one of these codes; the host turns
any other code into `refused`:

| Code | Meaning |
|---|---|
| `agent_in_control` | The owner does not hold control of OM Browser, or control changed while the request waited; the extension asks the person to take control first |
| `no_offer` | No offer has that id (never made, dismissed, saved or dropped) |
| `expired` | The offer's time ran out |
| `unavailable` | The controller is not reachable, not the owner's, timed out or answered something malformed |
| `refused` | Anything else: a malformed request, an unknown op, a write the broker refused |

Field limits the host checks before forwarding (the controller checks them again, and decides
everything else):

| Field | Limit |
|---|---|
| `frame_origin` | a canonical origin as above, at most 300 characters |
| `offer_id` | `[A-Za-z0-9_-]`, 1 to 64 characters |
| `extension_version` | 1 to 4 dot-separated numbers |
| `username` | text without NUL or line breaks, at most 1024 characters, may be empty |
| `password` | text without NUL, 1 to 4096 UTF-8 bytes (the vault's limit) |
| `form_signature` | `[A-Za-z0-9:_-]`, 1 to 64 characters, derived from the form's structure, never its values |
| `signal` | `[a-z_]`, 1 to 32 characters |

### What the controller does

- **Every op**: the peer must be `CE BROWSER`; anything else is `refused`. Requests carry exactly the
  fields above. An offered `password` is never logged, journaled, put in an operation record or returned
  by any op.
- **Every op that needs owner control** (`native.save_offer`) first asks the engine which extension holds
  the OS id: it must be loaded from the installed folder (`/usr/local/lib/ce-dev/browser/extension`) and
  enabled, otherwise `refused` (an extension loaded under the OS id from another folder, or a disabled one)
  or `unavailable` (the engine did not answer). Nothing is kept then.
- **`native.hello`**: `owner_has_control` is true while the owner holds control of the workspace
  through the viewer (Take control, or Stop agents) and no resume is under way, and false otherwise.
  `epoch` is the control epoch, which every takeover, resume, stop and engine reconnect advances. The extension
  itself no longer asks it (its popup, which did, is gone); the host and the controller still serve it.
- **`native.save_offer`**: owner control from the request to its answer, in one control epoch, otherwise
  `agent_in_control` and nothing is kept. It is `unavailable` when all 16 offers are being saved.
  The controller keeps the
  offer in memory only (never on disk), for at most 300 seconds (`expires_in` says how long is left), at
  most 16 at a time (the oldest one not being saved is dropped). An offer whose save the owner started in
  the panel is kept past both limits until that save settles; what a partial save leaves stays for the
  owner. `offer_id` is random, at least 128 bits. A password the owner's viewer fill just put into a
  page of that origin is the vault's own: that offer is answered exactly like any other (a different
  answer would tell code running as the extension whether a guess is the vault's password), but it keeps
  no password and the panel never lists it.
- **`native.login_result`**: sets the offer's outcome once; a second report is ignored. `failure` and
  `unknown` drop the password at once: such an offer can never be saved, so an update never
  overwrites a stored password with a value from a login that did not succeed.
- **`native.dismiss`**: drops an offer that is still open and its value; `no_offer` when there is none.
  One being saved, or a partial save the owner should see, is `refused`: only the panel's Dismiss drops it.

**Saving is the owner's, in the viewer.** The private viewer's Password Manager panel lists the offers whose
login worked: site, username, and whether it would update an account (the site's password accounts with the
same username) or create one (`/web/<host>/<username>/`, `-2` and on when that is taken, which the owner may
change; a private-host `http://` site goes to `password-manager`, only the `localhost` forms to
`password-manager-dev`). The owner's Update adds the offered password to that account's history
(`pm.write` `add_entry`, labelled `browser_save`) at the account's revision the panel showed, and never changes
its Default; a password the history already holds is `unchanged`. Save creates the account with the password
as its Default in one write (`add_account`). Save as Default (`default: true`, which only the owner's UI can
send, never the extension) makes the offered password the Default. Every save goes through the secrets
broker's lock into the Password Manager's local store. A write whose answer was lost is `unknown` and never
replayed. Any answer that reached the broker consumes the offer's password, so one offer is saved at most
once; an answer after which nothing was written keeps the offer for another try, within its original 300
seconds: `unavailable` (the broker was not reached), an update's `conflict` (the account changed since the panel
showed it) and `exists` (a new account's path is taken). A refused or unknown save stays in the panel, without
a value, until the owner dismisses it or an hour passes. An offer from a site that cannot be a fill origin (a
public `http://` site) is refused, and its password is not kept.

## The extension

- **Detection.** Content scripts run on `http` and `https` pages in all frames. They classify inputs
  by `autocomplete`, `type`, `name`, `id`, placeholder, ARIA label and label text: a login form (a
  current password, with a username or email before it), a username-first step (a username or email
  field and no password), a password step (a password and no visible username), and sign-up or
  change-password forms, which it leaves alone. Forms in same-origin and cross-origin frames are
  handled by that frame's own content script; open shadow roots are searched, closed ones cannot be.
- **No fill.** The extension lists no account and fills no field; it has no chooser. The owner fills from
  the viewer's panel, where the controller puts the values into the page through the browser engine.
- **Multi-step logins.** A username typed on a username-first step is remembered for the tab for three
  minutes, for the save offer of the password step.
- **Save offers.** On a submission with a password the person typed (one a page script set is not offered),
  the worker asks `native.save_offer` and then watches the login. Success is
  leaving the login document (a navigation in that frame or the top frame, or a history change) to a
  page without a visible password field, error, one-time code field or step only a person can do (a
  CAPTCHA, a passkey or security key, a device approval), or the form disappearing without an error and
  without such a step in its place. A code or a person's step is no outcome: the login is not done, so
  the watch goes on for up to three minutes (within the offer's time) and asks the page again until the
  step is gone. Failure is a visible error (an alert role, an error class, `aria-invalid`, or failure
  text in the form) or the login form again. No signal in 20 seconds, or by the end of a code or a
  person's step's time, is `unknown`. The worker reports `native.login_result`
  first; only after `success` does a note appear in the page's top frame (and a badge on the toolbar icon
  counts the waiting logins) saying the login waits to be saved in the viewer's Password Manager panel. It
  has no save button; "Not now" dismisses the offer (`native.dismiss`). The extension has no popup: OS
  Browser's policy would block it, as it blocks every page of the extension. The extension does not learn what
  the owner did in the panel: its note and badge stay until the offer's 300 seconds end, and
  "Not now" on an offer already saved or dismissed gets `no_offer`.
- **What is kept.** `chrome.storage.session` (memory only) holds offer ids, origins, usernames and
  deadlines. No password is ever in `chrome.storage`, a page attribute, the console or a log; the
  extension writes nothing to the console at all.
- **The native port.** The worker opens the port when it needs it, keeps it while a request or a login
  watch is pending (an open native port keeps a Manifest V3 worker awake), and closes it after 15
  idle seconds, which ends the host.

OM Browser adds no password-based page-read restriction after a login, viewer Fill, owner hand-back or save
offer. Manual Resume and automatic releases keep page fields as entered. The engine silently masks values of four
characters or more that it filled itself, in raw, JSON-escaped, URL-encoded and form-encoded forms, in the text it
writes: snapshots, evaluate, console, network, page-reading CDP and text files directly in the engine session output folder. The hold lasts while the filled
tab is open, through submit/navigation, and through a short grace after closing; tabs it opened share that hold.
Owner-typed values are not masked. Masking never refuses a tool.

## Limits

- Masking covers engine text only: screenshots, PDFs, desktop window titles and the clipboard are not masked.
  Caller-named files outside the engine session output folder and files in subdirectories are refused.
  UTF-8 text files directly in that folder are scrubbed regardless of suffix; screenshot and PDF outputs retain
  their binary bytes. Filled values shorter
  than four characters are not masked, since replacements would mangle unrelated output. Holds live only in the
  engine process: an engine restart ends them even when the tab stays open. Values are never persisted or re-read
  to rebuild holds.

- Detection is heuristic. Sites that build fields from canvas, swap fields between keystrokes or hide
  errors in images resist it; a misjudged outcome is always `unknown` or `failure`, so nothing is saved.
- An offer's frame origin is the frame's own (Chrome's sender information), not the page's.
- Closed shadow roots and `form.submit()` (which fires no event) are invisible to the content script.
- DevTools on an ordinary page reaches the extension's content script in that page (its console's context
  list, its Sources, a logpoint), as it reaches the page itself (its Network panel shows a form's body). Code
  there, or a logpoint while DevTools stays open on that tab, sees what that tab submits, and can propose an offer
  with any password for that frame; the owner sees it in the panel, with its site, username and time, and nothing
  is saved unless the owner saves it. Its Application panel lists the extension's worker and can read its session
  storage (ids, origins, usernames, deadlines; never a password). It cannot run code in the worker, in a page of the
  extension or in another tab.
