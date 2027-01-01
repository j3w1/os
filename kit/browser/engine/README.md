# OM Browser engine

The automation engine of OM Browser (j3w1/os#137). The OM Browser controller starts it as
a child process; it attaches to the owner's persistent Chromium with Playwright over the launcher's
one CDP connection and offers mechanisms: embedded Playwright MCP sessions, raw CDP, extension
development, download tracking, page observation and a verified credential fill. The controller
owns identity, leases, authentication waits and policy; the engine never decides who may do what.

The controller checks original file paths with the shared upload secret exclusions and stages regular-file copies
through the existing upload copy port. Chromium's permanent `file://*` policy has only the exact per-instance
staging-prefix exception, so original paths remain blocked with no engine attached. Relative sibling originals
are not copied; file links outside the staging prefix are blocked, while links inside it can load.
There is no engine file reader or request interception.
Embedded MCP permits file navigation, but the engine centrally confines every caller filename to a new direct
child of that session's private output folder, opened O_EXCL/O_NOFOLLOW mode 0600. Private storage-state exports
are removed at session close and by request-scoped `mcp.clear_exports` when the controller withholds a result
after Stop. Engine creation sweeps stale MCP session output folders, including all other artifacts, before any
session opens; crash leftovers remain private until that next start. UTF-8 text outputs are scrubbed regardless
of filename suffix; screenshot and PDF artifacts keep their binary bytes.
Neither payloads nor file contents enter diagnostics.

The browser, its default context and its pages belong to the owner. The engine never closes or
crashes the browser, never disposes the default context, never redirects downloads, and on
shutdown, on losing the controller and on losing the browser it only disconnects.

## Running

```bash
npm ci --ignore-scripts --omit=dev        # in a folder outside the repository; no browser download
OM_BROWSER_ENGINE_MODULES=/that/folder node engine.js     # or: node engine.js --modules /that/folder
```

The folder may be the `node_modules` folder itself or the folder `npm ci` ran in. Without either,
`./node_modules` is used (development only). Do not install into `kit/`: an ignored file under
`kit/` makes `omctl host update` refuse the checkout.

Exit codes: `0` after `engine.shutdown`, SIGTERM or when stdin closes (all three only disconnect),
`1` internal error, `2` bad usage, `3` the CDP connection was lost (restart the engine).

Versions are pinned exactly in `package-lock.json`: `@playwright/mcp` 0.0.83 and the
`playwright-core` it depends on, 1.64.0-alpha-1790635538000. The engine loads Playwright through
`@playwright/mcp`'s own resolution, so both use one Playwright instance.

## Protocol

Newline-delimited JSON-RPC 2.0 on stdin/stdout; stderr carries diagnostics, never parameters or
secrets. Requests may run concurrently and are answered as they finish. Errors:

| code | meaning | `error.data` |
|---|---|---|
| -32700 / -32600 / -32601 / -32602 / -32603 | parse error / invalid request / unknown method / invalid params / internal | |
| -32000 | the engine is not connected (yet, or any more) | `{state}` |
| -32001 | refused: nothing was done | `{refusal}`, a fixed code |
| -32002 | failed: the call was attempted | `{reason}`, a fixed code (`timeout`, `target_gone`, `cdp_error`, `not_connected`, ...); `cdp.send` also refuses (-32001) `target_gone` and `target_changed` before it sends |

### Methods

| method | params | result |
|---|---|---|
| `engine.init` | `endpoint` (`ws+unix://SOCK:/devtools/browser`), `downloads_dir`, `output_dir`, `cache_dir` (absolute), `allowed_tools[]`; optional `mcp_capabilities[]`, `connect_timeout_ms` | `browser_version`, `protocol_version`, `product`, `revision`, `engine_version`, `playwright_core`, `playwright_mcp`, `preflight {detached_sessions, unresponsive[]}`, `reconciled_downloads` |
| `engine.status` | | `state`, versions, `targets[] {target_id, type, url, title}` (pages), `mcp_sessions[]`, `cdp_sessions_open`, `kept_cdp_targets[]`, `open_dialogs`, `downloads`, `created_contexts[]`, `capture_active[]` |
| `engine.shutdown` | | `{ok:true}`, then the process exits 0 |
| `mcp.open` | `session`; optional `allowed_tools[]` (narrows the init list) | `session`, `output_dir`, `tools_allowed[]` |
| `mcp.message` | `session`, `message` (one MCP JSON-RPC object) | `{response}` (the server's reply, or `null` for a notification) |
| `mcp.close` | `session` | `{closed:true}` |
| `cdp.send` | `target` (`browser` or a target id of any type), `method`, `params`, `timeout_ms`, `keep`, `expect_url` | `{result}` |
| `cdp.detach` | `target` | `{detached}` |
| `ext.load` | `path` (absolute folder with `manifest.json`) | `{id}` |
| `ext.reload` | `id` or `path` | `{id}` |
| `ext.uninstall` | `id` | `{uninstalled:true}` |
| `ext.list` | | `extensions[] {id, name, version, path, enabled}` |
| `ext.trigger_action` | `id`, `tab_target_id` (a tab, or a page: its tab is looked up) | `{triggered:true, tab_target_id}` |
| `ext.sw_logs` | `id`; optional `since` (seq), `limit` | `entries[] {seq, ts, kind, level, text, url, line, column, worker_target_id}`, `next_seq`, `dropped`, `running_workers[]` |
| `downloads.list` | none | `reconciled_downloads` (new partials found, or `null` if the scan failed), plus `downloads[] {guid, url, suggested_filename, state, received_bytes, total_bytes, file_path, source, started_at}`. |
| `page.frames` | `target_id` | `frames[] {frame_id, parent_frame_id, url, security_origin, loader_id, name, host_target_id}` |
| `page.observe` | `target_id` | `{target_id, frame_id, url, origin, loader_id, title}` |
| `page.login_fields` | `target_id` | `{target_id, loader_id, origin}` of the main frame, `fields[] {frame_id, origin, loader_id, host_target_id, backend_node_id, kind, reasons[], attributes, visible, enabled, form_index, max_length, form_method, form_target, remote_address}` (`remote_address`: the address Chromium reported for that frame's document, or `null`), `signals {error_count, captcha, passkey, device_approval, signed_in, ready}`, `frame_signals[] {frame_id, origin, error_count}` |
| `page.fill_secret` | `target_id`, `frame_id`, `backend_node_id`, `expected_origin`, `loader_id`, `value`, optional `transparent_otp` | `{filled:true, origin, frame_id}` |
| `page.submit` | `target_id`, `frame_id`, `backend_node_id`, `expected_origin`, `loader_id`, optional `method` (`auto`, `enter`, `control`) and `transparent_otp` | `{submitted:true, method, note?}` |
| `page.clear_field` | `target_id`, `frame_id`, `backend_node_id`, `expected_origin`, `loader_id`, optional `transparent_otp` | `{cleared:true}` |
| `page.dialogs` | | `dialogs[] {target_id, type, opened_at, message_length?}` |
| `page.handle_dialog` | `target_id`, `accept`; optional `prompt_text` | `{handled:true, type, accepted}` |

Notes:

- **MCP.** One Playwright MCP server per `mcp.open`, created with `createConnection(config, () =>
  defaultContext)`: every session drives the owner's default context over the engine's single
  connection. `tools/list` is filtered to the allowed tools (`*` allows all); `tools/call` of any
  other tool is answered by the engine with error `-32602`, `data.refusal: tool_not_allowed`.
  `browser_run_code_unsafe`, `browser_install` and `browser_close` are never available. Server
  requests and notifications arrive as `event.mcp`; answer a server request with `mcp.message`.
  Capabilities (vision, pdf, devtools, ...) follow from the allowed tools unless
  `mcp_capabilities` is given. MCP writes its files under `output_dir/mcp/<hash of session>`; the
  engine's working folder is `output_dir`, which is MCP's only file root.
- **cdp.send.** Each call attaches its own flat session to the target, sends, and detaches;
  `keep:true` keeps that session for later calls to the same target until `cdp.detach`, the target
  closes or 5 minutes pass unused. `target:"browser"` uses one engine browser session. With `expect_url`
  (the URL the caller checked), a target whose URL is another one right before the send is refused
  (`target_changed`), and nothing is sent.
- **Extensions.** Loads are session-scoped (gone after a browser restart); the engine only reports
  what is loaded. Reloading re-loads the same path (developer mode must be on in the profile).
  Service-worker logs are captured from the worker's first instruction: a dedicated session
  auto-attaches to service workers with `waitForDebuggerOnStart`, enables `Runtime` and `Log`, then
  releases the worker. The ring keeps 1000 entries per extension.
- **Downloads.** Calling `Browser.setDownloadBehavior` on the default browser context (even with
  `behavior:"default"`) permanently replaces `ChromeDownloadManagerDelegate` with
  `DevToolsDownloadManagerDelegate`, which does not override `ChooseSavePath` and silently disables
  "Save page as" (#429). At `engine.init`, the engine therefore creates a temporary disposable
  browser context, sends `Browser.setDownloadBehavior {behavior:"deny", browserContextId,
  eventsEnabled:true}` on its control session (arming `BrowserHandler`'s handler-wide download
  events for the default profile without touching its `DownloadManagerDelegate`), and immediately
  disposes that temporary context; if arming fails, `engine.init` fails loudly at start instead of
  silently losing downloads. Chromium keeps saving default-profile downloads into the profile's
  download folder. For every disposable browser context created through `Target.createBrowserContext`,
  the engine immediately sets `Browser.setDownloadBehavior {behavior:"deny", browserContextId,
  eventsEnabled:true}` on its control session (keeping default-profile download events subscribed
  and attempting to dispose the context if that fails) before returning the context id. Caller
  `cdp.send` calls to `Browser.setDownloadBehavior` and `Page.setDownloadBehavior` are all refused
  (`forbidden_download_behavior`), keeping the default profile's `DownloadManagerDelegate` intact
  while stopping attachment navigations in isolated contexts before they reach GTK's
  download UI (which previously aborted Chromium via glycin's `bwrap --unshare-all` loader because
  `om-browser.service` sets `RestrictSUIDSGID=yes`: systemd 263 answers `openat2(2)` with `ENOSYS`
  under `RestrictSUIDSGID=yes`, which Arch's `bubblewrap` 0.13.1 built with `-D assume_kernel=6.18.0`
  requires; the empty `CapabilityBoundingSet=` made no difference in measurement, #420; Save As /
  Open File dialogs work under `RestrictSUIDSGID=yes` because `om-browser-launch` stages four
  original 16×16 ICNS icons under `.png` names — GTK 3 looks up `.png` names while `gdk-pixbuf2`
  sniffs the ICNS header and decodes in-process via `io-icns.c`).
  At connect, each `*.crdownload` in
  `downloads_dir` is listed as `in_progress_or_interrupted` (`source:"reconciled"`). A listing refreshes
  the scan and reports `ended_unknown` on `ENOENT`. Other stat failures leave the last state intact.
- **Dialogs.** The engine listens for dialogs, so Playwright neither dismisses nor accepts one by
  itself: a JavaScript dialog stays open until a person, an MCP agent (`browser_handle_dialog`) or
  `page.handle_dialog` closes it. While a dialog is open, that page's scripts and most CDP calls to
  it wait. A dialog that is open when the engine starts blocks Playwright's attach until a person
  closes it; `engine.init` reports such pages (`event.connection {state:"blocked"}`) and fails with
  `connect_blocked` after `connect_timeout_ms`. A crashed page (`Inspector.targetCrashed`) is instead
  sent to its current history entry, which loads a tab that session restore left unloaded. If no
  navigation starts, its process was killed: `Page.navigate` opens the address, once per connect.
  `Page.reload` would repeat a form submission.

### page.fill_secret

Checked at the moment of filling, in this order: no trace or recording is running
(`capture_active`); the target exists and is a page (`target_gone`, `not_a_page`); the frame still
exists with the same `loader_id` (`navigated`); its security origin from CDP equals
`expected_origin` exactly, scheme, host and port (`origin_mismatch`); the node resolves in that
frame and is an `input` of type text, email, password, tel or number (`not_an_input`; tel and number for one-time
codes); it is enabled and
writable (`disabled`) and visible (`hidden`); it takes focus (`focus_failed`); then loader and
origin are checked again, the text is inserted with `Input.insertText` (the page sees its usual
input events), and the field's value length is compared (`not_filled`). Anything else is
`-32002 fill_failed` with no detail. `frame_id` and `loader_id` come from `page.frames` or
`page.login_fields`; out-of-process iframes are filled through their own target.

The value is never written to stdout, stderr, events, errors or Playwright traces by the engine.
As defense in depth, while a fill runs and after a successful fill until its tab closes (at most
15 minutes), every byte the engine writes and the text files Playwright MCP writes into the session folder during a call
is scrubbed of the value, and no MCP trace, recording or video may start (`secret_in_page`). Page
reads after that window (an agent snapshot shows input values, password fields included) are the
controller's policy to govern.

### Login fields, code fields and signals

`page.login_fields` classifies the visible and hidden `input`s of every frame (attributes kept:
`type`, `name`, `id`, `autocomplete`, `placeholder`, `aria-label`, `inputmode`, `maxlength`; never a
value) into `username`, `password` and `code`. A field is `code` when its `autocomplete` is
`one-time-code`, when `name`, `id`, `placeholder` or `aria-label` names a one-time code (the words
otp, totp, hotp, 2fa, mfa, code, passcode, pin, verification, one-time..., in any case style) and
not a postal, promo, coupon, invite or similar code, or when it is a short numeric field
(`inputmode=numeric`, `maxlength` 1 to 10) that does not say it is a username or phone; a password
field is never `code` unless its autocomplete says so. `reasons` say why; `max_length` is the
field's `maxlength` (`null` when unset), so split code boxes show as several fields of length 1.

`signals` are computed in the engine's isolated world from the whole frame tree, as booleans and a
count only (no page text leaves it): `error_count` (shown, non-empty alert roles, error classes and
`aria-invalid` inputs, summed over frames; `frame_signals` has each frame's), `captcha` (a shown
CAPTCHA frame or text), `passkey` (passkey, security-key or platform-authenticator text),
`device_approval` ("check your phone", "approve the sign-in", ...), `signed_in` (a shown sign-out
control) and `ready` (the main document finished loading). They are heuristics for the controller
to verify an outcome, never proof of one.

When the main frame has the page's sole visible entry field, with explicit one-time-code autocomplete or
a visible instruction to enter an authenticator or one-time code associated with the field or in its
form or section, `signals.code_only` names that input's backend node. A password input or a form
action to another origin disqualifies the step.
The signal carries no input value or instruction text. `signals.observation_incomplete` means that
the engine could not finish reading the main frame. A complete read can still return zero login fields.
The sole main-frame input may have zero opacity when it has at least a four-by-four-pixel box
inside the viewport and explicitly identifies an OTP. The engine marks it `transparent_otp`
and repeats the full check during a bound code fill or submit.

A bare `aria-live=assertive` announcement is an error only with recognized English or Spanish failure wording:
Google's "Welcome" at the password step is not a rejection. Alert roles, error markers and `aria-invalid` inputs
still count regardless of language; unmarked errors in other languages
may go unrecognized.

### page.submit and page.clear_field

Both resolve the original input on the exact target, frame, `loader_id` and origin, then check
loader and origin again just before they act. Submit also requires a visible, enabled input of a
fillable type, as `page.fill_secret` does.

- `page.submit` sends the form once. `enter` focuses the field and presses Enter with trusted key
  events (the form's implicit submission); `control` activates the first visible, enabled submit
  button of the field's own form (`no_form`, `no_submit_control` otherwise). `auto`, the default,
  presses Enter while the tab is the one shown and uses the form's control while it is in the
  background: Chromium does not deliver CDP key events to a document that loaded in a background
  tab (seen on Chromium 154), so Enter there would be lost. A background tab whose form has no
  submit control is refused `background_tab` and nothing is sent. Once a key or the control was
  sent, a later error still answers `{submitted:true, note}`: the submission may have happened.
- `page.clear_field` empties the field with the input's own value setter and `input`/`change`
  events (an aborted credential flow clears what it filled); `not_cleared` when the page put a
  value back. A clear for the original field cancels a pending fill before insertion or waits up to
  20 minutes for Chromium's reply to an insertion already sent, then rechecks the binding. It can
  empty the original field if the page hid or disabled it after receiving the value. A new fill for
  the same field is refused while the previous fill or cleanup is pending.

### Events (notifications)

| method | params |
|---|---|
| `event.connection` | `{state:"connected", browser_version}`, `{state:"blocked", reason, targets[]}`, `{state:"disconnected", reason}` |
| `event.target` | `{change:"created"\|"changed"\|"destroyed", target_id, type, url, title, opener_id}` (page, tab, worker types) |
| `event.navigation` | `{target_id, frame_id, url, loader_id}` for main-frame navigations |
| `event.download` | a `downloads.list` entry, on start, on state changes and at most once a second while running |
| `event.dialog` | `{target_id, type, state:"opened"\|"closed", opened_at, message_length}`; `message_length` only for prompts, never the text |
| `event.mcp` | `{session, message}`: a request or notification from that session's MCP server |

## Hard refusals

`cdp.send` refuses, without sending the refused command: `Browser.close`, `Browser.crash`,
`Browser.crashGpuProcess` (`forbidden_method`); `Browser.setDownloadBehavior` and
`Page.setDownloadBehavior` (`forbidden_download_behavior`, including `behavior:"default"`, which
would replace the default profile's `DownloadManagerDelegate` and break "Save page as");
`Target.createTarget` targeting any non-default `browserContextId` whose download denial has not
been confirmed by the engine (`forbidden_download_behavior`);
`Target.disposeBrowserContext` of the default context or without a context id
(`forbidden_default_context`); and the session plumbing the engine keeps for itself,
`Target.attachToTarget`, `attachToBrowserTarget`, `detachFromTarget`, `setAutoAttach`,
`autoAttachRelated`, `sendMessageToTarget`, `exposeDevToolsProtocol`
(`session_management_reserved`; use the `target` parameter instead).

## The shared pipe

Chromium sees the launcher's pipe as one connection for its whole life, so it never cleans up after
a client. Before attaching, the engine therefore resets what an earlier client may have left on the
pipe: the root auto-attach (which otherwise hides every existing page from the next client), stale
sessions and target discovery. On shutdown it detaches every session it
and Playwright opened (which also clears the control session's download events) and turns their
auto-attach off before disconnecting. Sessions are detached
with a browser-side `Target.detachFromTarget`, which answers even while a dialog blocks the page.

A killed engine cannot clean up. Until the next engine starts, its sessions stay attached, and a
service worker that starts meanwhile waits before its first instruction (new tabs still load).
The launcher should therefore reset the pipe when its client disconnects, as
`test/live/launcher.js --reset-on-disconnect` does.

## Tests

```bash
OM_BROWSER_ENGINE_MODULES=/that/folder node --test kit/browser/engine/test                  # mocked
OM_LIVE_TESTS=1 OM_BROWSER_ENGINE_MODULES=/that/folder node --test kit/browser/engine/test  # + live
```

The mocked tests run the engine against a fake browser behind a fake pipe launcher (a WebSocket on
a Unix socket with one shared root state). The live tests start Xvfb on a free display (never the
sandbox's `:99`), `test/live/launcher.js` with `/usr/lib/chromium/chromium --remote-debugging-pipe`
and a scratch profile, and a localhost fixture site, and stop all of them afterwards.
`OM_LIVE_REPORT=FILE` writes the live observations as JSON; `OM_LIVE_KEEP=1` keeps the scratch
folder. A passing mocked suite says nothing about a live browser.
