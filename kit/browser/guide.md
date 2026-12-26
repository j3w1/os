# OM Browser guide

OM Browser is the owner's own Chromium (profile `j3w1`), signed in to the owner's accounts and shared
with the owner, who can watch and take over in a private viewer, and with other agents. You drive it only
through the `ce-browser` MCP tools. The controller decides what runs from who you are (your process's
account and cgroup), never from what you say.

## Etiquette

- The owner's tabs are not yours. Open your own tab first: `browser_tabs {"action": "new"}`; input
  tools refuse with `own_tab_first` until you have. Use `browser_tabs {"action": "select", "index": N}`
  only for a tab the owner pointed you at.
- Before you report done, close every tab you opened: a tab left open keeps its memory, and a full browser locks
  every agent out. Leave one open only when the task hands it to j3w1 or its sign-in still waits, or while j3w1
  controls the browser; name it in your report. Close only tabs you opened. Never sign out, change settings or clear site data unless asked.
- Chromium shows “You are using an unsupported command-line flag…” at each OM Browser start because `--disable-blink-features=AutomationControlled` is deliberate for Google sign-in. j3w1 dismisses the warning. Agents must leave the flag and its warning in place.
- Hold control briefly. Input takes the lease automatically when it is free; for a sequence, take it
  with `browser_lease {"action": "acquire", "purpose": "..."}` and release it when done. It expires
  after 60 s without input (or `ttl_s`, at most 300).
- Signed-in sites act as the owner. Do only what your task asks; ask before purchases, posts, messages,
  deletions or anything else that speaks for the owner.

## The snapshot/ref workflow

1. `browser_snapshot` shows the page as an accessibility tree with refs (`[ref=e12]`).
2. Act on a ref: `browser_click {"target": "e12"}` (Playwright MCP 0.0.83 calls it `target`, not
   `ref`), `browser_type {"target": "e7", "text": "..."}`, `browser_select_option`, `browser_hover`.
3. Look again after anything changes the page; refs from an old snapshot may point elsewhere.

`browser_navigate` drives your current tab. Snapshots and screenshots show what the page shows,
**input values included**: a password field on screen is in your snapshot. Do not copy such values
into argv, logs, evidence or repositories. Coordinates (`browser_mouse_click_xy`) come from a `browser_take_screenshot` of the same tab.

## Control, takeover and stale views

Every change of control advances the **control epoch**: the owner's takeover, resume or stop, a lease
expiring, a controller restart, a browser or engine reconnect. Then:

- input that was waiting in the queue is dropped, never sent (`dropped`);
- after a takeover, resume or other epoch change, look again before keys, typing, back, forward, reload,
  `browser_evaluate` or desktop key/type/focus, not only before refs and coordinates. While a dialog is open,
  every tool but `browser_handle_dialog` fails and shows the dialog; that is enough to answer it;
- refs and coordinates you saw before are stale: input that uses them is refused with `stale_view`
  until you take a new `browser_snapshot` (page) or a `browser_desktop` screenshot (desktop). Raw CDP that acts
  on the page as it is now (`Input.*`, `DOM.*`, `Runtime.evaluate`, `Runtime.callFunctionOn` and the like),
  `browser_file_upload` and `browser_tabs` close or select by `index` need that new look too; `target_changed`
  means the tab moved after OS's check: look again and retry;
- `owner_control`: the owner took over; pure page/desktop reads remain available, including reads spanning
  takeover, while input is refused. `stopped`: the owner stopped agents; reads are refused too, and an earlier
  read spanning Stop withholds its page even after Resume. Running input ends (`unknown`). For input, wait with `browser_wait {"events": ["control"]}` and do not retry in a loop;
- `lease_held`: another agent holds the browser (the refusal says who, since when). Wait for a lease
  event, or work on something else.

A result marked `unknown` (the engine restarted, or a call timed out) may or may not have happened:
observe the page before you repeat anything, especially a submit or a payment. Releasing the lease, or
the owner taking over, never undoes what was already sent.

`browser_status` shows the epoch, the lease holder, your view (`fresh`, `stale`, `none`), the engine,
dialogs that block the engine and anything waiting. `desktop.reachable: false` means desktop tools cannot reach
the display (`unreachable_reason` says why): tell the owner or your lead, who runs `sudo omctl host browser
restart --controller apply`; page tools keep working. A failed clipboard clearing (`desktop.clipboard_clear`)
never holds your input.

## Asking for the browser and waiting your turn

Pass a short purpose: `browser_request_control {"purpose": "open the order list for issue 10"}`.
It returns at once. When the owner holds control or has stopped agents, it asks the owner with Let it,
Not now and In 1 minute. Requests coalesce per connection; repeating one updates its purpose and keeps
its id. Wait with `browser_wait {"events": ["control"]}`. A request never takes control or clears Hold
or Stop. Not now suppresses further prompts from your connection until agents resume; respect that answer.
With no visible viewer, OM Browser sends at most one Telegram card for the request.

Between agents, the request or an input refused with `lease_held` or another agent's `credential_flow`
joins a first-come waiting list. The refusal names the holder, purpose, since and your place.
Use `browser_wait {"events": ["lease"]}` for a `granted` event, then look again before acting: a grant
resets your page and desktop views. Pass the last event number as `since` when continuing a wait.
An unused grant lasts 30 seconds before it passes to the next waiter. Waiting entries expire 120 seconds
after their last call; waiting calls refresh them. Takeover, Resume, Stop and controller restart clear the list.

Release with `browser_lease {"action": "release"}` when done. With someone waiting, a continuous turn
lasts at most 3 minutes, then passes after the current input finishes. Renewing does not restart that clock.
A credential flow or an attributed download finishes first; an upload is part of its input call. An attributed
download that reports no progress for 30 seconds, and every attribution at Take over, Resume, Stop or an engine
restart, stops protecting the turn.
The holder's next tool result carries one notice per new waiter, so it can release early.
Downloads have no engine session identity: conservatively, a download first seen in agent mode belongs
to the lease holder then (or to “an agent” if the lease is free). Downloads begun under owner control
do not count as agent activity. This attribution protects transfers without claiming exact provenance.

Readable names come from the bridge's Orca identity hints, formatted once by OM Browser and capped
at 120 characters. They are display labels, never authority: owner answers bind to a request id and its
controller connection. `browser_lease`'s `purpose`, `browser_login`'s `task_label` and a control request
update the purpose used by subsequent automatic leases. Keep it specific and free of private data.

## Dialogs

A JavaScript dialog (alert, confirm, prompt, beforeunload) stays open until someone handles it: use
`browser_handle_dialog` for your own tab. A dialog that was open when the engine started blocks it
(`engine: blocked` in status): only a person can close that one, in the viewer.

## Extensions under development

`browser_extension {"action": "load", "path": "/home/j3w1/worktrees/<project>/<task>/<extension>"}` loads
an unpacked extension (folders under `~/dev` or `~/worktrees`, with `manifest.json`). OS loads it again
after every browser restart; `uninstall` stops that. Then `reload` (by id) after edits, `logs` for the
service worker's console and errors from its first instruction, `trigger_action` or `open_popup` (with a
`tab_target_id`), `open_options`. Raw `Extensions.*` CDP is refused: use this tool. `extension_reserved`,
`extension_not_yours`, `not_dev_loaded` and `extension_replaced` mean: use a manifest key of your own, or none; an
extension belongs to the principal that loaded it, so another agent's extension, and one no agent loaded, are
`extension_not_yours` too. Extension input follows owner-control and Stop gates; your own extension logs may
be read during owner control. Stop blocks those reads too.
The browser runs a checked copy of your folder (the answer lists what was `left_out`: links, special files, keys,
credentials, environment files), so `reload` with this tool after every edit. `extension_file_access` means the
manifest could reach local files: use `*://*/*` instead of `<all_urls>` or a `file:` pattern, and no `downloads`
or `debugger` permission.

## Downloads and uploads

Downloads land in `~/Downloads/ce-browser`. `browser_downloads list`, `wait` (by `guid`, at most 120 s)
and `verify` (size and sha256 of a finished file there).
With `include_attribution` set to `true`, list and wait include the `frame_id` observed at download
start, or `null` if it is unknown. The page target is unverified and `target_id` is `null`.

Uploads: when a file chooser is open, `browser_file_upload {"paths": [...]}` with absolute paths. You may
upload from the browser's downloads (`~/Downloads/ce-browser`), `~/dev`, `~/worktrees`, `~/evidence`, `~/archive` and
`~/.cache/ce-dev/tasks` (OM Hermes: `~/Downloads/ce-browser` only); never keys, credentials or
`.env` files. The browser gets a checked copy (in `~/Downloads/ce-browser/.ce-uploads`), kept until your
session ends.

## The desktop

`browser_desktop` reaches the browser's private display: `screenshot`, `windows`, `focus`, `key`
(`ctrl+l`, `Return`), `type` (non-secret text only: the owner's viewer shows it), `click`, `move` and
`scroll` at desktop coordinates from a desktop screenshot, `clipboard_get` and `clipboard_set` (the
owner's viewer may share this clipboard with the owner's device: reading it needs control). Use it for
browser UI, native dialogs and extension popups the page tools cannot reach.

## Phones and Android apps

Use OS Phone through `browser_phone` for the dev phone and phone. Agent and coding worker
shells refuse bare host `adb` commands. OS Phone keeps the two debugging identities separate.

Use `browser_phone` with `connect {package: "com.example.metaapp"}` to open an app by its exact Android package.
`status {package: "com.example.metaapp"}` reads the saved route without connecting. The defaults are:

| Android package | Phone route |
| --- | --- |
| `com.example.metaapp` (Example app) | dev phone via ADB |
| `com.whatsapp` (WhatsApp) | phone via ADB over Tailscale |
| Other Android packages | phone via VNC |

The owner's Phone view accepts the same package under **Select app**. **App route** shows and saves the selected
package's route for both surfaces. On an ADB route, **Open app** launches the package after you take control.
The saved route survives a controller restart. The phone picker
still opens a phone directly. An explicit `phone` or `route` on the tool call takes precedence for that call.
A routed connection uses the selected transport. On ADB it opens the named app. On VNC, take a screenshot and
open the app through the phone screen. Use the returned `phone` and `route` for subsequent calls, and take a
fresh screenshot after connecting or changing routes.

The dev phone starts on demand and stops after 30 minutes without an ADB client. Use `list` or
`status` to check it and `connect {phone: "dev phone"}` to take the phone lease. The browser keeps
its own lease. j3w1's Take control or Stop ends the admitted phone operation.
If `connect` reports `starting`, use `status` to check when the dev phone is ready, then connect again.

For direct dev phone calls, include `phone: "dev phone"`. Use the latest `screenshot` before a `tap`, `swipe`,
`type` or `key`. Read Android UI text with `ui_text`. Run Android commands with `shell {argv}`.
Use `install {path}` with an APK from the browser's allowed files. Use `launch {package}` or
`uninstall {package}` with the Android package name.

The URL `/phone/device` selects the phone with ID `phone`. For this device, `connect {phone: "phone"}` tries Wi-Fi ADB first, then VNC. Choose `route: "adb"`
or `route: "vnc"` to use a specific route. On ADB, start with
`ui_text {phone: "phone", format: "compact"}`. It lists visible labels, descriptions, and
control states in Android's order, with bounds `[left, top, right, bottom]`. When `truncated` is
true, the result omits some controls or shortens labels. The transfer is capped after Android
writes its temporary dump. ADB pictures, compact text and **Open app** use the phone's one
internal display that Android reports as fully on. Compact text also requires Android to
identify the active window on that display. The Phone view shows why a picture request
was refused. If Android or the controller reports a conflict, it retries once after
15 seconds. Use **Try again** when the view pauses.

Read again after navigation, reconnect or a display change. Use compact text to decide when an image is needed.
Take a fresh `screenshot` before sending phone input, and use that picture's coordinates for taps and swipes.
After folding or unfolding, take a new picture before tapping, swiping, or rotating.
Omitting `format` on ADB returns raw XML for reading.

The phone’s ADB connection tries port 5555, then any recent protected port hint j3w1 gave up front (by using the literal Telegram command `fold ready <port>`
or by replying with the port on the phone start card), then the last wireless debugging port saved
privately by OS, then any supplied `debugging_port`. On a successful alternate connection, OS saves
the port, re-arms 5555 and verifies a fresh connection. If a stale or wrong port hint fails to connect, OS
clears it and fails closed into the normal port card. The port stays protected input: never put it in argv,
logs or evidence. When OS says a pairing code from j3w1 is needed, tell the Director.

For first pairing or a missing connection port, use `setup_adb {phone: "phone"}`. Before sending any port,
pairing or start card to j3w1, OS checks that phone answers over Tailscale; if it does not, OS reports
`"The phone's Tailscale does not answer"` and sends no card. Only one phone setup request for j3w1 can be open at a
time; a second caller receives `setup_in_progress` instead of sending another card. When the phone is already
paired and has a fresh up-front port hint, `setup_adb` tries that port first without asking and falls back to
the normal card if it fails (unless the phone rejected the stored key). Otherwise, for a connection port OS
sends a loud heads-up followed by a new
protected Telegram card with a 5-minute answer window and a China-time deadline (`Expires HH:MM.`). For first
pairing, its protected Telegram card asks j3w1 to reply with the port and code from the pairing dialog. Include
the connection port from the main Wireless debugging screen if you have it. OS checks for a single open port
if it is omitted. If it cannot connect that way, one follow-up asks for the connection port with the same loud
heads-up and 5-minute window. Connect again on port 5555 and read the screen before input. Use the Started wake
card to bring an already configured route online. If the phone rejects the stored dev key, OS clears its stale
pairing state and reports `authentication_failed` ("pair again") so the next `setup_adb {phone: "phone"}` reuses
the pairing route instead of asking for a port; you can also force re-pairing with
`setup_adb {phone: "phone", re_pair: true}`.

Use any phone app or setting j3w1 asks you to use. Never use the phone as a detour when a job's standard way needs j3w1's permission (docs/agents/ROLES.md#ask). Ask j3w1 to complete a lock-screen PIN, a
fingerprint or face check, a protected screen that appears black, or a Google or bank code.
Use an owner card for that step on the phone, or the protected code prompt when one is available.

If a phone probe times out while `tailscale ping` reaches it, first check Tailscale's
**App split tunneling** on the phone. For daily use in **Included apps** mode, select **Shell**
(`com.android.shell`) for ADB and **droidVNC-NG** (`net.christianbeier.droidvnc_ng`) for the VNC
fallback. Check the setting with an ADB connect and screenshot after switching modes.

During pairing, Android's pairing listener runs as **Android System** (`android`, UID 1000).
Include it temporarily if the picker offers it. If it is missing or the pairing port times out,
use **Excluded apps (0)** with **Shell** unchecked. That setting worked for phone pairing.

The Stop button closes the phone connection. Android keeps its debugging listener until you turn off
debugging or restart the phone.

On dev, place this `phones` entry in the root-owned `/etc/ce-dev/browser.json` during install.

```json
{"phones":[{"id":"phone","address":"198.51.100.52","port":5900,"password_id":"00000000-0000-4000-8000-000000000001"}]}
```

The VNC password comes from `password-manager` in partition `prod`. Use the account with that
UUID and origin `https://198.51.100.52:5900`. Its label is `droidvnc phone`.

## Raw CDP

`browser_cdp {"target": "<target id>|browser", "method": "Domain.method", "params": {...}}` needs
control, except explicit cookie reads (`Network.getAllCookies`, `Network.getCookies`, `Storage.getCookies`)
and `DOMStorage.getDOMStorageItems`, which need no lease and may run under owner control. Stop still blocks them.
Closing or crashing the browser, redirecting downloads, session plumbing, cookie import/clear, extension loading,
handing files to a page, protected `file:` targets and certificate-error overrides
(`Security.setIgnoreCertificateErrors`, `setOverrideCertificateErrors`, `handleCertificateError`) are refused. Protected file targets and the OS
Password Manager's pages are refused in every argument (`file_url`, `extension_reserved`); so is a `javascript:` URL
as a `url` (`javascript_url`), which would run in the page the tab shows; typed text may hold one. Raw CDP takes
no execution-context ids; use `browser_evaluate`. The browser's own pages and tools (`chrome:`, `devtools:` and
the rest) and the pages of extensions you did not load are refused everywhere (`privileged_page`); while one is
open in a tab you may only switch, close or navigate tabs (`privileged_page_open`). Network lists and request details, including bodies, headers and URLs, remain available.
The engine silently masks filled values in the text it writes.

## Cookies, storage and file pages

Read cookies with `browser_cookie_list/get`, local storage with `browser_localstorage_list/get`, and session
storage with `browser_sessionstorage_list/get`. `browser_storage_state` exports cookies and local storage into
the private engine session output folder: omit `filename` or supply a new JSON basename. Existing files, links,
and paths outside that folder are refused. Export files are mode 0600 and removed at session close; Stop removes
only the withheld request's export.
A hard crash can retain exports until engine creation sweeps stale MCP session output folders (all artifacts),
before any session opens. Keep values out of argv, logs, evidence and repositories; the requested MCP results or private export may contain values. Filled-password masking stays.
Cookie/storage set/delete/clear/import tools remain excluded.

`browser_navigate` and `browser_tabs new` may open regular `file:` pages, subject to the input lease. OM Browser
normalizes paths and resolves symlinks, then applies the upload policy's key/.env/secret-folder exclusions plus
OS state, browser profile/runtime, Infisical and existing staging exclusions. It opens a checked copy in
the connection's staging tree; Chromium permanently blocks original file URLs, including during an engine
disconnect. Each connection has an unguessable `session-` staging directory; its parent cannot be listed.
Relative sibling originals are not copied. File links outside the staging prefix are blocked; links within it
can load. Open additional original files explicitly through these tools. Session close removes the copies;
refused preparation removes that call's copies. Staging is capped at 512 MiB and 256 files per session.
Missing files, directories and special files are refused; the existing upload byte limit applies. No live file content
is read for source-only verification. While j3w1 controls the browser you may read, but never navigate, click,
type, evaluate code, select/close tabs or start a login. After Resume, look again before input.

## Logins, 2FA and masking

Never type a password into a page, never put one in a prompt, a message or a file, and never ask the owner
for a password or a code in chat. For a Default password proposal, report only the account (site and
username), proposal ID and confirmation channel, and keep both passwords out of agent chat.
To log in, ask OS:

```text
browser_login {"tab": "<target id>", "task_label": "check the CI dashboard", "wait_s": 45}
browser_login {"account": "<id or /category/service/account/>", "entry": "<entry id>", "tab": "<target id>",
               "task_label": "check the CI dashboard"}
```

- **Logins are automatic.** OS fills the account's Default password without asking anyone, for every agent:
  Hermes, Orca agents and coding workers alike. Never ask the owner whether to use a saved password, and do not
  wait for an approval: there is none.
- `tab` is your tab's target id (`browser_status` lists `tabs`). `task_label` says in a few words what the login is
  for: OS records it, and the owner reads it on Telegram if a code or a human step is needed.
- `account` is a saved Password Manager account (`omctl secrets tree password-manager` shows ids and paths,
  never values). Leave it out and OS uses the one account, in either partition, whose origins include the origin
  of the tab's main frame (where every login starts). Several such accounts: refused `ambiguous_account`, with
  `candidates` (`id`, `label`, `username`, `path`); pick the one your task means and call again with its `id`, or ask
  the owner which one if the task does not say. No matching account returns `no_account` except on a
  verified code-only page. A path that names an account in both partitions is `ambiguous_path`. Use the id.
- `entry` names a history entry (`e` and 16 hex digits) instead of the Default, when the owner or your task names
  one. The result's `entry` (`{"id", "default"}`) says which password was filled and whether it is the Default. A
  login with another entry never changes the Default; if the owner wants it to become the Default, propose the
  change (the owner confirms it).
- Start on the account's own login page. OS reads the tab's real origin from the browser and fills
  only an account that lists it (or, after the site's own redirect, its identity provider's), then
  submits once and reports what the page shows. It never retries a login and never guesses a code.
  Sign-up and change-password forms are never filled.
- **Stop and tell me.** When a login fails, report which entry failed (the result's `entry`) and stop. Do not try
  another entry, and do not try the same one again: tell the owner and wait for them to name the entry to try next.
  OS itself never tries another entry and changes nothing in the Password Manager.
- A one-time code is asked on Telegram (the owner replies with it) unless the account enrolled automatic
  TOTP. Use only OS's protected Telegram code prompt, never an ordinary card or chat message.
  After a provider sign-in, call `browser_login` on the open code-only page with its `tab` and `task_label`.
  OS needs one unambiguous main-frame code field and can ask for it even without a saved account.
  A code dialog over a page with other fields needs the saved account, but no saved password: call it there too,
  and never stop at a code page without the call.
  The protected prompt shows the exact origin, and only a direct reply can fill that step.
  An open code-only prompt holds the credential flow and blocks other agents' input. The wait
  ends when OS uses the code, the owner cancels, or the prompt expires after five minutes.
  Never ask j3w1 to open the viewer or take over OM Browser for a sign-in step. If the Telegram code
  prompt is unavailable, stop and report to your lead. Follow sign-in prompts P1-P6 in
  docs/run/ADMIN.md#ask-the-owner-from-an-orca-agent: scope first, Ready before triggering, then the exact
  page number, prompt, named device and expiry on the device-approval card. Its choices are Approved /
  No prompt arrived / Number differs / Another way. A new challenge replaces the card once; another
  change stops. Read failure alternatives from the page; retry once only.
- The call waits at most `wait_s` (55 s). A login still running answers its `state` and `login_id`:
  wait with `browser_login {"login_id": "...", "wait_s": 45}` or `browser_wait {"events": ["login"]}`
  (`auth` events show the owner's waits). One login per tab and per session at a time.

**The owner's network (LAN).** OS fills plain `http://` only on a private host: an address in `10.0.0.0/8`,
`172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `fd00::/8` or `fe80::/10`, or a `.local`, `.lan` or `.home.arpa`
name, and only when the address Chromium actually reached for that frame's page is private. Public sites are
https only; the tailnet's `100.64.0.0/10` counts as public. A page whose address Chromium did not report is
`address_unknown` (load the login page again with `browser_navigate`, then call again); a public address is
`address_public`, also for a LAN name that resolved to one. Both come before anything is filled. The dev partition's
`http://localhost` and `http://127.0.0.1` forms work as before. Limits: plain http sends the password unencrypted
across the LAN, and LAN reach depends on dev's own network.

**Certificate warnings (self-signed LAN devices).** Nobody clicks through a certificate warning in OM Browser: the
policy forbids it, and while any tab shows one OS refuses you the tools that act on a page (clicks, typing, keys,
mouse, drag, `browser_evaluate`, form fills), desktop input and **every `browser_cdp` call on every target**, whatever
its method (`certificate_interstitial`). Raw CDP waits until no warning or policy/recovery hold remains; use the
engine tools to look, leave or close the tab, or accept the intended private host below. Never type `thisisunsafe`
or look for another way through.
- A hold can outlive the warning. Check `browser_status.certificates`: `fence_ready`, `fence_error`,
  `unresolved_open`, `recovering`, `recovery_state`, `scan_exhausted` and `hold_remaining_s` explain it. A successful
  close retires its single-use permit and keeps the ordinary policy reload allowance. An unknown or interrupted
  close/reset requires successful broker reconciliation; elapsed time, an old CLOSED file or a later scan alone
  cannot release it, and `unresolved_open_remaining_s` is null. A new engine connection or a subsequent intended
  certificate flow can retry reconciliation. If it stays unresolved, tell the owner its status instead of repeating
  input attempts. An exhausted scan needs a new engine connection; unsafe/unknown policy still needs a safe closed
  file. The measured 20-second reload margin is an allowance, not Chromium acknowledgement.
- A warning on a **public** host: stop and tell the owner; a public site needs a valid certificate. Nothing accepts
  it (`public_host`).
- A warning on a **private** host (the LAN rules above) the owner wants you to use: `browser_cert_accept {"tab":
  "...", "task_label": "..."}` on your tab. It accepts exactly the certificate the warning shows, for the Password
  Manager account whose origins hold that host (name it with `account` when several do; `no_account` means add the
  account with an origin on that host first, `omctl secrets account add ...`), and opens the page. It answers the
  host, the certificate's SHA-256, the account and whether the page now shows. OS opens that host's pages by itself
  from then on, while the exception exists.
- Acceptance or automatic reapplication can refuse `address_public` (DNS includes a public address, even alongside
  private ones) or `address_unknown` (OS could not resolve it). Nothing proceeds. Tell the owner and check the device
  address and DNS before retrying. A document loaded with a certificate error also closes if Chromium reports a
  public or unknown connected address, even when that host/leaf was accepted.
- A changed certificate shows the warning again: accept it again only when the owner confirms the device changed it.
  `certificate_changed` also means the warning's document or execution context changed during the check: nothing
  proceeded. Look again; never retry Proceed or use raw CDP to get around the refusal.
- If OS closes a tab whose page loaded with a certificate error it does not accept (revoked, public, unknown), your
  next call says `certificate_guard`: tell the owner, retry nothing.
- A login on a page opened through an exception follows the LAN rule: a private address Chromium reported, else
  `address_unknown` or `address_public`. Each credential also needs a fresh acceptance for **its document's leaf**,
  including TOTP and the owner's panel; the background guard does not authorize a fill.
- `certificate_pending`: nothing was filled; wait for the document's leaf lookup, look again, then retry the login.
- `certificate_unaccepted`: nothing more was filled; the document's leaf is missing, its check failed, or its
  acceptance is gone. Stop and tell the owner. Accept an intended private-host warning only with
  `browser_cert_accept`; never bypass the refusal.
- `certificate_unknown`: OS did not verify this private HTTPS document, often because it loaded before the engine
  attached. Load the login page again with `browser_navigate`, then call `browser_login` again. Reconnect rescans
  existing documents, but an unverifiable private document stays ineligible until reload. Public HTTPS is unchanged.
  Limits: an exception trusts whichever device presents that certificate on that host, on every port.

| Outcome | What it means, and what you do |
|---|---|
| `success` | The page left the login and shows no login field (or a sign-out control). Go on. |
| `signed_in`, `no_login_form` | Nothing was filled: already signed in, or this is not a login page. |
| `failure` | The site showed an error or the login form again. Stop and tell the owner which `entry` failed; try no other entry until the owner names one. |
| `challenge`, `human_required` | The site needs a code OS could not get, or a human sign-in step. Report the page and any unavailable Telegram step to the lead. |
| `declined`, `expired` | The owner cancelled the code or the human step, or did not answer. Do not ask again for the same task. |
| `invalidated`, `cancelled` | The tab navigated or closed, or the owner took over or stopped agents. |
| `unavailable` | The vault or Telegram could not be reached; nothing was filled. |
| `refused` | OS would not. The `signal` says why: `ambiguous_account`, `no_account`, `ambiguous_username` (two or more fields could each be the login username: nothing was filled; report to the lead), `ambiguous_dialog` (a dialog has a password field and there is another login box beside it: OS never chooses, nothing was filled; close the dialog if it is open and not needed and call again, else report to the lead; after a submit the outcome is `unknown`), `ambiguous_path`, `unknown_account`, `unknown_entry`, `address_unknown`, `address_public`, a wrong origin, the identity provider's page (open the account's own login page; OS follows the redirect), a background tab whose form has no submit button (bring it to the front with `browser_tabs select` and call again), a form that sends its fields in the address, or that names no method and has no submit handler of the page's (`get_form`; OS also ends a login `get_form` when it had to stop such a submission, and empties what it filled), a form whose response opens in a named window or frame (`form_target`). |
| `unknown` | The page did not show what happened, or after the submit it shows an error or another site. Look at it (`browser_snapshot`) before anything else; never repeat the login blindly. |

While a credential flow runs, other input waits (`credential_flow`). After the flow ends, a password in a page
adds no refusal: page reads, tab list and close, network request details, raw CDP and extension tools stay available.
Viewer Fill, an owner-typed password and a save offer add no refusal either. Manual Resume and automatic presence
releases leave page fields as entered; Resume still waits for the viewer's fill to finish, empties the display
clipboard and advances the control epoch.

For values of four characters or more that OM Browser filled itself (including viewer Fill and TOTP), the engine
silently replaces raw, JSON-escaped, URL-encoded and form-encoded occurrences with `[REDACTED]` in the text it writes:
snapshots, evaluate, console, network output, page-reading CDP and text files directly in the engine session output folder. This lasts while the tab is open,
including after submit and navigation, and through a short grace after it closes. A tab it opened shares the hold.
Owner-typed values are not masked. Masking never refuses a tool; see the limits below.

**Takeover etiquette.** When the owner takes over,
stop: your pending code wait is cancelled, a human step stays for the owner. Do not send input
or start another login while the owner holds control; wait with `browser_wait {"events": ["control"]}`,
take a new snapshot after the resume, and check `browser_status` (or the login's outcome) before you start
again.

Ordinary owner control also resumes automatically when the viewer is absent or idle, through the same safe
Resume: normally 3 seconds after screen focus leaves (including sidebar, toolbar, Passwords/Files or tab/app
blur), 10 seconds after disconnect, or 300 seconds idle. The visible viewer announces Releasing in N s. An actual
typed/filled password, owner credential fill in progress, Look/Fill work in the viewer's Fill a login panel, or an
unknown observation keeps a bounded 120-second absence grace from absence start. Navigation alone does not.
Longer side-panel work such as the clipboard box needs Hold control. The phone keyboard field and bar count as
screen input. Returning focus only watches and refreshes current status; a deliberate
screen click/tap/key or Take control takes over. `browser_status.control.presence` distinguishes owner presence, deliberate Hold, Stop and agents, and
reports the pending handoff and last reason (closed, hidden, blurred, idle or button). Hold and Stop do not
auto-release. Control events announce transitions, not countdown ticks. Status and events disclose no viewer
counts or watching activity while agents hold control. Wait for the control event, take a new snapshot, and
continue the task normally when agents resume.
If the owner keeps taking over, pause your browser work and tell them what you were doing; do not repeatedly
fight for control, start new logins or try another tool to bypass it.

## Limits

- One browser, one profile, one input at a time; reading never waits.
- Existing masking covers engine text only. Screenshots, PDFs, desktop window titles and the clipboard are not
  masked. All caller filenames must be new direct children of the private engine session output folder; paths
  outside it, subdirectories, existing files and symlinks are refused before any tool runs.
  UTF-8 text files directly in that folder are scrubbed regardless of their suffix; screenshot and PDF outputs
  retain their binary bytes. Filled values shorter than four characters are not masked: replacing them would mangle unrelated output. Masking holds live only
  in the engine process; an engine restart ends them even if the tab remains open. Values are never persisted or
  re-read to rebuild a hold.
- Not offered: `browser_run_code_unsafe`, `browser_install`, `browser_close`; window resizing and media
  emulation (they outlive your session on a shared tab); request mocking and offline mode (they apply to
  the owner's whole browser); cookie/storage mutation and storage-state import; tracing,
  recording and video.
- The controller coordinates cooperating clients. It is not a sandbox against code that runs as the
  owner: such code can read the profile on disk.
