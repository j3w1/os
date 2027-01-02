# OM Hermes

OM Hermes is one persistent assistant on this server: the upstream
[NousResearch Hermes Agent](https://github.com/NousResearch/hermes-agent), pinned at release
`v1.0.6` (Hermes Agent v1.0.6), with pinned CPython 3.14.8. It runs as its own `om-hermes` account beside Orca. You reach
it through Telegram or an owner-opened SSH chat. This page owns service installation,
settings, transport, updates and preservation. The [role and decision contract](ROLES.md)
owns the OM Hermes workflow; [ADMIN.md](../run/ADMIN.md) owns OS operation safety and caller APIs.

## Set it up

Foundation ([REBUILD.md](../build/REBUILD.md)) creates the account and units and builds the pinned Hermes in
a sandbox; nothing starts. Each step below is yours, and nothing is scripted with your credentials.

1. **Start it once**, so the settings file exists: `sudo omctl host hermes start apply`. If the
   state repository already holds a preservation, set `state_repo` now (step 7) and bring it back with
   [`recover`](#on-a-rebuilt-machine-recover).
2. **Settings.** Edit `/etc/om/hermes.json` with `sudo vim` (no secrets go in it), then
   apply it with `sudo omctl host hermes restart apply`:

   | Key | Meaning |
   |---|---|
   | `telegram_user_id` | Your numeric Telegram user ID, the only account Hermes answers (step 5) |
   | `telegram_enabled` | `true` once the bot token is stored (step 5) |
   | `model_id`, `effort` | OM Hermes defaults are `gpt-6.2-sol` and `low`. Missing or blank settings take the defaults. OS preserves nonblank values, including earlier first-start settings, and verifies them in the effective managed configuration. |
   | `task_network` | Compatibility setting for the installed confined task runner, `{"project": true}` for network |
   | `age_recipient` | The public half of your recovery identity (step 6) |
   | `lfs_cap_bytes` | The most LFS storage preservation may use (step 7) |
   | `busy_messages`, `memory_notifications`, `scheduling`, `loop_*`, `goal_max_turns`, `mcp_servers`, … | Your preferences, with defaults ([Controls](#controls)); request changes through [OS operations](../run/ADMIN.md#this-machine-d) |

3. **Codex sign-in**, a device code in your terminal, stored in the Hermes account and never copied
   from yours: `omctl host hermes chat -- auth add openai-codex`. Pick the model with
   `omctl host hermes chat -- model`; `omctl host hermes status` shows which one is in use.
   Hermes has no backup model: when Codex quota runs out, direct chat waits for the reset.
   `fallback_providers` stays empty, also when a second provider is signed in.
4. **Talk:** `omctl host hermes chat`.
5. **Telegram**, the one messaging transport (WhatsApp is not a channel); the administrator needs it.
   1. Create a bot with @BotFather using the display name **OS status** and copy its token. Leave
      the bot's inline mode off. Renaming the bot is performed by j3w1 in @BotFather (the relay
      blocks `setMyName`).
   2. Run `sudo omctl host hermes telegram apply` and paste the token at the hidden prompt. It is
      stored only in `/etc/om/hermes/telegram.env`, root-only, and is never in the
      repository, the Hermes home or a preservation.
   3. Set your numeric user ID (from @userinfobot, for example) as `telegram_user_id`, set
      `telegram_enabled` to `true`, and run `sudo omctl host hermes restart apply` before
      anything else starts Hermes: until the managed file is written again, the start guard refuses
      every start (a chat's hand-back, a reboot) and says so.

   Hermes long-polls the Bot API. It answers only your user ID, never a group,
   and offers no pairing codes. Messages sent while Hermes is stopped or a chat is open wait, up to
   Telegram's 24 hours. Cron results and cross-platform messages always go to your direct messages
   with the bot; `/sethome` there changes nothing. Why each of these holds is in
   [SECURITY.md](../secure/SECURITY.md#om-hermes). To replace the token, run `telegram apply` again, then
   restart. Once the administrator is set up the relay holds the token, and `telegram apply`
   replaces the relay's token: revoke the old one with @BotFather first.
6. **Recovery key.** The existing age identity is in Infisical
   ([where it is](../secure/SECRETS.md#age-recovery-identity)); its public `age1…` line belongs in
   `age_recipient` (verify before recovery). That section also says how to compare again and how to save
   the identity as a file for a restore. If the lines ever differ, never change `age_recipient`. Make a new
   identity only if none exists: a classic X25519 age identity on a registered workstation. If `age-keygen --help` lists `-pq` or `-pq=false`, run
   `age-keygen -pq=false -o hermes-recovery.txt`. With older versions
   that lack the flag, run `age-keygen -o hermes-recovery.txt` (their default is X25519).
   Keep the file off this machine, in places you control (an independent owner workstation, a printout), and put only its public
   `age1…` line into `age_recipient`. Never keep it only in OS's Password Manager: that Password
   Manager's backups are encrypted to it ([SECRETS.md](../secure/SECRETS.md#backups)). If dev is lost, j3w1 must be
   able to sign in to Infisical without OS's Password Manager.
7. **State repository, when the owner requests preservation.** Set `state_repo` in
   `/etc/om/hermes.json` to the private GitHub repository (`OWNER/REPO`) under the configured
   GitHub account. The default branch is `main`. Confirm your GitHub LFS
   budget allows no overage, then set `lfs_cap_bytes` below it. The first
   `sudo omctl host hermes preserve apply` creates the root-only deploy key and prints the one
   `gh repo deploy-key add` command to run; run it, then preserve again.
8. **Set up OS administration.** `sudo omctl host admin setup` shows what it will bind, and
   `sudo omctl host admin setup apply` binds your GitHub login and numeric account id (from your
   own gh login), ce-edge and the native placements, moves the bot token into OS's
   relay and brings the administrator up, once ([ADMIN.md](../run/ADMIN.md)). Hermes could read the bot
   token until then, so revoke it with @BotFather and store the new one with
   `sudo omctl host hermes telegram apply`.

Optionally, `ssh om-hermes` on your workstation opens the chat on the same host, with no new key, daemon or
port. In this example, replace `dev-server` with your `machine_name`:

```text
Host om-hermes
  HostName dev-server
  User j3w1
  IdentityFile ~/.ssh/id_ed25519_dev_os
  RequestTTY yes
  RemoteCommand omctl host hermes chat
```

## Telegram

Your private DM with the bot is the everyday transport; only the configured owner user ID is
answered. `/new` (or `/reset`) in that chat starts a fresh Hermes conversation; it is the
only supported way to drop stale turns, so the Director asks for it once at takeover. The relay holds the bot token and provides model-free command/card handling:

| Entry | Reference |
|---|---|
| Work board and administration controls | [Board and controls contract](ROLES.md#stop-pause-and-resume) |
| `/os_status` | [Native status](../run/ADMIN.md#work-status-reports) |
| `/os_needs_you` | [Owner questions and delivery receipts](../run/ADMIN.md#ask-the-owner-from-an-orca-agent) |
| `/os_work` | [Work board](ROLES.md#work-board-and-honest-observations) |
| `/os_recover` | [Orca restart and reboot recovery](ROLES.md#orca-restart-and-reboot-recovery) |
| Cancel or supersede an exact request by its reference or bound thread | [Request disposition and recovery](../run/ADMIN.md#work-summaries-and-role-communication-w) |
| Codes, secret input and Password Manager confirmation | [Protected-input operations](../run/ADMIN.md#typed-operations-and-admin_run) |

Show the waiting-on-you list only in the pinned status message and in response to `/os_needs_you`.

OS's Telegram cards and notices use the free Bot API's HTML formatting. Messages are copyable.
Cards have a short bold title and a blank line between sections. When a subject is too long for the
title, the card uses a short complete subject and keeps the full wording in **What**. Lists keep
their items together and each section keeps its original line breaks.
The shared markers are 🟡 Needs you, 🔵 Working, 👀 In review, ⛔ Blocked, ✅ Delivered, and ❌ Failed.
Additional markers identify message types, such as ℹ️ status, 📥 waiting messages, and 📦 releases.
Named links open the relevant Workboard row when the request identifies an issue. The private Workboard
still uses its normal login.
Identifiers and commands shown as code can be copied. Operation detail opens from the expandable quote.

Question cards follow the style j3w1 approved in #635. Telegram has no font size or colour, so the card uses
bold, quotes, folds, markers and spacing only:

- Every section bolds its key words, and each line holds one idea of at most about two phone lines.
- The question sits in a quote under the title. Long delivery or operation details fold into an expandable quote.
- The choices appear on the buttons. The asking agent's recommendation is marked with ★ on its button.
- `Asks <project> <task> · <Workboard link>` is one italic line at the bottom.
- Once settled, the card is edited to one line, `✅ Resolved: <answer>`, with the answer exactly as recorded
  and escaped. A pending or unknown delivery stays on that line. A card settled by a recorded away-mode
  choice reads `✅ Resolved in away mode: <choice>`. A question its agent retired reads
  `✅ Resolved: directly in Orca`.

Confirmation cards, decision results and legacy change-request receipts keep their result lines.
Cards sent before this style keep their recognised shape for replies.

Ordinary question cards follow [Records, questions and results](ROLES.md#records-questions-and-results)
for **Other options**, direct answers and discussion. The card reports pending or unknown answer
delivery while receipt by the exact recipient is unproved.

Long notices and cards use numbered parts, with buttons on the original. OS counts rendered
text and splits at a line break when possible, then at a word boundary. When an indivisible
nonsecret value cannot fit, the part says **full value attached** and a `.txt` document with the
whole value follows it. Protected prompts use their dedicated send paths. For multipart notices with
a dedupe key, a known refusal can resume at that part, using the layout of the original attempt.
OS retains an uncertain send receipt and skips that send on automatic retry. Verified
direct-delivery receipts are the `👍` reaction on j3w1's message, with no text. They use the same notice store
(`notices.json`) with dedupe key
`tg:<update_id>:receipt` and at most one definite-429 retry after `retry_after`, checking the
already verified current bot identity (without refreshing `getMe`, so due retries after a restart
wait for accepted poll verification) and never retrying an ambiguous send or re-entering admission
or custody. A queued text receipt saved by an older release also settles as the reaction.

`/os_work` reads the generated OS status digest without a model or synchronous fleet probes.
It reports missing or stale readings with their age (six-minute freshness tolerance). The existing monitor refreshes the full text
at `/var/lib/om/monitor/om-status.txt` every five minutes while monitoring is active;
the Director reads it with `omctl tasks status` when restarting fresh (no sudo: the same cached read as the Workboard at `/`).
Open questions and pending decision cards
supply steps for j3w1; a notice or an answered request does not become a new step.
`/os_status` retains operation/runtime diagnostics; open `/` for the full Workboard, and fresh
top-level plain-text status or work questions default to the Director.
`/os_recover` is model-free, works while the Director is down, and opens one owner-only recovery card
showing the read-only seat report first, a link to `/agents` on the configured `web_address`,
and buttons for **Bring back the Director** (primary), **Restart Orca when idle**, **Drain and restart Orca**,
and **Reboot**; each tap opens the existing 15-minute confirmation card bound to its operation plan digest.
The generated view makes no hand-kept Workboard rows authoritative and never treats a staged
change, a closed issue or a dropped Pod objective as installed delivery.
The [Workboard](ROLES.md#the-workboard-and-j3w1s-steps) opens at
`/` in the private Browser UI. It refreshes while visible and uses the Browser's normal owner login, session
and CSRF checks.

The OS digest runs at 09:00 and 21:00 China time in the existing **Daily digest 09:00** job.
Hermes runs the OS script with `no_agent=True` and keeps its output local. The installed OS
shim at `/home/om-hermes/.hermes/scripts/om-digest.py` requests the digest from the existing broker.
The pinned gateway supplies neither message text nor recipient. The broker checks the configured
job, derives the China slot and sends the generated HTML to j3w1 through the OS relay. The
relay keeps the first payload and send receipt for a slot across restarts. The broker retries
once after a confirmed refusal, after checking the same slot is still due. It honours a
Telegram retry delay up to 12 seconds. The relay resumes from the first unsent part.
Hermes records refused and uncertain deliveries locally. If any parts have a relay receipt, the
local result gives the confirmed count and says whether delivery stopped or further delivery is uncertain.

The summary uses the cached Workboard and rechecks live owner cards, due Steps and verified dev and
edge versions when the job fires (reporting `unknown` if a version read fails). The delivery summary
names issue closures and proved installs since the last confirmed digest's slot. When the receipt
is unavailable, the digest reports that gap and uses the previous scheduled slot. Each open
Analyst plan shows open, closed and unknown issue counts from its `Touches:` line, with the named
issues in the digest detail. One bounded GitHub read checks their current state, including old closures.
Host and seat detail shows current monitor warnings and recorded lead restarts and cleanup.
Each open card contributes its leading bold headline if it opted into HTML and has one, or its first
line. The digest escapes that headline for Telegram, preserving literal tags on plain-text cards,
and shows how long a delivered card has been waiting at the scheduled slot.
Issue, PR and Pod references carry 2-5 word plain names from existing records. The visible summary
targets 15 lines and gives exact counts with `+N more` links to the Workboard. The writer budgets the
preview first and includes as many whole remaining rows as fit in one expandable block within
Telegram's 4096 UTF-16 limit. Rows and headings appear once, and Workboard links count any further
overflow. The job keeps only a delivery result in
Hermes, so Telegram has no cron header or footer. `/os_work` still answers from its existing cached
read.

After the release and restart, use `cron list` to identify the retained digest and the job to retire.
Set `DIGEST_JOB_ID` and `OLD_JOB_ID` to those two distinct IDs. Check the scheduler time zone first.
The example assumes a fixed UTC offset of minus five hours. For Asia/Shanghai use `0 9,21 * * *`.
Verify the retained job's schedule and local delivery after the change.

```bash
omctl host hermes chat -- cron list
omctl host hermes chat -- cron edit "$DIGEST_JOB_ID" --schedule "0 8,20 * * *" --deliver local --failure-deliver local
omctl host hermes chat -- cron remove "$OLD_JOB_ID"
omctl host hermes chat -- cron list
```

The readback should show one active digest job, `$DIGEST_JOB_ID`, with `no_agent` and the script
`om-digest.py`. The operator verifies the first scheduled Telegram message and its Workboard links.
If a restore leaves the schedule inert, the operator checks for the retained job before resuming it.
Restore keeps restored `cron/jobs.json` inert without rewriting it, so after restoring a backup made
before the `ce-om-digest.py` retirement, update any retained digest job's script from
`ce-om-digest.py` to `om-digest.py` before resuming it (Hermes seeds `scripts/om-digest.py` on start).
Each Hermes CLI command pauses the Telegram gateway for the seconds it runs.

Transport authentication, held input and redaction are documented in
[SECURITY.md](../secure/SECURITY.md#the-telegram-chain). These handlers precede ordinary message routing.
Request cancellation resolves the original work request before ordinary handover: Hermes confirms
the match and its actual state, without sending the cancellation as another task. The owner can
reply in that request's thread. A request to stop started work is reported as requested until its
actual outcome is proved; its earlier handover receipt and uncertain effects remain intact.

New intake sends no **Which project or task?** card. Authenticated fresh top-level ordinary
Telegram text (including bare status/work questions, references, and unrecognized addresses)
defaults directly to the standing Director's verified registered Run with j3w1's exact words,
while exact registered addresses still select that lead or Director and substantive results return
to the original Telegram thread. Start a fresh top-level text with `dir:` to address the Director
or `dev:` to address the `os` lead. These openings ignore case.
End the message at the colon or follow it with a space, tab or line break. The same `👍` receipt
confirms delivery, including when the Director receives a request for an unregistered or parked lead.
Protected password/code/Default/card prompts, `/om_*` commands, external or thread replies,
slash commands/controls and addressed captions keep their existing paths.
Ordinary eligible plain-text replies to OS bot messages (including quotes) follow
[Records, questions and results](ROLES.md#records-questions-and-results). The
Director is the Claude session of role record `director`.
After checking protected prompts and card follow-ups, the relay drops newly polled ordinary
edits, forwards, `via_bot` messages and dice before any Hermes acknowledgement or routing.
Ordinary eligible plain-text replies to j3w1's own non-sensitive messages also go directly to the
Director without a model, with the replied-to text quoted.
A fresh photo (including album photos and photos replying to j3w1's own message), document
(including album documents), video, video note, music audio, sticker, animation (GIF) or voice
note with no address opening, at top level or as a reply to a non-sensitive OS bot message
(a card, receipt or notice) or j3w1's own message, also goes to the Director without a model: as
its read-only inbox file (`Attached media (read-only inbox): PATH`) under j3w1's exact caption, or
the path alone without a caption, never as a OM Hermes summary. Each album item gets its own path
and the caption goes on the first. A voice note goes model-free to the Director inbox (audio file
plus `Voice transcript (local STT): ...`) when a local offline transcriber is installed (no chat
model); when no local transcriber is installed, voice notes continue to route to the OM Hermes as
today so no speech-to-text capability is lost.
Location, venue, contact and poll messages go to the Director as plain text without a model.
A reply to a non-sensitive OS bot message adds the line `reply to card <message id>` naming the
replied-to bot message; the Director relays the path to the agent that message came from. Documents,
video, video notes, audio, stickers, animations and voice notes up to 20 MB
(20,000,000 bytes) are saved read-only (documents under a sanitized original basename; above 20 MB,
Telegram replies `too big for Telegram, send a share link`), while photos keep their 10 MiB limit and
image type list; the block while a sign-in or password prompt is open and the one `👍` receipt are
those of addressed media. Inbox files are untrusted data: copy them to your own folder, never run or
unpack them in place, and run Python with `-I`. Photos replying to a sensitive card keep today's
guard. Only direct Hermes chat (when j3w1 talks to Hermes himself, such as `omctl host hermes chat`)
uses the Hermes OM Hermes model (`sol/low`, with no backup model).
OS routes text replies to OS bot messages under
[Records, questions and results](ROLES.md#records-questions-and-results).
A reply to a Director chat answer also carries the line
`reply to result <result id>`.
The relay logs one line per reply routing decision, `reply routing: message N target KIND route ROUTE`, never the text.
Fresh top-level text that defaults to a parked Director goes straight to the Director's
verified retained local Orca Run mailbox. The mail carries the exact words, original Telegram
update and message IDs, and the original China time. The relay reacts with `👍` after Orca
proves it stored the message. The Director reads it after returning to that Run.
The handover starts no provider and shows no typing indicator while parked. A failed delivery
gets `👎`. OS checks an uncertain send by native readback only.
An older OM Hermes request held for the Director keeps its exact words and goes to the standing
Director once that seat is registered and running. A request recorded for the retired Hermes
Director that was never sent follows the same queued path. Requests already sent or waiting on an
earlier card stay as recorded. Direct Hermes chat (a message without exact words that does not
take model-free Telegram routing, and is not a reply in a bound thread) goes to the Director as a
OM Hermes summary.
Historical temporary assignments retain their expiry and source checks. A "Which project or task?"
card sent before OS status is no longer answerable: a tap answers "no longer open", a typed reply is an
ordinary new message, and its request stays held until it is cancelled or the cutover settlement closes it.
The [OM Hermes intake contract](ROLES.md#concierge-intake-and-direct-routing) owns these rules.

The current work-result pickup sends already stored owner results before activity or board reads.
When a verified Director or Lead records a result with `omctl tasks result`, the Telegram relay
picks it up from the result store within 30 seconds. `--html` (or balanced `**bold**` and `` `code` ``) gives
a result the same flat bold, italic and code as `omctl tasks ask`; every other character stays escaped. A Director chat answer, recorded with
`omctl tasks result ID TEXT --reply-to N --chat` (N is the Telegram message ID in the handover), is sent as a
plain threaded reply with no notice header. For a running Director, the 2-second chat lane picks up the answer
while j3w1's message awaits it, for at most 120 seconds. Telegram shows "typing…" while waiting, and any posted
result threaded to that message ends it.
The Director marks a partial result with `--follow-up-owed` and the original `--reply-to` message ID.
Use a new result ID and the same `--reply-to` for each subsequent part. A confirmed delivery to that
thread without `--follow-up-owed` clears the debt. The first outstanding partial reply sets the 15-minute
deadline. After it passes, the Workboard shows a row while the debt is open and the next Watch pass
wakes the Director's Run.
A chat answer asks Telegram to thread strictly: if Telegram cannot find j3w1's message, the relay logs that and
sends the answer once, unthreaded. Other results edit the acknowledgement bubble in place when
an `ack_message` is bound. Every result keeps its original receipt and retry identity. Notice delivery checks at most eight pending
notices per pass, rotating past held or unknown recipients. Since Pod 0.22 the pass reads no repository main,
sends no main-moved notice, settles no merge admission and parks no idle lead.

OS keeps covered owner inputs in its existing durable `pending.json` until Hermes's own session
store proves it took them. It offers one between turns, only with a fresh idle gateway record.
`busy_messages` accepts only `queue`; activation changes any other stored value to `queue`.
The Steer/Queue buttons and OS's patched delivery endpoint are retired.
Memory notices use `memory_notifications`; they show additions, changes or removals when verbose.

### Telegram text standard

Use the [owner-facing format](ROLES.md#owner-facing-format) for all messages to j3w1.

- **Concise, nothing dropped.** No filler, no repeated facts, no greeting or sign-off. Keep every fact,
  number, name, link and next step (temporary exception for Plan so far until #675 (Long answers fold) ships:
  queued, held and live parts appear as counts and are named in the full version on "How is the plan so far?").
- **No canned acknowledgements.** “Delivered.”, “Received.”, “Got it.”, “Noted.” and “On it.” are never sent.
  The `👍` reaction and “typing…” already say it.
- **No "still waiting on you" recaps.** Never append a "still waiting on you" recap footer; only report a new wait or a changed state.
- **One answer, one bubble,** threaded under the message it answers.
- **Short first line with an emoji.** Start notices and headings with a short first line and its status or
  topic emoji. Result notices, release notices and questions with an authored heading (including standalone
  bold headings with a `·` or dash `—`/`–`/`-` qualifier; ordinary inline emphasis is unaffected) are refused
  when their first line exceeds the 268-unit card heading limit (roughly 25–30 ASCII characters).
- **Blank lines between parts.** Separate the heading, summary, details and next step with a blank line so
  each part reads cleanly on a phone.
- **Author new question cards with `--html`.** Begin with a short `<b>Subject</b>`, leave a blank line,
  then write `<b>TL;DR</b>` and the question. Keep each paragraph within 300 characters and four lines.
  Give each issue a short name and put each choice in its own single-line option flag. OS refuses malformed
  new drafts in plain and HTML modes. [Card command and draft check](../run/ADMIN.md#ask-the-owner-from-an-orca-agent)
- **Plain characters, never HTML entities for a symbol.** Formatting is the flat bold, italic and code of
  `omctl tasks ask --html` / `omctl tasks result --html`, or balanced `**bold**` and `` `code` ``.
  Only `<b>`, `<i>` and `<code>` tags are permitted outside literal code (using actual markup boundaries,
  so comments or attributes containing `<code>` do not hide following markup, and complete custom tag names
  including underscores are caught), plus at most one optional exact `<blockquote expandable>…</blockquote>`
  pair in `omctl tasks result --html` (and `--check --html`) and `omctl tasks ask --html`, holding only
  flat `<b>`, `<i>` and `<code>` inside and never appearing on line 1 (duplicate, nested or first-line
  quotes are refused; `tasks reply --html` and card options/parts keep flat `<b>`, `<i>` and `<code>`
  only). Other authored tags, inline Markdown links and defined reference Markdown
  links (including multiline and nested bracket labels), Markdown headings and Markdown bold (including
  CJK-adjacent `**` or `__`) in `--html` are refused; literal bracketed text (including adjacent brackets such
  as `[note][pending]` without a reference definition) and quoted code keep working. Use `<b>` for bold in
  HTML mode. In `tasks ask` and `tasks result`, including `--check`, raw bold, italic, code and blockquote
  tags require `--html`. To show a literal tag, use `--html` and put it inside a code span such as
  `<code><b>example</b></code>`. Type plain characters (`'`, `"`, `&`, `<`, `>`) directly. In `omctl tasks result --html` (and
  `omctl tasks result --check --html`), write explicit `\<`, `\>`, `\&` (and `\\` for a literal backslash
  before them) when literal `<`, `>` or `&` would otherwise look like a tag (for example `\<br\>`); without
  `--html` (including automatic `**bold**` and `` `code` `` conversion), as well as in questions and threaded
  replies, backslashes stay literal, and entity spellings such as `&quot;`, `&amp;` and `&#39;` display
  literally.
- **Notice style.** Start with an emoji and a short bold title. Use an italic summary under the title
  and end with an italic `Next:` line for release notices. Group details under emoji-led bold section
  headings with `•` bullets in plain words. Give the named issue (`#N (Short name)`) after each change.
  In cards and Plan so far posts, keep the required bold TL;DR above the details. Use one optional
  `<blockquote expandable>…</blockquote>` for "Still open" or extra details.
- **Check drafts locally.** Add `--check` to [a card command](../run/ADMIN.md#ask-the-owner-from-an-orca-agent)
  or run `omctl tasks result --check TEXT [--html] [--chat] [--post-kind KIND] [--json]`.
  Both commands report format and wording fixes together without recording or sending anything. If there
  are fixes, the check exits 1 and `--json` includes them in `fixes`. `Plan so far` posts
  (whether tagged with `--post-kind plan_so_far` / post
  metadata or starting with a `Plan so far` heading) are refused at admission and in `--check` unless line 1
  is a bold `Plan so far` heading and the next non-empty line is a well-formed bold `TL;DR`.
- **Issue numbers with names.** Every issue, PR or objective number carries a 2–5 word plain name in
  parentheses (for example `#938 (Owner text standard)`), never a bare number.
- **Plain words, no file paths or mid-word cuts.** Keep repository file paths (`kit/…`), line ranges
  (`file.py:12-14`) and raw findings off Telegram cards (leave them on the Workboard link) and never
  cut words mid-word with `…` or `...`; `omctl tasks ask` and `omctl tasks result` warn on stderr
  when owner text contains file paths, line ranges or mid-word truncation.

| Message | Shape |
|---|---|
| Delivery receipt | `👍` on j3w1's message, then “typing…” until the answer posts. No text. An album item, which cannot take a reaction, gets the typing only. A bare confirmation (the whole message is yes, ok, okay, thanks, thx or 👍, ignoring case and end punctuation) gets the `👍` only, with no typing: it needs no text answer. |
| Holding line | Optional and rare: one short line that fits the request, for example “🔎 **Reading the build log first.**”, from `omctl tasks result ID TEXT --reply-to N --chat --interim`. It posts only if the answer is still pending after 20 seconds. Then the answer replaces it in the same bubble, without repeating it; if Telegram refuses that edit, the answer posts as a new threaded bubble and OS deletes its own holding line. One per answer; none after the answer; a canned word such as “On it.” is refused. |
| Chat answer | One threaded bubble: the outcome first, then the details. j3w1's text reply to it goes to the Director, with `reply to result <result id>`. |
| Result, notice or operation notice | The outcome, why, and the next actor, in the card style. Threaded only under the message it answers; otherwise standalone. |
| Release notice | Post-install release notice sent with `omctl tasks result ID TEXT --html --post-kind release_notice`. Follow [Release notice](#release-notice) (italic one-line summary under title, emoji-led section headings, `•` bullets with named issue after each change, optional `<blockquote expandable>` details, italic `Next:` line). |
| Network alert | Generated monitor incident or recovery alert (`om_monitor.py`). Follow [Network alert](#network-alert) (at most 8 lines; plain problem first, whether j3w1 must act, what OS is doing, named open list, italic IDs last). |
| Plan so far | An Analyst's reply to a j3w1 prompt that changes a plan, posted unchanged by the Director as one threaded `--chat` reply, no buttons and no approval wording. Follow [Plan so far](#plan-so-far). |
| Update or restart card | One short question card (`🔄 Update and restart dev?`, counts by kind, all sealed names in `<blockquote expandable>` or linked on the Workboard when over 4,096 UTF-16 units; never `part 1/2`, handles, digests, codes or commands). After the tap it edits in place silently to live progress (`🔄 Updating dev`). Follow [Update and restart messages](#update-and-restart-messages). |
| Update or restart result | One new message with sound when recovery finishes (`✅ dev is updated` only when every pre-stop seat is proved back, otherwise `⚠️ dev is updated, N missing`), deleting the progress message only after saving the result message ID. Follow [Update and restart messages](#update-and-restart-messages). |
| Failure receipt | `👎` and one threaded line with the reason, such as “**Could not reach the Director.**” |

Add a row for each new message kind.

Advisory style logging never refuses, delays or drops a send, never changes a fact and never
weakens escaping or the secret and sensitive-content gates. `omctl tasks result` tidies an agent's words
before escaping, but only whitespace: it removes trailing spaces and runs of blank lines. It never deletes a line:
the first line is kept like any other. A later line always stays too, since Delivered or Received can be a real order
or payment state. A line or message that is only acknowledgement filler is kept and only warned about. Text with a
code block is left whole.
A result ID is one message: rerunning the same text is a quiet retry, and different text under a used ID is refused
with a `fix:` line naming a new ID, so nothing is sent twice or dropped silently.
It reports on stderr (`Telegram style: …`) for the agent to fix: a wall of text (a paragraph over
400 characters without a line break), a repeated line, a line that is only filler, or text that is only filler. The relay logs the same
names for every message it sends, never the text.

#### Release notice

```html
🚀 <b>OS 5.0.N installed</b>
<i>Dev · all tests passed (N) · Short plain summary of this release.</i>

🔒 <b>Section heading</b>
• Plain one-line summary of what changed — #1018 (Short issue name)

<blockquote expandable><b>Still open</b>
• Optional folded detail — #994 (Short issue name)</blockquote>

🧹 Finished but still there: 0

<i>Next: what happens next or nothing needed from you.</i>
```

- Must send one standalone release notice per install with `omctl tasks result ID TEXT --html --post-kind release_notice` (no `--reply-to` or `--chat`), within about 1,500 characters. A `OS X.Y.Z` notice must have the line `Finished but still there: N`, or OS refuses it. N counts finished task folders, branches and tabs the lead has not removed yet. Above 0, name each on that line: `Finished but still there: 2 — issue-12, issue-34`. Count them first ([cleanup](ROLES.md#completion-and-evidence-led-cleanup)).
- Line 1: emoji, bold title and version; line 2: italic one-line summary; body: emoji-led bold section headings with `•` bullets in plain words and named issue (`#N (Short name)`) after each change (no bare issue numbers or internal jargon), plus at most one optional `<blockquote expandable>…</blockquote>` (flat `<b>`, `<i>` and `<code>`, never line 1); last line: italic `Next:` (`<i>Next: …</i>`). Decided: Dec 11, j3w1 (new look + fold-out details, #1018).

#### Network alert

```html
❔ <b>Hermes safety check needs a re-run</b>

Hermes settings changed since the last safety check, so OS cannot confirm it is healthy yet. Nothing for you to do.

Watching; OS checks again in about 5 minutes.
Also open: Telegram API, disk space on /.

<i>Checked Thu 12:36 · inc-337ff14c · sw-19cb3d20</i>
```

- At most 8 lines (including blank lines), flat HTML (no `•` bullets).
- Line 1: status emoji + bold plain problem (`❔ <b>Hermes safety check needs a re-run</b>`), using the monitor's plain-words check-kind table.
- Body: one line on what it means for j3w1 ending with `Nothing for you to do.` or the exact step (`<code>…</code>` if a command), then what OS is doing (omitted on a clean recovery with nothing still open), and `Also open: …` naming other open problems instead of counting them.
- Last line: one italic line with short China time and IDs (`<i>Checked Thu 12:36 · inc-337ff14c · sw-19cb3d20</i>`), with no internal words (`boundary`, `broker`, `probe`, `sweep`, `Unknown is not healthy`); `--post-kind`-style warnings (`network_alert`) log with this anchor without refusing.

#### Plan so far

- An Analyst's reply to a j3w1 prompt that changes a plan, posted unchanged by the Director as one threaded `--chat` reply, no buttons and no approval wording.
- **Line 1:** the emoji followed by bold `Plan so far · <plan> · v<N>` (📋 for one open plan or the plan's colour square for two or more, chosen by topic — Training 🟩, Telegram 🟦, Workboard or OM 🟪, host or infra ⬛ or ⬜, anything else 🟫 — unique among the open plans, nearest free square if taken, kept for the plan's life).
- Immediately below the title, every message includes a bold **🧾 TL;DR** with 3–6 short bullets in plain words summarizing the whole plan as it stands: what changes, who does what, and what’s left.
- **Next:** the Analyst seat and stage strip, with the status counts (including `❓` and `❔` counts) inside the strip and no second count (for example `Project Analyst · Spec ✔ ▸ Build 🔨1 ⏳5 ▸ ✔6 live · ⏸️6` or `Lab Analyst · Planning · ❓5 ▸ Build 🔨1 ⏳2 ▸ ✔2 live · ⏸️1 · ❔1`; no time).
- **❓ Needs you** only if any open `❓` questions remain (options one per line, `★` on the recommended one; leave out a `❓` block when the Director already answered or carded it that turn).
- **📍 This turn** (`➕` added, `✏️` was … → now …, including status changes as `✏️` lines, `➖` dropped; name the source channel when an idea came from another; active `🔨 Now` lines when building). Collapse unchanged `✔`/`★` decisions to one line naming the current lists kept in the Analyst's `DECISIONS.md` (for example `✔1–7 unchanged (DECISIONS.md)`), then print new or changed **You decided** (`✔n`) and **★ Decided for you (reply ★2 no to change)** (`★n`; numbers are stable and never reused) in full.
- Omit empty sections; a real next-step line may stay, and a short “how it is shaping” line is optional and last. The stage strip counts queued, held and live parts. The full version names them individually (end with `Whole plan: ask "How is the plan so far?"`; temporary exception to "keep every fact" above until #675 (Long answers fold) ships).
- Statuses are read from the records (GitHub issue, issue labels such as `on-hold:j3w1`, the lead's queue — latest lead comment and queue order — Pod objectives, and release notes), never guessed: `❓` needs decision, `🔨 building #686 (Stop fails safe)`, `🧪` in review, `⏳` queued, `⏸️` on hold, `✔ live (release)`. An open issue in the lead's queue shows `⏳ queued`. When records don't establish the status, use `❔ unknown` on the line and `N unknown` (or `❔N`) in the count. Never show a bare question mark. A status change alone keeps the version; a re-post shows fresh statuses.
- A threaded "ok" takes the `★` option of each open `❓` question in that card only (never `★` lines, never "plan ready"). While j3w1 is still planning, the Plan so far is the only planning message (one message per plan per turn; when unclear which plan a prompt is for, the Director asks one short question; a question that changes nothing gets a short chat answer and keeps the version): send a card only when he says "plan ready" or "finalize", or for a real blocker (batch cards: os#653 (Batch cards)). With 2 or more plans open, a short answer starts with the plan's square and name. Never repeat lines, including inside a text mock. House style; the whole message stays within 3,500 characters.

#### Update and restart messages

An update, Orca restart or reboot sends one short question card (`🔄 Update and restart dev?`) that edits silently in place to live progress (`🔄 Updating dev` with `⏳ Restarting, back by HH:MM` and `Nothing by then? The machine did not start.`), then sends one new result message with sound (`✅ dev is updated` or `⚠️ dev is updated, N missing`) and deletes the progress message only after saving the result message ID.

- Every sealed DRAINED session name stays in `<blockquote expandable>` on the same card (with the plain note that a terminal opened in the last moment before the stop may also end); above Telegram's 4,096 UTF-16 limit the card links to `All names: Workboard` (`/steps/card-<hash>/names`) only after the complete list is written and verified readable there, and fails closed (no card sent, lead/Director mailed) otherwise. Never split into `part 1/2`.
- Never include `term_` handles, `sha256:` digests, `op-` operation IDs, internal codes, JSON or shell commands in Telegram.
- A green tick (`✅`) appears only when every seat that ran before the stop is proved back with its settings and Run and no duplicate tab or inventory gap remains; closed plans are never counted as missing. Later seat changes mail the Director only for seats that ran before the stop.
- Both shapes pass `omctl tasks result --check --html`.

### Owner-facing Telegram messages

Apply all six rules when adding or changing messages for j3w1. For new and migrated message types,
the quick lane must send on enqueue or within about five seconds, ahead of unrelated records.
Use batch sweeps for recovery on those routes. The relay picks up a strict follow-up reply
(`omctl tasks reply`) on its own two-second reply loop, which never waits for custody work or a
native read; the 30-second owner-request sweep only recovers what that loop missed.
Under rule 2, display short China times such as `12:19` and `Sun 12:19`.
Name the role and task in generated text, and keep raw identifiers in technical records.
Give j3w1 an action line only when he must act.

| Message type | 1. Quick delivery | 2. Short China time | 3. Readable names | 4. Owner action | 5. Card choices and closure | 6. Friendly format |
|---|---|---|---|---|---|---|
| Decision card | Send when the decision is ready. | Show the expiry or timing that matters. | Name the asking role and task. | Follow the [card wording rules](ROLES.md#card-wording). | Retire an obsolete card after direct Orca resolution or replacement. | Follow the owner-facing format. |
| Follow-up reply | Pick up on the quick lane after enqueue. | Use short China time when timing matters. | Identify the answering role and task. | Give a next step when j3w1 needs one. | Reply to the exact Telegram question. | Follow the owner-facing format. |
| Delivery receipt | React when delivery changes. | Use short China time if a line needs a time. | Use the verified recipient's readable name when shown. | Ask for a resend when delivery is definitively refused. | Acknowledge the original message. | Use 👀, 👍 or 👎. A delivery sends no text; only a refusal or failure adds its reason line. |
| Watch or operation notice | Send when its relevant state changes. | Show the short China time of the change when useful. | Name the role, task or operation in words. | State the action when the owner must intervene. | Apply the decision-card rules when the notice asks for a choice. | Give the outcome, reason and next actor. |
| Network card | Send when the owner needs the network status. | Show when the readings were taken in short China time. | Label each service and host by name. | State the recovery step that needs j3w1. | Apply the decision-card rules to any choice. | Give the overall health outcome and group the readings. |
| Owner-answer acknowledgement | Acknowledge as soon as the answer is recorded. | Use short China time when showing when it was recorded. | Name the asking role and task if needed. | Give a step when recording failed and j3w1 must act. | A recorded Telegram answer uses the original card. The asker runs `omctl tasks resolve-request REQUEST` to retire an obsolete card after direct Orca resolution or replacement. | Confirm the recorded outcome in one short line. |
| Board step | Send when the step needs the owner's attention. | Show relevant timing in short China time. | Name the role, task and step. | Show an action for an owner-held step. | Apply the decision-card rules when the step requires a choice. | Give the next outcome and supporting steps. |
| Update or restart card | Send when approval is requested; edit in place silently after the tap as steps advance. | Show expected return time (`back by 21:40`) in short China time. | Use role-record labels (`Director`, `lead`, `coordinator`, `Analyst`, `worker`, `shell`, `sleeping tab`) and name workers with open tasks; no raw IDs, digests or commands. | `[ DRAINED ]` / `[ Not now ]` (or `[ Approve ]` / `[ Not now ]`); no action needed while running unless the machine misses its return time. | One message only; complete sealed name list in `<blockquote expandable>` or verified Workboard link when over 4,096 UTF-16 units; never `part 1/2` or separate `Approved`. | Follow [Update and restart messages](#update-and-restart-messages). |
| Update or restart result | Send once from the recovery service as a new message with sound, save its message ID, then delete the progress message; tell j3w1 at once if Orca stays down. | Show elapsed minutes and short China time if a step needs one. | Count only seats running before the stop (never closed plans); plain words only, no codes or commands. | State only what needs j3w1, or that the dev lead is repairing missing seats. | One result per Orca start; no duplicate `Delivered` notice on success; failures/unknown still alert j3w1. | Follow [Update and restart messages](#update-and-restart-messages). |
| AFK summary and unreadable notice | Send one summary when j3w1 ends AFK, and one notice if the saved AFK record is unreadable. | Show start and end in short China time on the summary. | Plain card titles and Delegated choices; no raw IDs or file paths. | Tap another option on an open card to undo a Delegated choice, or send "AFK mode" if the record was unreadable. | One notice per ended AFK window or unreadable record; never resent on restarts. | See [AFK mode](../run/ADMIN.md#afk-mode). |

**AFK mode.** AFK mode has no time limit (no 09:00 automatic end) and stays on over reboots until
j3w1 ends it; the 09:00/21:00 daily digest and the lead's daily look stay unchanged. In Telegram,
only an exact whole message of “AFK mode” or “AFK mode on” (any case, at most one trailing `.` or `!`)
starts AFK, and only “im back”, “I'm back”, “I’m back”, “AFK mode off” or “AFK off” ends it.
“going to sleep”, “good night”, and sentences that only mention or ask about AFK change nothing.
Watch sends the AFK summary when j3w1 ends AFK, and tells j3w1 once if a saved AFK record is
unreadable (which reads as off). See [AFK mode](../run/ADMIN.md#afk-mode).

Ordinary question text (`tasks ask --html`) supports explicit `--html` for flat bold, italic and code
plus at most one optional `<blockquote expandable>…</blockquote>` pair (not on line 1) holding flat bold,
italic and code. Strict follow-up replies (`tasks reply --html`) support flat bold, italic and code only.
Nested markup displays literally.
A broken tag can make the surrounding text display as plain text, including the tags. The
message keeps its original words and line breaks.
See [owner questions and follow-ups](../run/ADMIN.md#ask-the-owner-from-an-orca-agent).

On rollback to OS 5.0.74, the relay can send plain queued replies to plain cards. Replies to
formatted cards wait even when the reply text is plain. Replies with formatted text also wait.
When the newer version returns, each still-eligible queued reply sends once to its exact Telegram
reply anchor. The durable send record protects the message from ordinary notice edits across restarts.

### At-least-once owner input

Covered inputs are eligible new messages (text, photos, voice, documents and locations) and the
turn-starting forms of `/queue`, `/steer`, `/goal`, `/learn`, `/plan`, `/init` and `/moa`.
Each photo in an album gets its own turn. OS commands, codes, passwords, Default confirmations
and owner-question answers retain their specialized handlers before custody and redaction.
Edits and forwards already in custody before the upgrade continue through existing recovery.

Before exposing an input, OS saves its native baseline: the number of distinct logical user rows
for its Telegram message id, including the original turn for an edit. Compression copies retain
the same logical id and cannot falsely confirm an edit. A fixed read-only SQLite query covers all
Telegram sessions for the owner's chat and user, with a ten-minute date tolerance. Admission runs
it only when the relay's own request attests the accepted bot identity. An unreadable, unsafe or
locked store, a missing schema, an unverified bot or a stale gateway record holds input; it proves nothing.

Owner replies to OS work/result cards and text target choices use `relay.work`. The relay includes
its own exact ingress answer and accepted bot identity so the capped admission unit need not call
the control socket back. Only the authenticated relay with identity `ok` can attest the matching
update; source and word-digest checks still run, and the answer lasts for that request's exact
`ingress.get` only. An older request without an attestation keeps the existing fail-closed callback.

Fresh ordinary eligible plain-text replies to OS bot messages (including quotes) follow
[Records, questions and results](ROLES.md#records-questions-and-results).
A later Director reply waits behind an earlier pending input to the same
Telegram message, including media (bounded by the 300-second retry cutoff for OM Hermes-held inputs),
while unrelated inputs continue.

For inputs that remain on the OM Hermes custody path (already-held OM Hermes updates and routes still
covered outside the direct bot-reply rule), poll retries and the custody tick share one owner so a tick
cannot hand an update to the OM Hermes while direct admission is in flight, a failed save keeps the
payload and retries without asking j3w1 to duplicate it, and once transferred or cancelled a late
response cannot restart direct admission. If a lost admission receipt leaves a direct handover and a
OM Hermes handover racing on the same update, the first publication owns the request and the later
publication returns the existing request, including through a coalesced or archived source when its
evidence is retained.

The monitor asks relay status to check ordinary owner updates marked handled in the last 24 hours
while their ingress records are retained. It checks for a recorded work request or owner decision,
a saved OM Hermes payload, or confirmed delivery or cancellation. It reports update and message
IDs that lack proof, and reports UNKNOWN when the evidence is unreadable or contradictory.

Each offer has a new relay update number from a reserved range, saved before exposure and
resolved only through its custody mapping. Lower update numbers retain their original Telegram
namespace, so a newer held arrival cannot collide with a handed input. Original Telegram message ids,
dates and source identity stay intact. A rising native count confirms that Hermes took the input,
including a turn that later fails; it does **not** prove the requested work finished. Until then OS
keeps the payload. A changed gateway re-offers it when idle; an idle wait first re-offers after
60 seconds, then after 1, 5, 15 and every 30 minutes. OS never gives up. After two unconfirmed
re-offers, or ten minutes of unknown store/runtime state, one note names the message, says OS
keeps trying and explains `/stop`. When Hermes reports that its model quota is exhausted,
the relay sends one plain-words notice naming the expected China
reset time, holds the update without re-offering or posting "Messages waiting" or duplicate-id
warnings until that time, and re-offers it once the window passes (`/stop` still cancels it, and
model-free cards, buttons, `/os_work` and notices remain unaffected).

`/stop` and `/new` cancel every earlier covered input Hermes has not taken; later inputs continue.
Other controls keep native immediate delivery: commands without their own stored turn (including
`/retry`, `/bg`, `/btw`, `/refine` and `/review`), buttons, reactions and membership updates.
A gateway crash at the instant of a control can lose it; replaying it could repeat an action, so
OS does not re-offer controls.

Delivery is **at least once**: an input taken just before a crash can run twice. After a re-offer,
`work.handover` reuses that original update's existing handover records, regardless of the supplied
target, reference or summary. A retained text edit has its own turn and update id. `work.handover` adds
it to the request its message already made, or records nothing
([intake](ROLES.md#concierge-intake-and-direct-routing)). Typed operations retain their
existing deduplication of identical
inputs; different inputs can repeat a repeatable operation. No exactly-once execution is promised.
A source that names no update binds the last input OS handed Hermes within the last hour, never
a newer held arrival. A background or scheduled turn immediately afterwards can inherit that
source. An explicit update id retains its existing source and age checks.

For [consent and yolo](ROLES.md#consent-and-yolo), `work.yolo` / `work_yolo` is retired: OS
keeps no separate yolo policy store, and j3w1 sets merge and execution policy directly in Pod
(`merge_authorization` or `pod record --authorize --words "..."`) and in each objective's own tab.
Keep j3w1's exact source and words; ask j3w1 through `tasks ask` when their words are needed.
Hermes never submits Pod authorization or changes merge policy itself.

### Share-link downloads

Files delivered in the read-only relay inbox (`Attached media (read-only inbox): PATH`) are untrusted
data: copy them into your own working folder, never run or unpack them in place, and run Python with
`python3 -I` when inspecting them.

When j3w1 sends a file-sharing link (such as OneDrive, Google Drive, Dropbox, file.io or WeTransfer)
with an instruction, the receiving seat dispatches a `scout` worker under the
[browser scout routing and profile rules](../browser/BROWSER.md#browser-scout-routing).
No new service is used.

- **Authorized profile and sign-in.** All share-link exports must use the provisioned, authorized `om-browser` profile and its hard-capped `~/Downloads/om-browser` staging, starting with
  `browser_guide`. Decline any link that requires a different profile — never switch to an unauthorized account and
  never send a share-link download to uncapped staging. If the link
  requires sign-in on `om-browser`, use `browser_login` only, never type a password into a page,
  and let only verification codes go to j3w1 through OS's protected Telegram code prompt. Report a
  missing or failed login without asking j3w1 for browser steps.
- **Hard 2 GB (2,000,000,000 bytes) staging bound.** Main OM Browser's managed staging folder
  (`~/Downloads/om-browser`) is backed by a fixed-size, preallocated exactly 2,000,000,000-byte ext4
  loop image mounted `rw,nodev,nosuid,noexec` by root (`home-j3w1-Downloads-om\x2dbrowser.mount`),
  with no fallback to uncapped `/home` ([download staging cap](../browser/BROWSER.md#download-staging-cap)).
  The 2,000,000,000-byte bound is **aggregate staging**: ext4 metadata, existing files in
  `~/Downloads/om-browser` and controller upload staging (`.ce-uploads`) all consume headroom, so
  usable space is strictly less than 2 GB.
  Before initiating a download, the scout must:
  1. Run `omctl host browser status --json` and verify **both** a positive cap readback and a
     running current main browser:
     - `download_cap.ok` is `true` (proving committed activation state, verified 2,000,000,000-byte
       ext4 loop mount, and no active pre-migration process), **and**
     - active main-service proof: `units["om-browser.service"].active == "active"`,
       `profile.restart_needed` is `false`, and `controller_restarts.main.state` is `"current"` or
       `"not-running"` (never `"pending"` or `"unknown"`).
     Refuse the download otherwise — even though uncapped ordinary browser use can continue before
     the scheduled quiet-point migration (`sudo omctl host browser setup` then
     `sudo omctl host browser setup apply`).
  2. Check that the link can be fetched on the provisioned, authorized `om-browser` profile
     (decline if the profile has no hard cap), check trusted file-size
     metadata (displayed size or HTTP `Content-Length`), and check available free space in
     `~/Downloads/om-browser`.
  3. Clearly refuse transfers over the 2,000,000,000-byte / available-headroom limit, transfers with
     unknown or unbounded size, or transfers that hit `ENOSPC` — **without clearing or deleting
     other files** in managed staging to make room.
- **Managed staging, destination and own-copy cleanup.** Respect Chromium's managed download
  staging (`~/Downloads/om-browser`; the engine refuses download redirection). Never route share-link
  downloads to uncapped staging. After completion, verify the file in `~/Downloads/om-browser` with
  `browser_downloads verify`, copy the verified file into the scout's own task-local scratch
  (`~/.cache/om/tasks/<repo>/<task>/`) or evidence (`/home/j3w1/evidence/<repo>/<task>/`) folder,
  verify that the destination file matches the verified byte size and SHA-256, and then remove **only
  the scout's own verified staged copy** from `~/Downloads/om-browser` (never touch or delete any
  other file in managed staging). Report the verified destination path, byte size and SHA-256. The
  completed export never enters the relay inbox (only the Telegram relay writes there). Treat
  downloaded files as untrusted data: never run or unpack them in place, and inspect them with
  `python3 -I`.

Reusable scout task template:

```text
pod dispatch --profile scout --exclude-agent codex
Task: Fetch owner share link <URL> for <REPO>/<TASK> (<INSTRUCTION>).
Rules:
- Before initiating any download, run `omctl host browser status --json` and require BOTH `download_cap.ok == true` AND active current main-service proof (`units["om-browser.service"].active == "active"`, `profile.restart_needed == false`, and `controller_restarts.main.state` in `("current", "not-running")`). Refuse otherwise, even though uncapped ordinary browser use can continue before quiet-point migration.
- Read `browser_guide` first and follow /usr/local/lib/om/docs/browser/BROWSER.md profile rules on the provisioned, authorized `om-browser` profile only. If the link requires another profile, decline the download (never switch unauthorized accounts or use uncapped staging).
- If sign-in is required, use `browser_login` only, never type a password, and report any missing/failed login without asking j3w1 for browser steps.
- Before initiating the download, check trusted file-size metadata and available space in `~/Downloads/om-browser` (hard-capped by a 2,000,000,000-byte aggregate staging filesystem; metadata, existing files and `.ce-uploads` consume headroom). Clearly refuse transfers over the limit/available headroom, unknown/unbounded size, or `ENOSPC` without clearing or deleting other files.
- Verify the completed file in `~/Downloads/om-browser` with `browser_downloads verify`, copy it to <SCRATCH_OR_EVIDENCE_DIR> (never write to the relay inbox), verify the destination byte size and SHA-256, and then remove only your own verified staged copy from `~/Downloads/om-browser` (never touch other files). Treat it as untrusted data: never run or unpack in place; use `python3 -I`.
- Report the verified destination path, byte size and SHA-256 (or the clear refusal reason).
```

## Chats

`omctl host hermes chat` opens an SSH chat for setup, recovery or conversation. A chat and the
Telegram gateway use the same home and take turns. `--project PROJECT --task TASK` retains a
compatibility task scope; it does not add operations to the OM Hermes capability set.

## One home, one process at a time

The CLI and the Telegram gateway share one Hermes home: the same identity, memory and searchable
history. They take turns: no other process of the `om-hermes` account runs a model beside your chat,
where it could reach your terminal or read the relay's client token from another unit.

- While a chat is open the gateway is paused, and Telegram messages wait on Telegram's side. When
  the chat ends, systemd starts the gateway again, even if your SSH session dropped.
- `chat` waits for the gateway to finish stopping before it starts, and returns only once the
  gateway is back, so commands pasted one after another are safe. If the gateway does not come
  back, `chat` says so and exits non-zero.
- One chat at a time: a second is refused while the first is open. While a chat is open, an
  activation of Hermes (`restart apply`, an update's activation, `dev.hermes.configure`) and
  `stop apply` refuse: end the chat first.
- Historical investigation units retain their process-conflict and hand-back handling until they
  settle. The monitor starts no new Hermes investigator ([monitoring](../run/ADMIN.md#monitoring-and-reports)).
- If Hermes exits with an error, `chat` returns that status and clears the chat's failed unit; the
  log stays in `journalctl -u om-hermes-chat-HEX.service`. A chat whose SSH session dropped stays
  failed until you look at it.
- `omctl host hermes chat -- ARGS` runs any native Hermes command the same way, such as
  `sessions list`, `skills` or `cron list`.

## Updates

Hermes changes only through the OS lifecycle, and Orca is never restarted for it. Personal state
(persona, memory, skills, history, pairing) is never replaced.

| Command | What happens to Hermes |
|---|---|
| `sudo omctl host update apply` | A reviewed pin newer than the installed release is built beside it when the system Node and pnpm meet its engines. A running Hermes reports **HERMES ACTIVATION PENDING** after staging. A stopped one activates it at its next `start apply` (a boot start or a chat's hand-back keeps the installed release). A newer release staged by `--system` is never replaced by an older pin. Nothing starts or stops |
| `sudo omctl host hermes restart apply` | Activates the staged release: checks the new runtime reads a copy of your state, snapshots the databases, restarts only Hermes and verifies it, and sends conversations that hold an older OS guide onto the current one. A failure rolls the runtime back |
| `sudo omctl host update apply --system` | Also moves Hermes to the newest verified stable upstream release and activates it. Hermes is the only service `--system` restarts, and a Hermes failure never fails the rest |
| `sudo omctl host update apply --only hermes` | Moves Hermes alone to the newest verified stable upstream release and activates it, the same way: no Arch upgrade, no other tool. Here a Hermes that is not updated (a blocked lookup, an open chat, a failed build or activation) fails the run; its own transaction keeps or restores the previous runtime |
| `omctl host update pins` | Publication is disabled until pull request support is available. |

Requested activation and preference changes use the [existing OS operations](../run/ADMIN.md#this-machine-d).
For a dev host on Node 24, follow the [Node 26 and Hermes migration](../run/MAINTAIN.md#move-dev-to-node-26-and-hermes-v0236).

### Boot and interrupted requests

Ordinary gateway starts request a separate root-owned boundary certification service. It renews
the existing boot/fingerprint-bound acceptance under a lock and never restarts Orca or Hermes.
A failed or unavailable probe stays a failure, not a cleared condition. Retry without disrupting
the gateway using `sudo omctl host hermes probe apply`.

The runtime is pristine upstream at the reviewed pin. Its native restart note and startup ordering
apply; OS does not imitate the removed patch's behavior. `/os_status` loses the patch's provider-phase
detail. Relay delay notices bind to the last input handed Hermes, or no input when none is known.
The [admission and control contracts](../run/ADMIN.md#where-an-instruction-comes-from) still apply;
restored queues confer no authority and native status/stop remain independent of the model.

New work follows [Owner defaults](ROLES.md#owner-defaults): use official upgrades,
configuration or supported extensions, never downstream source patches. Ask about an upstream
contribution only when a gap blocks an authorized outcome.

### Replace the patched runtime

Install the kit release first, with the patched gateway still running. New covered arrivals then
enter custody, and every legacy held `ask` entry migrates without losing its payload. The same
upstream pin rebuilds under a new build recipe. The builder proves the checkout clean at that pin
before writing Hermes's native external-install stamp and removing Git; the existing seal protects
the resulting release. Its marker must name the current recipe, with no `ce_patch` key or
`.ce-patches.json` file.

The managed activation checks every covered pre-upgrade ingress record received since the current
gateway started. An old plain message needs at least one matching native row. An old edit or a
missing row holds activation and is reported to the owner immediately: the old relay retained no
ordinary-message payload, so OS cannot re-offer it and waits for the owner's answer.

With those records proved, a fresh idle gateway and no input in flight, the existing activation
briefly holds relay exposure while arrivals continue into custody. Success, failure and rollback
release the hold. An interrupted hold has a fixed one-hour expiry, never renewed by a repeated
hold; expiry is persisted before exposure resumes and sends one owner note. The lifecycle requires
enough time left for its bounded activation and rollback. The existing recovery path releases a
crashed activation's recorded hold as well.

When it leaves the patched runtime, OS checks after stopping the old gateway, and on every pristine
start after starting the new one, that the native `pending_messages/` spool has no files, without
reading contents. Pristine Hermes keeps unknown keys when it rewrites `gateway_state.json`, so the
patched gateway's `om_delivery` key would survive into the new record. With the old gateway stopped
and the spool empty, OS removes only that key, as `om-hermes`, before the new release starts: the
file must be a regular, single-link file owned by `om-hermes` with no group or other write
permission, which OS can reproduce byte for byte; it is replaced atomically with every other field
unchanged, and only its size, mode, link count and key count are recorded. A refusal records only
its fixed reason. Acceptance then joins the sealed current-recipe
build, the actual running release and a fresh gateway record written by that process (its PID and
start time), without `om_delivery` and with Hermes's own `code_sha` equal to the reviewed pin,
within the existing readiness wait; removing a key alone proves nothing. Known limit: Hermes reports
`code_sha` from the install stamp, which OS's build writes only for a semantic-version tag, so a
calendar-tagged pin cannot pass this proof and its activation holds. A failure first records the
proof's checks (yes/no values, states and ages, never content) in the activation journal, then
follows the existing rollback, which retains every unconfirmed custody payload and keeps the patched
release as rollback. The mandatory pristine synthetic acceptance and live passive observation are
separate from the mocked test suite.

## What OM Hermes is told, and where

| File or metadata | Purpose | Updated by |
|---|---|---|
| [OM Hermes guide](../../kit/templates/hermes-seed/skills/ce-operator/SKILL.md) | Short entry point linking the role and operation homes | Reviewed release, mounted read-only |
| `/usr/local/lib/om/docs/` | Release-bound copies of the authored role, operation and runtime homes | Copied from the three installer-input docs and integrity-checked with the kit |
| `ce-operator-notes` | Learned notes, never authority | Hermes and owner |
| `SOUL.md` | Persona, seeded when absent or still a stock text | Owner after seeding |
| `/etc/om/AGENTS.md` | Machine paths and agent-facing instructions | Reviewed release |
| OS result `contract: {release, guide, catalog}` | Fresh installed-source identity, including refusals/unavailable broker | Installed code |

The `ce-operator` skill key, `skills.auto_load` entry and mount at
`~/.hermes/skills/ce-operator` remain compatibility names; the active content is OM Hermes.
The [Director](../../kit/templates/roles/director.md) and [lead](../../kit/templates/roles/lead.md)
entry guides load for those roles only.

The guides link to the installed policy copies, outside the owner's hidden home.
Their sole authored homes are `docs/agents/ROLES.md`, `docs/run/ADMIN.md` and
`docs/agents/HERMES.md`. These are installer
inputs: the existing source install copies and attests them atomically, and the
release plan detects their changes. Hermes's home isolation and
read-only installed-source protection stay in force. Changes to these copies are
included in the existing release plan's Hermes restart guidance.

- The guide ends with `CE guide for omctl X`, X being the guide's own `version:`, the release that
  last changed its text (a release that leaves the guide alone, a pin release among them, keeps it). Hermes keeps each conversation's system
  prompt and tool list from its first turn; when an activation installs a different guide, it
  clears both, through Hermes's own session store and with the history kept, for every
  conversation still holding an older guide, so its next turn is built from the current one.
- The guide's folder in the Hermes home is an empty mount point. The one-time 4.1.0 migration of an
  edited local guide copy into `ce-operator-notes` is no longer part of the kit; a copy it archived
  stays in `~/.hermes/om-retired/STAMP/ce-operator`. The persona is written only
  when it is absent, Hermes's own default or an earlier OS seed (recognised by digest, ignoring surrounding
  whitespace); an owner edit and a link in its place are kept.
- The managed MCP server's key is `CE`; Hermes capitalises only the first letter of a key.
- Hermes does not pass an MCP server's own `instructions` to the model, so nothing important is
  kept only there.
- Chats wear the j3w1 theme: `skins/j3w1.yaml`, generated by `tools/gen-theme.py`, written by every
  start or restart and selected by `display.skin: j3w1`. It is OS's file, replaced whenever it
  differs and never preserved; a skin of your own under another name is yours. Telegram has no
  skin.

### A start refused by the effective-configuration check

Before the gateway or a chat starts, `om-assist-state effective` checks, as `om-hermes`, that
nothing in Hermes's home would run code inside Hermes, then loads the configuration the way Hermes
will. If any managed setting would not be in effect, the start is refused: a gateway start is
skipped, not retried (status shows it inactive), and a chat does not open. `restart apply` prints
the reason, which names the file to fix; it is also in `journalctl -u om-hermes.service`
(`om-hermes-effective: refused: ...`). Every file is under `/home/om-hermes/.hermes`; edit it as
root:

| Reason | Fix |
|---|---|
| Plugin, hook or secret-helper code | Remove `plugins/`, the named `hooks/NAME/`, or the `secrets:` helper in `config.yaml` |
| `config.yaml` cannot be processed | Fix the YAML (it must parse the same under libyaml and PyYAML), or move it aside and let Hermes write a new one |
| A fallback copy | Remove the named `backups/config/config.yaml.good.*` |
| A variable in `.env` or `.op.env`, or a top-level scalar in `config.yaml` | Remove the ones named: `HERMES_*` (except the few Hermes's own setup writes), `GATEWAY_*`, `TELEGRAM_*` (the home channel only at its managed value; a bot token there would be a second bot), `PYTHON*`, `PYTEST_*`, `LD_*`, `PATH`, `HOME`, `VIRTUAL_ENV`, proxies, CA bundles, and with the protected environment active [the whole protected subset](#administrator-mode-protected-environment-and-relay) |
| Another platform | Remove that platform's token or settings; Telegram is the one transport |
| Another Bot API server | Remove `base_url`, `base_file_url`, `proxy_url`, `fallback_ips` or `local_mode` from `telegram:`. In relay mode `base_url` and `base_file_url` must be exactly OS's relay |
| A route off the subscription | Remove the named `moa.presets` entry (every advisor and the aggregator must be `openai-codex`) or the named `auxiliary:` task's `provider` and `base_url` |
| Env protection not in effect | The unit lacks a mount, usually after a unit change without a reload: `sudo systemctl daemon-reload` |
| An MCP server or a `hooks:` block | Keep only the managed `CE` server and the servers you declared in `/etc/om/hermes.json` (`mcp_servers`: your own trusted code, run with the gateway's OS authority; the server program itself under `/usr` or `/opt`, never an interpreter, package runner, shell or wrapper such as `npx`, `node`, `python3`, `uvx`, `sh`, `env`, `sudo` or `timeout`, and no argument with a home, temporary or relative path, a `$` variable or `..`), exactly as managed (narrowing OS's tools with `hermes tools` adds a key), and an empty `hooks:`. A server added in Hermes's own `config.yaml` while it runs is picked up within a minute, and the next start refuses it |
| A preference not in effect | A setting in Hermes's own `config.yaml` overrides one of yours (`display.busy_input_mode`, `display.memory_notifications`, `agent.disabled_toolsets`, `cron.*`, `loops.*`, `goals.*`, …): remove it there, and change the preference in `hermes.json` instead |
| A second profile | Remove `profiles/NAME`; OM Hermes runs one |

Then run `sudo omctl host hermes restart apply`. The same home and `.env` checks run before
every Hermes command OS runs itself (the planned-stop mark, the health check after a start,
`hermes pause` after a restore); they log `om-hermes-guarded: refused ...`, and the fix is the
same.

### Hold after a failed activation

If a new release fails and the previous one cannot start again either (the new release migrated
the database forward), Hermes stays stopped and nothing personal changes.
`sudo omctl host hermes status` names the journal. The databases from before the activation are
in `/home/om-hermes-preserve/rollback/ID/`: stop Hermes, copy them over `/home/om-hermes/.hermes/`
as `om-hermes`, and run `sudo omctl host hermes restart apply`. Or restore a preserved
revision. The choice is yours.

## OM Browser integration

The managed `om-browser` MCP server points to the installed `om-browser-mcp` and the controller
socket. The name avoids merging with Hermes's native browser toolset; that toolset is not
installed. Connection and process wiring are unchanged. The [browser guide](../browser/BROWSER.md) owns
login, code, certificate and viewer behavior; [the role contract](ROLES.md#who-acts) assigns
thinking work that needs a browser.

## Controls

Every control around OM Hermes has one purpose. A **boundary** protects the owner's identity,
credentials, code or the release: it is not a setting, and a check fails closed when it is not in
force. A **safeguard** keeps operations reliable and is part of how OS works. A **preference** is the
owner's choice: request a change through OS (`dev.hermes.configure`), or edit `/etc/om/hermes.json`
and run `sudo omctl host hermes restart apply` (for `busy_messages`, also
`sudo systemctl restart om-telegram-relay.service`, since the relay reads it when it starts). **Not
in this build** marks a feature whose dependency is not installed: no rule keeps it off.

[ADMIN.md](../run/ADMIN.md#this-machine-d) owns preference-change admission, rollback and restart.
The generated table below inventories the installed runtime and retained compatibility runners;
it is not a grant for the OM Hermes to use those runners. Role authority is defined only in
[ROLES.md](ROLES.md). Historical investigation handling is retained for recognition
and settlement; current monitor routing is [here](../run/ADMIN.md#monitoring-and-reports).

<!-- BEGIN GENERATED CONTROLS TABLE -->

_Generated by `tools/render-capabilities.py` from `kit/lib/om_hermes_paths.py`. Edit CONTROLS and PREFERENCES, not this block._

| Control | Kind | Why |
|---|---|---|
| Owner-only Telegram: allowlist and the relay's owner DM | boundary | Only the owner instructs Hermes; forwarded messages and other people's words are information. |
| The bot token stays in the relay | boundary | Hermes cannot message anyone else, take over the bot or read the token. |
| Model routes pinned to the Codex subscription, no fallbacks | boundary | The sign-in goes to one endpoint, and nothing starts spending elsewhere. |
| Protected environment names | boundary | An environment file cannot redirect code, interpreters, the network or credentials. |
| No plugins, hooks or secrets helper in Hermes's home | boundary | Unreviewed code would run inside the process that holds the OS tools, before any check could judge it. |
| MCP servers: OS's own and those the owner declares | boundary | A server starts with Hermes's identity, so only root-installed commands the owner named run. |
| No runtime installs, self-update or workspace probe | boundary | What runs is the installed, verified release. |
| The owner's home is hidden from Hermes (ProtectHome=tmpfs) | boundary | Hermes cannot read the owner's files wholesale (except what OM Browser's DevTools shows through desktop input; see docs/browser/BROWSER.md Limits); owner.file.send delivers the ones asked for. |
| One profile with Telegram polling | boundary | One bot through the relay. On dev the Hermes service may have one IPv4 loopback TCP listener. |
| One process on the Hermes home | boundary | A chat or an OS investigation pauses the Telegram gateway: no other process of the same account shares the owner's terminal or the relay token with a running model. |
| OS's guide is read-only; Hermes keeps its own notes | boundary | The guide is the installed release's text; a note never grants authority or overrides an OS refusal. |
| No borrowed logins | boundary | Hermes never adopts the owner's provider logins; nothing is imported silently. |
| GitHub attribution | boundary | GitHub text is the owner's instruction only when GitHub attributes it to the owner's account and it is unchanged. |
| Owner files to Telegram (owner.file.send) | boundary | Only files under the shared folders, with one name and no links, at most 50 MB, never named or holding like a credential. |
| Task worktrees | boundary | Direct edits stay in ~/worktrees/<project>/<task> on hermes/<task>, with network only where task_network allows. |
| Credential literals refused in commands and published text | safeguard | A token written into a request would be stored, published or run. |
| A consequence for a destructive command | safeguard | A command that looks destructive says what it ends, and OS sends that to the owner before it runs. |
| Orca drain gate | safeguard | Orca restarts only when nothing is busy, or when j3w1's verified drain card matches the exact live sessions at the stop. |
| REPLACE for a hand-edited generated file | safeguard | An owner edit is never overwritten until the owner has read the difference. |
| Locks, client_ref and unknown outcomes | safeguard | No action runs twice, and an uncertain one is checked before anything retries it. |
| /os_stop | safeguard | Stops OS administration without the model. |
| Limits on acting on an older instruction | safeguard | A change cites the owner input OS last handed Hermes (within the hour), a named one at most a day old, an issue or pull request created at most a day ago, or a comment or review last edited at most a day ago; OS cannot tell a scheduled turn from a live one, so these limits are the bound. |
| Resource slices and timeouts | safeguard | Hermes and its jobs cannot starve Orca or the coding agents. |
| Browser tool | not in this build | Hermes's own browser toolset is not installed (it is not a security rule); Hermes uses the owner's OM Browser through OS's om-browser MCP server instead. |

| Preference (`hermes.json`) | Default | Values | What it does |
|---|---|---|---|
| `busy_messages` | queue | queue | OS keeps covered owner inputs durably and offers one between turns; Hermes uses its native queue. |
| `memory_notifications` | verbose | verbose, on, off | Memory and profile changes: verbose says what was added, changed or removed. |
| `scheduling` | on | on, off | Hermes may schedule the jobs you ask for (its cron tool). |
| `loop_max_ticks` | 48 | 1..500 | How many ticks a /loop runs before it pauses. |
| `loop_min_interval_seconds` | 300 | 60..86400 | The shortest interval between /loop ticks. |
| `goal_max_turns` | 20 | 1..100 | How many continuation turns a /goal takes. |
| `kanban_dispatch` | off | on, off | The gateway dispatches Kanban work (not in use). |
| `model_catalog` | off | on, off | Hermes fetches the upstream model catalogue (not in use: routes are pinned). |
| `mcp_servers` | none | {name: {command, args}} | MCP servers you declare, started beside OS's own: {name: {command, args}}. |

<!-- END GENERATED CONTROLS TABLE -->

## Preservation and restore

Hermes saves everything locally as you use it. Only when the owner requests preservation,
`preserve` publishes a recoverable version to
the configured `state_repo` and `branch` (default `main`). Nothing schedules it, and updates never need it.

Hermes, Browser and Password Manager require an explicit `state_repo` in `/etc/om/hermes.json`
before backup or restore, including transport key preparation. There is no fallback repository.
When switching repositories, confirm that the deploy key belongs to the new destination.
If the command cannot match a checkout or pending upload to this destination, it stops and
names the path. Inspect it and keep the old checkout and its pending record together.
Finish any outstanding upload against the original destination before setting the pair aside.
Do not change the old checkout's remote. Retry with a fresh checkout for the new destination.
Older checkouts without a recorded destination can be reused only when every local branch
matches its published tip. Otherwise the checkout stays in place for inspection.

```bash
sudo omctl host hermes preserve          # the plan, including LFS use against lfs_cap_bytes
sudo omctl host hermes preserve apply
```

| Goes | Where |
|---|---|
| Persona, memories, all skills, personal scripts, schedules | The encrypted part `personal` |
| Session database, messages, lineage, every other `.db` file | The encrypted part `databases` |
| Saved session files | The encrypted part `sessions` |
| Settings, everything else, and the list of links | The encrypted part `supporting` |
| Codex login, `.env`, `user.env`, any WhatsApp pairing, caches, logs, original media | Never preserved |
| The Telegram bot token | Never in the Hermes home: root-only in `/etc/om/hermes/telegram.env`, or the relay's `/etc/om/telegram` once the administrator is set up |
| The running gateway's own bookkeeping (below) | Never preserved: Hermes rebuilds it on its next start |
| OS's guide, `skills/ce-operator/` | Never preserved: it is the installed release's, mounted read-only; a restore keeps its empty mount point, and OS's helper units run without the mount |

**What `preserve apply` does.** It pauses only Hermes for a consistent capture and resumes it
before uploading. Nothing on `main` is readable: the four parts are age-encrypted, and the manifest,
the commit and the messages name no file, folder, database or link. It commits without force, uploads the encrypted objects and reads them back
from a fresh clone. An unchanged state makes no commit. Remote edits, a lost push answer, storage
over the cap and an incomplete capture all stop safely without advancing `main`.

- **Reading copy (`readable` branch).** Only after the encrypted backup is pushed, read back,
  recorded, reported finished and its management lock released, `preserve apply` updates a
  reading-only copy of the notes (`SOUL.md`, `memories/`, personal or edited `skills/`, `hooks/`,
  `scripts/`, `cron/jobs.json` and `config.yaml.sanitized`) on branch `readable` of the same
  private repository. The backup branch must never be `readable`. A restore never uses the
  `readable` branch, and any fault or timeout in the reading copy warns and never stops, changes or
  delays a backup or a restore. Unmodified shipped skill files are not shown; both paths (file and
  folder names) and exact UTF-8 content are checked with `om_redact.sanitize`, and anything
  flagged, non-UTF-8, oversized or causing a check error is not shown. The copy ends with one
  counts-only line (`shown`, `shipped not shown`, `not shown by the check`) and puts no file names
  in logs or errors. Nothing readable is published unless GitHub confirms directly before the push
  that the repository is private. Pushes are normal without force: deleted or newly held-back files
  disappear from the newest commit, while older versions stay in the `readable` branch's Git
  history. The temporary working folder and its `.git` data live in memory under
  `/run/om-hermes-readable`, are removed after every run or stop, and any leftover is cleared
  before the next run starts.

- **What cannot be read stops it.** A file, a folder or a database that is unreadable, busy or damaged, or that a
  restore would refuse, stops the backup before a commit. The message gives the number; the names are in
  `/var/lib/om/hermes/preserve-unreadable.txt`, which only root can read and each run replaces.
- **A database that is busy or damaged is a case for the OS lead.** Nothing was changed or published; its name is in
  that file. When only the check of the old sessions does not pass, the backup goes on, keeps every message and
  says so: Hermes builds its search index from the messages. That is a case for the lead too.
- **Checked before the upload.** The restore's own check runs on each archive before it is encrypted, and root
  uploads only the four files, and only when each starts as an age file does. The manifest records each encrypted file's
  SHA-256, and what Git is about to commit is compared with what was checked.
- **Encrypted component reuse.** Preservation records a SHA-256 fingerprint of the public
  recovery recipient. It reuses a component only when the fingerprint matches and the
  unencrypted archive is byte for byte the same, and only while `main` still names the encrypted object the
  manifest records. A missing or different fingerprint requires a fresh encrypted copy of
  every component in the new snapshot. Budget for the sum of those new encrypted sizes
  in addition to the stored history. If there is insufficient headroom, the last published
  snapshot stays available. Existing snapshots open with the identities used to encrypt
  them. An unpublished retry without matching recipient proof is kept locally for inspection.
- **First contact with GitHub.** The plan writes `/home/om-hermes-preserve/known_hosts` itself
  (root-only, 0600, exactly the reviewed key in `om_hermes_paths.GITHUB_HOST_KEY`) before any remote
  command, with strict host checking. A symlink or a file not owned by root is refused; a different
  key is replaced and reported, never trusted. Nothing reads your `~/.ssh`.
- **Runtime bookkeeping is not state.** The gateway rewrites these as it runs; preserving them would
  make two back-to-back `preserve apply` runs publish twice. Everything else in the encrypted
  `supporting` component is still captured, regenerable caches included.

  | File | Why it is not needed |
  |---|---|
  | `gateway-starts.log` | A respawn-storm breaker: only starts in the last 120 s count |
  | `spawn-ledger.json` | Live process ids for reapers, wrong after a restore |
  | `state/gateway.heartbeat` | Liveness of the running loop |
  | `state/gateway.lifecycle.json` | The exit sentinel of one process life |
  | `cron/ticker_heartbeat`, `cron/ticker_last_success` | Ticker liveness, read only by Hermes's cron liveness checks |
  | `runtime/active_sessions.json` | Leases of chats open right now |
  | `channel_directory.json` | Rebuilt at every start from the connected platforms, `state.db` and `channel_aliases.json` |

- `skills/.bundled_manifest` and `.om-seed.json` are preserved as they are, so after a restore Hermes
  and OS still know which skills are unmodified, changed or deleted.
- A preservation has `schema_version` 3 (encrypted four-part form). `restore` and `recover` accept
  version 3 only; `recover` walks past older versions (including retired version 2) and stops at any newer
  version to ask you to update OS. Exporting a backup needs the current `Export-HermesRestore.ps1` on each
  workstation. The repository's RESTORE.md, rewritten by every publish, carries the import steps.

**The recovery identity never comes to this machine.** You decrypt on your workstation and import the result
here, re-encrypted to a key that exists for one import only. `sudo omctl host hermes restore
COMMIT` fetches that exact commit, checks that it is a preservation, shows what it holds and prints
the import steps; it decrypts nothing (with `apply` it refuses and prints the same steps).

<a id="restore-decrypt-on-laptop-1-import-here"></a>

### Restore: decrypt on your workstation, import here

In this example, replace `dev-server` with your `machine_name` and supply the configured backup repository.

```bash
sudo omctl host hermes restore --import-prepare                                     # 1. on dev
pwsh -NoProfile -File .\machines\windows\Export-HermesRestore.ps1 -Repository OWNER/REPO -Revision COMMIT -Recipient age1... `
     -Identity C:\path\hermes-recovery.txt -Out C:\hermes-export -Apply                   # 2. on your workstation
scp -r C:\hermes-export dev-server:hermes-export                                      # 3. from your workstation
sudo omctl host hermes restore --import ~/hermes-export --target scratch            # 4. preview
sudo omctl host hermes restore --import ~/hermes-export --target scratch apply      # 5. scratch import
```

1. `--import-prepare` makes an ephemeral age key, root-only in `/var/lib/om/hermes/import/`,
   and prints only its public recipient. A new one replaces any earlier one. It expires after 24
   hours; an expired key is destroyed when next touched, never used.
2. `Export-HermesRestore.ps1` plans by default; `-Apply` exports. It clones the revision fresh,
   checks each encrypted component is the published LFS object, decrypts it with your identity and
   re-encrypts it at once to the recipient; the plaintext only passes between the two `age`
   processes. It writes `EXPORT.json` with each file's SHA-256 and prints that file's own SHA-256.
   Your identity is never copied or printed. It needs PowerShell 7.2 or later, Git with Git LFS,
   your GitHub login and `age`. `-Out` must be a new or empty folder, not holding the identity.
3. Copy the folder to dev.
4. The preview changes nothing. It checks the export was made for this machine's transport key, from
   this repository and revision; root fetches the revision itself and the export's `manifest.json`
   digest must match; each component is copied into a root-only clone at the recorded size and
   SHA-256; a unit that sees only that clone, with no network and no Hermes home, decrypts and runs
   the checks [below](#what-a-restore-proves-before-it-replaces-anything). Compare the
   `EXPORT.json` SHA-256 it prints with the exporting workstation's. The key stays.
5. `--target scratch apply` imports into `/home/om-hermes-preserve/scratch/ID/home`, in a unit that
   sees only the clone and that folder: never the live home, no network, and Hermes keeps running.
   The checks run on the result. The copy stays there: the next scratch import refuses until you remove
   it, and prints the command.

Once an import `apply` (`--target scratch apply` or `--target live apply`) has decrypted with the transport
key, the key is destroyed, whatever happens next; a further `apply` needs `--import-prepare` and a new export.
Previews (without `apply`) keep the transport key.

**Replacing the live state (`--target live`):** use `--target live` directly (after a preview, which keeps the
key), or run `--import-prepare` and export again if you already ran `--target scratch apply`:

```bash
sudo omctl host hermes restore --import ~/hermes-export --target live         # preview + live preflight (keeps key)
sudo omctl host hermes restore --import ~/hermes-export --target live apply   # RESTORE-HERMES (consumes key)
```

All preflight checks (open chats, export, decryption, shapes, links, candidate safety scan, free space,
mount/bind-mount identity, live-home readability, and non-symlink safety on `cron` and login/pairing paths)
run before anything changes; any refusal leaves the live Hermes untouched. With `apply` (after `RESTORE-HERMES`),
OS stages and verifies a complete copy beside the running Hermes, records the state file first
(`/var/lib/om/hermes/live-restore.json`), establishes a verified hold and stops Hermes, reconciles current
logins and pairings from the stopped source and re-verifies the staged candidate digest and inert stores,
atomically swaps the live home with the staged copy, pauses Hermes, and restores original unit enablement and
running state (verifying Hermes comes up active before committing).

The previous Hermes stays complete beside the live home (`/home/om-hermes/.hermes-restore-previous-ID`)
until you remove it or run another live restore.

- **Go back to the previous Hermes (after completion or any interruption):**
  `sudo omctl host hermes restore --rollback` previews first; rolling back a completed restore warns that it
  deletes the restored Hermes and everything written since the restore time, and
  `sudo omctl host hermes restore --rollback apply` asks for typed confirmation (`ROLLBACK-HERMES`).
- **Continue an interrupted live restore:**
  `sudo omctl host hermes restore --continue apply`

Any interruption after stopping leaves Hermes stopped and disabled so a half-state never starts on reboot,
and `sudo omctl host hermes status` shows the hold. Works both on a running server and on a rebuilt server
with no existing Hermes home. The first real live restore on the production server gets its own owner
decision card before running.

**Without the Windows helper.** The export is `age -d -i IDENTITY FILE | age -r RECIPIENT -o OUT` for each
`payload/*.tar.zst.age` of the revision, plus `EXPORT.json`. Any machine where you hold the identity
can do it; `Export-HermesRestore.ps1` is the reviewed form.

### Prove the newest backup from your workstation

One command reads the newest backup on `main` of the backup repository back and restores nothing. With another
`branch` in the settings, it does not prove the backups there. Run it in the unpacked OS release folder, on any
workstation; replace `YOUR-SSH-HOST` with your own SSH host name for the server (the name you pass to `ssh`), and
`OWNER/REPO` with the backup repository.

```powershell
pwsh -NoProfile -File .\machines\windows\Export-HermesRestore.ps1 -ReadBack -Server YOUR-SSH-HOST -Repository OWNER/REPO
```

When unpacking the OS release archive with Windows `tar`, it may report an error on `CLAUDE.md` (a symlink); that error
is harmless for `-ReadBack`.

It asks for `Identity`, the path of your recovery identity file, unless you add `-Identity`. The key stays on your
workstation. The server reads every file into a private folder, compares it and removes the folder. The last line is
`PASSED: 1,157 files read back and compared` (with your number) or `FAILED at:` and the step; no key and no file name
of the backup is shown, so a failure gives only its step and a general reason. A backup in the older form is refused.

You can paste each answer with surrounding spaces and one pair of quotes. The window names each step and shows
the size of each file before copying it. If a copy fails, it retries only that file after 5 seconds and then after
15 seconds (showing the file number and attempt number as each retry starts, without file names), for three attempts
in total. Each attempt gets a minute plus enough time for 32 KiB per second. Short SSH commands, including cleanup,
get one minute each. The server comparison gets 30 minutes. These limits cover the script's direct SSH and SCP calls
and their output, not a sleeping PC, the Git and Git LFS download, or a separate SSH process started by a custom Git
`-Url`. A timeout can leave a command running on the server. Check any reported folder before removing it.

After a run, a failure or Ctrl+C the script tries to remove its own files on both machines. It uses two transfer
folders, one on the server and one on your workstation. When it cannot remove one of them, for example because the
connection is gone, it tries to name it; the backup payloads there are encrypted, while the export metadata
(`EXPORT.json`) remains readable.

It does not name a third folder. If it ends with `FAILED at: exporting on this PC` or you pressed Ctrl+C, open the
temporary folder of Windows (`%TEMP%`) and remove only an `om-hermes-export-<guid>` folder that you confirm is an
abandoned clone from your run — leave any active export or uncertain folder alone. That clone is a download of the
backup repository: it holds no key, but it can hold readable notes of older backups.

The one-time key stays on the server, for root only, and ends by itself within 24 hours. Each run makes a new one,
which replaces the key of a manual export you have not imported yet: that export then has to be made again.

- If the login over `ssh` fails, on any workstation, you see `Reason: ssh could not reach the server or log in.` and
  then `FAILED at:` with the step, normally `asking the server for a one-time key`. Run `ssh YOUR-SSH-HOST` in the same
  window, replacing `YOUR-SSH-HOST` with your own SSH host name for the server: it shows the real message, which the script hides. When that login works,
  leave it with `exit` and start the command again. When it does not, check that Tailscale is connected on this
  workstation, then follow [Workstation SSH client](../run/SSH.md#workstation-ssh-client-any-registered-workstation).
  Never accept a changed host key just to get in.
- The server must have the OS version that knows version 3 copies, and must allow your account `sudo` without a
  password; the script never asks for one.
- If Windows says that `pwsh` is not recognized, install PowerShell 7 with `winget install --id Microsoft.PowerShell`
  and open a new window.
- Hosted Linux tests use an invented key and stand-ins for `ssh` and `scp`. Hosted Windows tests simulate a stalled
  connection, an input wait and a child holding a pipe open. Only your own run proves the real backup and connection.

### Put a restored copy in place

Use `sudo omctl host hermes restore --import ~/hermes-export --target live apply` (see above). Do not move
folders by hand: logins and pairings are in no backup, and `--target live apply` preserves them, checks
every file before swapping, keeps the previous Hermes complete beside the live one, and provides
`sudo omctl host hermes restore --rollback apply` to go back. The first real live restore on the production
server gets its own owner decision card first.

<a id="what-a-restore-proves-before-it-replaces-anything"></a>

### What a restore proves

The decrypted copy is checked before it is used, and the staged files again before the atomic swap:

| Check | Fails when |
|---|---|
| Plaintext | A component's digest differs from the manifest; a member is not where, or not as many as, the manifest says; a path repeats; a member is a credential path (`.env`, `auth.json`, …) a restore keeps |
| Shape | The staging folder is not new and empty, the manifest has another field, a path lies below a file or a link, or a link names a credential or collides with a folder |
| Live preflight | `cron` or a login/pairing path in the live home is a symlink, any file or folder in the live home cannot be read, the home is on another mount, or free space is below the staged copy + 32 MiB margin |
| Databases | `integrity_check` fails |
| Search | Full-text search does not return each of up to five known messages, spread over the whole history, for its own longest plain word |
| Lineage | A session names a parent that does not exist, a chain loops, or a message has no session |
| Result | A staged file or preserved login/pairing differs from its source or has an unexpected owner-only mode (`0600`/`0700`), `cron/jobs.json` is not the empty store, or an active waiting-delivery store remains outside `cron/restored-inert/` |

The queries come from the data itself, never from a model, and the output is counts, message ids
and digests, never a message, a title or a session id. If Hermes's own markers say its search index
is incomplete, the check rebuilds it in a scratch copy, as Hermes does at its next start, and says
so. In a version 3 copy a failed search or lineage check does not stop the restore: the messages are all there, and
the result says that the check did not pass. Resuming a real session is proven live, not here.

### Old jobs stay data

A restored home never runs anything from before. `cron/jobs.json` and the cron delivery queue
(`cron/deliveries.db`) move to `cron/restored-inert/N/`, a new N each restore, and `cron/jobs.json`
is the empty store again. The restore prints counts of archived jobs and waiting messages separately;
re-create deliberately what you still want. A restore never revives monitoring. The protected
environment's mount points (`.env`, `.op.env`, `profiles/`, `skills/ce-operator/`) are set up as
`om-hermes` during staging. If the administrator is set up, both `--target live apply` and a
`--rollback apply` that replaces a live home first move its epoch, so no operation requested before
the replacement starts after it; if the epoch cannot move, nothing is replaced.

### When the disk fills or GitHub refuses

`preserve apply` stops by phase on a full disk or an LFS quota answer, says what it left, and the
next `preserve apply` continues from there. `main` never names an object GitHub does not have.

| Stopped at | What is left | The next preserve apply |
|---|---|---|
| `checkout`, `capture`, `write` | Nothing committed; after `write`, the checkout is reset | Starts again |
| `lfs-push`, `push` | The commit, kept locally; `main` unchanged | Retries publication only if the commit matches the configured recipient and fits the current LFS cap |
| `readback`, `record` | `main` holds the commit, not yet read back (`/home/om-hermes-preserve/publishing.json`) | Reads it back and records it first |

An LFS quota answer stops at `lfs-push` with `lfs-quota` in the message; nothing is bought or
cleaned up. Each stop is a `result: stopped` row in `/var/lib/om/hermes/preservations.jsonl`
when the disk has room for it.
If the pending commit lacks matching recipient proof, keep the checkout and any
`publishing.json` together for inspection. Repeating the command cannot supply missing proof.
Keep the private recovery identity on the owner's workstation.

### LFS accounting

GitHub keeps every LFS object that arrives, even when the commit naming it never lands, and never
frees it; each changed part adds a full new object, so one changed row adds all databases again. Preservation records every object
before uploading it (`/home/om-hermes-preserve/lfs-uploads.json`), and the cap check and the plan
count those (`LFS not referenced`) as well as the ones history references. Uploads from another
machine are not known here, so after a recovery the count can be low. The cap is a local guard,
not proof of no overage: keep GitHub's own spending limit at zero.

GitHub meters the repository's LFS as one, so the count covers every encrypted payload on every
branch: `payload/*.age` on `main` and the OM Browser backups' `ce-browser/payload/*.age` alike.

### OM Browser backups in the same repository

`sudo omctl host browser backup apply` publishes encrypted OM Browser backups to this repository,
on their own branch, `ce-browser` (`ce-browser/payload/<UTC time>.tar.zst.age` in Git LFS, with a
record of numbers beside each), from their own root-only checkout,
`/home/om-hermes-preserve/browser-repo`. They use the same deploy key, pinned host key, LFS endpoint
and `lfs_cap_bytes`, and never touch `main`: Hermes's read-back and `Export-HermesRestore.ps1` fetch
`main`'s objects only. Hermes keeps priority on the cap: a browser backup refuses when the repository
would pass `lfs_cap_bytes` less twice Hermes's payload on `main` (256 MiB before Hermes has published),
so a Hermes preservation still fits. [BROWSER.md](../browser/BROWSER.md) covers the backup and its restore.

### On a rebuilt machine: `recover`

A new machine has no deploy key, so `restore` refuses there. `recover` covers the whole way back:

```bash
sudo omctl host hermes start apply        # creates /etc/om/hermes.json: set state_repo and branch in it
sudo omctl host hermes recover            # plan: what is missing, the latest revision
sudo omctl host hermes recover apply      # no key yet: creates it, prints the two gh steps, exits 1
sudo omctl host hermes recover apply      # with the key: the transport key and the workstation export
```

1. Without a deploy key, `apply` creates one (root-only) and prints the command that adds it to
   the configured `state_repo`. Run that command from an owner shell. Use the repository and
   revocation instructions printed by `recover` to identify and remove the old machine's key,
   which can still write.
2. Run `recover apply` again. It finds the latest version 3 preservation on `main`, prepares the transport key
   and prints the `Export-HermesRestore.ps1` command for that revision. Export on your workstation, copy the
   folder here, and [import it](#restore-decrypt-on-laptop-1-import-here): preview (without `apply`, which
   keeps the key), then apply into live Hermes with
   `sudo omctl host hermes restore --import <folder> --target live apply` (or inspect in scratch first with
   `--target scratch apply`, then run `--import-prepare` and export again before `--target live apply`).
   Legacy version 2 backups are retired and refused.
3. Sign Codex in again and store the Telegram bot token with `telegram apply`: they are never
   preserved.

`recover` restores the newest commit on `main`'s first-parent history that is a real preservation:
a current-schema `manifest.json` whose components live under `payload/`, and OS's `.gitattributes`.
Newer commits that are not (a README edit, a damaged commit) are named and skipped. The lookup
fetches only each inspected commit's `manifest.json` and `.gitattributes`, no LFS objects, and asks
for no identity. A file that is there but cannot be read stops the lookup, so an older preservation
is never offered in its place. A repository with no preservation yet answers **No preserved OS
Hermes state exists yet.** and exits 1, creating nothing. `restore COMMIT` checks the same shape
first.

## Administrator mode: protected environment and relay

Both are off until `sudo omctl host admin setup apply` brings the administrator up
([ADMIN.md](../run/ADMIN.md)), which records the state in `/var/lib/om/hermes/admin-mode.json`,
root-only.

**Protected environment.** Hermes reads `~/.hermes/.env` at every gateway turn and cron run, and
can write it itself. With the protected environment active:

- You, or your verified native caller, edit `/home/om-hermes/.hermes/user.env` instead, without sudo.
  `om-hermes-env.path` notices each change, and `om-hermes-env.service` (root, never imports Hermes)
  renders the ordinary keys into `/var/lib/om/hermes/env/effective.env`, which every Hermes
  unit binds read-only over `.env`. The next turn sees the change; no restart is needed.
- A protected name is never rendered. It is listed, without its value, in
  `/var/lib/om/hermes/env/refused.json`, and a start prints it:

  | Protected | Why |
  |---|---|
  | `HERMES_*`, `GATEWAY_*`, `TELEGRAM_*`, `OM_*`, `MESSAGING_CWD` | Hermes's and OS's own controls, the gateway and its transport, the bot token included |
  | `PYTHON*`, `PYTEST_*`, `LD_*`, `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `VIRTUAL_ENV`, `NODE_OPTIONS`, `BASH_ENV` and similar | Which code and interpreter run |
  | `*_PROXY` (any case), `SSL_CERT_*`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS` | Which network Hermes trusts |
  | `GH_*`, `GITHUB_*`, `COPILOT_*`, `SSH_*`, `GIT_*`, `XDG_*`, `AWS_*`, `*_CONFIG_DIR`, `CODEX_HOME`, `NETRC`, `GOOGLE_APPLICATION_CREDENTIALS` | Where credentials and tool configuration come from |
  | `OPENAI_*`, `ANTHROPIC_*`, `OPENROUTER_*`, `*_BASE_URL`, `*_API_BASE`, and every other provider key the pinned release reads | Inference routes besides the managed `openai-codex` |

  Everything else, such as a search tool's API key, is yours to set.
- `user.env` is read as data the way both of Hermes's parsers read it (python-dotenv, and cron's
  tokenizer). A key they would read differently, or a value that interpolates `${VAR}`, is
  refused. An unsafe `user.env` (a link, another owner, over 64 KiB, not UTF-8) changes nothing:
  the last rendering stays.
- `.op.env` is an empty read-only file, so `hermes config set`, `hermes setup` and `/sethome` cannot
  write `.env`; edit `user.env`.
- Hermes's home and its `cron/` folder are bound onto themselves, so neither can be moved aside and
  rebuilt. Every start creates a missing mount point as `om-hermes` and renders `user.env` again;
  the start check refuses a protected unit that lacks a mount.
- Setup copies the ordinary keys of the current `.env` into `user.env` and names the rest. The old
  `.env` stays on disk beneath the bind, unread.

**Relay mode.** The Telegram endpoint is OS's relay on loopback: the managed configuration pins
`telegram.base_url` (`http://127.0.0.1:6790/bot`) and `base_file_url`, at the top of the block and
in its `extra:`. The gateway discovers no fallback addresses
(`HERMES_TELEGRAM_DISABLE_FALLBACK_IPS=1`), and the start check refuses any other endpoint, proxy or
address. The relay holds the real bot token.

## The retired Hermes Director

Until OS status (#403) the Director was a Hermes Agent session with its own profile
(`~/.hermes/profiles/director`). That profile is retired. The current Director uses the
Claude session of role record `director` ([ROLES.md](ROLES.md#roles-and-fixed-routes)), and
OM Hermes is the OM Hermes only.

- `sudo omctl tasks roles director status --json` shows the stored record as it was retired. Nothing
  reads it natively, and every other action on it is refused: OS starts, resumes and creates no Hermes
  Director.
- An install no longer writes or checks the profile and never deletes it. The folder holds that
  profile's own Codex login, sessions and memory. Once you have kept what you want from
  `~/.hermes/profiles/director/memories/USER.md`, sign the profile out and remove `~/.hermes` yourself;
  until then `host check` lists it as an unexpected home entry.
- OS's Hermes build still adds upstream's TUI bundle; nothing runs it.
- OS redeems no banked Codex reset by itself: `/usage reset` in the OM Hermes chat stays yours, and
  an agent on Codex that reaches its limit uses its own `/usage reset`.

## Automation

Installation leaves no scheduled jobs, watchers or background preservation. The existing
[OS digest job](#telegram) uses the constant script shim that every Hermes start writes.
OS's model-free
monitor starts through administration setup; [monitoring](../run/ADMIN.md#monitoring-and-reports)
documents its observation records. There are no active seed routines.

Native scheduling preferences remain recorded in `hermes.json`: `scheduling`, bounded `/loop`
and `/goal`, Kanban dispatch and the model catalogue. Their values and enforced routes are
listed in [Controls](#controls); changing a runtime preference grants no additional capability.
OS cannot distinguish a scheduled turn from an interactive one. Source ages remain enforced by
[admission](../run/ADMIN.md#where-an-instruction-comes-from).

Jobs left from before 4.1.0, and jobs restored from preservation, remain in
`cron/restored-inert/` as data. `omctl host hermes status` and `host check` report the native
job count as information. Recovery and re-creation do not replay an old authorization.

## Status, health and removal

`omctl host hermes status` shows the pin, the installed, running and staged releases, the
boundary probe, the managed configuration, listeners, the Telegram adapter, sign-in and pairing
presence, scheduled jobs (yours, never a fault) and storage, and exits 1 on WARN or FAIL. `omctl host check` includes
the same rows.

- **Gateway listener.** On dev the native gateway may have one TCP listener at `127.0.0.1` in the
  exact `om-hermes.service` socket cgroup. The check uses the kernel cgroup filter in `ss` to
  confirm the same socket by inode and cookie. Additional Hermes listeners, UDP,
  other addresses and other cgroups fail the check. The check reports NOT_TESTED when it runs
  outside the host namespaces or cannot read the socket inventory.
- **Cached status for chat.** The OM Hermes reads OS records. Operator diagnostics below are
  native lifecycle checks; [the contract](ROLES.md#records-questions-and-results) owns who
  requests a refresh, and [ADMIN.md](../run/ADMIN.md#monitoring-and-reports) owns the monitor.
- **Telegram adapter.** With Telegram enabled, the installed release must carry
  `python-telegram-bot`; with sudo, Hermes's own requirement check and the adapter object are proven
  too, as `om-hermes` behind the home checks. A release without it is FAIL: run
  `sudo omctl host update apply`, then `sudo omctl host hermes restart apply`. With
  Telegram off the row reads OFF.
- **Who owns the Hermes home.** `hermes status`, `host check` and `host update status` share one
  reading, `Mode`, from systemd, the chat units and the activation and preservation records:

  | Mode | Meaning | Check |
  |---|---|---|
  | `gateway` | The Telegram gateway runs | PASS |
  | `interactive` | One verified chat owns the home; the gateway is paused and comes back when it ends | PASS; WARN if nothing will bring the gateway back |
  | `investigation` | A historical investigation unit still holds the home; no new investigator is started | PASS |
  | `transition` | A start, stop, activation or chat hand-over is under way, or the gateway changed while it was read | WARN |
  | `stopped` | Hermes is stopped and disabled, or not installed | INFO |
  | `held` | A failed activation or restore left Hermes stopped on purpose | WARN |
  | `outage-or-held` | Enabled but down, and only root can read whether a hold was recorded; `sudo omctl host check` tells them apart | WARN |
  | `outage` | Enabled but not running with no chat owning the home; a gateway that keeps restarting; a transition over 120 s | FAIL |
  | `conflict` | The gateway and a chat, or two chats, run on the home together | FAIL |
  | `unknown` | systemd could not be read | NOT_TESTED |

  A chat counts only when systemd shows its unit's whole launch contract (the `om-hermes` user and
  slice, the gateway conflict, the sealed Hermes program); a look-alike is named and reads at least
  WARN. During a chat the running release is the chat's: without root it is read from the process's
  command line, or from `current` when that link has not moved since the process started, and is
  otherwise left unnamed, with the reason.
- **Boundary record.** `start apply` and `restart apply` record a boundary probe in
  `/var/lib/om/hermes/boundary.json`: the service cannot see your home or change its managed
  configuration; a task unit cannot read your credentials, other projects, the canonical Git
  metadata or the network; neither can open the system bus socket, and an observation that reads
  systemd is refused unit management.
- **Removal.** `sudo omctl host hermes stop apply` stops and disables Hermes (refused while a
  chat is open, whose end would start the gateway again); OS, Pod and Orca keep working. A release without the Hermes pin builds nothing.

Resource limits (`om-hermes.slice`: 3 GiB soft, 4 GiB hard, 1024 tasks, no CPU cap) come from an
idle measurement of about 210 MB and 14 tasks, to be re-measured with Telegram and real turns.
