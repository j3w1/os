# OS administrator

OS operations implement the owner's verified requests with one planner, executor and readback
path. Conflicting work waits for locks; uncertain effects retain their identity for native
reconciliation. [ROLES.md](../agents/ROLES.md) owns roles and decisions. This guide and the
[capability source](../../kit/lib/om_admin_capabilities.py) own operation inputs, safety and receipts;
[HERMES.md](../agents/HERMES.md) owns the service/runtime.

| Component | Implementation |
|---|---|
| Admission | Verifies owner source and native caller binding, validates inputs, records plans and notices |
| Executors | `om-govx-…` dynamic-uid steps, `om-govr-…` installed root steps, `om-govf-…` family fronts, `om-admin-…` owner commands with sudo |
| Credential service | Step-scoped native credentials through systemd |
| Relay | Bot-token custody, verified ingress, cards, receipts and model-free entries |
| Monitor | Deterministic observation records and existing bounded repair paths |

The records live in `/var/lib/om/admin`, root's alone except `relay/`, where Orca's terminals
read the short-lived request of a message in flight ([the relay courier](#how-a-message-travels)); `pub/status.json`
there is a redacted view anyone may read. Its operation counts include `unreadable` when an operation
file cannot be read; public admin status shows that gap and exits 1. Until setup, every request is
refused with `not_set_up`.

Trusted-owner Orca uses `j3w1` with the owner's sudo. It replaces the retired public
`omctl agents admin` launcher; Hermes's internal `om-admin-*` owner executor, admission,
credentials and separately confined units are unchanged. Root-capable Orca agents can alter local
policy and records, so those are cooperative controls, not tamper-proof barriers.

## Set it up

Once, from your own SSH login on dev:

1. **Install dev** with [REBUILD.md](../build/REBUILD.md), including your gh login (`gh auth login`),
   a restricted gateway account if public previews are enabled
   ([SSH.md](SSH.md#create-dev--edge-access)), the secrets catalog ([SECRETS.md](../secure/SECRETS.md)) and
   OM Hermes with Telegram ([HERMES.md](../agents/HERMES.md#set-it-up)).
2. **Read the plan, then apply it:**

   ```bash
   sudo omctl host admin setup          # plan: what it would bind, and what is already set
   sudo omctl host admin setup apply
   ```

   | Item | From | Missing means |
   |---|---|---|
   | `owner` | GitHub's answer for your gh login: login `j3w1` and its numeric account id | Every request refused, `not_set_up` |
   | `edge` | Gateway address, user and verified host key |
   | `github-native` | `~/.config/gh/hosts.yml` | GitHub, git and `dev.pins.publish` get no login |
   | `gateway-key` | The explicitly configured dedicated identity for the gateway |

   The first two go into the accepted policy, `/etc/om/admin.json`; the two native
   placements into the secrets catalog, through its configure transaction. Setup fills only what is
   missing and never changes an accepted value: a different one is shown as `kept`, with how to
   take it. Running setup again changes nothing.
3. **The bring-up** is part of the first `setup apply`. It refuses until the store exists (install
   creates it) and matches its anchor, Telegram is on in `/etc/om/hermes.json`
   (`telegram_enabled`, `telegram_user_id`) with a bot token stored by
   `sudo omctl host hermes telegram apply`, a Hermes release and this release's units are
   installed, and no Hermes chat is open. Nine phases then run in order, each recorded in
   `/var/lib/om/admin/activation.json` before the next starts:

   | # | Phase | Does |
   |---|---|---|
   | 1 | `gateway-stop` | Stops the Hermes gateway, a planned stop |
   | 2 | `token-move` | Moves the bot token into the relay's root-only custody (`/etc/om/telegram`); Hermes gets a client token only the relay accepts |
   | 3 | `hermes-mode` | Turns on Hermes's protected environment and relay mode ([HERMES.md](../agents/HERMES.md)) |
   | 4 | `relay-start` | Starts `om-telegram-relay.service` and waits for Telegram to accept the token and the bot |
   | 5 | `executor-sockets` | Enables the admission and credential sockets, and reconcile at boot |
   | 6 | `gateway-start` | Starts Hermes in relay mode through its guarded start |
   | 7 | `boundary-probe` | Runs the [boundary probe](#the-boundary-probe), which must PASS, and checks the gateway holds the client token alone |
   | 8 | `record` | Records setup: mode `normal`, a new epoch |
   | 9 | `monitoring` | Turns [monitoring](#monitoring-and-reports) on and enables `om-monitor.timer` |

   A failure rolls the completed phases back in reverse and names the phase and the reason; the
   journal stays. Every phase can run again, so `setup apply` again finishes an interrupted
   bring-up. When it is done, Telegram says so.

   Run `sudo omctl host admin setup` to inspect a missing or damaged Stop record. If the
   protected store and its anchor match and the witness proves the epoch ceiling, run
   `sudo omctl host admin setup apply` to repair it. Setup saves readable malformed
   `state.json` bytes in a root-only diagnostic copy and restores the state as `stopped`
   at a strictly higher epoch. The protected `control-epoch.json` witness keeps the epoch
   even when public status is stale. A damaged or foreign witness with a valid `state.json`
   refuses new effects. `setup apply` keeps the bad file as a diagnostic copy and replaces the
   witness at an epoch above both readable records. A foreign store or ambiguous or unreadable
   evidence blocks repair.
   After checking the repaired state, resume explicitly with `sudo omctl host admin resume apply`.
4. **[Rotate the bot token](#rotate-the-bot-token).**
5. **Check it:**

   ```bash
   omctl host admin status
   mkdir -p ~/evidence/os/admin-setup
   sudo omctl host admin probe --evidence ~/evidence/os/admin-setup
   ```

   Then request observations for each enabled family (`github.identity` and
   `edge.health`) and wait for the first monitoring report. Fixture evidence and the separate native gates
   are described in [ROLES.md](../agents/ROLES.md).

### Rotate the bot token

Until setup, Hermes held the bot token in its environment, where the model could read it. Revoke it
in Telegram (@BotFather → `/mybots` → your bot → API Token → Revoke current token), then run
`sudo omctl host hermes telegram apply` and paste the new one at the hidden prompt. In relay
mode this stores it for the relay alone, restarts the relay and waits for Telegram to accept it;
Hermes keeps its client token. Same bot, same chat: a token that was ever in Hermes's environment is
refused, and so is another bot's. Until you rotate it, Hermes could still reach Telegram with the
old token, around the relay, and the monitor reports the relay's custody as WARN.

## Upgrading from 3.2.x

The release migrates the administrator in place, in its `admin-migrate` step on dev. Nothing is
reinstalled: the bot, the chat, Hermes's memory, your logins and the operation history stay. Each
part of the step stands alone and is idempotent; a part that fails is a warning in the release
record ("ADMINISTRATOR MIGRATION INCOMPLETE", naming what to run), never a failed release, and
`sudo omctl host admin setup apply` finishes it. From 4.1.0 the readers no longer accept the
retired keys: before it installs, a release runs this migration once more and refuses to install,
changing nothing, while a retired key remains, naming it and `setup apply`. The release also
restarts the Telegram relay
(`relay-restart`) when it runs older code than the one installed: admission reads its message
record, which the 3.x relay does not keep.

- The policy loses its retired keys (`repos`, `extra_repos`, `routine_repair`, `objective_projects`,
  `card_ttl_minutes`, `envelope_max_hours`) and gains `owner` from your gh login when GitHub answers.
- The secrets catalog loses its per-capability lists (`admitted_capabilities` on native placements,
  `capabilities` on admin aliases).
- An activated 3.x administrator is recorded as set up; `observe-only` becomes `stopped`.
- `/etc/om/hermes.json` loses `edit_projects` and `handoff_projects`.
- The relay's card record is removed; an old Approve or Deny button is answered as retired.
- Operations 3.x left waiting for a card (`awaiting-approval`) end `expired`, and approved ones that
  never started end `interrupted`; ask again for what you still want. Finished records stay as
  history.

Afterwards, check what is left to bind, and load Hermes's new tools and guide:

```bash
sudo omctl host admin setup
sudo omctl host hermes restart apply
```

If the plan shows something to set, run `sudo omctl host admin setup apply`; on a machine whose
3.x administrator was never activated, that also runs the bring-up. A stopped administrator starts
again with `sudo omctl host admin resume apply`.

## Admission and execution

### Where an instruction comes from

Every change names the instruction it acts on, as `source`. Admission checks it
with the integration that saw it, never with what the model wrote:

| You wrote it | `source` | OS checks |
|---|---|---|
| In your Telegram DM with the bot | `{"kind": "telegram"}` for the last input OS handed Hermes, with `"update_id"` (the Telegram update number, or its mapped relay-served number, not the chat's message id) for an explicit one | The relay's ingress record says the update came from you, in your DM, and was not forwarded or sent through a bot: the last handed input within the last hour by Telegram's own date, or a named one within 14 days (a day for a change). A newer held arrival never becomes an implicit source. Original identity and age survive every re-offer |
| On GitHub, as `j3w1` | `{"kind": "github", "repo", "object", "content_sha256"}` with `number` for an `issue` or `pull`, `id` for an `issue_comment` or `review_comment`, both for a `review`; `content_sha256` is what `github.read` reported for the text the caller read | `github.attribution` reads it with your login: GitHub must name `j3w1` with your numeric account id as the author, and its text (title and body of an issue or pull request, the body of a comment) must still hash to `content_sha256`; for a change, an issue or pull request must have been created within a day, and a comment or review last edited within a day (an issue's last activity moves with every comment, OS's receipts included, so it does not count; to act on an old issue again, add a fresh comment). Posts by your own tooling count |
| In a chat you opened over SSH | `{"kind": "chat"}` | Only a `omctl host hermes chat` unit can name it |
| At your terminal | none | `sudo omctl host admin …` from your SSH session is you |

Refused: `source` (none, malformed, no message of yours in the last hour, or a chat source outside a
chat); `source_not_owner` (someone else wrote it: evidence, not an instruction); `source_receipt` (it
carries a `om-op` marker: OS's own output); `source_changed` (its text changed since the caller read
it; a new comment on the issue does not count); `source_forwarded` (a forwarded Telegram message:
someone else's words); `source_stale` (a change citing a Telegram message or GitHub text more than
a day old);
`source_unavailable` (the relay or GitHub could not answer, or the relay still runs the previous
release; nothing ran). A read (class O) needs no
source. The monitor acts on standing authority, which covers observations and routine repair only
(`standing` otherwise). A verified source proves who wrote the instruction, not that the caller
understood it ([ROLES.md](../agents/ROLES.md)). OS cannot tell a scheduled turn from one you are
watching: the ages above are what it enforces for every change.

### Typed operations and `admin_run`

Verified native callers use these clients, with bounded nonsecret JSON on stdin for requests:

```bash
omctl tasks operation capabilities --json
omctl tasks operation request --json
omctl tasks operation show OPERATION --json
```

Example request shape (use actual assigned references):

```json
{"capability":"dev.host.check","args":{},"client_ref":"check-assigned-host",
 "authority":{"duty":"director-status-sweep"}}
```

The native caller endpoint uses the client's native handle/pane. Root derives the exact caller, incarnation,
local host, worktree, provider route/session and Run. `authority` names exactly one of: an enumerated own
standing duty (`duty`), a [confirmation card](#confirmation-cards) (`card`, which admits nothing and asks
j3w1), or — exclusively for post-merge `dev.release.install` — the root-sealed `oq-…` ship confirmation card
(`request`). Generic delivered WorkRecords handover requests (`wm-…`) were retired in R3 and refuse
(`om_admin_callers._request`); `authority` accepts no `source`, principal or role claim. Blocking native reads
are followed by fresh state and peer checks, and the same binding is revalidated before each effect, credential
and launcher. Changed recipients, epochs or Stop hold the effect. A board alias is insufficient.
See [om_admin_callers.py](../../kit/lib/om_admin_callers.py) for admitted capability/duty sets.
An owner Stop can only be lifted by the owner.

For a refused request, look for the `om-admission` refusal record in the
`om-owner-requests@…` or `om-gov-admission@…` service journal. It records the failed
field or check, exception classes, and safe details such as the operating-system errno.
The journal uses fixed validation text where available and includes source locations.
These diagnostics stay in the service journal.

<a id="what-the-director-runs-typed"></a>
**What the Director runs typed.** The Director (role record `director`) calls its enumerated host and
record rows. `authority` is the `director-record-read` duty for scoped record reads, the
`director-status-sweep` duty for the eight observations, the `director-standing-delegation` duty for
eligible host rows outside the confirmation list, an ordinary confirmation card (`card`) for listed
host rows outside `dev.release.install`, or the root-sealed `oq-…` ship confirmation card
(`request`) for post-merge `dev.release.install` (generic delivered WorkRecords handover requests
were retired in R3 and refuse). This example uses standing delegation.

```json
{"capability":"dev.roles.resume","args":{"role":"lead","project":"pod"},"client_ref":"resume-pod-lead-1113",
 "authority":{"duty":"director-standing-delegation"}}
```

The confirmation list is `dev.reboot`, `dev.system.maintain`, `dev.release.install`, `dev.config.replace`,
`dev.orca.maintain` with action `restart` or with `drain:true` (`restart` or `update`), `dev.roles.start`,
`dev.roles.retire`, `dev.roles.switch` (except a single-lead `"action":"restart"` when the owner's
`single_seat_restart` switch is on, no other restart is pending, and the same lead was not restarted
within 10 minutes), `github.labels.delete` for registered repositories without a lead, and `dev.roles.resume` or
`dev.roles.reestablish` with `model`, `effort` or `agent`. The standing duty refuses all of these, and generic
delivered WorkRecords handover requests currently refuse as well (`om_admin_callers._request` retired WorkRecords
request authority in R3). Outside `dev.release.install`, the Director asks for an ordinary
[confirmation card](#confirmation-cards) (`Approve` / `Decline`). `dev.release.install` has its own card rule
and likewise refuses standing duty and generic delivered handover requests: the Director proposes a root-sealed
`Ship it` / `Decline` confirmation card (`kind=question`, `oq-…`) with exact `{"sha":"<40-hex candidate>"}`.
For an install-only reissue after merge, the Director proposes with the exact PR head SHA. The new card names
the merged `main` SHA. After approval, the Director submits one `dev.release.install` request with the exact
merged SHA and `"authority":{"request":"oq-…"}` from the approved card.
`dev.roles.reconcile` stays outside the card list and takes no `branch` argument.
`owner.exec`, `secrets.*` and repository rows
refuse with `director_scope_refused` as typed operations (the two account rows `dev.roles.park_account` and
`resume_account`, conditional maintenance `dev.maintenance.conditional` and the lead quota fallback
`dev.quota.continue` are retired capabilities and refuse as unknown). The fixed `owner.exec` projects command,
and `admin.resolve` require a card. A named ordinary `dev.roles.reconcile` is a fresh observation:
a retry with the same `client_ref` returns the same operation, a new `client_ref` reads again.
A start refused before any step ran ends its operation as `failed` with the reason, so asking again
plans a new one. If a matching request is still `planned` after five minutes with no wait, reservation, step, intent
or cancel, the next request ends it the same way. A planned operation that waits on another one is returned as it is.

Governed executor steps verify their launch proof at [credential delivery](#credentials-for-executor-steps).
This does not authorize additional rows for the Director. The Director uses these typed, card and CLI paths.

| How | Rows |
|---|---|
| Typed status sweep (`director-status-sweep`) | With empty arguments, `ce.update_status`, `ce.projects`, `ce.previews`, `ce.orca`, `dev.orca.status`, `dev.host.check`, `edge.health`, and `edge.preview.list` |
| Typed record read (`director-record-read`) | `admin.capabilities` and `work.overview` with empty arguments, and `dev.roles.status` with `{"role":"director"}`. `work.decisions` refuses (`director_scope_refused`): the Director reads decisions where they live, in Pod and GitHub. |
| Typed standing delegation (`director-standing-delegation`) | Enumerated host operations outside the confirmation list. |
| Typed operation under j3w1's delivered request (WorkRecords handover, retired in R3) | Generic delivered WorkRecords handover requests currently refuse (`om_admin_callers._request`), including for listed host rows such as `dev.reboot`, `dev.system.maintain`, and `dev.release.install`. Use standing duties for unlisted rows, ordinary confirmation cards for other listed host rows, and the sealed `oq-…` ship confirmation card (`authority.request`) for post-merge `dev.release.install`. |
| By card: j3w1 confirms, OS runs it | `dev.reboot`; `dev.system.maintain`; `dev.release.install` (ship card: full candidate SHA -> `Ship it`/`Decline` -> post-merge install with exact merged SHA and `authority.request`); `dev.config.replace` (REPLACE card with exact diff attached via `owner.file.send`); `dev.orca.maintain` (`restart`, or `restart`/`update` with `drain:true` as a DRAINED card); `dev.roles.start`; `dev.roles.retire`; `dev.roles.switch` (except a switch-gated single-lead `"action":"restart"` when `single_seat_restart` is on, one at a time, 10-minute per-lead cooldown); `dev.roles.resume` or `dev.roles.reestablish` with `model`, `effort` or `agent`; `edge.release.install` (Telegram card omits `test_hostname` and `test_target`); `edge.release.undo` (binds both live version and target rollback version); `github.labels.delete` for a registered repository without a lead; `omctl projects add\|unregister SLUG apply`; `admin.resolve` when the preview selects `resolve_without_role` |
| CLI with sudo | Only for unlisted host work permitted by the same delegation. |

Although a trusted-owner Orca agent has working sudo, the governed typed enforcement of `dev.release.install`
is separate from the cooperative operating rule that agents must use it for post-merge `main` dev installs:
working sudo in a Director Orca tab grants no direct post-merge dev release install under the Standing Orders
and confirmation list, even though raw `sudo omctl host update apply` enforces only the exact protected
checkout copy rather than the `host admin` SSH principal guard. Post-merge `main` dev release installs from
the Director therefore use the sealed ship card plus exact merged SHA through `om-govr`, separately from
j3w1's own owner SSH apply (`omctl host update plan` and `sudo omctl host update apply --commit FULL_COMMIT`)
and
the commands in [COMMANDS.md](../reference/COMMANDS.md) remain the way for eligible CLI work.

<a id="confirmation-cards"></a>
**Confirmation cards.** For an operation on the confirmation list an agent never asks j3w1 to run a command:
it asks for a card, j3w1 taps, and OS runs the operation. The request is the ordinary typed request with
the `card` authority, which holds only the agent's one-line reason (plain ASCII, at most 200 characters):

```json
{"capability":"dev.reboot","args":{},"client_ref":"reboot-kernel-1113",
 "authority":{"card":"Kernel 6.18.61 is installed; 6.18.60 runs."}}
```

It admits nothing. The reply is `{"ok":true,"result":{"card":"oq-…","state":"waiting_card","expires_at":…}}`,
and root records one decision row of type `confirm`, sealed over the capability, its validated arguments,
root's own effect line and the reason. The relay shows it with `Confirm` and `Decline`:

```text
OS request · Director: Confirm · Needs you.
The Director asks to reboot the development host. Orca, Hermes and the relay start at boot. See Orca restart and
reboot recovery in /usr/local/lib/om/docs/agents/ROLES.md.
Operation: dev.reboot {}
Why (the agent's words): "Kernel 6.18.61 is installed; 6.18.60 runs."
Expires 19:02.
```

| Class | On the card list (`om_decisions.CONFIRM`, the one table) | Card expires |
|---|---|---|
| 1 | `dev.reboot`; `dev.orca.maintain` with action `restart` or `drain:true` (`restart`/`update`); `dev.system.maintain`; `dev.config.replace`; `edge.release.install` (operation line omits `test_hostname` and `test_target` on Telegram); `edge.release.undo` | 1 hour |
| Ship | `dev.release.install` with exact `{"sha":"<40-hex candidate>"}` (no overrides or implicit latest); creates one `kind=question` `oq-…` card with `Ship it` / `Decline` | 24 hours |
| 2 | `dev.roles.start`; `dev.roles.retire`; `dev.roles.switch` (single-lead `"action":"restart"` runs without a card only when the owner's `single_seat_restart` switch is on, default off, one at a time, and not within 10 minutes for the same lead; Director restart stays on the card); `dev.roles.resume` or `dev.roles.reestablish` only with `model`, `effort` or `agent` | 24 hours |
| 3 | `owner.exec` with exactly `{"argv":["omctl","projects","add" or "unregister",SLUG,"apply"],"as":"root"}`; no other `owner.exec` shape | 24 hours |
| 4 | `admin.resolve`, only when its preview selects `resolve_without_role` for `ordinary_unknown` or `cancelled_or_advanced` | 24 hours |

- **Release installation.** On a host that installs published OS releases, a ship card binds the published release tag,
  commit SHA, archive SHA-256 and manifest digest, and shows the version, short commit and published-release wording on
  the card. The commit must be on GitHub's `main` (verified by GitHub compare; it need not be the current tip), its
  GitHub build attestation and checks on that exact commit must pass, and all four bound values are rechecked at
  admission and again directly before the install. Old checkout-format cards are refused on published-release hosts.
  On a legacy host that still installs from a checkout, a proposal names the exact candidate, a matching owner tap and
  a checked merge into `main` are both required, the approved base and candidate must be the exact parents of the merge,
  and the operator must supply the merged commit. In both modes, admission binds the requester, operation, epoch and
  current role to a single authorization; Stop, expiry, withdrawal, a moved tag, a different archive/manifest/candidate
  or missing evidence prevents installation, and a failed or interrupted step must be reconciled against the protected
  release record before any retry.

- **Who asks.** The Director (role record `director`) for every class. A repository lead only for class 4,
  and only for an operation of its own repository. An Analyst, a coordinator, a worker
  and a plain tab are refused (`card_proposer`, or no role binding at all). The asking role is verified
  natively before the dry plan and again after it, and the card is written only if its protected role record,
  the connector and the administration epoch are unchanged at that write (under the store lock).
- **The text is root's.** The effect line comes from the table, the operation line is the capability and its
  arguments as ASCII JSON, and the reason is JSON-quoted, so no agent text can leave its quotes or imitate
  root's lines. The expiry is in China time.
- **Confirm (ordinary cards).** For ordinary confirmation cards (all classes except `dev.release.install`), the
  relay records j3w1's `Approve` tap, then `owner.deliver` admits the operation in root's admission
  unit: initiator `owner-card`, no typed caller, source `{kind: owner-card, id, update_id, message_id, run}`
  with the asking agent's Run. Root reads everything again first: the row is j3w1's authentic tap of this
  epoch for the current owner account, at most 15 minutes old, unused and not withdrawn or replaced, and the
  sealed operation still validates against today's list (the same operation, effect text and waiting time)
  and capability table. Planning can wait, so the same approval is read once more with the store lock held
  at the moment the operation is recorded (for a settlement: at the settlement write). The operation takes
  the card's epoch, never a later one. The card then reads `Approved; admitted as op-…`, and the operation's
  end is told as a reply to the card. (For a `dev.release.install` ship card, tapping `Ship it` admits nothing
  at tap time; admission happens once post-merge within 24 hours of the tap as described above.)
- **Once.** The operation carries `client_ref` `card:oq-…`. A retried delivery, a relay restart or a crash
  between admission and the row's own write returns that operation and never admits a second one. If
  admission stops before a role switch starts, delivery settles the untouched operation as failed. The
  card records its operation ID. The operation verdict reports `card_stale` for an expired approval.
  If recovery sees a withdrawal, replacement or Stop under the store lock after observing expiry,
  the verdict and the card report that reason. The untouched operation fails without a start.
  With a fresh approval that still passes the checks, the verdict says admission stopped before the
  switch began and asks for a new card. For a `dev.release.install` ship card, an exact retry returns the
  stored operation's state and never marks a live creator failed or starts a second effect; an interrupted
  or uncertain admission stays spent. For other ordinary operations, a retry within 15 minutes can start the
  unstarted operation under the original checks. After 15 minutes the ordinary card reads `card_stale` and the
  unstarted operation stays unstarted.
- **Nothing runs** on `Decline`, on an expired card, when an ordinary card's operation is not recorded within
  15 minutes of the tap or a ship card's post-merge install is not requested (or its effect has not been claimed)
  within 24 hours of `Ship it` (`card_stale`), after a Stop or in a later epoch, after the asking agent withdrew the
  card or replaced it, when the list, its waiting time or the operation changed since the card (`card_changed`), or
  when the operation cannot start at that moment (on an ordinary card, the card shows the planner's reason; on a ship
  card, a pre-spend planner refusal is returned directly to the Director's post-merge request). Each of these also
  holds when it happens while admission is planning. On an ordinary tap-time card, a delivery refusal records
  `confirm_refused` and spends the card: ask again with a new `client_ref`. On a ship card, a pre-spend post-merge
  refusal leaves no operation recorded (ask again only if the approval and base still hold; a moved base, stale tap,
  Stop or spend requires a new card).
  A settlement card that meets a busy operation store waits up to 5 seconds. If the store is still busy, the tap is
  kept and tried again without a new card, at about 1, 3 and 7 minutes after the first try. If every try in the
  15 minutes meets a busy store, it ends as `card_stale`; then ask with a new card.
- **The asking agent** gets one Orca mail notice on its Run after the tap: on an ordinary card it reports approved
  and admitted as `op-…`, approved but nothing ran and why, or declined; on a ship card it reports that `Ship it` was
  recorded with nothing run yet, or declined. An approval notice for a pre-merge card describes the remaining release
  steps for merging the pull request and requesting installation. The install-only notice gives
  the exact merged SHA and card ID for `dev.release.install` after the release checks pass. If no Run can be resolved,
  nothing is sent and the card and the operation record still hold the outcome. The asking agent reads the result
  with `omctl tasks operation show op-… --json`;
  the Director or lead seat that asked may read it, also after its session was restarted. When the operation
  ends, [Watch](#monitoring-and-reports) mails the asking Run its id and final state, once. If the agent is
  gone the operation still runs.
- **Limits.** At most three confirmation or ship cards wait at once (`card_limit`). The same `client_ref` returns its
  card and what became of it; the same operation asked again with a new `client_ref` replaces its older card.
  The asking agent withdraws an open card with `omctl tasks resolve-request oq-…`.
- **Refusals at the request:** `card_proposer`, `card_not_listed`, `card_scope` (a lead outside its
  repository's settlement), `card_limit`, `card_plan: …` (the operation cannot start now, so no card is
  asked), `card_settlement` (the preview does not select `resolve_without_role`; use j3w1's SSH command
  to inspect the exact result).
- See [Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery) for which sessions return and who acts.
- A retire card can end the running session. When Orca shows the recorded terminal is connected,
  OS requests its closure before marking the role retired.
- A system-update card with `only` updates only the named tools; a full one runs the planned package and
  developer-tool updates while Orca keeps running. Each card says so in its effect line.
- **DRAINED and REPLACE cards share this owner-card mechanism and the existing
  `dev.system.maintain` operation plan digest.** OS records the card's operation before launching it.
  - **DRAINED (`dev.orca.maintain` `restart` or `update` with `drain:true`):** root reads Orca's complete local
    terminal inventory reconciled with `orca-serve.service`'s cgroup process/session census (never an
    agent-supplied list), lists every live session by plain name and count on the card, names sleeping tabs
    (no terminal session) apart, and seals the exact stable session identity and label digest into the card binding (single-use, conservative 15-minute
    `CONFIRM_TAP_SECONDS` bound from known card time and preserved first-observed tap time). While a drain
    card is out or preparing to stop, OS holds ordinary Pod dispatches and governed session starts.
    It verifies the owner-side Pod soft drain before publishing the card and releases it when the card or
    pre-stop operation settles. See [the Pod hold limits](MAINTAIN.md#the-confirmation-words).
    Root finishes all blocking prep before running the final
    complete fresh local census and binds the stop manifest to that same snapshot immediately before the stop;
    any changed, unattributable (such as a detached background agent), or unreliable census fails closed and
    requires a new card. Because installed Orca exposes no native admission freeze for direct local panes,
    a terminal opened in the last moment before the stop may also end (disclosed on the card and accepted by
    j3w1). Post-crossing compensation stops are restricted to a proved workload-free replacement invocation,
    and interrupted update recovery stays separate. A drain ends panes only by stopping Orca. It never parks,
    retires or edits a role record or receipt, so every ended seat becomes owed and `/os_recover` or the
    existing bring-back path resumes it in its same session.
  - **Model-free Telegram recovery (`/os_recover`):** accepted only from j3w1's verified private Telegram
    DM through the kernel-pinned relay (`relay.recover.*`) and works with the Director down. Opens one card
    with the read-only seat report first, a link to `/agents` at the configured viewer, and buttons for
    **Bring back the Director** (`dev.roles.switch` `bring-back`), **Restart Orca when idle**
    (`dev.orca.maintain` `restart`), **Drain and restart Orca** (`dev.orca.maintain` `restart` with
    `drain:true`), and **Reboot** (`dev.reboot`). Each tap proposes the existing 15-minute `CONFIRM` card
    sealed with `plan_digest` (reusing the same plan-digest binding and `owner-card` admission path in
    `Admin.admit_card`). **Restart Orca when idle** reuses `dev.orca.maintain` `restart` to wait for busy
    sessions to finish and re-check a complete idle/stopped census at the stop without cutting off live work;
    **Reboot** from `/os_recover` binds a sealed internal recovery guard in plan facts so it fails closed on
    live jobs or an unproved Orca census at proposal, admission and effect time without accepting
    `consequence` overrides, while other `dev.reboot` callers keep their prior contract. Agents can never
    invoke `/os_recover` or supply `DRAINED` or `REPLACE`.
  - **REPLACE (`dev.config.replace`):** root inspects hand-edited managed files (generated kit files,
    `/etc/shells`, `/etc/php/conf.d/60-om.ini`, managed Hermes files, Orca unit and retired Orca drop-ins,
    and retired ledger entries) directly through bounded descriptor-relative reads (never an agent-supplied
    diff or file), reserves a fully renderable proposal and its slot before uploading the full byte-exact
    unified diff via `owner.file.send`. The card requires a direct Telegram reply to the verified
    attachment and its recorded file identity and size. It summarizes each
    path, action, line count, disclosed live effects (`visudo`, scoped `sysctl --load`, stale-unit stop/disable,
    `systemctl daemon-reload`, `systemd-analyze verify`), and seals the exact diff SHA-256 (single-use,
    conservative 15-minute bound). Any unsupported drifted path (such as a non-symlink command alias or drifted
    optional unit) fails closed to a terminal rather than being omitted. Root re-checks the exact diff and
    card freshness at admission and at every final write, unlink, stop/disable, reload, and verify port, using
    descriptor-pinned fd staging (`fchmod`/`fchown`) and atomic inode verification to preserve competing
    concurrent edits. The executor records rollback copies and write intents before filesystem commits
    and requires native readback for systemd stops and scoped sysctl loads.
- **j3w1's own commands stay:** `projects rename` and `projects migrate` (they need Orca stopped), and
  every person-only boundary in [ROLES.md](../agents/ROLES.md#owner-defaults).

Hermes's MCP retains only `work.handover`, `work.how_decided`, `work.overview`, `work.decisions`,
`admin.capabilities` and `admin.ops`. Legacy observation, task, Pod, maintenance and `owner.exec`
calls are refused, including before setup. The shared runners remain installed for admitted native
callers and monitor internals; their presence does not grant them to the OM Hermes.

Every OS MCP result and `host admin --json` result carries fresh installed `contract` metadata:
`{release, guide, catalog}`, including refusals and broker-unavailable results. A plain non-JSON
unknown-tool answer has none. `owner.exec` is the existing internal owner-command capability;
`admin_run` is a historical tool name, not a OM Hermes execution path.

**The typed operations** are the rows of the [capability table](#capability-table): what OS does
reliably, with exact commits and heads, locks, native readback and records. The table is a
catalogue, not a limit.

### Notices and results

- **A notice.** A class D row carries a one-line notice (the Notice column below); a planner can
  add facts, such as what an Orca maintenance waits for, and a `consequence` adds yours. OS sends
  it to your DM before the work starts and records it. It is a notice, not a question: the work
  starts whether or not Telegram took it, and Hermes does not ask again.
- **The result.** When an admitted operation ends, OS replies to your message itself, with no
  model in between, in plain words ("OM Hermes · Orca maintenance (update) completed: …"): a long
  one (a release, maintenance, Orca maintenance, a Hermes restart or setting) in any state; any other
  change that failed, was stopped or has an unknown outcome, unless Hermes already had that answer
  in its own reply, and a command or a file that succeeded after outliving the
  one-minute wait. Nothing is sent for a request refused before
  any step ran (Hermes had that in its reply), or for operations admitted before 4.1.0. A failure
  keeps up to 600 characters of its verdict. A quick successful result is recorded for the caller and OM Hermes to report. A notice the relay could not take is sent by a later monitor sweep, for a
  day from the end (or from the first failed attempt). A Hermes restart never stops an operation: it
  runs in its own unit, and Telegram reconnects.
- **Several messages.** **Steer current task** targets the observed turn; **Queue next** remains
  a separate later turn. OS updates the prompt from native receipts, never treating poll offsets
  as processing. Unavailable/ended turns fall back explicitly without cancelling OS operations.
  Queue ownership and restart recovery stay in the relay ([preference transaction](#hermes-preference-transaction)).
Questions follow the [role contract](../agents/ROLES.md#records-questions-and-results), through
the existing ordinary or protected handlers. Operation input validation does not invent consent.

### One instruction, one effect

- **`client_ref`.** Every change names its action with one (`client_ref`
  otherwise), kept on every retry, a lost reply or a restart included. The same reference returns
  that operation and its result while it is open, unknown or done; one that ended with no effect
  (`failed`, `rejected`, `interrupted`, `safely-stopped`) runs again. The same reference with other
  inputs is refused (`client_ref_conflict`). A deliberate second action (tests again, CI again, a
  second commit) takes a new reference and runs.
- **Never doubled while open, never repeated per instruction.** Without a matching reference, the
  same row, inputs and source return the first operation while it is still open or unknown, whoever
  asks. Once it had an effect, it is returned too when the row is not repeatable and the source is a
  Telegram message or a GitHub text: a comment, a merge, a push or a Pod start happens once per
  instruction, whatever reference a regenerated turn picks. Repeatable rows (task work, `owner.exec`,
  routine repairs, CI re-runs) run again under a new reference. A retry with the same reference whose
  only difference is that your latest Telegram message moved on is the same action.
- **Locks.** Rows that touch the same resource (a repository, a branch, the release,
  the package database, Orca, the edge, a worktree, a preview) take turns: a later one stays
  `planned` with `waiting_on`, and starts by itself, in its own unit, when the blocker settles.
- **The plan still holds.** Before every effect OS derives the plan again; if the commit, the head
  or the installed release changed, it refuses (`binding`); inspect the changed binding before a new request.
  The stored plan must still match its digest. A capability's `targets` and `effect` text only describe it, so
  a plan that differs from the new one only in that text still holds (#398). The exception is text that code
  compares: Pod's start and continue `effect` must match exactly. Any other difference refuses, including the
  capability's family. A plan recorded before plans carried a family binds the family its capability had then.

## Stop and resume

The single [control contract](../agents/ROLES.md#stop-pause-and-resume) defines the emergency entry,
current owner-shell compatibility commands and the still-open D2 controls. Stopping the Hermes
service alone is a separate lifecycle operation ([HERMES.md](../agents/HERMES.md#status-health-and-removal)).

After initialization, a missing, unreadable or malformed Stop record blocks new write effects.
An `EAGAIN` while reading that record reports `control_state_needs_check`. Inspect and repair it
through `sudo omctl host admin setup` and `sudo omctl host admin setup apply`. For a damaged
epoch witness, setup shows where it keeps the original bytes (`control-epoch.json.broken.*`) and
repairs into stopped mode at an epoch above both readable records. `sudo omctl host admin stop apply`
and an operation cancellation stop eligible running owner command units before attempting the
control write. Stop skips unreadable operation records and still stops administration and acts on
the readable records. A failed read of the control record still refuses new effects.

## When an outcome is unknown

An executor that ends without a result leaves its operation `unknown`, never success; so does a Pod
start or a push launcher that died or ended with a reboot. Reconcile settles it only from the
family's native readback: at boot (`om-gov-reconcile.service`), after each monitor sweep that finds
one, and on `sudo omctl host admin reconcile apply`. Use `sudo omctl host admin reconcile` to
preview recovery. A protected control read fault leaves a booked operation needing a check, with
its reservation and any executor receipt retained. Reconcile retries settlement from that receipt
and can start admitted waiters once their blockers clear and control state is readable. A detached
launcher records its exit against the current reservation if its exit callback cannot read control
state. Reconcile can use that record after systemd collects the unit. When a control read fault leaves a
direct reservation with no booked step, reconcile interrupts the operation and releases its locks.
Reconcile requires evidence that the exact detached launcher attempt ended before recovering its
reservation. For an older shared launcher unit, its retained environment must identify the current
reservation. A readback that needs the network or your
login runs in a `om-govx` unit with its row's credential, only reads, never while stopped, and at
most every 15 minutes per operation.

The exception is a live read-only observation (authoritative capability class `O`, such as
`edge.health` or `dev.host.check`): because it has no effect, an uncertain executor/front outcome or a
prior local `unknown` record settles automatically as `failed` with verdict
`read-only probe; no effect; retried by the next probe`, without owner resolution or an extra native
readback; the next scheduled probe retries it normally. Effectful operations retain `unknown` and
their locks, native readback, and owner settlement rules.

For an UNKNOWN single-role mutation, OS can also record supersession from a later operation's
native binding receipt. The receipt must name the same role and project and show a different
incarnation with a retained exit for the old binding, or a higher recorded generation. A later
operation must have verified a live or parked binding. OS records the proof operation and both
binding identities, then ends the old record as failed with a superseded verdict. The original
outcome evidence stays on the record, and the original request stays consumed.
This runs no role action and asks for no card. An UNKNOWN without that proof stays open.
Reconcile reports how many unreadable operation records it skipped.

| Family | Read back from |
|---|---|
| D | The release record and its transaction, the maintenance record, the Hermes activation journal, a unit's result, the preview record, Orca's new start, the boot id |
| P | Orca's Run and Pod's objective |
| `owner.exec` | The exact unit invocation and, for a script, its completion marker. |
| G | The item carrying the operation's marker, the merge state or the run's attempt, read with your login |
| `git.push` | Its booked push step's own readback of the requested SHA, or its booked base probe showing the branch already at that SHA. Reconcile can recover the private push receipt when the exact executor is proved ended, or the copied receipt after systemd collects the unit. A ref seen separately from the operation leaves its result unknown. |
| D, `dev.orca.maintain` | This operation's own facts only: its own update journal id, whether Orca's invocation changed, and Orca's readiness |
| E, `dev.pins.publish`, `secrets.reveal`, `owner.file.send` | Nothing yet: resolve them after you looked (a file or a value may already be in your DM) |
| `secrets.pm.password` | No step ran (the reply never came): failed, nothing written. A write whose answer was lost stays `unknown`: check `omctl secrets show` or `omctl secrets audit` |
| `secrets.input`, `secrets.delete`, `secrets.restore` | Inspect the live tree, recovery metadata and native outcome, resolve this operation, then explicitly acknowledge an unknown target on a new write. Never replay. An input prompt with no material step wrote nothing. |
| Other `secrets.pm.*` | Nothing yet: check `omctl secrets show` or `omctl secrets audit` (the operation id is the entry's label), then resolve |

For `owner.exec` scripts:
- The script must run to its last line; do not exit 0 early and do not redirect the shell's own
  output. Its commands read no standard input (it is `/dev/null`), and only a script that reaches
  its end prints the completion marker that exit 0 needs; without it the outcome is `unknown` (#384).

For Password Manager Default changes:
- **A Default change** is `secrets.pm.default.propose {"alias": …, "account": …, "kind": "switch", "entry":
  "e…"}` (`kind` `switch`, `add_default` with the new password in `ephemeral.value`, `remove_default` with a
  `successor` whenever another entry remains, or `confirm_provisional`). It returns the proposal and, once, in `ephemeral`, the old and
  new plaintext passwords labelled `old (current Default)` and `new (proposed Default)`. The proposing agent
  reports the account, proposal ID and confirmation channel, and keeps both passwords out of agent chat.
  It then follows the proposal with `secrets.pm.proposal {"alias": …, "proposal": "p…", "wait_seconds": 120}`
  while you answer OS's own Telegram message or its card on the private UI's Passwords page. The result names
  the actual channels; when Telegram is down or the values exceed one message, the proposal waits on the UI only
  and the verdict directs you there. It expires after 15 minutes; only your bound Telegram reply or authenticated
  private-UI confirmation lets OS change the Default. No agent can confirm, even if the owner asked in advance.
  A delivered Telegram proposal accepts only the owner's reply to that exact message: YES/y/confirm or
  NO/n/decline, case-insensitively. An unbound yes confirms nothing. The first bound Telegram or private-UI
  answer decides once. `secrets.pm.entry.remove` of the Default and `secrets.pm.field.remove` of `PASSWORD`
  are refused `confirmation_required`. At most ten nonexpired proposals wait across all channels. The broker
  refuses an eleventh before changing the store (`proposal_limit`); a relay `rate_limited` refusal creates
  no UI fallback and removes that never-delivered proposal and its held new password. The nonsecret audit keeps
  the refusal's diagnosis.

An `unknown` operation keeps its locks, so later work on the same resource waits, and nothing is
retried before its effect was read back or resolved. What no readback can prove is settled by
the owner after checking native evidence, in one of two ways: j3w1's own
`sudo omctl host admin resolve op-… succeeded|failed apply`, or their tap on a
[confirmation card](#confirmation-cards) that the Director, or the lead of the operation's repository,
asks for with `admin.resolve` and the evidence it checked. Cards require a preview action of
`resolve_without_role`, which the classifier selects for UNKNOWN records classified as `ordinary_unknown`
or `cancelled_or_advanced`. Both paths record the outcome without restoring a role. While any operation stays
`unknown`, the monitor sweep's Watch wakes the running Director with one grouped mail. It lists every unsettled unknown
operation (the first 15, newly unknown ones first; then a count and `sudo omctl host admin status`, which lists them
all) with its id, its command, its reason and its settle route (an admin.resolve card request when the classifier
selects `resolve_without_role`, or the SSH command otherwise). It is sent again every 30 minutes while any of
them stays unsettled. A newly unknown operation wakes the Director at the next sweep in that same grouped mail
and restarts the 30-minute interval. `watch.json` records each confirmed grouped wake and the operations it named,
so a restart never repeats one; its Orca request is derived from the slot, the operation set and the Director's
Run, so a lost reply is retried under the same request and a changed set gets a new one.
An unknown `dev.roles.reconcile` also settles itself when a later `dev.roles.reconcile` of the same role, started
after it went unknown, verified that role live: the record ends `failed` with a verdict naming the proof
operation (its original verdict is kept only as `role_reconcile_verified.unknown_verdict`), resolved by `reconcile` as "later reconcile verified healthy"; only the root-side reconcile's own result
counts, never a caller's words. A reconcile that finds a role's terminal not live parks its record and reports
`reconciled_exited`; nothing repeats a reconcile on a timer, so no new operation appears per sweep. Resolving frees the locks and runs
nothing; the record keeps who resolved it and why (`owner`, or `owner-card` with the card's id). An
operation of a capability a later release
removed (`dev.projects.cleanup`, `dev.projects.cleanup.plan_read`, `dev.scratch.sweep`) stays in the store:
`host admin ops` and `show` still show it and `resolve` still settles an `unknown` one, but nothing can
request, plan or list that capability again, and it has no readback of its own. A request that waited across a reboot ends
`interrupted`. At cancellation, waiting operations end `interrupted`; typed work reaches its
native safe point (`safely-stopped`, or `completed-after-cancel` when already complete). A cancelled
push with a no-dispatch receipt ends `safely-stopped`. A cancelled push with its own matching SHA
receipt, including an already-current branch, ends `completed-after-cancel` even if a later signal ends
the executor. If a booked push refuses before dispatch after Stop persists and before the cancellation
sweep, settlement keeps it `unknown` with its reservation for owner resolution. When retained control
history cannot account for the epoch changes since the push was admitted, settlement keeps the same
Stop protections. Without a matching SHA
receipt or definite no-dispatch evidence, a cancelled push stays `unknown`. A started
release or push finishes, or an Orca update finishes or rolls back.
`owner.exec` is ended and stays unknown until checked, except while holding pacman's transaction
lock: that command finishes and is named in the stop receipt. Credential delivery stops.
`admin_cancel` is the internal cancellation path for one operation. None of these receipts prove
an absent agent exited or authorize a replacement. Finished operations are pruned after each sweep: observations after 3 days,
everything else after 30.

## Owner commands

On dev, from j3w1's own SSH session, run `sudo omctl --for-request REQUEST COMMAND [ARGS]` to mail a
command receipt to the Orca Run recorded on that exact owner request. Use its `oq-…` reference. For example,
`sudo omctl --for-request REQUEST host admin status` mails the command name, exit status and China time.
Command output stays on the terminal. OS verifies the recorded asker before starting and before
mailing. The command keeps its normal options and exit status. If delivery cannot be verified, OS prints
a separate message on stderr. When the verified receipt matches one open Workboard step's command part, OS
closes that step on exit 0 (on the last command part for multi-part steps) with that receipt as its note, or
keeps the step open with the exit error on failure; ambiguous, instruction/prompt-only and unmatched steps stay
manual.

A plain `sudo omctl COMMAND` from that same session settles its Workboard step in the same way, without a card or
a mail: it must match the command part of exactly one open step. An agent's command never settles a step.
Steps that j3w1 runs without `sudo`, with redirected output or outside `omctl` are finished by hand.
`omctl tasks needs-you` lists every step that is still open.

| Command | Does |
|---|---|
| `omctl host admin status` | Setup, mode, epoch, monitoring and operation counts, exit 1 while an outcome is unknown or a public operation count is unreadable; with sudo, also which outcomes |
| `omctl host admin capabilities` | The [capability table](#capability-table); `--json` for all of it |
| `sudo omctl host admin ops` | Open operations, newest first; `--all` for finished ones too |
| `sudo omctl host admin show op-…` | One operation's record: its source, notice, steps and outcome |
| `sudo omctl host admin setup apply` | Binds the owner, the edge and the native placements, and brings the administrator up once |
| `sudo omctl host admin stop apply` | [Current control entry](../agents/ROLES.md#stop-pause-and-resume) |
| `sudo omctl host admin resume apply` | [Owner-shell compatibility entry](../agents/ROLES.md#stop-pause-and-resume) |
| `sudo omctl host admin installs off apply` | Turns automatic OS installs off at once without a card (stays off by default; turning on requires j3w1's own card, not before Jan 11) |
| `sudo omctl host admin resolve op-… succeeded\|failed apply` | Settles an `unknown` operation from what you checked, frees its locks and runs nothing. When the preview selects `resolve_without_role`, your tap on a [confirmation card](#confirmation-cards) can also settle it. |
| `sudo omctl host admin reconcile apply` | Retries deferred settlement, reads native outcomes and starts admitted waiters whose blockers have cleared |
| `sudo omctl host admin monitor` | The monitor's last sweep, one line per area; `--json` adds incidents, what it held back and the outbox |
| `sudo omctl host admin probe` | The [boundary probe](#the-boundary-probe); `--evidence DIR` records the result |

The unattended deep-review proof reads Pod logs as the `j3w1` account; this proof trusts the same account as the merge itself does and is no protection against that account.

Each `--json` result (`status`, `capabilities`, `ops`, `show`, `probe`, `monitor`) carries the same
top-level `contract` as the `CE` server's results, read fresh, and their text ends with one line naming the release
and the guide, such as `OS 4.4.2 · CE guide for omctl 4.4.2`.

Every command without `apply` changes nothing and shows what would happen. The full syntax is in
[COMMANDS.md](../reference/COMMANDS.md#help-host-admin).

## Credentials for executor steps

A `om-govx` or `om-govr` unit names its credentials with `LoadCredential=`; systemd fetches each
from the credential socket when the unit starts and keeps it in the unit's private credentials
directory. The value is never in a command line, an environment, a record or a reply, and Hermes
never holds it.

- The service delivers only what the row lists (the Credentials column below), once per step, while
  the operation is starting or running, OS is set up and not stopped, and the plan still holds; a
  readback step of an `unknown` operation qualifies too. A refused delivery leaves the credential
  empty, and the step does not run.
- A native placement must be yours, of class `NATIVE_NONEXPORTABLE` and for the admin executor; it
  is read at effect time, without following links, with owner, mode, size and shape checks.
  `github-native` is gh's `hosts.yml` login for `github.com` and `j3w1` alone (a keyring login is
  refused), and every GitHub step first checks that `GET /user` answers `j3w1`. `gateway-key` is one
  unencrypted ed25519 key only you can read, matching the recorded fingerprint.
- The credential `step` carries the step's inputs, plan facts and your login and numeric GitHub id,
  so no request content appears on a command line.
- The credential service cannot observe a native caller in its sandbox, so these steps of a typed
  caller have their native observation in the governed root entry instead. Delivery still checks
  the protected binding under the store lock.
  - The secret-free root instruction (`step`) of `dev.orca.maintain`. Its
    root entry performs the full native binding before any effect, after waits, and at its final gate.

  For other admitted typed-caller executor steps, delivery accepts the launcher's proof for the exact
  operation, unit and credential set. This includes the known `git.push` base probe and its staged bundle,
  and the `secrets.input` target probe. The credential service checks the same proof and all protected
  caller and source records under its lock. Newly covered root steps repeat the native binding before
  any effect. A missing or mismatched proof never supplies a delivery exception. The credential service's
  confinement stays in place.
  A refusal emits a bounded redacted category/code/message to its root journal and delivers nothing.
- Steps of an operation admitted from a [confirmation card](#confirmation-cards) use owner-sourced
  delivery without a native caller read.
- `dev.reboot` and `dev.system.maintain` are confirmation-list operations (generic delivered WorkRecords
  handover requests were retired in R3); when admitted from a confirmation card they use the owner-sourced
  delivery above, while a post-merge `dev.release.install` ship-card operation carries its authenticated
  ship-card launch proof through `om-govr-…`.
- `owner.exec` uses the owner account and its logins.

Placement details are in [SECRETS.md](../secure/SECRETS.md).

## GitHub (`G`)

Each G row runs in its own `om-govx-…` unit with your gh login, on any `j3w1/…` repository. It calls
a small, fixed set of REST routes on `api.github.com`, with no redirect and no proxy; no input
becomes a route. The result is what GitHub reads back, never a copy of the request.

| Row | Checks first | Sends | Reads back |
|---|---|---|---|
| `github.issue.create` | Your newest issues, for this operation's marker | `POST …/issues`: title and the marked body | Issue number and link |
| `github.issue.edit` | The issue exists and is not a pull request; only changed fields are sent | `PATCH …/issues/N`: title, body (marked) or state | The fields as GitHub kept them |
| `github.issue.comment` | Nothing | `POST …/issues/N/comments`: the marked body | Comment id and link |
| `github.pr.create` | The base is `main`, the [allowed task branch](#pushing-a-branch-git) exists on GitHub, no other pull request is open from it | `POST …/pulls`: title, head, base, marked body, draft | PR number and head sha |
| `github.pr.merge` | Eligibility, below | `PUT …/pulls/N/merge` with `sha` = the planned head | `merged: true` and the merge commit |
| `github.labels.delete` | Exact names, protected labels, and a verified archive | `DELETE …/labels/NAME` for each exact current match | Every requested name is absent and the retained label rows match the archive |
| `github.actions.rerun_failed` | The run belongs to the repository, has finished and failed | `POST …/actions/runs/ID/rerun-failed-jobs` | The run's new attempt number |

- **What OS creates carries the operation's marker**, an invisible `<!-- ce-op:op-… -->` at the end.
  Creating an issue or a pull request, or editing an issue's body, first looks for an item already
  carrying it (among your newest 100 issues) and returns that, so a retry never opens a duplicate.
  A marked item whose text differs from the plan is refused (`marker_conflict`), and so is text
  that already holds a marker (`marker_in_body`). A comment has no such search: its `client_ref`
  makes a retry safe.
- **Typed issue and PR writes refuse metadata.** The planner refuses labels, assignees, milestones,
  Project fields and issue types with `unknown_key`. The executor checks again and refuses with
  `metadata_field`. Set workflow labels with `gh` through `owner.exec`.
- **Who wrote it.** `github.read` of issues, pull requests and comments reports GitHub's author of
  each; `github.attribution` is admission's source check.
- **Anything else** (`gh release create`, settings, starting workflows) goes through `owner.exec`.

**Deleting repository labels.** A verified repository lead uses `github-label-delete` for its own
repository. Send one request per repository through `omctl tasks operation request --json`.

```json
{"capability":"github.labels.delete","args":{"repo":"j3w1/os","names":["area:legacy"],"reason":"#991"},
 "client_ref":"labels-991-os","authority":{"duty":"github-label-delete"}}
```

For a registered repository without a lead, the verified Director supplies
`"authority":{"card":"Remove unused labels in the example project after #991."}` and that repository's exact
name and label list. Each card shows one repository and every requested name. OS runs the
operation after j3w1 approves. A repository with an assigned lead uses the own-repository duty,
including while its lead is parked.

Send exact, case-sensitive names. OS refuses the whole request for `priority:*`, `release:*`,
or a protected priority label. It reads all label pages and
the affected open and closed issues and PRs. Admission hands off the operation to its family
launcher, which saves and verifies a private
`~/archive/<repo>/github-labels-<operation>.json` before it starts the DELETE step. Each row saves
the name, color, description, ID and default flag. The DELETE step rechecks the archived catalog and
the exact current row before deleting by name. It succeeds only when GitHub reads back zero requested
names and the retained rows match the archive. Follow an unknown outcome through the existing native
readback and the saved archive. Reuse the same `client_ref` to read an open, succeeded or unknown
operation, or to retry a definite failure before DELETE.

**Merging.** The plan binds the pull request, the head sha the caller saw, the base `main` and the
method. Before its one merge request the executor checks that the pull request is open and not a
draft, still at that head, merges into `main` from a branch of the same repository, has at least
one check run or status on that head with all finished and passing, and is mergeable by GitHub's
answer. Otherwise it sends nothing and names why (`head_moved`, `base_mismatch`, `fork_head`,
`checks_pending`, `checks_failing`, `no_checks`, `conflicts`, `behind`, `blocked`, …). A head that
moves after the checks is GitHub's 409: `head_moved`, never retried. Failed checks are passed only
when you say so: `override_failed_checks` with a `consequence` lets a merge past `checks_failing`,
after OS sends you that consequence. Pending or missing checks still refuse.

## Pushing a branch (`git`)

`git.push` pushes one exact commit to an allowed task branch of a registered project's GitHub
repository through the same login. Push and pull request creation allow the prefixes `om/`,
`hermes/`, `orca/` and `agent/` after refusing `main`, all `os/` branches, `orca/ce-lead`
and `orca/ce-director`. Force pushes and branch deletions go through `owner.exec` with a
`consequence`.

1. When its native caller requests it, OS reads the commit from `~/dev/<project>` with the confined reader and binds
   its tree and parents into the plan (`commit_missing` when it is not there).
2. OS packs only the commits GitHub's branch (or, for a new branch, the default branch) lacks into
   a bundle of at most 1 MiB, from your checkout's objects alone; the executor verifies it in a
   private, empty repository with Git configuration, hooks and filters off.
3. A commit that changes `.github` needs a `consequence` (`workflow_change` otherwise): its
   workflows run on push, before anyone reviews them.
4. It pushes `<commit>:refs/heads/<branch>` and succeeds only when the branch reads back at that
   commit. A branch already there succeeds without a push.

| Refusal | What to do |
|---|---|
| `commit_missing`, `not_a_commit`, `commit_unreadable` | Commit it in the task worktree first |
| `fetch_first`, `non_fast_forward` | `git fetch` in `~/dev/<project>`, rebase onto GitHub's branch, ask again |
| `bundle_too_large`, `too_large` | Split the change, or push it through `owner.exec` |
| `plan_mismatch`, `fsck`, `bundle`, `bundle_verify`, `unbundle` | Nothing was pushed; ask again, report it if it repeats |
| `push_rejected`, `readback` | GitHub refused the push, or the branch did not read back: read the verdict, look at the branch |

## Task worktrees (`T`)

### Work summaries and role communication (`W`)

The legacy `tasks work` CLI (`tasks work`, `record`, `result`, `route`, `show`, `fallback`) and the
old `admin/work/records.json` WorkRecords store are retired (R4). Live work state comes from Pod
(`pod status --all --json`) and Orca (`omctl tasks status --json`,
`omctl tasks board build --json`). In Telegram, `/os_work` shows the cached
[OS status digest](../agents/HERMES.md#telegram) without a model, and the full
[Workboard](../agents/ROLES.md#work-board-and-honest-observations) is at `/`.
OS keeps only the thin root-owned Telegram result queue (`pending-results.json` and
`delivered-results.json`) and thin role bindings (`roles.json`), using atomic writes under the
existing admin store lock.

| Capability | Result |
|---|---|
| `work.overview` (`project?`, `details?`, `generated?`) | With `generated: true`: cached OS status digest text, without fleet probes. Otherwise live project/Pod/Orca work overview from OS's read-only OM projection |
| `work.decisions` (`project?`, `task?`) | Read-only decision summary surface (no separate WorkRecords store; Pod and GitHub hold live decision records) |
| `work.handover` (`summary`, `project?`, `task?`, `delivery?`) | Verify the owner source, acknowledge first, and deliver directly to the target Orca Run (`om_telegram_results.py`); task/card replies bypass Director |
| `work.how_decided` (`summary`, `project`, `task?`) | Correlated question delivered directly to the target project lead's Orca Run |

The retired `work.yolo` capability and `tasks yolo` CLI are removed (R6b); see
[consent and yolo](../agents/ROLES.md#consent-and-yolo).

Keep the handover's `client_ref` on every retry. Native Orca Run delivery, the owner's receipt and
the role's result are separate facts. Unknown delivery is read back under the same identity,
never resent under a fresh identity. The operations use detached family fronts so a native relay
wait does not occupy the OM Hermes. Owner updates are verified through the existing admission
source checks; no caller supplies a trusted `source` or `role` dictionary.

The optional handover flag `yolo: true` (`/pod ... yolo`) is kept on the handover with j3w1's
verified source and exact words, and binds nothing: lead commissioning is removed
([lead task records](#lead-task-records)), and OS applies no yolo scope to Pod. A merge follows j3w1's `merge_authorization` in Pod or j3w1's words
recorded with `pod record --authorize --words "..."`; a summary is never promoted to authority.

The [role contract](../agents/ROLES.md#who-acts) owns project-less routing and fixed routes.
The native General placement prerequisite is specific:
General must already exist as a local Orca folder context at
`/home/j3w1/.cache/om/tasks/os/general`, named **General**, beneath the actual
Director worktree. OS only reads its exact folder identity, name and parent before any job
effect. The public interface has not established independent General creation and parenting;
this remains an unwaived native acceptance prerequisite. Setup metadata alone proves no usable
context. OS neither creates nor reparents General, substitutes a Git worktree for it, nor
registers a dummy OS project. A missing or unproved context refuses a new job before any effect.
The managed General area is kept; its disposable job worktrees are removed by hand like any finished task's.

Verified Director (`director`) and repository Lead (`lead`) seats return structured owner
replies through the narrow result client, with at most 64 KiB of nonsecret JSON on stdin:

```bash
omctl tasks result --json
```

#### Work status reports

The legacy `tasks work record` `report_status` client is retired (R4). Repository leads and Pod
coordinators keep live objective status in Pod (`pod status --all --json`, `pod record`) and Orca
Run threads rather than a separate OS work-status store. Write status lines, blockers and next
steps for j3w1 in short, nonsecret plain words naming what is waiting, why, who acts next, and
roughly when (using issue numbers as the only IDs). Workers report progress to their coordinator,
who updates the objective they coordinate.

Run `pod status --all --json` to see recorded waits across repositories.
Watch mails the lead when a dependency reaches an open owner card or question, when an unowned
pull request finishes its checks, or when a default-branch check fails or times out.
Watch uses the latest completed result for each workflow, or each app for checks without a workflow. Each failing head gets one immediate notice and one reminder if it stays red for an hour
with nothing running. The hourly list includes new quiet jobs, finished jobs whose tab is still open
after ten minutes, unowned issues and unowned pull requests without checks. A job qualifies after an hour without a Pod record when
it has no running worker, active check on its head, or open card. Changing a note or wait does
not earn a second notice. Messages start with `Watch: Standstill`. After an hour without a
complete check, Watch reports the gap to the lead and Director, then reports recovery.
A standstill notice with an uncertain receipt holds its items across recipient changes for 24 hours
from its first send attempt. Queueing alone starts no clock. After a day Watch may repeat a still-current
notice. Older attempted rows without a timestamp start the day at first observation.

#### Work requests

OM Hermes `work.handover` and `work.how_decided` deliver verified owner requests directly to the
bound Orca Run (target repository Lead or Director) through the root-owned `om_telegram_results.py`
front.

When a Director or Lead finishes or replies to an owner request, it writes a short structured
result through `omctl tasks result --json` with stdin JSON containing `request_id`, `outcome`,
`reason`, and optional `facts`, `dedupe_key` (safe identifier `[A-Za-z0-9._:-]{1,128}`), and
`thread_ref`. Admission pins the caller's peer and verifies its live Orca terminal, Run, and
`roles.json` binding via `om_admin_callers._role_sender` (accepting only verified `director`
and `lead` callers). Accepted results are appended atomically to root-owned `pending-results.json`,
and the Telegram relay picks them up within 30 seconds and records delivery receipts in
`delivered-results.json`, without a model intermediary.

Legacy work-record routing (`tasks work route`, `tasks work record`, `tasks work show`,
`tasks work fallback`), lead admission (`tasks lead`, `admit_task`, `admit_merge`, `set_queue`,
`record_proof`, `release_merge`), `work.safe_point` / `record_safe_point`, and Director
`assign_request` / `bind_programme_requirement` are retired (#403, R4). The lead sequences or folds
overlapping work itself using Pod (`pod status --all --json`), and `pod deliver` / j3w1's
`merge_authorization` own proof and merge authority.

The monitor records no main move and sends no main-moved notice since Pod 0.22. A worktree-ps
observation binds exact path and time; unknown host coverage is never an empty-work claim.
The `/os_work` digest puts open work and programme delivery first; open `/` for the full view,
and fresh top-level plain-text questions default to the Director.

[ROLES.md](../agents/ROLES.md#names-and-presentation) owns names, lineage and presentation
limits. The [Director](../../kit/templates/roles/director.md) and
[lead](../../kit/templates/roles/lead.md) entry guides link to that contract.

The lifecycle clients are `omctl tasks roles director ACTION [apply] --json` (the Director)
and `omctl tasks roles lead PROJECT ACTION [apply] --json`, with `start`,
`status`, `park`, `resume`, `reconcile`, explicit owner `retire` and `reestablish`, `switch` and `bring-back`.
Use `omctl tasks roles director status --json` to read the standing Director's role record and
observed terminal state.
From the owner's SSH terminal, run `sudo omctl tasks roles director reconcile apply --json`
or `sudo omctl tasks roles lead PROJECT reconcile apply --json`. Without `apply`, the owner CLI
prints a plan. It reports `reconciled_live` when Orca shows the exact recorded pane of a settled,
running role connected, or `no_record` when there is no role record.

A role starts only in its reserved folder. When a lead's folder is missing, `start` saves nothing, asks Orca nothing
and answers `role_worktree_missing` with the command that creates it:
`omctl tasks add PROJECT lead origin/main --branch os/PROJECT-lead apply` (use `os/lead` for `os`). Run it, then start the lead again.

When Orca's reply to a first start is lost, the role record keeps that start as pending and every action reports
`role_launch_pending`. Run `reconcile apply`: on the same Orca runtime it clears the start (`first_launch_settled`) once
120 seconds have passed, no Run was requested, and two reads in a row show no tab in the reserved folder and no process
of that session. It starts nothing. Run `start` again. When a proof is missing, it changes nothing and names it.

A first start that already asked for its Run needs its tab. Keep the tab open and run `reconcile apply` while its agent
runs: it takes the start over when its Run was saved (`first_launch_recovered`). When that tab is closed, the start stays
pending. If Orca had refused the Run, `reconcile apply` clears it after the next Orca start. If Orca had created the Run,
no command clears it yet, also not after an Orca restart.

When a complete local inventory shows the old handle is gone, the owner CLI can rebind a running
or parked role on the same boot. It requires one connected pane in the exact reserved worktree and
the installed provider process on that pane. The process must prove the retained session and
exact standing role MCP flags, with no owner-session opt-in. Reconciliation of a reopened
lead whose standing browser scope is `none` accepts an absent scope variable. A conflicting
scope holds reconciliation, and a scope-bearing role must prove its exact scope. Claude proves model and
effort through its arguments or a fresh status sample from the retained callback. Codex proves
the resumed session in its arguments and the matching session, model and effort in its footer.
The retained Run must read back the replacement pane as its coordinator. OS attaches the Run
when the pane has no current Run and reuses an exact binding Orca already reports.

On success, `reconciled_rebound` records both bindings and the reason in role history. History certifies the old
provider's exit only when OS can verify the recorded process ended. Missing or conflicting
required evidence holds the restore and keeps the role record intact. If the hold comes after Orca
accepted the Run attachment, the next owner reconcile can verify that attachment and finish.
For a native restore that lacks exact route or launch proof, use the normal
[bring-back](#switch-or-bring-back-roles) after an authorized exit and positive exit proof.
The reconcile command launches no session. The `tasks roles` CLI accepts
`--client-ref` but does not use it. The result is the role readback, without a managed
operation reference or admission reuse fields.
An unavailable Claude route may include a finite `readback_reason` in the public
role result, identifying the failed projection, inventory, Run, process, ancestry,
worktree or deadline check. It includes no native values or exception text and
does not establish capture, exit or permission to replay. The outcome remains
unknown; the exact recorded binding and all admission checks still apply.
The Director is a Claude or Codex session (role record `director`). The Hermes Director is retired
([HERMES.md](../agents/HERMES.md#the-retired-hermes-director)).
An explicit `dev.roles.park` ends the named role's session. OS requests closure of the exact
terminal and records the exit before marking the role parked. An already-exited role can be parked
after OS checks the recorded terminal. The lead keeps its reserved worktree and Run. When
the result is uncertain, inspect the role record before resuming the retained session with
[bring-back](#switch-or-bring-back-roles).

Retirement requests closure of a recorded terminal that Orca shows connected before marking
the role retired. `reestablish` accepts a parked or retired lead or a retired Director.
First verify that the old session has ended. OS cannot confirm this in every case.
When the retained Run is missing, `reestablish` creates a new Run and saves the previous
and current runtime bindings in history. It starts a fresh session itself. The old conversation is not continued.
Do not start the role again.
`status` is read-only;
a transient read failure invalidates route proof without changing a known
running/parked lifecycle. A status read that overlaps another read which recorded a failure refuses
`status_read_overlapped`, writes nothing and is retried; the earlier failure stays until a later read succeeds.
Unavailable or inconsistent pre-effect reads during
`park`, `resume` and `retire` preserve that intent too. Positive identity conflicts
in those actions leave a held record; use an owner-admitted `reconcile` or `resume`
against a fresh matching binding. Unknown mutations require reconciliation.
Settled role histories fold into bounded digest chains and an exit ledger. Exit
proofs still needed by unsettled work or a live task's assignment chain stay exact;
only a necessary set that fills the record holds further changes. Unreferenced
exits eventually leave the ledger and become unverified, never inferred from a
digest or absence. Referenced work, delivery and role operations survive the
monitor's ordinary age-based pruning.
An unreceipted terminal launch retains its kernel boot before dispatch. Only a
later boot plus an owner-admitted `reconcile` can release that uncertainty, and
`resume`, `retire` and `reestablish` each recheck it. This permits no reboot;
the same boot, an Orca restart, a missing tab and a legacy record without the
retained epoch all remain held.
Trusted role agents use the pinned owner-request read endpoint, rather than
claiming the owner's SSH identity. OS records requested and effective routes
separately. Unknown/mismatching facts stay unverified and never select another
model. Usage-window displays are bounded observations, distinct from a
provider-blocked request; missing, stale or partial limits remain unknown.
Claude's public agent inventory uses a fixed pinned `claude agents --json` read with host
PID visibility. Its UID, executable, PID/start ticks, cwd and Orca ancestry checks also run in
that fixed confined host reader, before and after the projection join and after the outer native
bracket; the generic reader cannot check host PIDs through its private `/proc`.
The other observation protections remain. Generic readers keep their private
PID namespace. The role reader has one 15-second monotonic budget: only a missing status
projection may wait for a late callback; stale, foreign, partial or unsafe evidence stays
unknown. The fixed provider read and Orca MainPID read each take at most five seconds and
the remaining budget. The final join rechecks actual projection freshness and process identity.
An uncertain read cleanup remains `read_cleanup_unknown` and starts no further native read.
This bounds the leaf read; the surrounding terminal/Run/epoch brackets retain their own limits.

In Claude Code, pressing Left Arrow on an empty input line or using `/bg` moves the
conversation into the background. Role status reports `role_process_duplicate` when it
finds both processes. To disable the Left Arrow shortcut, run
`claude -p "/config leftArrowOpensAgents=false"` as the owner. This is a global Claude
setting.

If a background copy caused the duplicate, write a handoff note first. Keep the agent view
enabled (`disableAgentView` off) so you can identify the copy's ID in `claude agents --json`.
Run `claude stop ID` followed by `claude rm ID` without force. Avoid Esc in the Claude agent
list because it exits Claude in that tab. For recovery by adoption, exit Claude normally
and leave the role tab open.
Get the owner's approval and follow the [tab adoption procedure](#manual-role-recovery)
from that shell.
Read the role status again with `omctl tasks roles director status --json` or
`omctl tasks roles lead PROJECT status --json`.

A fresh positive mismatch or native limit records one coalesced owner notice per
invocation, code and administration epoch in Needs you, and pending deliveries
name it. The same record admits one model-free Telegram notice and keeps its
delivery receipt. An uncertain send stays unknown and is never replayed by a
later status read. An open notice expires after seven days; recovery clears
the role pointer without silently closing its notice. No notice authorizes a
route change.
OM Hermes checks read managed configuration; they do not prove the running
gateway's exact session or effort. An idle lead with complete no-open-work proof may park
through the narrow `dev.roles.park_idle` routine, which the Director runs by hand under its standing duty;
the monitor never requests it, because nothing changes a healthy agent's state by itself. The lead's process and
worktree remain reserved. The proof reads Pod's own list (`pod status --all --json`): any open objective
of the lead's repository is open work, and a list Pod cannot give, or an objective log of that repository it
cannot read, is `work_inventory_unknown`, never "nothing open". A current owner request still recorded, sending or unknown for that lead is open work, as is one the lead received or consumed within the last 30 minutes (`IDLE_REQUEST_GRACE`, measured from the first positive delivery readback or consumption and checked at the role parking effect) without starting it; a withdrawn, stopped, answered, old-epoch or other-lead request is not. The first positive delivery readback records `delivered_at` once; later sweeps or readbacks never refresh it. Legacy delivered rows without that timestamp retain only their bounded creation-time grace, rather than inventing a recent delivery. The pass that resumes a lead for a waiting request reads the lead's role once, fresh, and sends in that same pass when it is running. An admitted resume uses the exact live binding, or,
with positive exit evidence, binds the old runtime to the new exact handle,
incarnation, provider session and retained Run. For Claude roles, OS reads
only that prior binding's verified `provider_session` from its role record. A
regular owner-owned session file in the provider's exact worktree store permits
`--resume SESSION`, with the lead's retained model and effort choice (its default
when no choice exists), name and status settings. The
readback must report that same session; a different one holds with
`provider_session_changed`, without another launch. A positively missing session
or no recorded session uses a fresh UUID. An unreadable store, a symlink at any
folder of the store path or at the session file, a partial read, or an adapter with no session reader (or any other verdict) holds
before launch with `provider_session_unknown`; a later admitted resume can retry. OS checks file existence and type, never session
contents. The result and role record retain `session_reuse` with its mode,
recorded session (or null) and reason.

Before a launch, `run_not_bound` keeps a retained Run held by a live, unreadable or unproved tab. A positively
closed holder in the role worktree can release it. After a reboot, a stale pre-boot holder can also release it:
Orca must answer `terminal_handle_stale` for that exact handle, the Run's own `run-show --full` `updated_at` must
include a timezone and be strictly older than the kernel boot (`/proc/stat` `btime`), and the role record must
retain a boot exit proof for that Run and worktree ending at the current boot. A second Run read must retain
the same id, holder, timestamp and `consumer_generation`, under the same kernel boot and Orca invocation.
A Run updated at or after the boot keeps refusing this recovery; unreadable or contradictory evidence does too.
The same check runs again when binding the new tab; no missing tab alone authorizes takeover.
Only a boot proof already stored in the role's `exit_proof` or `runtime_history` counts. A role retired before
this boot without that stored current-boot proof keeps refusing reestablishment from a stale pre-boot holder,
before the retired record changes; a freshly re-proved exit alone does not release the Run.

Positive exit proofs are a changed kernel boot, an admitted maintenance receipt,
an exact native exit receipt, or `orca_restart`. Without a maintenance receipt,
`orca_restart` requires one bracketed read of the same kernel boot and a new
active Orca service invocation: complete worktree inventory omits the exact old
handle and incarnation, showing that handle reports `terminal_handle_stale` or
a different incarnation, and the recorded Claude provider PID and start ticks
are positively gone. For Codex the old handle must report `terminal_handle_stale`
(a recycled handle does not count), and its recorded session must have exactly
one trusted rollout file in Orca's Codex session store. A bounded host `/proc`
read must prove that no process of j3w1 has that rollout open, including an idle
Codex or a process outside Orca. It checks both the file's device/inode and
rollout names for that session, including deleted files; it reads no transcript,
arguments, environment or account. Complete process and descriptor inventories,
process start ticks and rollout identity must remain stable across the read.
An owner process in kernel state `Z`/`X` is omitted only when its stat reports
one thread and its complete task inventory contains only its leader; a dead
leader with live threads is unproved. This reads host `/proc` from the root role
front. An inaccessible process or descriptor, including a non-privileged reader's
denied read, stays unknown; no privilege is widened or incomplete scan accepted.
An idle process with an old, unwritten but open rollout still holds the role.
Continue in Chat and an account switch supply no exit proof.
The rollout proof depends on Codex keeping its session rollout open while alive,
observed with Codex 0.169.0 and Orca 1.4.261 on dev, idle sessions included. Recheck
that dependency when the provider changes. These are current kernel observations,
not a reservation against future opens: a process can open the rollout after its
descriptor reads, and a dormant Continue in Chat pane can start a process later.
The read also assumes a live Codex leader shares the session descriptor table with
its threads. It does not inspect separate per-thread descriptor tables. A racing
inventory or descriptor makes this single bounded attempt unknown; it retries no
launch and starts no recovery by itself.
The epoch must remain unchanged through the read. Any
partial, unreadable or contradictory fact stays unknown. A retained restart
proof applies only in its same boot and exact new invocation; Codex re-proves
its complete restart evidence on each read rather than trusting a stored
`orca_restart` proof. Its native exit, changed boot and
admitted maintenance proofs retain their separate requirements. Absence alone
never permits another launch; an unreceipted launch still requires the boot
recovery described above. These observations start no role by themselves and
add no caller-supplied session, handle or proof argument.

Recovery after an Orca restart (#361):

- **Retire of an ended role.** `retire` presents the role with the exact exit proof it observed (a changed boot,
  an admitted maintenance receipt, `orca_restart` or a native exit). When Orca reports the recorded tab
  `terminal_handle_stale`, retirement skips only that tab's rename and readback, and records the skip.
  - Worktree metadata is still set and read back.
  - A live role, any other Orca answer and any other action keep the full presentation.
- **A new request after a proven end.** A `reconcile` that proves its intent's binding ended (`binding_exited`,
  or an adoption) is a positive end, once per intent. The owner's next role action is therefore a new request.
  - The superseded UNKNOWN action is settled `failed` with a `superseded` verdict and is never replayed.
  - Within one generation an identical open or UNKNOWN action is still returned.
- **Adoption.** After an Orca restart or a plain reboot, `reconcile` can adopt a live Director
  or lead when the kernel proves an OS launch for the retained role in its worktree and no other
  live process holds that role or session. OS compares the executable, provider settings and
  retained session or launch nonce. Orca pane keys, tab and leaf IDs, incarnation and Run holder
  details are recorded as warnings if missing or inconsistent. Identity reconciliation leaves
  Run ownership intact. To bind the retained Run deliberately, run
  `orca orchestration run-use --id RUN` from the seat's own pane.
- **A tab Orca restores itself (#357).** OS launches a role as `<agent command> || exit $?`, so a failed start
  or a crash ends its pane, while a clean `/exit` or `/quit` keeps the shell. A tab Orca restores itself runs
  Orca's own resume command instead, so a failed restore there still drops to a shell that Orca's mail wake types
  into; end such a tab by hand (exit its shell) and never close it.
- **A started request follows its role (#365).** A consumed or started owner request keeps its holder until the
  role record proves that holder's binding ended: an exit entry of exactly that binding (`orca_restart`, `boot`,
  `native_exit` or `maintenance`), or its retirement with that exit and the reestablishment. Then the role's
  current, natively verified binding of the same role, Run, provider session and owned worktree takes it over at
  its next consume, begin, result, typed operation or lead start. The move is recorded in the holder's `moves`
  (at most eight) with the old binding, the proof and the time. Operations admitted under the old holder are
  never rewritten or replayed; only new admissions use the new holder. Anything less refuses as before.
- **Completing a launch or resume.** A pending Claude or Codex launch or resume needs the intended terminal,
  incarnation, provider session and bound Run, with the requested model and effort. A fresh Codex launch takes
  its session from the exact actor's current OS footer under the verified Orca screen contract
  (including 1.4.261). A recorded session must still match. Matching readback sets the phase to `ready`
  and settles the UNKNOWN action as `succeeded`. If Claude reports a different route, OS retains
  the verified session and process and waits for matching readback or proof of exit. The original action
  keeps its claim until its operation records that result. After completion the lead or Director can
  change model and effort in the tab. OS adopts a Codex lead's new route only if Pod enables it.
  Reconcile reads back only; it never launches or sends input.
- **Launch tabs.** A failed launch records the tab it created before any later refusal. A tab it created but
  could not record is closed only when Orca shows it disconnected, with an exit receipt, no agent and no other
  pane in its tab. Otherwise it is kept in `launch_leftovers`.
  - A recorded leftover refuses as `launch_leftover_open`. An extra agent tab or an unproved extra tab blocks
    binding verification and is named in the `native_inventory_incomplete` message.
  - When verifying the Director's binding, OS can exclude a separate connected pane named Terminal, Shell,
    bash or zsh. Orca must identify the exact local pane as agent-less and show a single terminal leaf in its
    visual tab.
    A complete kernel process census after the pane reads must show its sole process is a foreground login
    shell with no child or other process on its TTY or in its session.
    Workboard writes use that same binding check. OS leaves the shell alone, and a recovery launch still
    requires the ordinary empty-slot proof.

#### Lead model and effort

Claude Opus 5.6 medium is the default for the os and pod leads, Sonnet 5.6 medium for the others. A fully joined live observation of
another model or effort is accepted and retained as the lead's current route,
without a park, routing block, corrective card, relaunch or Director correction.
Status and the board show current and default together. Provider identity,
process, session, terminal, incarnation, Run, worktree, freshness and Stop checks
still apply. A genuinely recorded non-Claude lead receives one informational notice
per invocation and epoch and remains routable. The Director starts on the same default and keeps its own
verified route.

#### Switch or bring back roles

`dev.roles.switch` is on the confirmation list (generic delivered WorkRecords handover requests were
retired in R3 and refuse). From the Director's tab, propose one confirmation card with
`omctl tasks operation request --json` using `authority.card` for the whole batch:

```json
{"capability":"dev.roles.switch",
 "args":{"targets":[{"role":"lead","project":"theme","model":"claude-opus-5-6","effort":"high"},
                    {"role":"lead","project":"pod","action":"bring-back"}]},
 "client_ref":"theme-and-pod-1","authority":{"card":"Switch theme and bring back pod."}}
```

One card displays and approves the whole batch and its saved role binding generations.
If a target binding changes before approval takes effect, ask for a new card. Omitting `action` switches the role
to a fresh session, on the retained route when no route options are supplied. Use `"action":"bring-back"` to
resume the exact saved provider session and route for a parked or retired role, or a role whose program
has already exited. Use `"action":"restart"` (without route overrides) to restart one live, idle seat
keeping the exact same model, effort, settings and conversation: OS proves the exact pane, single-tab
reserved workspace, live fenced provider process (comparing PID and start time), absence of running
background child work (`seat_background_work`; for Claude only `_idle_claude_service` children such as
`daemon run`, `--bg-pty-host`, `--bg-spare` and unprompted bg sessions are normal; Codex and Antigravity
have none), idle turn (`tui-idle`), empty input line, and retained session file both before and right
before closing the pane (if any proof is unreadable or fails, OS holds and restarts nothing). Wakes that
live only inside a provider session cannot be read from outside and are not preserved across a restart.
When the owner's `single_seat_restart` switch in admin state is `on` (default `off`, paused under Stop,
switched on only by the owner's card and not before Jan 11), `director-standing-delegation` may run a
single-lead `dev.roles.switch` with `"action":"restart"` without a confirmation card, one at a time
(a second restart while one is pending, or restarting the same lead again within 10 minutes, goes to a
confirmation card). Restarting the Director itself, any model or effort change, fresh session, multi-seat
batch, or `bring-back` still requires a confirmation card.
Bring-back accepts the role and,
for a lead, its project. OS requires the saved session file, positive exit evidence, a clear role worktree and
the retained Run. After creating the pane, it verifies the resumed provider and Run before recording the role as
running. An unproved launch holds with the available evidence. The Director runs last when included.
If an earlier target has an uncertain outcome, the Director stays available to read it.
The switch front allows eight targets per batch. When there are more, OS reports how many
batches to submit before it admits an operation or opens a card.
Keep the same targets and `client_ref` to read back a lost reply. A new, deliberate attempt uses a new
reference after reviewing the recorded outcome. The operation records each target's outcome and continues with
the remaining approved leads while their authority and bindings still hold. The batch succeeds when every target
succeeds. An unverified effect makes the batch outcome unknown.

From j3w1's SSH terminal, omit `apply` to preview:

```bash
sudo omctl tasks roles lead theme switch --model claude-opus-5-6 --effort high apply --json
sudo omctl tasks roles lead pod bring-back apply --json
```

Use `director switch` and `director bring-back` without a project. The Director's switch accepts
an explicit provider with its model and effort. A Codex choice must be enabled in Pod.
A lead switch can select a Claude model or effort. With no route options it starts a fresh
session on the retained route.

Immediately before a switch closes a pane, OS compares its runtime, handle, incarnation and
worktree with the recorded role. A replacement requires positive exit evidence. OS verifies a
successful native close against the same runtime's complete terminal inventory, or uses an exact
native exit observation. A changed kernel boot proves the old process exited, and the new inventory
must still show the seat clear. A refused or uncertain close holds the switch. The operation and CLI
report the actual result for each target.

Closing a tab also frees the Run its session held and raises the Run's generation by one (Orca 1.4.317). A switch
accepts exactly that change after its own close: nobody holds the Run, and its number is unchanged or one higher.
Any other number, or another holder, stops the switch. A role whose tab was already closed or whose session already
exited can be switched directly, at any later Run number, once OS proves the old session gone, the reserved
workspace empty and the Run free of any other holder.

If a switch closed the old tab but started no replacement, the role record keeps the unfinished switch:
`status` shows it under `pending`, and another action reports `role_launch_pending`. Close every other tab in the role's reserved workspace, then run
`reconcile apply` from another terminal. On the same Orca runtime, reconcile proves twice that the old and the
planned session are both gone, the workspace is empty and the Run is unheld. It then clears the unfinished switch
and leaves the role `parked` (`failed_switch_cleared`); it starts nothing. Run `switch` or `bring-back` next. When a
proof is missing, reconcile changes nothing and names it. If the tab creation was already sent and its reply was
lost, reconcile waits 120 seconds from that moment before it can clear the switch.

`reconcile apply` clears a `start`, `resume`, `bring-back` or `reestablish` in the same way when Orca never confirmed
its new tab (`failed_start_cleared`). The role keeps the state it had before, so run the same action again. For these,
and for a switch after a reboot, the Run may still name the closed old tab.

Two attempts of a role that ran before are not cleared on the same Orca start. `status` keeps showing them as pending,
and every other action is refused. The next Orca start alone does not finish them. After it, a person runs the command:

- The attempt saved its new tab but was never proved (`rebind_record_unverified`, `rebind_pending_unverified` or
  `rebind_no_candidate`). If Orca restored that tab, `reconcile apply` takes over a `resume` or a `bring-back`. After a
  `start` or `reestablish`, close the restored tab and run `bring-back`. If Orca restored no tab, run `bring-back`; it is held with
  `run_holder_unverified` while the Run still names the attempt's own new tab.
- A switch without a reboot, whose Run still names the closed old tab (`role_launch_pending`, "Another seat holds the
  Run"). Run `bring-back`, then `switch` again.

A `retire` that a reboot interrupted is finished by running `retire` again: no process may hold the old session and the
role's workspace must have no tab.

OS reads the full retained Run and a complete same-runtime terminal inventory before creating
the pane and again before binding the Run. A Run can be used when it is unbound or when its recorded
previous holder is positively absent. If the program exited but its tab is still open, you can run
`bring-back` without closing the tab. OS uses the same exit evidence as a switch and checks that no
process still holds the session or terminal. If the old pane is still listed, Orca must confirm its exit
again before OS takes the Run. Hold on a live or reused handle, unreadable or changed binding,
or retired Run.

For a parked lead, `resume` (host command and `dev.roles.resume` alike) checks the retained Run first.
When the Run still exists on the same runtime, `resume` continues the old session on it and answers
`Continued the old conversation.`. When Orca answers `run_not_found`, `resume` accepts that missing Run
only when two complete terminal inventories read before and after `run-show` name the same runtime and
neither lists a live or conflicting pane; it then reuses the `reestablish` path to start a fresh session
with a new Run (preserving exit-proof, session-absence and card checks) and answers
`Started fresh: the old work list was gone, so the old conversation does not continue.`. Anything unclear,
a runtime that changes between reads, a live pane, a retired Run or an unproved exit of the old session
starts nothing and names the reason. `bring-back` still holds on `run_not_found` and suggests
`sudo omctl tasks roles lead PROJECT reestablish apply --json` when no tab remains in the worktree.
First Run creation uses the existing start path. That path has no native request staging for a lost reply.

When `resume` or `bring-back` sees the exact recorded pane connected, OS inspects host `/proc`
under Orca's pinned service PID rather than treating a connected terminal as a live agent:
it returns `already_running` only when a verified matching fenced provider runs in that pane;
holds without native writes on any unfenced or foreign provider, busy shell, session live elsewhere,
or unreadable process evidence; and only when the exact pane holds a verified idle login shell with
positive host-wide provider absence does it recheck the pane, close that shell via the outgoing close
guard, and launch a fenced replacement pane bound to the retained Run and recorded session (never raw
in-pane PTY injection).

After an Orca runtime change, recovery checks the reserved workspace for a verified OS
provider before creating a tab. A single fenced provider on the retained session and route can
be adopted with stale or absent Orca layout data. A hand-resumed or unfenced provider needs a
normal exit and a fenced relaunch. Inspect a foreign provider session before recovering the
retained session. When a running, parked, or retired standing-role record's pane is provably gone (absent from a
complete inventory on the current Orca runtime, `terminal show` confirms absence, no live
provider process holds the session or handle, and no other tab occupies the reserved worktree),
`bring-back` treats the seat as stopped with no owner card: it accepts a forward `run_generation`
on the retained Run (for example after an earlier `run-use`), resumes the retained session when
its session file is available (or reestablishes a fresh session on the same retained Run for a
vanished running seat when it is not), and advances `run_generation`. OS keeps exact pane and
process checks when closing an idle shell or settling an earlier native operation whose outcome
is uncertain.

To recover a restored or retired-by-accident lead pane without a relaunch, preview and apply from
j3w1's SSH terminal:

```bash
sudo omctl tasks roles lead PROJECT reconcile --json
sudo omctl tasks roles lead PROJECT reconcile apply --json
```

Check for `reconciled_rebound` with `state` set back to `running`, or `reconciled_retired`
(`absent`) when reconciling a retired record with no live process to sync a forward
`run_generation`. A matching Run generation is recorded when available. A Director or lead with an
unfenced provider exits normally and leaves the shell open before j3w1 runs the corresponding
`adopt-this-tab` command below.

The Director can also prepare a fenced exec in the idle shell. OS checks the caller's
worktree and the absence of another provider before printing the exec. Orca layout and Run
discrepancies are logged as warnings.

```sh
director_launch=$(sudo omctl tasks roles director relaunch-in-pane apply) && eval "$director_launch"
```

Once Claude opens, run `sudo omctl tasks roles director reconcile apply --json` inside that tab.
Reconcile verifies the retained session and launch arguments and records the new process.
The Director is launched without browser tools.

Never close a role tab before running `dev.roles.retire`. If Orca still reports the exact recorded
terminal in the recorded runtime with `connected=false` and `writable=false`, retirement can record
`terminal_disconnected_no_owner` as exit proof after a complete host `/proc` census rules out a live
owner of the recorded session, handle, or PID. A connected or writable terminal cannot supply this
proof. A live or unreadable owner holds retirement.

When an earlier `retire` close became unverified and persisted `retire_close`, a retry whose exact
recorded handle answers `terminal_handle_stale` and is absent from Orca's complete local terminal
inventory while a complete host `/proc` census proves no live owner process holds the recorded session,
handle, or PID records that readback in `exit_proof` (`terminal_stale_absent`), clears only its own
unchanged `retire_close` marker, and completes retirement so `reestablish` and `bring-back` can proceed.
A live or unreadable process, missing session, stale handle alone, mismatched `retire_close` binding,
or other Orca error keeps holding without a second close.

Orca keeps answering `terminal show` for a tab closed by hand until its next start. OS uses one
shared proof for "this tab is closed": either Orca no longer knows the handle (`terminal_handle_stale`
or `terminal_not_found`), or it reports the local tab orphaned, not connected, not writable, and with
exit cause `operator_close` matching the saved incarnation, while a complete host `/proc` census proves
no live process carries its handle, saved pane key, or conversation. A tab that sleeps, crashed, or
lost its connection does not count; an older record missing its recorded incarnation or pane key holds
and names the missing fact; an unreadable process holds and names the process. Retire, park, switch,
bring-back, Analyst replacement (`--replace-terminal` and hand recovery), and `close-analyst` all use
this proof. An Analyst whose tab was closed by hand before `close-analyst` ran is closed only after its
Run ownership is verified and its process and conversation are proved gone.

After an uncertain Run use, OS keeps the pane and pending evidence, including any exact request
ID returned by Orca. OS checks for a completed native receipt before retrying that ID, and only
publishes the running role after reading back the Run on the exact pane. While the attempt is pending,
read the role record and operation to inspect the affected pane. Orca currently accepts pane creation,
close and Run use as separate writes, so another Orca client can still act between a read and write.
Conditional native writes are tracked in #475.

Once Orca documents the restore primitives, verify capabilities on the active runtime before using
stable seat identities, guarded closes, or conditional Run binding. Restore events can trigger the
same native readback. Keep the current read-only fallback when any required capability is missing.
[Orca restore contract #56849](https://github.com/stablyai/orca/issues/56849)

#### Manual role recovery

After a host reboot or an unplanned restart most seats come back by themselves. Some coordinators still need a hand resume
after an Orca restart: one without a launch record, one whose record names no conversation, and two that name one folder.
The report names them.
For any seat the seat report still names, follow
[Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery).
From Telegram (including while the Director is down), `/os_recover` renders the read-only seat report
first with a link to `/agents` at the configured viewer and opens existing 15-minute confirmation cards
for Director bring-back (primary), idle Orca restart, drained Orca restart, or reboot.
Run `sudo omctl tasks roles report --json` first (read-only, works with no Director and monitoring off)
to inspect standing roles, coordinators and Lab Analysts in one same-runtime snapshot before acting.
For a Claude standing role or Lab Analyst, `DRIFTED` identifies a verified live process whose launch
arguments or browser scope no longer match its role settings. The report names the
statusline or MCP mismatch it observed. Unverified Claude launch evidence makes the report
incomplete. Recovery is a separate, guarded operator action.
A Director or lead with a verified OS launch in its role worktree and a single live provider can
reconcile even when Orca returns stale layout or Run holder details. The report includes those
details as warnings. An unfenced provider must exit normally before j3w1 resumes the retained
session with `adopt-this-tab`. For a foreign provider session, inspect which session occupies the
role worktree before recovering the retained session. Operations that close a terminal still verify
the exact target.
If Orca confirms a missing Run for a verified live lead, the report shows `HELD`.
For a running lead without process proof, a confirmed missing Run makes the report incomplete
with `rebind_native_unavailable` and `run_not_found`. A parked lead's status alone does not
tell you whether its Run still exists.
For a Pod coordinator, each `TWIN` row names an extra proved coordinator pane and the current Run
holder, with their handles, pane keys and incarnations. A pane with missing or contradictory
evidence may leave the objective row `UNKNOWN`. See [coordinator wakes and seat reporting](../agents/ORCA.md#coordinator-wakes-and-seat-reporting).
Before creating a replacement, verify the previous agent exited, its session and route are known,
and the worktree has no live or unproved occupant. Check the recorded Run and hold replacement if
its holder is live or uncertain. An already-bound fenced pane may be adopted under the restart
checks above. The `status` command alone does not prove those facts. From the authorized operator session, the
retained-role commands are:

```bash
sudo omctl tasks roles director bring-back apply --json
sudo omctl tasks roles lead PROJECT bring-back apply --json
```

After an Orca start this also works while the role's old tab is still listed asleep: run it alone, and close the old
tab afterwards. Do not open the sleeping tab first; Orca would start the agent there without OS's settings.

If Orca's layout readback blocks standing-role recovery, j3w1 can adopt the open
tab directly. Run the matching command inside that Orca tab, from the standing role's worktree.

```bash
sudo omctl tasks roles director adopt-this-tab
sudo omctl tasks roles lead PROJECT adopt-this-tab
```

The command takes effect with j3w1's own sudo. It records the override in the role's
runtime history and updates the role binding even when Orca cannot confirm layout or
the Run holder. In an idle shell it resumes the retained session with OS's role
settings. It refuses if another live process holds the role or its session.

`host orca resume-owed apply` brings owed seats back now, and checks readiness and outstanding
entries in sealed maintenance windows. Use the [manifest readback](../agents/ORCA.md#restore-agent-sessions-after-maintenance) for held entries.

The owner from SSH, or a verified Director or lead from their standing session, can retire a
sealed manifest with stale handles. Preview with `sudo omctl host orca retire-resume WINDOW`,
then repeat with the `apply` suffix. Apply takes a fresh, complete Orca terminal snapshot and
refuses if any listed manifest handle is still connected, the snapshot is incomplete, or the
manifest is being written. The manifest retains a retirement receipt with the checked handles,
snapshot time and operator. Retirement starts no sessions. Later `resume-owed` runs exclude the
retired entries.

After an uncertain resume result, run the role's `reconcile apply --json` for a fresh check of
the recorded terminal.

The Director's reserved branch is `os/director` in
`~/worktrees/os/director`. It is never pushed. A Director record on any other branch fails
its binding check; no card or operation changes the recorded branch.

For a per-session Claude launch choice, the owner uses the existing lifecycle
CLI from their active SSH terminal. `start`, `resume` and `reestablish` accept
`--effort low|medium|high|xhigh|max` and optional `--model MODEL`; these options
are owner-only and never set the owner's global Claude default. For example:

```bash
sudo omctl tasks roles lead theme resume --effort high --json
sudo omctl tasks roles lead theme resume --effort high --json apply
```

The first command previews the retained choice plus the selected flags. Apply
holds with `route_change_requires_exit` while a different current choice is live.
At a safe boundary the owner ends that lead normally, then applies the same
resume command. OS requires positive exit proof and a present retained Claude
session, launches with per-invocation `--model`, `--effort` and `--resume`, and
requires that exact session in native readback. A missing or unreadable session
holds this explicit choice instead of silently starting fresh. OS sends no
provider input, interrupts no work and writes no global settings file. In-tab
`/effort` also saves a global default, so it is not this per-session procedure.
Plain resume preserves the last verified choice; a new lead starts on the
default. `reestablish` starts a fresh session.

On Claude, standing launches for the Director, `os` lead and `pod` lead also pass
`--autocompact 330k`. That uses Claude Code's `--autocompact <auto|tokens>` flag (`330000`
decimal tokens) to target an observed compaction point near 300k tokens instead of the default
~366k from ~400k. Other repository leads, Codex routes, Analysts, Designers, coordinators and
workers stay unchanged. Native process inspection (`om_orca_proc.PROVIDER_FLAGS["claude"]`) and
adopted-pane rebind (`om_roles_thin._rebind_invocation`) allow `--autocompact` while still
accepting valid pre-release invocations without it and preserving existing session, route and MCP
fences. Recovery verifies the exact restricted MCP configuration. The Director
keeps its state card (`om_director_card.py`) current. Leads have no state card and use
checkpoints and current Pod notes instead. Compaction can still lose detail. In the week after
launch, check the three seats' recorded compaction points and cost per call from installed logs
against the pre-change baseline. Recorded compaction points verify whether compaction lands near
300k tokens instead of ~366k, and cost per call verifies whether per-call spend falls below the
baseline. Use `ctxcap.py` only as the modelled replay comparison, not as the source of actual
weekly metrics.

New OS coordinators also use a titled terminal from creation, including an
explicitly selected route. OS waits for current provider model, effort and
session readback before sending the task prompt. Codex exposes its current
footer; Claude uses a per-process statusLine callback in that task's private
scratch directory. Neither changes the owner's global provider configuration.
Missing status holds the same terminal for inspection, without a second launch.
Historical starts retain their recorded uncertainty. Initial route proof keeps
its observation time after the task starts; it is not relabelled as a new read.

The lead task adapter for commissioning and delivery is removed ([lead task records](#lead-task-records)).
The Director and the monitor delete nothing in a repository.

Worktree display names, status, and comments are updated automatically through `om_orca_names`
(`tasks presentation` is retired). Extra issue/programme links
use public `orca reference add`/`list`. The installed Orca API currently exposes
no pin, ordering or archive-only action. Those R10 requirements remain explicit
native blockers, distinct from supported names/parents/status/unread/references;
the adapter never edits private Orca state or substitutes removal for archive.
Needs you is a custom Orca column, not one of its default columns. The current
adapter requests the id `needs-you`; that column must already exist with that id.
An arbitrary stored status can render in Orca's default group, so backend readback
alone does not verify the column. OS reports this prerequisite as unverified and
keeps R10 native acceptance open; it neither creates a column through private state
nor treats a fallback group as passing. State changes replace OS's own startup and
default comments while preserving meaningful existing notes.
Task record/admission updates apply supported presentation immediately, and the
existing monitor repairs missed changes from OS records. Missing project records
prevent fallback writes. Parked roles remain reserved and show a parked comment;
unknown/failed work needs attention. Unbound legacy names and shell job labels
are preserved until an explicit backfill can establish better context.

`task_ensure`, `task_run`, `task_read_file`, `task_write_file` and `task_git_commit` work in
`~/worktrees/<project>/<task>` on `hermes/<task>`, in owner-confined units with no credentials, no
sudo and no network unless the project allows it (`task_network` in `/etc/om/hermes.json`).
These are retained runner procedures for admitted native callers, not tools the OM Hermes may
invoke. A historical owner-opened task chat retains its exact recorded scope.

<a id="quota-handover"></a>
#### Quota reading, pauses and policy

This section is the single guide home for AI quotas in OS. Code lives in two homes beside each other:
`kit/lib/om_orca_quota.py` (reading, cache, hourly history, forecast and `omctl agents quota`) and
`kit/lib/om_quota_handoff.py` (pauses, holds, conditional pause end, refusal classification and route decisions).
`kit/lib/om_claude_usage.py` stays as its own small file because it is the sole module that talks to Anthropic's
network OAuth endpoint with a login. Token-counting modules (`kit/lib/om_work/token_usage.py` and
`kit/lib/om_work/agy_token_usage.py`) count tokens rather than plan quota and stay separate.

**Policy.** Run to empty: no pre-emptive slowdown, rerouting or stop while a pool has quota left (#834). Antigravity
weekly and five-hour quotas gate new dispatches at the first fresh 0% reading per pool (`agy-gemini`, `agy-claude`).
Codex remains eligible on credits at 0% baseline quota. Pod is the sole pause store. Unknown, stale, malformed or
unavailable quota stays **UNKNOWN** and never parks work. OS never moves or returns a lead or Director provider by
itself ([rule](../agents/ROLES.md#roles-and-fixed-routes)); coordinators follow the automatic fallback chain for their
reserved tier (`pod resume`, no card; [#915](https://github.com/j3w1/os/issues/915)), while an explicit Stop from j3w1
requires his direction to resume. A lead's provider changes only on j3w1's explicit choice
([lead model and effort](#lead-model-and-effort)).
`om_claude_usage.read()` runs one bounded observation unit as you. It reads the current Claude Code OAuth
access token from `~/.local/state/claude/.credentials.json` in memory only (no link, your file, mode 600,
at most 64 KiB; never refreshed, copied, logged or printed) and makes one TLS-verified GET of
`https://api.anthropic.com/api/oauth/usage` (10 s, 64 KiB, no redirect, no model call). It prints only the
five-hour, weekly and model weekly windows (`seven_day_opus`, `seven_day_sonnet`) and the receipt time; root
checks them with the status-line window checks. Only windows actually present and applicable to the model
are judged; no particular window is required. A plan without a five-hour limit shows no five-hour gauge.
In `omctl agents quota` (text and `--json`), a fresh `ok` pool reading with a valid weekly window and an explicit
absence of an active 5-hour window (`session: null` present for `claude-max`/`codex`, or a readable bucket list
holding that pool with no active 5-hour bucket for `agy-gemini`/`agy-claude`) reports `no limit running`;
`UNKNOWN` is reserved strictly for missing keys, unreadable lists, missing pools, malformed, expired or stale values.

A Pod pause can carry an automatic end condition as its entire `--reason` text in the exact form
`until <pool> at <N>% left` (for example `pod models --pause codex --reason "until agy-gemini at 10% left"`), where
`<pool>` is one of `claude-max`, `codex`, `agy-gemini` or `agy-claude` and `<N>` is a whole number `1` to `99`
representing the **weekly** remaining percent (never the 5-hour window). Any other reason text—or a reason that merely
contains those words—is a plain pause and ends only by hand. The monitor ends a conditional pause on one of the four
pools only on a fresh, `ok` weekly reading strictly newer than the pause itself, through the owner-confined Pod unit
after re-reading Pod immediately before and after the unpause; `omctl agents quota` displays either the weekly end
condition or `plain pause, ends only by hand`.
A reading counts for 10 minutes after receipt; a status-line
time is never a fetch time. A rejected or expired login, a
rate-limited request, a timeout and a
missing, malformed or contradictory value stay **UNKNOWN**, not healthy or exhausted. Unknown quota
does not park work. A window whose reset has passed proves nothing.
For Claude, no provider refusal, Orca dialog or rate limit on the quota-reading endpoint moves or stops anything.
An unusable login is a monitor gap plus one model-free notice to you per incident, never a
paid-API fallback.

The monitor calls `om_claude_usage.tick()` once per configured sweep for a fresh native Claude account reading. Only the
weekly window (`seven_day`) can say exhausted, when nothing is left; a missing, stale or expired weekly window is unknown.
On an exhausted reading the monitor pauses `claude` in Pod, and it lifts that pause on the first fresh reading with quota
available or at the recorded reset.
The lead quota fallback is removed (#403): the `dev.quota.continue` capability, the `tasks quota` simulate,
conserve and return commands, the Director's `director-quota-conserve` duty and the Telegram conserve and return
requests are gone. A Telegram message in that old wording reaches the Director like any host-wide request and
starts nothing. Stored quota operations are records: `host admin show` and the operation list read them, and
j3w1 settles an UNKNOWN one like any other (`sudo omctl host admin resolve OPERATION failed apply`), with no
role restored.

##### Direct coordinator launch

Leads start and resume coordinators through OS's coordinator launcher with browser and MCP tools off.
Create the task worktree with `omctl tasks add PROJECT TASK [BASE] apply`, then launch or resume through the
launcher.

The issue's `deep` label selects the Complex coordinator tier. Standard follows
1st `antigravity/gemini-4-neon/medium` → 2nd `codex/gpt-6.3-astra/medium` → 3rd `claude/claude-opus-5-6/medium`.
Complex follows `antigravity/gemini-4-neon/high` → `codex/gpt-6.3-astra/high` → `claude/claude-opus-5-6/high`.
The earlier “no 4th no cards no astra no terra, just set these fallbacks” instruction originally described Standard;
#393 (Astra Medium routing) updates new Standard choices and `review-fast` to Astra medium while keeping
legacy `gpt-6.2-sol/medium` and older Complex `gpt-6.3-astra/medium` records readable with their stored tier.
For Complex work, j3w1 named Astra at step 2 in #1241 (Coordinator tier routing)
and raised it to high in #1288 (Accepted model tables).
See the [coordinator model routes](../agents/MODEL-STRATEGY.md#seats-and-worker-routes).

Direct coordinator start and resume verify that the task checkout is under its own project's lead
in Orca. The launcher repairs a missing or different parent through Orca metadata and reports the
change. If it cannot verify the lead worktree or the resulting parent, the launch stops.

```sh
# Automatic launch picks the first eligible step for the issue tier
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --worktree WT

# Automatic resume of an idle, restored, quota-refused, or content-refused coordinator in the same worktree and objective (pod resume, no card)
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch resume --worktree WT [--objective ID]

# Lead-ordered route switch of an idle coordinator on the same objective and Run (verified live repo lead only; --owner-card or --words required for out-of-chain routes)
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch resume --worktree WT --route AGENT/MODEL/EFFORT (--owner-card oq-... | --words "...")

# Lead only: resume every open coordinator that is not asleep, without duplicates (reused, launched, or held)
omctl tasks coordinators resume-all --dry-run
omctl tasks coordinators resume-all

# Read-only route selection preview
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch select

# Explicit route launch (codex, antigravity, or claude; no owner card required)
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --worktree WT AGENT MODEL EFFORT
```

The launcher opens the new Orca pane itself, names only that tab under [the tab naming rule](../agents/ORCA.md#tab-names), and
records its launch receipt through a private single-use handoff bound to that pane; it never titles or publishes a
receipt for an existing calling pane.

Every coordinator start ends with exactly one coordinator tab in the worktree. This covers `start`, `resume`, `resume-all`,
`start-ready`, a route or model switch, the recovery after an Orca start, and the starts Watch makes by itself (a ready
issue, a stopped coordinator, a move after a quota or content refusal). Watch's closed unit cannot see whether an old tab
has ended, so it opens nothing beside a tab that Watch has not looked at (`coordinator_tabs_unseen`). Watch then looks,
closes an old tab only with the full proof, and asks the unit again. It never closes a tab with a running agent, a draft
or typed text. When an old tab stays, nothing opens and one mail names it to the lead. Watch leaves that job out, so the
others get their turn, and looks at the tab again in the next sweeps, the longest unseen first. A look that fails without
naming a tab is mailed only after 30 minutes; before a move to another provider it is not mailed, and the result of that
sweep names the reason. A stopped coordinator whose own session still sleeps in Orca is not restarted by Watch at all
(`restart_held_sleeping_session`), and a `resume` there holds too: the recovery brings it back. Before a
tab opens, the launcher closes the coordinator's own old tabs there, sleeping ones too, once each is proved ended. When
one cannot be closed, or may be the coordinator's without proof, nothing starts, a coordinator that still runs keeps
running, and `coordinator_old_tab_open` names the tab and the reason. Read that tab, end what still runs in it, then
start again. `coordinator_tab_waking` means Orca is still opening such a tab: try again when it shows its agent or an
idle shell. Worker tabs, plain shells, tabs of another conversation are never closed.
`start` without `--worktree` is refused, because it would start a coordinator in a tab the launcher did not open.

After installing the release and weekly thereafter, the lead can run the read-only capacity drill as j3w1.

```bash
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch fallback-drill [--json]
```

The drill simulates Codex unavailable, then Codex and the Antigravity Claude pool unavailable. It reads
Pod preferences, provider quota readings, local launch receipts and Pod dispatch records. Each scenario shows the
first route in the remaining chain, its eligibility, the eligible landing route, and when the latest launch
for those routes was confirmed in China time. Pod worker estimates use the normal profile chain and any current
Pin. A real dispatch also depends on the task, runtime and worker capacity. The drill runs no launch
preflight and applies no holds. Its observed Codex quota and credits describe the live reading separately.

**Automatic selection and continuity.** For a fresh issue worktree, `start --worktree WT` proves the issue
from its Orca issue link or numbered task name, then resolves labels in that registered repository. Link the issue
in Orca before starting a named worktree that has no issue number. Unproved bindings or labels block launch.
A direct issue start submits the same Pod opening prompt as `start-ready`, including the launch decision.
An explicit issue route must belong to the reserved tier. Mark Complex work with `Tier: Complex` or
`[Complex]` in the objective text or the worktree comment for a fresh start. For Complex work,
add the `deep` label and open the objective from that issue with `pod open --issue N`.

To cite a local Analyst brief in the objective, issue or fresh worktree comment, use
`Brief: ~/evidence/PROJECT/analysts/TASK/JOBS.md section Job C0`. Put the path on the same line
as `Brief:` or on the very next line, with no blank line between them. The launcher checks that heading
and its subsections for markers such as `## Job C0: Foundations (Complex)`. Each parent heading
and the text before its first child also apply to the cited job.
Omit the section to check the entire file. Fenced examples do not count as headings or tier markers.
The launcher treats local `Brief:` citations in issue text as active, even in quoted examples.
Use a UTF-8 Markdown file of at most 64 KiB under the same project's
Analyst evidence directory. A missing or ambiguous section, an unclosed code fence, an unreadable
file or a symlink blocks a Standard launch. Correct the citation or restore the file. The launcher
does not fetch web links.

Automatic starts without an issue or a Complex marker use Standard. `resume --worktree WT` reads the exact
repository and issue from the bound Pod objective, including in worktrees that have no Orca issue link.
It uses the issue's labels when the objective has no reserved tier. If a reserved Standard tier conflicts
with a `deep` label, resume reports the conflict and the Complex chain before launching a pane.
Watch checks the issue before ranking starts and restarts, then checks again before sending the prompt.
If a Standard reservation conflicts with a Complex label or marker, Watch skips it so other eligible
work can proceed. Removing the label does not downgrade a recorded Complex reservation.
A previously prepared Watch start or restart can complete on Sol high after Watch verifies its exact receipt.
On an idle coordinator, a verified lead can switch to an enabled route outside either chain, including Sol high,
with exact owner words or a verified owner card.
The launcher picks the first available step: not paused or soft-drained in Pod (`pod config --json`), provider quota or
Codex credits not exhausted (read via sanitized local `orca-ide account list --json`, `agy usage --json`, and local
Claude usage fallback without root), and no provider quota or content refusal on its last turn. New launches return to step 1 once
it is available again. Claude is judged like every other step. An unreadable
quota makes its own step unavailable, and an unreadable snapshot refuses the launch (`coordinator_quota_unreadable`)
instead of guessing healthy availability. On a content refusal, handoff keeps
the full tier, marks every step through the refused step unavailable for that handoff (never returning to an earlier
step), preserves step numbers and the handoff cap, and holds if no later step is available. A per-worktree lock serializes automatic,
explicit, and resume launches, and unexpired `.coordinator-launch` handoffs count as active/booting panes so concurrent
calls never open duplicates; the launcher never displaces an active or booting coordinator (`coordinator_active`), even
when a refusal reason is supplied, scopes Pod refusals to the exact current unsuperseded Run holder, fails closed if a
refusal cannot identify the refused provider (`coordinator_refused_provider_unknown`), refuses any explicit
`--refused-agent` or refusal reason that contradicts the live pane or stored receipt
(`coordinator_refused_provider_mismatch`) instead of silently remapping it, refuses unproved live content-refusal
screens or rollouts with `coordinator_content_refusal_unproved` (holding with `content_refusal_rollout_unproved` in
Watch sweeps) instead of treating them as healthy idle seats, and never conflates generic
or unknown failures with quota loss or supported content refusals (`coordinator_non_quota_failure`). For absent or
vanished panes, `resume`, `omctl tasks resume-stopped`, and Watch accept exact verified or structured
(`content_refusal:codex:cyber_policy`) Pod `coordinator_refusals` records scoped to the exact open objective, Run, and
Run holder whose provider matches the stored receipt (never free-form substring prose), advancing forward-only in the
job's reserved tier. Any coordinator launch
(automatic, explicit, or guarded) refuses with `coordinator_active` when a connected coordinator pane (including an
Orca-restored pane) already exists in that worktree or when the objective's Run already has a live holder. On
post-restart or idle resume, `resume` keeps the coordinator's recorded route when it matches an eligible profile step,
including its effort. A recorded step that has left the chain resumes on the first available step of its tier. A route
j3w1 approved outside the chain stays. The one exception is the Claude Opus 5.5 step that the job's own tier once had:
its approval lasts one more automatic restart in a new tab and then ends.
A changed label leaves the recorded tier in force. Watch uses the same rule
when relaunching a stopped coordinator. `resume` adopts and reuses an eligible restored connected coordinator pane by sending
`pod resume --objective ID` into it instead of opening a duplicate, and closes stale bare-shell tabs only after reading
them. After an Orca start the coordinators come back by themselves; `sudo omctl host orca resume-owed apply` is the same
way back by hand. The verified lead runs `omctl tasks coordinators resume-all` (or `--dry-run`) at any other time to
apply these rules across every open objective, report one line per objective (`reused`, `launched`, or `held`, with
the reason), wake idle bound coordinators with unread Run mail, flag coordinators with unread mail older than 15
minutes as stalled (also surfaced on `omctl tasks roles report` and the Workboard), and inspect Orca's retained
sidebar rows. `resume-all`, `resume-stopped`, Watch, `start-ready`, and `om-coordinator-launch` never launch or reuse
a coordinator in a reserved role worktree (lead, Director, or Analyst workspaces) or on a reserved role branch
(all branches under `os/`), and never count a standing-role pane as a coordinator; they hold such objectives
with `reserved_role_worktree` so the lead can drop or move them. A listed pane key can survive after its place is gone. `resume` checks `orca agent show` before
it calls a coordinator asleep. It never wakes one, because Orca would start it without OS's settings: it holds with
`coordinator_asleep` and names `sudo omctl host orca resume-owed apply`. That command closes the sleeping tab and
starts the same conversation with its settings; an Antigravity coordinator starts a new conversation. Finished rows with `places: []` and no connected pane remain in the diagnostic
output with `orca_cli_no_dead_agent_prune`. Retiring those rows requires an Orca command that can remove a
session by ID after verifying it has no place or live process ([Orca #62600](https://github.com/stablyai/orca/issues/62600)).
The roles report uses connected terminal panes as its live inventory. A Pod job that a standing role runs on its own
Run and in its own folder has no row of its own: the row of that role names it (`jobs`).
A verified coordinator shows its job count (`job_count`). A job alone on a verified vacant Run
with a PR, recorded waits and no unaccepted assignments shows the PR and those waits as written.
An uncertain holder still needs inspection. The card check retains its shared-folder block.
For a parked lead the report shows whether its Run exists, ended, is missing or could not be read.
Inspect any pending operation or uncertain retirement even when Orca is offline.
When resuming after an idle
seat on an unavailable step or a last-turn provider quota or content refusal, `resume` cleanly retires the idle/refused pane first,
opens the replacement on the next eligible step in the same worktree with no card, verifies the replacement pane is
bound to a published live launch receipt before delivering the `pod resume --objective ID` continuation prompt or
confirming resume, and returns `HELD` (`coordinator_resume_unconfirmed`) with retained pane state if confirmation fails.
Passing `--objective ID` queries `pod status --local --objective ID --json` so multiple open objectives naming the same
worktree do not block resume. Resume allows up to 25 seconds for that read under load. If Antigravity has exited,
resume can replace the Run holder's pane after verifying its empty shell prompt and child-free foreground shell,
even if Orca still shows the old session as working. Watch recognizes Antigravity's “Individual quota reached”
banner when the feedback survey is also visible.
For a lead-ordered route switch (#1095), only the verified live
repository lead runs `om-coordinator-launch resume --worktree WT --route AGENT/MODEL/EFFORT (--owner-card oq-... | --words "...")`.
It refuses non-lead callers, busy or booting prior panes, disabled/unknown/malformed Pod routes, ambiguous
`--owner-card` + `--words` combinations, and out-of-chain routes without a verified answered/approved owner card or
explicit owner words, leaving the prior pane untouched; on success, it closes the idle pane via the governed close path,
starts one replacement pane on the named route on the same objective and Run, verifies the live receipt containing route,
`lead_route_switch` reason, reserved tier, lead Run, and owner evidence, and delivers `pod resume` plus
`pod record --decision` in the continuation prompt (unless `--no-prompt` is passed).
Record each pending owner card with `pod record --wait owner:REQUEST` on the job that asked.
On a switch, the result and resume prompt list those IDs, including the other jobs in a
`--whole-seat` switch. A restarted coordinator sees them again when it resumes. Read Run mail
for the answer before acting. An ID alone grants no approval. For a whole-seat switch, verified text
jobs count as Standard when comparing jobs. The holder keeps its reserved tier. Restore unreadable
Pod source and retry `--whole-seat`. If Standard and Complex jobs share the Run, finish the jobs
of one tier before switching the rest.
A step of the seat's own chain needs no approval. For `--words`, the lead reads j3w1's wish and names
the route (including a group wish such as "those coordinators"), storing the words as typed; if model or
level is unclear, the lead asks once. Never reword them. Empty, over-length or secret words, a clear
refusal, or words naming only another job's number are refused.

<a id="route-switch-card"></a>
**Card for a route outside the chain.** Use the reference `PROJECT/TASK` and exactly two paragraphs:
`<b>Route switch: TASK</b>`, then `<b>TL;DR:</b> switch the TASK coordinator to AGENT/MODEL/EFFORT.` Nothing may follow
that sentence, because an explanation could change what a `Yes` means; send it as a separate message. An answer such as
`Yes` or `Approve agy-opus` passes; `agy-opus`, `agy-sonnet` and `agy-gemini` stand for the Antigravity route the card
names. Recommend the approving option, type it `owner` and the other one `hold` (`--option-types`), and pass
`--afk-exclusions none`, so AFK mode leaves the card to j3w1; an answer AFK mode gave never approves a switch. Before sending, run the same `omctl tasks ask` with `--check`: it names the answers that approve the switch, or
says that none does. The lead who runs the switch must send the card; the check cannot see who sends it.

**Automatic monitor trigger (#915, #1086, #1090).** During its existing sweep (no
new service, unit or timer), `om-monitor` inspects idle coordinator panes for open objectives. It reads Orca's worktree and terminal lists
once per sweep to find them, skips a worktree without a connected terminal, and reads a refused pane again on its own
before it acts (#1293). When a pane shows a
provider usage-limit or out-of-credits banner (for example `"You've hit your usage limit..."`), a verified provider
content-refusal banner as its latest provider output on the current rendered screen (`orca terminal read --screen`) from
the bound Run holder's provider confirmed read-only by the matching Codex session rollout JSONL's latest turn
(`task_complete` with `error.codex_error_info == "cyber_policy"`, matched by footer session ID; holding with
`content_refusal_rollout_unproved` in sweeps and `coordinator_content_refusal_unproved` in the launcher when unavailable
or ambiguous; unverified Claude or Gemini wording is unsupported; echoed, fenced,
wrapped, stale, and busy panes are ignored), or a fresh Codex quota reading
reports 0% with no credits (or a fresh Antigravity pool reading is empty), OS automatically resumes that coordinator
on the next eligible step of its reserved tier (never an earlier step on content refusal) in the same worktree and objective (`pod resume --objective ID`),
with no owner card, and records the chosen route in the launch receipt, the handoff category in the continuation prompt,
and the route, trigger, and reason in monitor state (`quota_handoff.coordinator_fallbacks` and bounded active 6-hour
hops in `quota_handoff.coordinator_handoff_hops`, so diagnostic tail trimming never evicts active hops). Absent refused
seats are recovered through Watch (`restart-<objective>.json`), sharing the same per-objective 6-hour handoff cap across
live sweeps, Watch reservations, and prepared restarts (failing closed on unreadable or duplicate-key records). Active or booting panes are
never displaced, and per-pane deduplication and the per-objective handoff cap prevent retry loops.

**Provider enforcement.**
- **Codex**: disables `om-browser` via `--config mcp_servers.<name>.enabled=false` and sets `OM_BROWSER_SCOPE=none`.
- **Antigravity (`gemini-4-neon/medium`)**: runs with zero MCP and zero browser tools from its own settings folder,
  passed as `--gemini_dir`. Its `config` holds `mcpServers:{}`, a seat-scoped `mainAgent: true` / `inheritMcp: false`
  allowlisted agent definition, and the safe non-MCP OS rules and Orca hooks; global configuration is not modified. Its
  `antigravity-cli` is a link to `~/.gemini/antigravity-cli`, so the sign-in and conversations are used in place and never
  copied. The seat runs in no namespace, so files of root show as root's and `git push`, `gh` and `omctl` work. A
  repository's own `mcp_config.json` does not block the start: the seat's agent does not load it. Workspace `plugins.json`
  and symlinked plugin directories are refused. Session-only `--settings` deny `mcp(*)`, `read_url(*)`, and
  `execute_url(*)` and pre-trust only that exact task worktree via `trustedWorkspaces` (so a fresh worktree reaches a
  verified receipt without a manual trust answer or mutating `~/.gemini/antigravity-cli/settings.json`). The launcher sets
  `OM_BROWSER_SCOPE=none`, cleans up the seat's folder on launch failure without following the link, and proves zero
  configured MCP servers (`agy mcp list`) and seat-agent discovery (`agy agent`) before `os.execve` (refusing fail-closed
  with `coordinator_mcp_scope_unenforceable` if isolation cannot be proved). `agy mcp list` covers only the seat's own
  folder and does not list a repository's servers. That those do not start rests on the seat's agent and deny rules,
  measured with `agy` 1.6.4 and a dummy server. Repeat that measurement when `agy` changes how agents inherit MCP
  servers. `--gemini_dir` is missing from `agy --help`;
  if a later `agy` drops it, the start is refused and the reason names the option. A second `agy` that a seat starts by
  hand in its shell uses the normal settings, not the seat's.
- **Claude (`claude-opus-5-6/medium`)**: launches directly with no owner card (`exception_card: null`, no `⚑` badge),
  a fresh session ID, prompt suggestions disabled, `--strict-mcp-config`, `--mcp-config '{"mcpServers":{}}'`,
  `--disallowed-tools`, and `OM_BROWSER_SCOPE=none`. Legacy launch receipts carrying an earlier approved `exception_card`
  remain readable.

For fresh work without an issue, give the coordinator its objective and route reason after native readiness.
It runs `pod open` itself. For an open objective, resume the coordinator in the same worktree.

Use `start` for each new coordinator and `resume` to continue an open worktree objective. The former lead/coordinator
quota capability (`dev.quota.continue`) stays removed (#403).

For retained Claude invocations, the supported options are the long
`--model`, `--effort`, `--name`, `--settings` and exactly one `--session-id UUID` or `--resume UUID`, all before
any `--` terminator. With neither session option, the launcher inserts one UUID session id before the
terminator. Duplicate/ambiguous options, `--continue`/`-c`, `--fork-session` and other session forms are refused.
Positional text after `--` never supplies route or session facts.

##### Close finished Analysts

The Workboard shows j3w1 **Analyst ready for Close all** under System → Needs a look. That page refuses
agents, so at the stalled-work check the Director reads the facts behind the row: an open plan with a live
Analyst workspace is ready when it has no `Unfiled:` entries, its `Touches:` line names at least one issue and
`gh issue view` shows every one closed. Match its project and task to the same open plan and exact Analyst workspace
before adding it to the existing **Close all N** card. Send one card for the batch and skip plans
already on an open card. On j3w1's approval, recheck the plan, issue states and exact seat bindings.
Run this command from the Director seat once for each approved Lab workspace:

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch close-analyst --workspace id:WORKSPACE --words 'j3w1 authorization'
```

Use the full native workspace selector and j3w1's actual words. Before closing any tab, the command
checks the first five lines of an existing `PLAN.md`. If it flags a status line, correct the named
line and retry with the same approval. An open plan needs no `Status:` line. The marker
writer reads and validates the plan again after the seat closes.

The command verifies the Analyst, Designer and Challenger bindings, closes their terminals by
exact handle, removes the workspace row,
drops the Pod seat objective, then writes a `Status: Closed (YYYY-MM-DD, analyst closed)` marker at
the top of `~/evidence/PROJECT/analysts/TASK/PLAN.md` when that file exists. It copies
the Analyst's transcript to `transcripts/` in that folder; `transcript` in the reply names the copy or
says why there is none, and then the Director copies it by hand. An unverified pane or an empty workspace without a verified close attempt holds the close for inspection. The folder and
plan evidence stay (never moved or deleted). If the close is interrupted, retry the same command
with the same selector and words.

Closing removes the entire workspace, including spare shells. If the command names an extra tab,
inspect it, save its work and close it first. Then repeat the close with the same approval.

For older retired plans whose Analyst workspace was already closed before `close-analyst` wrote the
marker, j3w1 can run the one-time backfill to plan first and then apply markers (marker only; never
deletes or moves evidence, and never touches plans with a live Analyst workspace).

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch backfill-closed-plans
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch backfill-closed-plans apply
```

`close-analyst` and `backfill-closed-plans apply` keep a save made at the moment OS exchanges
the plan and the marked file.
On a conflict, inspect the paths in the error before retrying. If two edits overlap or the
command stops during the exchange, a `.PLAN.md.*` file may contain an edit. Compare it with
`PLAN.md` and keep the intended changes. OS ignores these files on later runs. If the filesystem
does not support atomic exchange, OS refuses the write and leaves the plan unchanged.
A program that keeps the old file open can still lose writes made after OS checks that file.

##### Start an Analyst

Follow the lifecycle, placement and brief rules in the [Analyst guide](/usr/local/lib/om/templates/roles/analyst.md)
(summary in [ROLES.md](../agents/ROLES.md#roles-and-fixed-routes)). Every Analyst runs in its own **non-root** native
workspace inside the one permanent local Orca folder project **Analysts** (exact root
`/home/j3w1/.local/share/ce-dev-analysts`, real directory owned by `j3w1`, mode `0700`, non-symlink, no `.git`)
for **any** scope (`single-repo`, `cross-repo`, or `host-wide`). Scope is recorded metadata only; never create an
Analyst as a repository Git worktree (`omctl tasks add`) and never pass `--parent path:LEAD` or
`--parent path:DIRECTOR`.

Its sidebar place (**Analysts → Lab → each Analyst**) follows the [Sidebar rule](../agents/ORCA.md#sidebar).
The launcher discovers **Analysts** strictly by its exact root path (never by display name alone and never
hardcoding a host project ID), verifies **Lab** by its exact native ID (`<project>::/home/j3w1/.local/share/ce-dev-analysts`)
and `instanceId`, never creates, recreates, re-registers, or renames **Analysts** or **Lab**, and keeps the
**Lab** root workspace untouched (refusing it as an Analyst seat by `isMainWorktree` and native ID,
never by path).

**Shared-ROOT non-root workspaces and display:** in Orca, every sibling Analyst workspace in **Analysts** has its
own non-root native `worktree.id` (`<project>::/home/j3w1/.local/share/ce-dev-analysts::workspace:<instanceId>`)
and `instanceId`, parented directly under the local **Lab** root workspace (`<project>::/home/j3w1/.local/share/ce-dev-analysts`),
while `worktree.path`, `terminal.worktreePath`, and process `cwd` are all shared **ROOT**
(`/home/j3w1/.local/share/ce-dev-analysts`). There is no path-derived seat identity and no subpath/`cd` workaround.
Choose a registered repository `PROJECT` and task slug `TASK`, create a fresh non-root workspace under
**Analysts** with `orca worktree create --environment local --name 'TASK' --repo id:<ANALYSTS_PROJECT_ID> --parent-worktree id:<LAB_ROOT_WORKTREE_ID> --json`
(Orca 1.4.278 `create` returns a non-root workspace without `address` and may omit the parent), pass its exact raw
`worktree.id` to `orca worktree show --environment local --worktree id:<RAW_WORKTREE_ID> --json` to read the canonical
`worktree.address.worktree` (`id:` selector including `::workspace:<instanceId>`) and inspect parent lineage. **Only
if** that workspace has no parent, explicitly run `orca worktree set --environment local --worktree id:<RAW_WORKTREE_ID> --parent-worktree id:<LAB_ROOT_WORKTREE_ID> --json`,
then run `orca worktree show --environment local --worktree id:<RAW_WORKTREE_ID> --json` again and require exact native
**Lab** lineage (`lineage` and `workspaceLineage` matching child ID/instance and local Lab ID/instance) plus
pre-registered task-only `<task-slug>` `displayName` (never blank, never `Lab`, never a tab title; legacy composite
`<repo> · <task-slug>` display is accepted only for compatibility against an already validated bound `.analyst` record,
never as repo authority) before launching; if a different parent is already present, refuse instead of overwriting it.
Pass explicit validated `--repo PROJECT --task TASK` launch inputs at launch and relaunch in that exact `id:` selector
(never inferred from `displayName`), preserving canonical `PROJECT · TASK` topic/Run, folder selector, and no-delivery
objective identity. The dispatcher uses `start --role analyst --worktree ORCA_SELECTOR` to create the Analyst
tab with its route-only title `Analyst │ <model>/<effort>` up front, with no post-create Analyst or Designer title writes.
The launcher checks the fresh workspace for a single initial shell. Scoped artifacts/evidence live at `~/evidence/PROJECT/analysts/TASK/`
(persisted as `evidence_dir: analysts/TASK` in the Analyst launch record alongside `studied_repo`, `task_slug`,
`workspace_id`, `workspace_instance_id`, and `workspace_selector` for `plan-review` and future Agent Map
folder-seat rendering; the existing Agent Map renderer continues to display legacy seats until its separate
folder-seat lane ships). If an optional private notes directory is retained at
`/home/j3w1/.local/share/ce-dev-analysts/PROJECT/TASK`, it must be a real `0700` directory owned by `j3w1` with
no `.git`, and is never used as workspace binding or Pod `cwd`. Valid providers are `antigravity`, `codex` and
`claude` with an admitted model and effort; if j3w1 gives no route, apply [MODEL-STRATEGY.md](../agents/MODEL-STRATEGY.md).

```sh
# 1. Discover the existing permanent local Analysts folder project by exact path (never recreate or rename it or Lab):
orca repo list --environment local --json

# 2. Create a new non-root workspace under Analysts (never touch Lab itself),
#    then inspect it by exact raw selector via worktree show:
#    LAB_ROOT_WORKTREE_ID is ANALYSTS_PROJECT_ID::/home/j3w1/.local/share/ce-dev-analysts
orca worktree create --environment local --name 'TASK' --repo id:ANALYSTS_PROJECT_ID --parent-worktree id:LAB_ROOT_WORKTREE_ID --json
orca worktree show --environment local --worktree id:RAW_WORKTREE_ID --json
#    On Orca 1.4.278, create may omit the parent. ONLY if the workspace has no parent
#    (if a different parent is already present, refuse — never overwrite it), link Lab explicitly
#    and re-run worktree show to confirm exact native Lab lineage (lineage + workspaceLineage)
#    and canonical worktree.address.worktree (ORCA_SELECTOR) before launch:
orca worktree set --environment local --worktree id:RAW_WORKTREE_ID --parent-worktree id:LAB_ROOT_WORKTREE_ID --json
orca worktree show --environment local --worktree id:RAW_WORKTREE_ID --json
orca worktree set --environment local --worktree ORCA_SELECTOR --display-name 'TASK' --json

# 3. Launch in the fresh workspace:
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --worktree ORCA_SELECTOR --repo PROJECT --task TASK --topic-title 'Agent Map layout' --dispatcher director --analyst-scope single-repo claude claude-opus-5-6 high

# Explicit cross-repo or host-wide scope uses the exact same shared-ROOT non-root workspace placement:
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --worktree ORCA_SELECTOR --repo PROJECT --task TASK --dispatcher director --analyst-scope cross-repo claude claude-opus-5-6 high

# Pre-launch fallback route (chosen by the dispatcher before launch when appropriate):
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --worktree ORCA_SELECTOR --repo PROJECT --task TASK --dispatcher director --analyst-scope single-repo antigravity gemini-4-neon high
```

For a lead-dispatched Analyst, pass `--dispatcher lead` instead of `--dispatcher director`. Always resolve the
canonical `id:` selector (`worktree.address.worktree`, full raw `worktree.id` including `::workspace:<instanceId>`)
from `orca worktree show --environment local --worktree id:RAW_WORKTREE_ID --json` after `worktree create`.
The default Analyst route order lives in [MODEL-STRATEGY.md](../agents/MODEL-STRATEGY.md). The dispatcher chooses the
fallback route before launch when appropriate and never auto-retries after the launcher has claimed the seat;
seats j3w1 names explicitly keep their routes.

Pass `--startup-shell HANDLE` only when you have independently identified the exact initial shell.
After verifying the new Analyst, the launcher rechecks the exact workspace, single-pane tab, PTY session and root PID. Cleanup requires
the stock untouched Lab prompt, a complete empty output stream and no running shell job. A busy shell, a custom
prompt or inconclusive evidence leaves the pane open with a `startup_shell_kept_reason` in the launch result.
If the result says `confirmed: false`, inspect the returned terminal before attempting recovery.

To switch a stopped Analyst to another route, use its existing workspace selector and the previous
Analyst terminal handle. First save the handoff with the Analyst's plan. With j3w1's authorization,
the Director closes the Analyst's tab through Orca. Use the same repository, task, dispatcher and
Analyst scope as the previous launch.

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --worktree ORCA_SELECTOR --replace-terminal OLD_HANDLE --repo PROJECT --task TASK --dispatcher director --analyst-scope single-repo claude claude-opus-5-6 high
```

The launcher requires Orca to report the previous terminal stale or closed (`orphaned` and disconnected), the recorded provider process
to be gone (with no live process holding that tab or conversation), and the exact Run and Pod seat objective to remain available. It binds the replacement
tab to that Run from the replacement tab itself and retains the Pod objective and evidence directory.
It keeps the stored display title when it fits the receipt. The provider starts a fresh conversation. Send the saved handoff after
the replacement is ready. If confirmation fails, inspect the returned tab and Run before retrying.
To retry a failed handoff with a new tab, close the failed tab first and use the terminal handle
from the current Analyst launch record.

The dispatcher may supply `--topic-title` once on a fresh Lab Analyst launch. Use 1 to 120 printable Unicode
characters with no surrounding whitespace or credentials. The private
`.analyst` receipt stores this display title within its 2048-byte limit. Agent Map shows it for the verified
Analyst and its verified same-folder Designer. When the title is absent or invalid, Agent Map uses its existing
older title or task-slug fallback. On an exact relaunch, omit the option to retain the prior valid title when it
fits the receipt. Workspace and terminal names, evidence paths, Run and Pod bindings, and
scope all continue to use their existing inputs, including the canonical `<repo> · <task-slug>` topic.

At launch, `/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst` validates
the permanent `Analysts` root on disk (real directory, owned by `j3w1`, exact mode `0700`, non-symlink, no `.git`)
and in local Orca (`kind: "folder"` discovered by exact path) plus its local **Lab** root workspace
(`id: <project>::ROOT`, `isMainWorktree: true`, valid `instanceId`, refusing `analyst_root_invalid` on missing,
symlinked, wrong-mode, wrong-owner, or foreign/misbound project or Lab root), proves the exact non-root
shared-ROOT workspace (`isMainWorktree: false`, valid `instanceId` bound to
`id: <project>::ROOT::workspace:<instanceId>`, canonical `address.worktree` `id:...`, exact local **Lab** native
lineage (`lineage` and `workspaceLineage` matching current child and local Lab raw ID/instance, treating navigation
`parent` as display-only and checking any optional top-level `parentWorktreeId`/`parentWorktreeInstanceId`), task-only `<task-slug>` display matching explicit validated `--repo`/`--task` launch inputs—accepting legacy composite `<repo> · <task-slug>` display only against an already validated bound `.analyst` record, never as repo authority—refusing `analyst_workspace_invalid` on repository Git worktrees, subpath/`cd` workarounds,
`--parent` Lead/Director flags, missing/stale/ambiguous or unrelated/repo/Lead/Director parent metadata, the
**Lab** root/main workspace by `isMainWorktree`/native ID, malformed/unbound `instanceId`, same-pane live or
uncertain occupancy—allowing restart recovery only for a positively gone recorded PID/start_ticks/boot process
matching the exact terminal, native workspace/instance, live Run/generation, and open Pod objective without
creating duplicate Pod work, or explicit replacement of a stale terminal via `--replace-terminal`—or cross-workspace concurrent/active `(repo, task)` evidence-directory reuse across
distinct workspaces sharing `ROOT` before side effects), gates on Pod's read-only literal
`capabilities.folder_no_delivery: true` in `pod config --json` (refusing `pod_folder_support_missing` before side
effects while installed Pod lacks it), binds or creates the seat's own exact local native Run (using genuine
session context without raw `--from`, creating only on explicit `{'run': None}` and rejecting any foreign Run),
runs `pod open --no-delivery --seat --run <RUN>` from `ROOT` with Pod 0.23.38 or later, verified against Pod's detailed folder binding
(`workspace_id` equal to canonical `address.worktree` selector `id:...`, `workspace_instance_id` equal to native
`instanceId`, `workspace_kind: "folder"`, `worktree: ROOT`, exact own Run, `delivery: "none"`, and explicit
`branch: null`, `pr: null`, `target: null`) plus `pod status --all --json` (with v1 list `target: "none"`,
disambiguating shared-ROOT siblings by exact objective ID/Run and bounded authoritative folder JSONL binding
proof—never scoped sibling CLI and never path uniqueness—while verifying the seat's own objective with both
exact scoped `pod status --objective <ID> --json` detail and authoritative persisted folder JSONL `delivery: "none"`
proof before reuse, post-open confirmation, or helper dispatch), re-verifies the connected pane and current Run/generation, and persists `studied_repo`,
`task_slug`, `workspace_kind: "folder"`, `analysts_project_id`, `workspace_id`, `workspace_instance_id`,
`workspace_selector`, Run, generation, objective ID, and `evidence_dir: analysts/TASK` in the per-workspace
launch record before execing the provider. When a helper launch or Designer bind finds the bound objective absent
from the open list, it checks its exact binding and directs the caller to a fresh Analyst seat if the objective ended.
Existing seats get the guard the next time a launch or resume opens a fresh Analyst objective. The Designer shares that objective.

After native readiness, send the filled [standard start brief](/usr/local/lib/om/templates/roles/analyst.md#standard-start-brief).
The Designer, ordinary Scout helpers, and Challenger all run **inside the Analyst's own exact non-root folder
workspace**. Pod dispatch receives that workspace's exact `id:` selector through `--worktree`.
The launcher passes `--tab-role Designer` and `--tab-role Challenger` for those two helper roles.
The Designer launcher verifies and supplies the selector internally.
To start an optional permanent Designer seat inside a verified canonical Analyst folder workspace
(gated on Pod's `capabilities.folder_no_delivery: true`, using a configured Pod `implement` profile via
`--profile NAME`, default `ui-design`. Pod must resolve an allowed default Designer route
(`codex/gpt-6.3-astra/high`, direct Claude, or `antigravity/claude-*`, including via an Astra Pin or a
compatible `implement` profile or overlay) unless the caller supplies
`--route AGENT/MODEL/EFFORT` with `--reason TEXT`. The launcher uses the verified native
`--worktree ORCA_SELECTOR` on the Analyst's own no-delivery folder objective plus Orca's durable `worker-keep-open`,
active `worker-show` `terminalResource` + exact same-folder native binding proof, and explicit readiness/retention
confirmation on the exact active dispatch, never raw `worker-start`), bind an existing Designer seat from the
standing Director, or run a read-only Challenger plan review in collect mode over a validated bounded file inside
the Analyst's exact evidence directory. The launcher uses Pod's `challenger` `investigate` profile in the
analyst's exact folder workspace, binds the plan by SHA-256, and verifies the effective route in a fresh
session (never reusing the author's session). It follows the `challenger` profile chain in order without
excluding the plan author's family. An incompatible owner Pin refuses the launch. See the
[Challenger routes](../agents/MODEL-STRATEGY.md#challenger-routes).

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch designer --title 'TITLE' --spec-file PATH
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch designer --title 'TITLE' --spec-file PATH --profile NAME --route AGENT/MODEL/EFFORT --reason 'TEXT'
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch bind-designer --analyst TERM_ANALYST --designer TERM_DESIGNER
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch bind-designer --analyst TERM_ANALYST --designer TERM_DESIGNER --legacy-analyst
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch plan-review --plan ~/evidence/PROJECT/analysts/TASK/PLAN.md --title 'TITLE' --repo PROJECT --task TASK
```

If the Analyst's original startup shell remains open, pass its previously recorded exact handle to
`designer` with `--startup-shell HANDLE`. The Designer launcher applies the same idle-shell checks after
it confirms the seat.

From the verified standing Director terminal, `bind-designer` registers an existing already-running Designer
seat under an existing Analyst by exact local terminal handles—supporting same-folder Designer seats inside the
**Analysts** folder project (matched by exact non-root `worktreeId`/`instanceId` sharing `ROOT`) as well as
legacy pre-migration child-worktree or same-worktree pairs during migration (writing the `.designer` launch record
via atomic no-clobber publication, without reading tab titles, creating a Pod objective, changing either live
process, or overwriting a contradictory record). The Director reads its own Run from its genuine current context
(`orca orchestration run-current --environment local --full`) and reads another seat's Run through bounded local
`orca orchestration run-list --full` and `orca orchestration run-show --id RUN --full` (never `run-current --from`
claiming another terminal). Only positively proved absence of a Run across complete non-truncated pages admits the
legacy Git no-Run path (folder Analyst binds require a complete canonical folder `.analyst` record, matching
live Run/generation, and exact expected objective proved via `pod status --all --json` plus bounded authoritative
persisted folder JSONL binding for admission, all revalidated at the write edge, rejecting positively absent,
superseded, or swapped bindings), and `--legacy-analyst` is allowed only
when no `.analyst` record exists on disk in a genuine legacy pre-migration registered local Analyst workspace
under a proved live standing parent.

Seat lifetime and closure authority live in the [Analyst guide](/usr/local/lib/om/templates/roles/analyst.md#stages-and-triage).
When closing a seat (closing seat, workspace and Run together), verify the exact local terminal handle and bounded
local `run-list`/`run-show` readback in the intended workspace. When a Run is positively proved absent on
a legacy seat, legacy close also requires protected pairing attestation (such as the verified Director-bound
`.designer` attestation) and exact local terminal proof before closing.

##### Recover an Analyst in the same Lab workspace

**What OS does on its own.** After every start of Orca, also after a reboot, an Analyst comes back like every
other seat: the same conversation, settings and Run, in the same Lab workspace
([Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery)). A Claude Analyst without a
stored conversation never starts fresh by itself and is named as not back. A Gemini (`antigravity`) or sessionless
Codex Analyst comes back fresh with its settings, the same open objective and the same Run once its old process and
tab are proved gone and Pod settings allow its route; its first message names its guide, brief, `PLAN.md` and
objective and states that the old conversation is gone. Any Analyst whose Run a live tab holds, or whose old process
and tab cannot be proved gone, is named as not back and nothing starts. An Analyst whose Pod objective or plan is
closed is skipped.

**Bring back one Analyst.** Check the exact Lab workspace and former Analyst pane first.
From the dispatcher, use the saved route, scope and dispatcher with the full `id:` workspace selector.
It re-links a live session once it is proved. If the Analyst sleeps or its tab is gone, it starts the same
conversation again in this workspace, never a second one beside it.

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --resume --worktree ORCA_SELECTOR --repo PROJECT --task TASK --dispatcher director --analyst-scope single-repo claude MODEL EFFORT
```

Before sending `/exit` or closing a restored tab, recovery checks whether the owner can read the
processes needed to rule out another copy of the conversation. The new tab checks again. If
`analyst_session_live` names unreadable processes, save remote work, end the SSH login and repeat
the command. Running recovery as root still leaves the new tab running as the owner.

The command waits up to 15 seconds for an old session to finish exiting or Orca's tab list to settle
before starting the new session, so one run may take up to about 30 seconds. If
`analyst_attempt_pending` or `terminal_list_incomplete` still appears after that, check the Analyst
tab to confirm the old session has exited and no new session is already starting, then repeat the
command once it settles.

An idle shell in a separate tab stays open during recovery when its prompt is empty and it has
no agent, Run or child process. Inspect any tab named in a refusal. In Claude, leave the input
box visible and empty. A page title in the permissions footer is fine. Save drafts before retrying.

**Route when the Analyst's owner session is gone (for example after a host reboot).** Require positive exit
and terminal absence first; keep any live or uncertain seat held.

1. From a shell in the Analyst's exact Lab folder workspace, run `pod resume` to take over the former
   Analyst's objective and Run.
2. Accept and settle every pending assignment on the old Pod objective (`pod accept ASSIGNMENT --discarded`
   or `--refused`), then drop the objective with `pod drop --why 'REASON' --words 'WORDS'` using the
   approved seat words and naming the intended successor in the drop reason.
3. Close that settlement shell.
4. Launch the Analyst again from a clean sole shell in that same Lab workspace:
   - Use `--resume` with the recorded Analyst scope to resume a saved Claude conversation. It may name another
     valid Claude model or effort; the new record and the process both use it.
   - Use `--relaunch` with the intended route for a fresh conversation in the same workspace. **Codex
     Analysts use `--relaunch`** (exact-session `--resume` without a live restored pane requires a proved
     Claude session).

Both `--resume` and `--relaunch` require the exact receiving shell to be the sole pane and preserve the
former receipt and plan files. Both keep the Analyst's own Run, so waiting mail still reaches it. The start is
refused and names the holder when a live tab holds that Run, when a live or unreadable process still belongs to a
holder Orca calls closed, or when Orca cannot say who holds it; it never makes a new Run instead. The new Analyst
objective records the former objective in its first note.

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --resume --repo PROJECT --task TASK --dispatcher director --analyst-scope single-repo claude MODEL EFFORT
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --relaunch --repo PROJECT --task TASK --dispatcher director --analyst-scope single-repo claude MODEL EFFORT
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch start --role analyst --relaunch --repo PROJECT --task TASK --dispatcher director --analyst-scope single-repo codex MODEL EFFORT
```

Use `--dispatcher lead` for a lead-dispatched recovery. Exact resume holds when the Claude session,
saved conversation or absence of another writer cannot be proved. For an interrupted attempt, use
the same receiving pane, route and options. If the launcher reports an uncertain attempt in another
pane, inspect the pane, Run and objective before making another attempt.

##### Retitle a live Lab Analyst

Run this from the verified standing Director's local Orca terminal after j3w1 approves the exact Analyst and title.
Use the Analyst's full native terminal handle from local Orca.

```sh
/usr/bin/python3 -I /usr/local/lib/om/bin/om-coordinator-launch retitle --analyst EXACT_TERM --topic-title 'New display title'
```

The command verifies the Director's protected seat and Run, the Analyst's live pane in its exact non-root Lab
workspace, the private launch receipt and canonical repo and task, and the matching live Run generation and
persisted no-delivery Pod objective. The title uses the same 1–120 printable Unicode character and 2048-byte
receipt limits as a fresh launch. Keep credentials and surrounding whitespace out of the title. A title that is
already current returns `"changed": false` after verification. A successful change updates the receipt's display
title for the Analyst and its verified same-folder Designer on the next normal Agent Map refresh.

### Lead task records

The lead task adapter (`tasks lead start`, `tasks lead answer` and `tasks lead delivery`) and its commissioning,
consultation and delivery steps are removed (#403). Leads start coordinators directly
([direct coordinator launch](#direct-coordinator-launch)), questions for j3w1 go through
[`tasks ask`](#ask-the-owner-from-an-orca-agent). Commission, delivery and
cleanup records an earlier release left on task rows stay readable in the work records; nothing advances them.
A lead is held only by open tasks, open Pod objectives, a waiting request and an operation it requested that
has not ended. What refuses another Run, terminal, worktree or objective under a task's name is live work,
never a cleanup record: a commission that is not settled, or an open task that still carries its commission
request, start operation or delivery record. `record_task` then answers "still holds live work".

The legacy `om-design-review` CLI (`tasks review`) and Pod 0.21 size gate are retired; leads run
design/plan reviews through Pod reviewer profiles directly.

Coordinator routes and selection belong to the [role contract](../agents/ROLES.md#roles-and-fixed-routes).

**Ready issue start list and lead-only guarded start.** The lead starts public repository work by hand. Leave the `ready` label absent. `omctl tasks start-ready --dry-run`
is a read-only preview for the repository lead that lists open GitHub issues in `j3w1/os` labeled
exactly `ready`. It excludes issues labeled `on-hold:j3w1` and reports when an open Pod objective,
a live Orca coordinator with an issue-bound Run, or a registered task worktree already covers the issue.
Worktree matches use Orca's GitHub issue links or OS's issue-number display names, including custom paths.
The preview changes no state and fails closed when the GitHub, Pod or Orca inventory it needs is incomplete.

`omctl tasks start-ready --issue N` executes a guarded start for one explicit issue from the verified live
`os` lead. Wait for code dependencies to merge before starting work. Use
`pod status --all --json` for Pod waits. Execution is serialized under an exclusive lock, rechecks readiness,
`on-hold:j3w1`, any open or unreadable GitHub blocked-by relation, and open Pod
objective binding, and checks for live coordinators and registered task worktrees before reserving.
It refuses duplicates, including in-flight reservations and retained unknown state before the
new coordinator opens Pod. The number of working coordinators is not limited
(#1350): memory, pressure and build slots decide. It requires at least
2 free Pod build slots from proven active Orca worker census. The reviewed Pod total/build/review caps are 24/16/8.
The launch needs an eligible route in the permanent fallback chain and a readable Pod role-hold status with
no `implement` hold. Linux `MemAvailable` must be at least 12 GiB, with at least 8 GiB of headroom under the
workload slice's `memory.high` when finite (subtracting reclaimable `inactive_file` page cache from
`memory.stat`, while keeping `shmem` counted). Unavailable or invalid required memory evidence holds a launch.
Sustained host or workload PSI breaches at or above 1% memory `some`, 0.1% memory `full`, or
2% I/O `full` (confirmed across a 10-second gap) hold new starts from the first install on,
until pressure stays continuously healthy for 60 seconds with at least 16 GiB host `MemAvailable`
and 10 GiB workload memory headroom. A missing or unproved sample appears as unavailable.
CPU load is reported for context. It refuses any pre-existing `issue-N` worktree path (regular path, symlink
including dangling, dirty, or apparently safe) without attempting Git or Orca adoption, creates a fresh task
worktree via `omctl tasks add` (never launching if worktree creation races, fails, or ends uncertainly),
then launches the coordinator through `om-coordinator-launch` with initial goal `Deliver #N`
bound to `pod open --issue N --target main --run RUN`. The coordinator uses its own current Orca Run,
creates one only if Orca reports none, and checks the binding with `pod status --local --json`. When the
worktree already has an open objective for that issue, the same block runs `pod resume` and keeps its Run.
It stops first when that Run belongs to the Director, a lead or an Analyst, when another open tab still
holds it, or when either cannot be read.
Unknown or partial outcomes are retained for diagnosis without
retrying a possibly effective launch.
A start or Watch restart that ended without saving its tab is let go after 10 minutes, once Orca's complete list shows
no tab in its folder, sleeping ones included (`no_tab`). The next start or Watch sweep does this by itself. A folder it
left behind still refuses a new start (`worktree_exists`): check it and remove it first.

The dry run reports current memory headroom and recent active refusals without writing state. The guarded
commands keep a bounded refusal journal next to their reservation state. Each project writes its own
`issue-<N>.json` records inside `.start-ready/<project>/` (owner-owned `0700`, no symlinks), while the host
lock, freeze flag, pressure state, refusal journal, and weekly counters stay in `.start-ready/`. Legacy flat
`issue-<N>.json` records are still read for their own project (the project subfolder wins), ignored by other
projects, and never modified, moved, or deleted. A single damaged own record (or an unidentifiable damaged flat
record without an own-folder record) blocks only that issue number while other issues start; an unsafe or
unreadable directory refuses everything. Repeated observations of one
reason for the same candidate are counted within the same period. Blocked time measures the span between
the first and last refusal observations. A new verdict ends that period. Watch checks memory and pressure again before
submitting a prepared prompt, using the existing reservation. An unsubmitted, still-bound pane can be
rechecked after a memory or pressure refusal.
Memory and pressure holds use the installed policy and the latest available observations.

During each monitor service sweep, Watch can start one eligible ready issue and restart one eligible dead or absent
refused coordinator using the reserved coordinator tier, the standing lead's protected Run, and the same
start-ready gates and lock. When automatic starts are refused with `start_ready_state_unreadable` or a damaged
start-ready record skips an issue, Watch mails that repository's lead once per reason through its existing
`seat-blocked` mail path and keeps the active reason across delivery-mark expiry so an unchanged refusal is
not repeated. Starts skip issues with active reservations, open objectives, live coordinators or
existing task worktrees. A ready issue can start once GitHub confirms that all its blockers are closed.
An open blocker or incomplete dependency information still prevents a start. If a later step of
an OS objective requires an OS issue's code to be installed, record a separate `release:#N` wait for that step.
A coordinator may hold objectives of several worktrees: while the holder of an objective's Run is a connected local tab
running an agent, that objective counts as active wherever the tab sits. If Orca's tab list is unreadable, the holder is
unknown and nothing starts. Watch reads the chosen seat again right before it reserves the restart.
If a restart is refused for a reason that concerns only that coordinator and nothing was started
(`PASSED_RESTART_REFUSALS`), Watch tries the next stopped coordinator in the same round: at most three tries, none begun
after 25 seconds, at most one restart. The refused ones stay in its result as `passed`, and for 15 minutes after such a
refusal a ready issue no longer gives way to that coordinator. When the reason is an old tab that is still
open in another worktree although its agent has exited, Watch mails that tab to the lead, again after eight days if it
is still open; it never closes the tab.
Watch restarts only a coordinator that was there: the objective has a Run, or a launch record in its worktree names it.
An objective without a Run may be held by a coordinator in another worktree, so without that record Watch starts nothing
(`restart_never_started`) and mails the lead once in eight days once 30 minutes have passed since the objective opened
(or at once if its opening time cannot be read); the seat report lists it too, with `reason=missing_run`.
With the record Watch starts at most one; if that one ends and the objective still has no Run, Watch mails the same way.
One sweep names at most 12 such objectives and says how many more there are.
Restarts select only open objectives whose seat is proved dead—or absent with a current, provider-verified Pod
`coordinator_refusals` record still under the shared per-objective 6-hour handoff cap—with no unmet or unknown waits,
no hold, and no competing live coordinator in another worktree (never displacing a live or idle seat, and skipping objectives with retained unknown restart records
or active cooldowns). Both ready-start scheduling and Watch restarts receive the same live-sweep handoff counts so a
cap-exhausted absent refusal never blocks an eligible ready start. Before preparing a restart pane, Watch also checks `orca agent list --worktree path:<worktree> --json`
and holds with `restart_held_sleeping_session` (emitting a `monitor/watch-restart-held` finding with no pane created)
if any listed agent session in that worktree is not a proven-dead pane (including Orca-restored sleeping sessions). The confined project unit records the reservation and prepares the pane without sending
a prompt. Watch checks the live pane generation, process and PTY against the launch receipt on the host.
The confined unit rechecks the receipt, pane, and (for refusal handoffs) open objective, Run, and refused holder under the start-ready lock before submitting the goal or
`pod resume` prompt. An uncertain launch or submission retains its reservation for diagnosis, unless it left no tab (see above). The sweep
records both outcomes (`coordinator_start` and `coordinator_restart`) in the Watch status.

<a id="ask-the-owner-from-an-orca-agent"></a>

**Ask the owner from an Orca agent.** Follow [Records, questions and results](../agents/ROLES.md#records-questions-and-results) for card ownership, direct
delivery, reply routing and the Director's in-tab clarification rule.
Never use AskUserQuestion or equivalent UI prompts. Send Telegram cards with `omctl tasks ask` or the
[confirmation card](#confirmation-cards) where a host action lists one.

```bash
omctl tasks needs-you --json
```

Use `--html` and put a short bold subject on the first line, then a blank line, then a bold
`TL;DR` and the question. Use blank lines between paragraphs. Keep each paragraph under 300 characters
and within four lines. Add a short name in parentheses after each issue number and supply choices
with separate `--option` flags. Check the draft locally by adding `--check`.

```bash
omctl tasks ask --check --html fixture-target '<b>Choose a test target</b>

<b>TL;DR</b> Which disposable target should I use?' --option Local --option Staging --recommend 1 --json
```

The check runs locally without recording or sending anything. It reports the draft fixes together
and exits 1 if there are any. With `--json`, read the `fixes` array. Review-cap checks read local Pod
status to build the draft. Remove `--check` to send the card.

A Lab Analyst does not use `omctl tasks ask`. Mail the question, the options and any recommendation to
the dispatcher Run named in the Analyst brief via `orca orchestration send`. The dispatcher owns the
card and sends the answer back to the Analyst.

Use two to four `--option` flags, one per genuine choice, and mark one with `--recommend N`.
Each choice can contain up to 100 characters. OS adds ★ to the recommended button.
The command refuses authored recommendation marks such as ★ and `(Recommended)`, built-in action names,
and option text that duplicates a direct reply, such as `Request changes`, `Reply for corrections` or `Other`.
Read the exact question and its options before treating a tap as j3w1's decision.
Write a specific question of at least 10 characters after trimming. Empty questions and placeholders
such as `QUESTION`, `REFERENCE`, `TODO` and `TBD` are refused. Check examples only with fixtures or a dry run
that sends no card. Put example commands in a quoted heredoc when mailing them.
Use the existing protected prompts for codes and credentials.

**Decision cards.** Send the card as soon as the decision exists. A tab summary can point to the card.
Follow the [card wording rules](../agents/ROLES.md#card-wording).
For the labelled decision form, use `--decision-option LABEL TEXT` per choice. Its buttons have a
30-character limit including markers. `--exact-first` exempts the first button from that limit
and records the original first choice verbatim for a Pod authorization sentence.

For a question settled directly in Orca, retire its Telegram card with
`omctl tasks resolve-request REQUEST`, using the card's exact `oq-…` ID.

After about two hours without an answer while work is blocked, the Director checks `omctl tasks needs-you`
and sends one Telegram reminder digest card listing all open decisions. Use one `omctl tasks wake --at TIME`
to check whether the reminder is needed. j3w1 answers each decision on its original card.

When you submit the card, keep using the Run already bound to your terminal. If the terminal has no bound Run, use
`orca orchestration run-use --id RUN` to bind your existing Run, or
`orca orchestration run-create --objective "TASK"` if you need a new one. OS verifies that the native
asking terminal owns the Run before it records a new question or sends a Telegram card.
For a Pod merge, follow [Consent and yolo](../agents/ROLES.md#consent-and-yolo). When Pod requires j3w1's exact words,
put the verbatim authorizing sentence naming the merge and commit in the card body. Until the bound-tap
form is available, ask for an exact typed reply on the card. The bound-tap form uses the fixed button
`★ Allow (sentence above)`. Record the exact displayed sentence together with j3w1's verified tap on that
card and revision. Pass the authorized sentence to `pod record --authorize --words "..."`.

**Sign-in and approval prompts (P1-P6).** Every agent follows these orders when a sign-in, 2FA,
device approval, passkey or consent screen needs j3w1. They prepare the human step an authorized
task needs; routine saved-password use still needs no permission question.

- **P1 Scope first.** The first card repeats the exact change the sign-in is for in one line:
  the service, account and what changes.
- **P2 Warn before triggering.** Send one card: "About to sign in to SERVICE as ACCOUNT; a prompt
  will appear on DEVICE. Ready?" with **Ready / Not now**. Trigger only after Ready; Not now
  means wait. Read the service's named device from the page; say when it is not named.
- **P3 Show what to approve.** The approval card carries the service and account, device named
  by the page, the exact number to tap read from that page, its exact prompt and expiry. Say
  explicitly when no number could be read or the page does not state an expiry; distinguish the
  page's expiry from the card's own expiry. Use **Approved / No prompt arrived / Number differs / Another way**.
  A changed or expired challenge needs a fresh page reading and a new card that replaces the old
  one with the new number; an answer to the old prompt grants nothing for the new one.
- **P4 Telegram codes only.** An agent gets a one-time code through OS's **Telegram code prompt**:
  `browser_login` asks on Telegram, j3w1 replies to that protected prompt, and OS fills it.
  A code is never asked in an ordinary card or chat message. An agent never asks j3w1 to open the viewer or take over OM Browser
  for a sign-in step, and an approval card carries no viewer link. If the Telegram code prompt is
  unavailable, the agent stops and reports to its lead. Passwords use the saved-password login;
  never ask for one in an ordinary message. Agents only read while j3w1 controls the browser.
- **P5 Read the failure.** Read the current page and offer only the alternatives it actually
  shows, such as a backup code, text, security key or another device, as card options. Never
  substitute an open "Problem?" question or invent an alternative.
- **P6 Retry once.** Retry once with a fresh prompt and card; after a second failure stop,
  report what the current page says and wait. No retry loops. An approval covers one prompt only.

OS's device-approval card form (P7, #454) reads its number and prompt through `browser_login`
and shows the number prominently. The browser replaces a changed challenge's card at most once
without triggering another sign-in; another change stops the login. P4 above supersedes the
original draft's viewer instructions and P7 viewer link (#456, j3w1's later decision).

The kit installs a Claude Code `PreToolUse` hook matching only `AskUserQuestion`. Question rules live in
`/etc/om/AGENTS.md`, which Claude imports and the managed Codex and Antigravity instruction files
carry alongside the profiles card. Every Orca agent session is managed:
Orca's terminal metadata has no reliable owner-versus-agent creator field, and orchestration records
identify only some agent launches. For Claude, each question becomes its own `tasks ask` card with the
same option labels and the descriptions in its text. For multi-select questions, reply to the card
with all selected labels; tapping a button selects just that one option. Questions must fit the
existing ordinary card limits (four options, 100 characters per label, 2,400 characters of card text);
the hook refuses malformed, secret-bearing or oversized content without truncating it. No in-tab
prompt is opened. Typed user input and other tools do not match this hook.

The hook reports each admitted request reference and tells the agent to end its turn while waiting
for the existing Orca-mail answer. Admission is separate from Telegram delivery. It keeps the same
session/tool-call/question reference and revision on retries, and reports known receipts and remaining
references after a partial batch failure. The denial includes exact shell-quoted card commands for
unconfirmed and unattempted questions, including the composed text and option descriptions; replay
those commands unchanged after uncertain admission. An `owner_request_unavailable` response means
question admission or the asking identity could not be verified. Retry the same reference and
revision once administration and the same Orca Run can be verified. An explicit `owner_request`
rejection or a **closed**, **superseded** or **expired** request goes to the caller for resolution.
Keep the exact reference and revision while resolving it. Each admission attempt has an eight-second
limit. The hook has a 45-second limit and `onFailure: "block"`, so a timeout, missing adapter or crash blocks only that
question, with a visible reason. Check `tasks needs-you` and retry the same reference/revision after
uncertain admission. No agent polls for an answer or treats silence as consent.

Only j3w1 may opt out for their own interactive session by starting it with `OM_OWNER_SESSION=1`,
for example `OM_OWNER_SESSION=1 claude` or `OM_OWNER_SESSION=1 codex` in an Orca shell. This
variable is per session; agents never set it to bypass the rule. Plain owner CLI sessions without
Orca or OS agent markers bypass automatically, before the Claude adapter starts. An OS agent outside
Orca (`OM_CONTEXT=coding` or `OM_AGENT_UNIT`) still has its in-tab question blocked and must put the
question and options in its final result to its caller; it cannot send a card or invent a native
sender. The installer preserves unrelated Claude settings, hooks and Codex instructions.
Development-agent configuration applies only on the development host.

Malformed or unreadable Claude settings, or the owner's `disableAllHooks: true`, stop dev configuration
at the question-policy step without rewriting those question settings. Earlier installation steps
may already have completed. j3w1 inspects and repairs the canonical
`~/.local/state/claude/settings.json` before the lead retries the reviewed release; agents never clear
an owner-set global hook-disable flag themselves. For a personal interactive session, use the
per-session opt-out above. See [release installation](MAINTAIN.md#install-a-release-on-dev).

Use `--recommend N` to mark exactly one offered option recommended. The CLI is
**one-based**: `--recommend 1` selects the first `--option`; it converts once to the zero-based
`owner.ask`/stored `recommend` index. Bools, noninteger indexes, indexes outside the offered
options and recommendations without options are refused. Button labels follow the card form above.
Cards mark the recommended choice with ★, and ordinary Needs you views say
`Asking agent recommends: <option>`.
Stored options and returned answers stay plain, without the ★. While AFK mode is on, the recommendation also
decides which typed option AFK applies: the recommended one, or the first `progress` option when the
recommended one is `park`, `drop`, `hold` or `stop`.
A recommendation grants no consent and cannot be attached to a typed host confirmation.

Keep the reference and `--revision` (default `1`) on every retry; changed content needs a new
revision (including a changed recommendation), and after a stop/resume refusal, use a new revision.
A new revision replaces the open card with the same reference. The answer of `tasks ask` then names that card and says
whether it had been sent (`replaced_warning` with `--json`). Give a different question its own reference.
`--readback` lets the original verified sender recover a legacy optionless request using its exact original
reference, question, revision and expiry. It creates and sends nothing. Before creating a new ordinary card,
OS searches the last 14 days of verified card answers and recorded inbound Telegram messages from j3w1
for exact key matches (same `REFERENCE`, issue number such as `#NNN` or `pod#NNN`, store code `S\d{3}`, or
non-generic option label). On a strong match (same `REFERENCE`, or the same issue number plus at least one
matching non-generic option label), `omctl tasks ask` creates no card, prints j3w1's earlier words verbatim
with their short China time and source, and exits with status `4`; pass `--new-question` to send the card
anyway and record that earlier answers were shown. On an advisory match (issue number or store code alone),
`omctl tasks ask` shows j3w1's earlier words verbatim and still sends the card so a new question on the same
issue or store is never swallowed. To read an answered ordinary
request by exact `oq-` request ID (as its verified sender or verified current role seat), use
`omctl tasks show-request REQUEST --json`.
`--expires-in SECONDS` optionally expires the question after 60 seconds to seven days.
OS records it before asking the relay to send its card. Admission, card delivery, answer recording
and delivery to the agent are separate receipts. If admission times out, retry that same reference
and revision. After 90 seconds, Needs you shows **Not delivered** for an open ordinary Orca question
whose card has no confirmed Telegram message ID. It shows a safe transport reason when available.
An unconfirmed card may still have appeared. A verified tap on that exact nonce-bound bot card can
recover a lost binding. The next owner-request sweep attempts one Orca notice to the Run verified
when the question was asked. If the sweep is down, the notice is best effort when it resumes and
the question is still open. Check whether j3w1 received the original card before asking again with
a new revision. OS keeps the original send attempt on record and does not replay it.
An admission outage leaves an answer unconfirmed for the same update to be checked again.
OS sends one unconfirmed notice and paces those checks. At least three identical structured errors
persisting for five minutes end checking
of that update with one plain message; the owner checks Needs you and uses the original card, and
recording remains unconfirmed. Store availability refusals use `owner_request_unavailable`, separately
from definite card refusals (`owner_request`).
While administration is stopped, OS refuses an answer without recording it; answer after resume.
An unreadable recipient keeps the answer pending with its last reason. A fresh Pod read failure
before any delivery attempt also stays answered, with a nothing-sent detail.
A protected hold still decides first: Send to Hermes on a held card reply tells the owner once
that it was not recorded as the card's answer and to reply to the card again.

Keep reference/revision on retry, and use a new `--revision` for changed content. OS records before
sending a Telegram card. Stop/resume retires old-epoch cards; after a stop/resume refusal, use a new revision
with `--revision`. An identical ask from an earlier epoch is refused. An initial ask with a stale pane after a
tab move is refused without recording; start the asking agent in its current pane, while existing request
delivery and acknowledgment follow its stable native identity. `omctl tasks needs-you --json`
distinguishes open questions, results owed and unknown delivery. Read the exact returned answer before running
its `tasks acknowledge-request REQUEST RETRY` command; use `tasks resolve-request REQUEST` after direct Orca
resolution. Silence, quiescence, model verification and coordinator acknowledgment are not owner decisions.

Option labels display as literal text. For question text, use balanced top-level `<b>`, `<i>` and
`<code>` pairs in lowercase and without attributes. With `--html`, one optional exact
`<blockquote expandable>…</blockquote>` can hold fold-out details below the subject and TL;DR. Use only
flat `<b>`, `<i>` and `<code>` tags inside it and keep each paragraph within the card's length limit.
The draft check reports duplicate, nested and first-line fold-outs. Raw angle brackets and ampersands
display literally. New `tasks ask` questions and their `--check` drafts refuse raw bold, italic, code
and blockquote tags without `--html`. To show a literal tag, use `--html` and place the tag inside
a code span such as `<code><b>example</b></code>`.
Telegram does not render Markdown, so without `--html` balanced `**bold**` and single-backtick `` `code` ``
pairs are sent as `<b>` and `<code>`, with angle brackets inside code shown literally. This covers decision
cards and `tasks reply` too. An opening `**` right after an ASCII letter, digit, `_`, `/` or `)`, or a closing `**` right before an ASCII letter, digit, `_` or `/`,
stays literal (`2**8`, `f(**opts)`, `(1+r)**(-n)`). Chinese and accented bold converts, unless an ASCII letter or digit touches
the outside of a marker (`请**登录**GitHub` shows its asterisks). A converted sign-in
request is still refused with the browser_login guidance. Unbalanced markers and ```` ``` ```` fences stay literal text. Conversion
leaves the whole text literal if an opaque tag or comment prevents it from preserving the visible words.
Fresh cards still have to pass the format check. The managed question hook supplies the subject and
TL;DR and uses the same check. A retry with the same words
can match a row stored before the format change.
Keep the same `--html` choice on every retry or readback of that revision.

Answers and confirmation-card outcomes arrive as Orca mail through the existing courier. For a new
ordinary question, OS records the asking Run and verifies it again against the native sender before
mailing the answer. For older questions, OS can resolve the Run from the recorded native sender
when delivering the answer. If the asking seat now has another Run, see
[When the asking Run changed](#when-the-asking-run-changed). If the Run cannot be verified,
`tasks needs-you --json` shows the reason for the undelivered ordinary answer. A confirmation outcome stays on its card. An operation record exists
only when an operation was admitted. A declined or refused confirmation has only its card outcome.

To read the recorded answer for the example above, repeat the original ask with `--json` from the
same asking agent in the same administration epoch, or read directly by exact request ID:

```bash
printf '%s\n' 'omctl tasks ask fixture-target "$original_card" --html --option Local --option Staging --recommend 1 --json'
omctl tasks show-request oq-0123456789abcdef01234567 --json
```

Set `original_card` to the exact text sent above. Keep the original question, options and flags,
including any `--revision`, when repeating `tasks ask`.

**Review-cap cards.** When the [review-cap rule](../agents/ROLES.md#owner-defaults) calls for a
card, run `omctl tasks ask REFERENCE --kind review-cap --plain-summary "…" --json` from the
objective's worktree. The command reads `pod status --local --json` to verify the open cap state and
builds a decision card within 900 characters with a bold subject and a bold TL;DR naming the issue
(`#N (short name): review failed twice; how to continue?`), followed by the coordinator's required
`--plain-summary` (2–4 short plain lines on what is wrong, never raw findings or file paths) and a
pointer to the Workboard link for the full findings. The choices appear as separate buttons, with a
star on the recommendation.

- With one finding left, **Fix this one point and ship** is first and recommended. It authorizes
  a round focused on that point, followed by shipping through the usual gates.
- For a repeated cap decision on the same issue, add `--second-cap`. The command also detects a
  failed round beyond the cap. With multiple findings, it recommends **Split and retry**, or
  **Park** when you pass `--no-split` because the work cannot be split. To choose the star yourself
  with multiple findings, give a reason in the question position and pass `--recommend N`.
  Only **Split and retry** and **One more round** qualify, and only when offered. For example,
  `omctl tasks ask review-82 "Both fixes need the same change." --kind review-cap --second-cap --plain-summary "Two checks failed on the same input." --recommend 2 --afk-exclusions none --json`
  recommends **One more round**.
- Pass `--known-limit TEXT` only when shipping with the stated limit is a real option. If j3w1
  chooses it, use his words to record the applicable Pod waiver before proceeding.
- When the case supplies no automatic recommendation, put your reason in the quoted question
  position after REFERENCE and use `--recommend N` for the offered choice. The choices are
  **Ship with a known limit** when supplied, **Split and retry** when available, **One more
  round**, and **Park**, in that order. A single-finding card uses the focused round in place
  of **One more round**.

Retry with the same reference, revision and flags while Pod still reports the same card content.
Use the returned request ID to track an existing card if Pod's findings change. The token-patterns
Analyst reruns the card-table analysis once after 50 more cap cards.

When a verified standing role seat (`director` or repository `lead`) asks an ordinary question, OS
durably binds `source.role_seat` to that role and repository. After a reboot or relaunch, the current
verified holder of that exact role and repository (proven by `RoleRecords`, live native terminal and
Run readback) can read its own answered ordinary requests with `omctl tasks show-request REQUEST --json`.
Pre-feature cards without `source.role_seat` are readable only when `RoleRecords` (`runtime_history`
via `slot_exited`) proves the exact original terminal, incarnation, Run, thread and project belonged to
that seat with no cross-role ambiguity; missing, stale, ambiguous or mismatched callers fail closed.
`tasks show-request` returns only least-access ordinary answer fields (excluding decisions, ship
confirmations, protected input, strict follow-ups, Telegram card/owner IDs and raw delivery or native
details). When delivery observes a reused handle with a new incarnation on a role-bound ordinary
answered card, it keeps the send fence (`final=True`) without marking the card superseded so the
verified relaunched seat can still read it. Read `request.answer` in the result. It is `null` while the
question is unanswered on `tasks ask` readback (`tasks show-request` requires an answered ordinary
request). OS retains the answer text until it compacts the settled request. Reading the answer this
way is read-only and leaves the delivery receipt unchanged.

After 15 minutes without confirmed answer delivery, the monitor sends one alert per ordinary
Orca card to the running Director. The alert names the card ID and points to Workboard Needs you.
For an ordinary answer with an incomplete recipient read or an Orca outage, delivery can make
one immediate reread before backing off. It still requires the recorded live identity and a verified Run.
When an unreadable recipient delays the first send, the monitor gives the scheduled retry one minute
to run, up to 31 minutes after the answer was recorded.
If Orca confirms the original asker is gone and its bound objective, issue or pull request is closed,
the monitor records the card as handled without sending an alert.

<a id="when-the-asking-run-changed"></a>
**When the asking Run changed.** The answer goes to the seat's current Run only when OS proves it is the
same seat:
- Orca shows the same terminal and incarnation that asked, and the recorded Run is gone (`run_not_found`) or
  has no holder. A Run held by another terminal is refused.
- The worktree, repository, task and any role seat match the card. The current Run belongs to that same seat
  and each of its Pod objectives is in the seat's own worktree, whatever its name, or is in the same
  repository and records `owner:oq-…` for this card or its parent card.
- Right before the send, the terminal still holds that Run with the same `consumer_generation`, which must be
  an exact integer.

After a proved delivery, the other cards of that seat that are still pending on the old Run, with no send
attempt yet, use the new Run too. An earlier attempt that stopped at `run_not_found` is sent again, with a new
request, only when Orca's receipt proves that nothing was sent and the same seat has another verified Run.

**Answers that delivery stopped trying to send.** The monitor does not wait 15 minutes for these. Its next
sweep sends the running Director one alert per card (`final-refused-answer:REQUEST`, subject
`undelivered answer REQUEST`) in place of the overdue alert:

| Alert says | Meaning | Director's next step |
| --- | --- | --- |
| `could not be delivered (REASON)` | The seat changed or did not match, and nothing was sent. REASON comes from a fixed list, such as `recorded agent identity changed` or `recorded role seat moved to a different terminal`. | Read j3w1's answer on Telegram and relay it by hand. If the seat that asked is unchanged, have it run `omctl tasks resolve-request REQUEST` afterwards; a changed seat is refused, and the card stays in `needs-you`. |
| `hit asking Run not found; delivery is unconfirmed` | Orca did not find the Run. | Do not only wait: no second alert follows while the asking terminal is live. OS sends again by itself only when the receipt proves nothing was sent and the same seat has another verified Run. Look at the card again in `omctl tasks needs-you --json`. If you relay by hand, have the asker run `omctl tasks resolve-request REQUEST` as soon as the answer is there, so OS cannot send it a second time. |
| `has an unconfirmed final delivery receipt` | The answer may or may not have arrived. | Check the receipt before relaying, so the answer is not given twice. |

When delivery proves the recorded sender terminal is permanently absent from Orca's complete local
terminal census (`terminal show` absence and a complete local `terminal list` both carrying the same
Orca `runtimeId`, never on a missing, unreadable or incomplete census and never for a live sender),
delivery marks the answer **orphaned** (`delivery.final = true`, `delivery.orphaned`
holding the census exit proof). A frozen `unknown` send attempt whose Orca `request-show` receipt
positively proves no message was sent can enter the same orphaned lifecycle; uncertain delivery stays
fenced. Watch tracks orphaned alerts separately (`orphaned-answer:REQUEST`), reports an orphaned answer
once (`orphaned answer REQUEST`) and then stays quiet; ending the orphaned answer immediately stops all
alerts and clears any pending retry.
An operator close counts only for the exact handle and incarnation, disconnected, unwritable and
orphaned, with the same complete census proof of absence. The relay rechecks unsent ordinary answers
when the coordinator changes tabs. Exactly one open job in the original repository must name the card
in its owner wait, on the original Run. The new holder must be in the original seat's worktree.
A verified answer less than a day old can follow it. This gives a late reply a full day from the answer
while leaving older instructions for manual review. A card bound to a closed job needs no mail.
For an unbound card, automatic retirement requires a complete list showing no open job on the
original Run or in its folder. The folder name alone cannot identify the asking job. A prior send
with no receipt stays on its original reconciliation path. Only the recipient acknowledges delivery.
Sign-ins, phone starts, confirmations, follow-ups, session-bound answers and standing roles keep
their existing rules.

Two manual options remain for orphaned ordinary answers (including photo-only answers), both of
which bind standing roles to their fenced provider process, fail closed on a missing or unreadable Orca
census, and never retire a live sender:
- A verified successor seat for the same role (`director` or repository `lead`, proven by `source.role_seat`
  or historical role binding) or the same open Pod objective runs
  `omctl tasks resolve-request REQUEST --takeover --json` to take over the answer (`state = delivered`,
  `orphan_takeover` audit record with the fresh census exit proof; returns a least-access answer projection
  including any verified photo references).
- The current verified Director runs `omctl tasks resolve-request REQUEST --reason "…" --json` to retire
  it (`state = superseded`, `orphan_retirement` audit record with the fresh census exit proof and reason;
  returns a narrow retirement receipt without exposing the answer text or Telegram metadata).
  The same command can retire an older open AFK review card with the same proof that the sender
  has gone. OS checks the answer again in Pod. A selection, claim or old timestamp alone is insufficient.
The monitor keeps the original send request while its outcome is uncertain and checks its receipt
before sending to a replacement Director Run.

The [role contract](../agents/ROLES.md#records-questions-and-results) owns ordinary card answers and follow-ups.
The original Orca asker uses the exact follow-up `oq-` reference from the Orca delivery and one
quoted, nonsecret reply.

```bash
omctl tasks reply oq-0123456789abcdef01234567 'Both checks passed.' --json
```

OS queues the reply to j3w1's exact Telegram message. A legacy change request keeps its
original card closed. The exchange is discussion only and grants no approval. A legacy change
reply that has not started is withdrawn when you resolve its follow-up,
when j3w1 edits that Telegram message, or when your agent is no longer the same native incarnation;
a reply already sent keeps its record. Reuse the exact reference, text and `--html` choice to check delivery.
Replies accept the same `--html` tags and preserve line breaks. For example,
`omctl tasks reply oq-0123456789abcdef01234567 '<b>Both checks passed.</b>' --html --json`.
Put flags before `--` when passing a literal argument such as `--html` as reply text.

When the asker receives an **Other options** request for a Pod card that already has a selection,
use the original reference and a new `--revision` to offer different choices.
For other cards, reuse the original reference, revision,
question and `--html` setting with `omctl tasks ask`. Add `--append-options TAP_UPDATE` using the
update ID in that mail, two to four new `--option` flags and a `--recommend N` for one of the new
choices. Reuse the same tap and choices on retry. The card keeps the original message and choices.

During rollback to OS 5.0.74, queued plain replies from the legacy question button on plain
cards can still send. Direct card-question replies, change replies and formatted replies wait for
their supporting version. After restoring support, the
relay can send each still-eligible queued reply once to its exact Telegram message. The durable
delivery record protects sent replies from ordinary notice edits across rollback and restart.

An uncertain mail attempt is read back first. Only the existing courier recovery proof (no message,
no receipt and no live courier) permits another courier, with the same Run, body and retry id.
The card sweep schedules cleanup on the existing asynchronous delivery worker when a request ends
outside mail delivery, including epoch retirement and confirmation supersession. That worker revokes
the send request and closes identified couriers; cleanup creates no new delivery.
When an answer arrives, its mail supplies the exact acknowledgment command:
`omctl tasks acknowledge-request REQUEST RETRY --json`. Use it only after reading that answer.
The request, retry id, native recipient and process incarnation must all match. Native
`input_accepted` and mail delivery are not proof of reading or turn start. After a question is resolved directly in
the Orca conversation, its asker runs `omctl tasks resolve-request REQUEST --json` to retire
the Telegram card. OS does not scrape a terminal to infer an answer.
Moving a tab does not change an existing request's recipient: delivery, acknowledgment and resolution
bind the handle, incarnation, local host, agent identity and worktree, not its tab or leaf position.

For a historical ordinary question whose original native sender is unavailable, the genuine
owner SSH session can retire that exact card through the installed root command:

```bash
sudo omctl tasks retire-request plan REQUEST --json
sudo omctl tasks retire-request apply REQUEST --expect 'EXPECTATION_JSON' --json
sudo omctl tasks retire-request show REQUEST --json
```

Replace `REQUEST` with the exact stored reference and `EXPECTATION_JSON` with the unchanged
`expectation` object returned by plan. Run all three actions directly with terminal input and
output; piping or redirecting JSON refuses the principal check. Apply rechecks the original
source, revision, row epoch,
current administration state and actual owner principal. Changed facts require a new plan.
The command records the current owner SSH actor without borrowing the original sender or
inventing an answer. The `REQUEST` form handles ordinary questions only; decision authority is excluded.
An attempted unknown answer remains unknown with its delivery receipts. Retirement may reduce
authority while administration is stopped under its exact current stopped epoch; it never resumes
work. Card refresh is reported separately, and an unconfirmed refresh does not undo the record.

To retire OS's outstanding notices in one owner action, use the same installed root command
from the active owner SSH terminal:

```bash
sudo omctl tasks retire-request plan --notices --json
sudo omctl tasks retire-request apply --notices --expect DIGEST --json
```

Replace `DIGEST` with the unchanged `expectation` string from plan. The plan lists each notice's
id, revision, project/task, state and age in seconds, with a count and one digest over the exact
sorted id/revision set. It includes eligible OS notices whose state is `open` or `unknown`,
including notices that need owner action, attempted sends without proof and open notices with
Telegram receipts. Questions, decisions, `result_owed`, silent notices and notices from other
sources stay outside the retirement set.
Apply checks the complete set and every revision under the existing store lock before any write;
a changed set or revision refuses and requires a new plan. It supersedes exactly those notices
and records the owner SSH principal and set digest on each, retaining all original delivery and
card receipts. Retirement makes no delivery claim and sends nothing. An unchanged repeat from the same
owner SSH session is idempotent; a different session refuses the old digest and must run a new plan.
If a file write interrupts a batch, the recorded receipts remain; retry the same digest from the same
owner session while the set and control state are unchanged to finish that exact batch.
This bulk form accepts no request id and has no `show` action; plan reads the current remaining set.

The small `/run/om-admin/owner-requests.sock` socket is `0660 root:j3w1`. Each connection starts
`om-owner-requests@.service`, which runs the same admission program in the same sandbox as
`om-gov-admission@.service`. It changes neither `admission.sock` access nor service capabilities.
The connector is kernel-pinned with pidfd and per-message credentials; asking, resolving and
acknowledging require j3w1 in the exact Orca service cgroup. OS separately records the caller's
supplied handle/pane and the native local connected agent, incarnation and worktree facts it
verified. A non-Orca owner shell may read Needs you, generated `work.status` and yolo status.
Any of these peers reads the Workboard (`board.read`). Its steps are written over this socket (`board.step`)
only by the Director, verified by the same role-sender check as its typed operations; j3w1 writes them in process
with sudo from the owner's SSH login session (the owner principal), never as a
non-Orca peer, which a Hermes task also is ([the Workboard](../agents/ROLES.md#the-workboard-and-j3w1s-steps)).
The private Browser controller uses the same owner-account read socket
for the Workboard at `/` (`work.status` and `board.read`), behind its existing UI login/session/CSRF checks.
This is cooperative same-owner attribution: another trusted j3w1 Orca process can copy attribution,
and root can alter local
records. It is not hostile same-UID isolation. No question endpoint grants generic administration
or access to protected-input handlers.

**Pod questions.** Pod 0.22 keeps no questions; card ownership and coordinator `tasks ask` rules live in
[Records, questions and results](../agents/ROLES.md#records-questions-and-results). The command a Pod 0.21 coordinator ran after each checkpoint
(`tasks notify-questions`) was removed, and OS no longer reads Pod's recorded questions or relays an
answer to a Pod 0.21 objective (#403). The question rows a Pod 0.21 objective left are records:
- one an earlier release held for its lead (a pending consultation) is released to j3w1 by the same rules
  as before: at once when it is answered in its tab or its lead is absent, not running or has a pending
  change, and otherwise after 30 minutes;
- an answer due for delivery on a Pod route is settled `superseded` once, and nothing is sent; the delivery
  evidence of an earlier attempt stays as it was;
- OS creates no new question on a Pod route; agents ask with `tasks ask`.

One root-owned file per request lives in `/var/lib/om/admin/owner-requests` (`0700`, files
`0600`), using the admin store's lock and atomic writer. It keeps question/answer text, source and
native references, card bindings, state and delivery receipts; no transcript or protected input.
Completion and notice sends create compact `result_owed` or `notice` records before attempting
Telegram. Their outcome remains discoverable after ordinary operation retention. Settled records
can be compacted while retaining identity and receipt; open obligations are never age-pruned.
Questions retired before their card was sent record `not_sent` and need no Telegram edit before compaction;
a card send whose receipt is unknown keeps its uncertainty.
`/os_needs_you` and `tasks needs-you` derive the same list, including pending and unknown delivery.
The relay verifies the configured owner's main private chat and any required reply target in
Telegram's send receipt. The receipt covers message placement. OS shows an ordinary question
under **Telegram cards not delivered** on the Workboard and queues a notice to the sender's original
Orca Run if placement fails verification or an older receipt lacks that proof. For sends still in
progress, OS allows up to 90 seconds for a receipt. Repeating the same `tasks ask` request reports
the delivery status of the existing card.
Needs you hides informational notices. It keeps open or unknown notices for held Orca automations,
unreadable hold inventories, unverified session recovery and retained role route or usage blockers.
These notices can still require action after Telegram records a delivery receipt.
Both views and pending or unknown card labels show the latest recorded delivery reason.
Protected-input pointers, catch-up and executor recovery are separate work and are not provided
by this view. Source/fixture evidence does not prove installation or a native Telegram round trip.
The existing protected-input hold decides before an ordinary card reply is used. Old-epoch cards
are retired before accepting another answer and visibly edited on the relay's next refresh.
An answer never attempted is superseded; an attempted delivery without proof remains unknown.
The monitor also supersedes OS's open `notice` records whose reported operation is settled or whose
role condition has ended, but only before any send was attempted. A corrected role route requires a
fresh native observation matching its current requested route, or a recorded change to that requested
route; a retired role ends its role notices. Cleanup keeps the record, receipt fields and a reason,
records no owner answer, and reports counts in the sweep's `notice_settlement` result. Questions,
decisions and `result_owed` records are outside this cleanup. Send intent is recorded before new
operation notices and announcements reach the relay; if an existing record's attempt marker cannot be
written, no send starts. Only ordinary operation start notices qualify; specialized hold notices keep
their own lifecycle. Historical operation notice/announcement records and an `unknown` notice state
also count as send evidence: missing request-side markers alone prove nothing. Attempted unknown
notices, including corrected route notices, stay unknown; confirmed-send receipts stay as recorded.
If an operation start-notice attempt marker cannot be written, no relay send begins: its request
stays open without an operation-side notice record, so later cleanup can still prove it unstarted.
Terminal unknowns retain their reason without more native sends; other unproved deliveries back
off in the existing relay tick. A Needs-you copy points to the original card for an answer.
A failed or incomplete Orca read leaves an unattempted answer pending with that backoff. Before any
attempt, only a readable row proving a changed recipient ends delivery, as superseded. A recipient
change after an attempt leaves delivery unknown. Commands starting with `/om_` retain
their command routing when sent as replies to ordinary question cards.
An attempted standalone delivery reads its bound native retry ledger first, even if the terminal is
gone. Proven turn start settles delivery; a resend still requires the recorded recipient's verified
identity, and an unreadable recipient keeps the earlier attempt's uncertainty reason.

<a id="consent-cards-and-yolo-operations"></a>

**Merges and the yolo record.** A merge follows j3w1's `merge_authorization` in Pod: until
`pod config --json` shows `coordinator`, a merge needs j3w1's words recorded with
`pod record --authorize --words "..."`. In `coordinator` mode, the coordinator or lead authorizes
the merge after a Codex review passes and the checks are green, then tells j3w1. OS relays no
merge consent or yolo scope to Pod. The merge card (`tasks consent`), the merge verifier action,
`tasks yolo verifier`, `tasks yolo apply` and `tasks notify-questions` were removed.
[ROLES.md](../agents/ROLES.md#consent-and-yolo) is the single policy home;
[SECURITY.md](../secure/SECURITY.md#decision-records) owns the decision boundary.

A merge or yolo-scope card that an earlier release recorded stays a record. `tasks needs-you` and its
Telegram card still show it; the relay's next read closes it as superseded when it still waited for a
tap or a delivery; a tap on it answers that the question is no longer open; nothing creates one again.

#### Delegated Pod decisions

When Pod's `authorization_verifier` names `/usr/local/lib/om/bin/om-pod-verifier`, the
program recognizes delegated review-cap and scope requests. It binds the reply to the
repository, objective and choice, plus the card and its review failures or scope text for
Pod 0.23.70 requests.

The legacy `tasks yolo` CLI and OM Hermes `work.yolo` capability are retired (R6b): Pod 0.22 reads
none of OS's old yolo policy store, and j3w1 sets `merge_authorization` directly in Pod or in
each objective's own tab. Agents cannot set, widen or renew merge defaults. Stored historical
`work.yolo` operations remain readable as retired records.

#### Dropping orphaned Pod objectives

The verifier's `drop-orphan` action checks the live repository lead. Pod checks
that the issue is closed, the worktree is gone and the objective's Run has no holder.

#### Waking the lead when an objective closes

When an objective closes or is dropped, Pod asks the verifier's `dispatching-lead` action which
lead launched its coordinator and sends that lead's Run one done message. A coordinator that no
verified lead launched, that started before its launch receipt recorded the lead, or that closes
from a pane OS did not start or adopt, sends no wake. A coordinator started without an issue
also sends no wake. Closure is unaffected in each case.

### AFK mode

From his SSH session, j3w1 can run `omctl tasks afk on --words "AFK mode"` when he
steps away and `omctl tasks afk off` when he returns. The switch takes effect without a
confirmation card. AFK mode has no time limit (no 09:00 automatic end) and stays on over
reboots and installs until j3w1 ends it.

In the verified Telegram chat, only an exact whole message of “AFK mode” or “AFK mode on”
(any case, optional surrounding blanks and at most one trailing `.` or `!`) starts AFK
directly. Sending “afk” alone (any upper or lower case, optional surrounding blanks) is
answered by OS itself with one button, **Switch AFK mode on**; only the verified owner can
start AFK mode this way, and any longer message containing “afk” changes nothing.
“going to sleep”, “good night”, and sentences that only mention or ask about AFK (such as
“if i enable afk mode ...?”) change nothing. Send “im back”, “I'm back”, “I’m back”,
“AFK mode off” or “AFK off” (any case, optional surrounding blanks and at most one trailing
`.` or `!`; `?` never matches) to end it. Questions, card taps and replies to protected
prompts leave AFK active. Repeated start messages keep the original interval, and a replay
of the same update leaves the current state intact.

Any verified seat can run `omctl tasks afk status --json`. A missing record reads as off.
Old records that already ended with `backstop_0900` remain readable. A record that is truly
unreadable reads as off and Watch tells j3w1 once. The record stores the start time, words
and source.

**Type every card.** While AFK is on, a card gets its recommended option at Watch's first pass after it is 2 minutes old, recorded as
**Delegated (AFK)** and never as j3w1's words. OS reads the types the asker gave. It never reads
the option text. Give one type per option, in order, and the protected flags:

```bash
omctl tasks ask --check --html fixture-target '<b>Choose a test target</b>

<b>TL;DR</b> Which disposable target should I use?' --option Local --option 'Wait for j3w1' --recommend 1 \
  --option-types progress,hold --afk-exclusions none --json
```

| Type | Use it for | AFK |
| --- | --- | --- |
| `progress` | Work continues | Can apply it |
| `park`, `drop`, `hold`, `stop` | Work stops or waits | Never applies it |
| `owner` | Only j3w1 can choose it, such as shipping with a waived finding | The card waits when this is recommended |

If the recommendation is `park`, `drop`, `hold` or `stop`, AFK takes the first `progress` option on the card.
With none, the card waits. Flags keep the whole card for j3w1: `money`, `secrets`, `replace`, `drained`,
`default-password`, `waiver` and `data-integrity`. Use `--afk-exclusions none` only after checking them all.
On a review-cap card, `data-integrity` still allows **One more round** and **Split and retry**. A type or flag
grants nothing: the command that would do a protected action keeps its own checks.

An untyped card waits for j3w1. `tasks ask` returns an `afk_warning` for one. Asking again with the flags
leaves that card unchanged; use the new `--revision` the warning names, which replaces the card. While AFK
is on, `tasks ask` refuses a new untyped card with a `fix:` line. The phone start card always waits, because
it needs j3w1's hand.

**Cards AFK cannot read.** While AFK is on, Watch mails the asking Run once per AFK window and question about an
open card that is 2 minutes old and has options without types, or is a review-cap card that never bound to
Pod. A card written without `--kind review-cap` that recommends **One more round**, **Split and retry** or
**Fix this one point and ship** counts as unbound too, because Pod could not record its answer. The asker asks again with the next `--revision`; no second letter follows if that card cannot bind either.
A card j3w1 has answered is never replaced this way.

**Ordinary cards.** Watch records the answer and OS mails it to the asking Run as a normal answer, labelled
Delegated (AFK). The card stays open, headed **Answered by AFK**, and shows the applied option; the same heading
marks a Pod card once its asker has recorded the answer. An ordinary card leaves `needs-you` and the Workboard only
once that answer is delivered, and returns if j3w1 then asks a question or wants other options. A later tap on
another option is j3w1's answer: the asking Run gets it with a line saying which Delegated answer it replaces. A tap
on the option the asking Run already has settles the card: the record says j3w1 confirmed it, and nothing is sent.
A tap before the mail goes out cancels the Delegated answer.

**A question from j3w1 stops AFK on that card.** AFK waits until the asker has the question and another
30 minutes have passed. A tap on **Ask a question** without a question only restarts the card's 2 minutes.
A Delegated answer that was recorded but not yet mailed waits too, and is dropped if AFK ends meanwhile.

**Summary.** When j3w1 ends AFK, Watch sends one Telegram notice. It gives the
start and end, each Delegated answer with how to undo it, and each waiting card with its reason. A tap on another
option of the card is the undo while that card is open; work already done stays. A window that ended more than a
day ago gets no summary, and neither does one that a new AFK start replaced before Watch's next pass.

**Pod cards.** `--kind review-cap` types its own options. Pass only `--afk-exclusions`. For `--kind pod-scope`,
type the options as above; the applied option's text becomes the recorded scope. **Fix this one point and
ship** is recorded in Pod as one more round. **Ship with a known limit** needs a waiver, so it always waits.
A review-cap card binds when Pod reports the pending decision with its exact failed reviews.
When `auto_round_left` is `1` and a risk or the risk-path check forbids the automatic round, the job's own
coordinator runs `pod record --auto-round-not-allowed "WHY"` first (and then
`pod record --nothing-to-cut "WHY"` if `rescope_left` is also `1` and nothing can honestly be cut),
then sends the card (or the same card with the next `--revision`) so it binds to Pod.

When a step fails, the card stays open for j3w1 and its record keeps the reason in `afk_wait`. Watch answers
cards and sends the two command mails below at the start of its turn, before it reads GitHub.

Watch checks open, eligible Pod cards that the coordinator is waiting on. Once a card is
2 minutes old and AFK is active, Watch sends the project's lead the exact
`omctl tasks afk select` command for that card, revision and AFK window. The broker
checks that the selecting seat is distinct from the asker. Watch then wakes the existing
Pod Run holder with the exact command to record the delegated recommendation. If either step is
ten minutes late, Watch checks again before waking the Director once for that step.
The ten minutes start when the step becomes eligible, after any question or tap delay.
An issue hold prevents the alert. If no other lead can select, the Director still hears about the delay.

Watch closes a review card when Pod shows the current delegated decision for that objective,
Run, action and AFK window. An unreadable status, a different or superseded decision, or a
new question from j3w1 leaves the card open. A confirmed scope card leaves `needs-you` and
the Workboard but stays open for a later response.

Once selected, a Pod card needs a new revision to change its choices. The selection expires
with its AFK window or if the card's revision, recommendation or Run changes.
The current holder can consume it once (exact retries within the same active window
stay idempotent). Pod status still shows historical delegated park records.

## Pod objectives (`P`)

<a id="pod-022"></a>
**Pod 0.22.** Pod's eight commands (`open`, `dispatch`, `accept`, `record`, `status`, `deliver`,
`resume`, `drop`) are the whole procedure, in the installed `pod` skill. Checkpoints, admission, the
Governor, succession, `pod internal`, `pod sweep`, `pod status --run`/`--list` and the 0.21 relay no
longer exist. Leads start coordinators directly: `omctl tasks add PROJECT TASK [BASE] apply` for the
task worktree, a coordinator tab there through the launcher, and the coordinator runs `pod open`
itself ([direct coordinator launch](#direct-coordinator-launch)). The OS commands that called
removed Pod 0.21 commands are removed: `tasks lead` (start, delivery, answer), the `tasks work record`
admission methods, `tasks notify-questions`, `tasks consent`, `tasks yolo apply` and `tasks yolo verifier`.
Card routing and owner questions follow [Records, questions and results](../agents/ROLES.md#records-questions-and-results)
(command syntax: [`tasks ask`](#ask-the-owner-from-an-orca-agent)); a merge follows j3w1's
`merge_authorization` ([consent and yolo](../agents/ROLES.md#consent-and-yolo)).

**The family is retired (#403).** The nine `pod.objective.*` operations served OS-started Pod 0.21
objectives: `start`, `continue`, `observe`, `reconcile`, `message`, `redeliver`, `retire`, `followup` and
`recovery`. They are retired with the broker's `pod.status` read: a request for one is refused
`unknown_capability`, and a stored one still loads, shows and can be settled, as a record only
(`om_admin_capabilities.RETIRED`). Nothing starts, resumes or reconciles one. A Pod 0.21 question or answer an
earlier release recorded is settled once and never delivered, and a question it held for a lead is released to
j3w1 by the same rules as before. The monitor no longer tracks objectives.

What stays of the family's code (`om_admin_fam_pod`, no longer a family module) has live callers elsewhere: the
owner-confined `orca` and `pod` calls; the work board's reading of Pod's readiness contract (`pod-readiness/v1`, which
only Pod 0.21 prints); the Run and terminal readers of the roles and of projectless work; the provider-process
readers of a lead's provider; the start records Orca recovery reads; and the relay
courier below, which Watch and the work family use.

<a id="how-a-message-travels"></a>
**How a message travels (4.3.29, PES #122, pod#52 Path B).** OS's root services have no Orca terminal, and
Orca picks a sender only from inside a terminal. So each message (a Watch letter, a work request pointer, a
handover or an explanation) gets its own relay: a fresh Orca terminal that OS creates in its own canonical
checkout (`~/dev/os`, never a task worktree), bound to no Run, whose only command is
`om-hermes-relay send <operation>`. Inside its pane the relay reads the one request OS wrote as root
(`/var/lib/om/admin/relay`, 0640 root:j3w1, bound to this boot, expiring two minutes later, removed once the
relay is done), posts it with `orchestration send --to <recipient> --retry-request <id>` under the pane's own handle
(`ORCA_TERMINAL_HANDLE`; it refuses without one, so Orca never picks a sender for it, and it never passes `--from`),
and exits.
- **Delivered** means Orca's own mailbox record (`orchestration inbox --terminal <recipient> --full`, whose
  `count` covers every row) holds exactly one message under the send's subject, from that relay's handle (and its
  pane, when Orca's create reply named it), with the text OS sent. The relay's own account in
  `~/.cache/om/hermes-relay/<operation>.json` only explains a failure; it is never proof.
- **One retry id per message, ever.** A lost create reply is recovered from Orca's own records: the relay is the
  terminal new to OS's canonical checkout whose handle and pane (`tabId:leafId`) are exactly the mailbox row's
  sender. Orca's list leaves out a terminal once it exits, so an exited sender is read from `terminal show`. A title
  never identifies it, since Orca shows whatever the running command last set. A row whose sender is no such
  terminal settles `unknown`, and OS never closes a terminal it found this way. A relay still running, or a
  mailbox read that is incomplete, leaves the send open, and the next read only reads Orca again.
- **Orca's records settle it, never a clock (4.3.31).** Orca states no bound on when a send whose caller gave up
  completes, so OS assumes none.
  - Every local caller reaches Orca through one authenticated transport and shares one caller identity, so a retry
    id acts globally across OS's relays. The sender is part of a request: another terminal sending the same id
    is refused `request_mismatch`, and only one message can ever exist for the send.
  - **Not sent** needs every relay of the send to have exited with a code that rules out a late landing: 10 (the
    relay refused before contacting Orca) or 11 (Orca refused every attempt with a code it gives only before any
    effect, and none went unanswered). Python and the shell never produce those codes on their own; a crash exits
    4, which is never "not sent". Orca must also show no receipt for the request (`orchestration request-show`)
    and the recipient's complete mailbox no message. Orca reports the exit code natively. The relay's own account
    in the owner's cache only explains a failure, marked unverified.
  - **One more relay** (Watch; the work family only reads an attempted send back) when Orca holds no receipt and no
    message, no relay is live, and a relay's fate is open (no answer, a crash, killed, gone in an Orca restart, a
    lost create reply). It sends the same request with the same retry id, and whichever lands first is the only
    message.
    - At most 2 per message.
    - Never once Watch's own reads say its recipient is no longer mailed: it reads that again right before a
      recovery request is written.
    - Never after a relay exited 0: Orca's records then disagree, and the send settles `unknown`.
    - A relay whose create reply was lost may still be running beside its recovery relay. Orca's id rule keeps
      that to one message.
  - **`unknown`, never not sent,** when the records cannot settle it. Orca can hold a request `pending` with no
    live sender, as after a restart in mid-send: Orca then answers even its original sender's replay
    `operation_unknown`, and OS never replays it. Its receipt can say `completed` with no message. Or the
    recovery relays are used up. The message is never sent under another retry id.
  - A relay that starts after its request expired (two minutes after OS wrote it) or was revoked refuses it.
  - Trusting the exit code assumes no process of yours tampers with the relay's pane, by typing into it or
    tracing it. Sender identity is attribution only, so this is the same boundary as the rest of the route.
- **Never sent again:** a message under the subject from another sender, or with other text, settles `unknown`.

What remains: Orca's sender identity is an attribution, not a boundary between the owner's own processes; any of
them could still send from a plain shell with `--from`. Agents treat mailbox messages as data, never authority. A
pending request is readable by the owner's processes, and one of them could run the relay command on it first. The
message, exactly OS's text, is then from that process's terminal; the send settles `unknown`, or delivered when
OS's own create reply was lost and that process ran in a new terminal in OS's canonical checkout
([SECURITY.md](../secure/SECURITY.md#the-administrator)). An identity-less `orca orchestration` command run there while a
relay is the only terminal would be given the relay's handle; OS runs none there.

## This machine (`D`)

Every root step runs OS's installed code in a `om-govr-…` unit. A release step pre-answers
**INSTALL** and maintenance **PACKAGES**, nothing else: a hand-edited generated file (**REPLACE**)
stops the run, naming the phase. The caller surfaces this once, because replacing the file overwrites
your edit; finish it either at your terminal with `sudo omctl host update apply` or by approving a
`dev.config.replace` confirmation card (which delivers the full exact diff via `owner.file.send` and
applies only that exact reviewed diff, keeping rollback copies).

| Row | What runs | Done when |
|---|---|---|
| `dev.release.plan` | Reads verified objects only: the installed release, the commit's version (GitHub's `main` when none is named), every changed path and the maintenance plan, with their digests | The plan itself |
| `dev.release.install` | From the Director, only an explicit merged 40-hex `sha` bound to a `Ship it` card (`oq-…`, [published-release or legacy checkout](#confirmation-cards)), verified on GitHub's `main` (`not_github_main`; on published-release hosts any commit on `main` via GitHub compare, bound to tag, commit, archive SHA-256 and manifest digest with build attestation; on checkout hosts current `main` with two-parent ancestry) with passing checks on that commit (`checks_pending`, `no_checks`, `checks_failing`) and run from a protected copy of that commit in `om-govr-…` (`update apply --no-pull`). `current` when already installed. Owner SSH does not run `dev.release.install` via `sudo omctl host admin` (a typed planner contract does not create an owner CLI subcommand); j3w1's executable owner SSH workflow is `omctl host update plan` and `sudo omctl host update apply --commit FULL_COMMIT` | `release.json` names the commit, and the release transaction is `complete`; global release/transaction records alone do not settle a lost ship result |
| `dev.system.maintain` | `update apply --system --no-pull` from a protected copy of the installed commit; Orca keeps running. With `only`, `update apply --only TOOLS --no-pull`: no Arch upgrade, and `only: [hermes]` updates OM Hermes alone | `machine-update-status.json` reads `accepted`, scope `system` |
| `dev.config.replace` | Applies the exact reviewed `REPLACE` diff from j3w1's verified confirmation card (full diff attached via `owner.file.send`) through the real guarded managed-file writers and retirements, preserving rollback copies; refuses any changed diff or stale tap | Exact diff SHA-256 applied, rollback copies saved, and managed ledger updated |
| `dev.pins.publish` | Publishing tool versions is not set up yet. | It comes with a pull request in part 6. |
| `dev.hermes.restart` | `omctl host hermes restart apply`, outside Hermes's own units; refused while a chat is open | A new `InvocationID`, active, and the activation journal `accepted` |
| `dev.hermes.configure` | One preference (`busy_messages`, `memory_notifications`, `scheduling`, `loop_max_ticks`, `loop_min_interval_seconds`, `goal_max_turns`, `kanban_dispatch`, `model_catalog`) written to `/etc/om/hermes.json` (a value back at its default leaves the file), then the same restart, then the relay's for `busy_messages`. Refused, changing nothing, while a chat is open or a new Hermes release is staged; a failed restart puts the previous value back unless the activation had already accepted it ([preference transaction](#hermes-preference-transaction)); the same value again changes nothing | The setting in `hermes.json`, a new, accepted invocation, and for `busy_messages` the relay restarted after the change |
| `dev.host.check` | `omctl host check --json --full --auth` as root: root-only probes run directly (sudo refuses in its NoNewPrivileges unit), your tools and logins are probed as you | The summary and every row that needs attention, redacted |
| `dev.orca.status` | Orca's terminals, runs and automations through its own CLI as you, OS's hold, the policy, and the installed, reviewed and latest stable versions | The state itself |
| `dev.orca.maintain` | [Orca maintenance](#orca-maintenance) as one operation: `drain`, `resume`, `restart` or `update` (`target` `latest` or `reviewed`, optional `drain:true` on `restart`/`update` behind j3w1's verified DRAINED card) | Version, invocation, readiness, IPC, listener and policy CURRENT; the paused automations back |
| `dev.reboot` | `systemctl reboot`; refused (`busy`) while a release transaction, machine maintenance or any package transaction (pacman's lock) runs; a running OS operation needs `consequence` (you agreed it may end) and is named in the notice; `/os_recover` reboot cards additionally carry a sealed internal guard requiring Orca proved idle or stopped and refusing live work without `consequence` | A new boot id, read back after the boot |
| `dev.unit.start` | `systemctl start` of `om-project-audit.service` or `om-preview-local-expire.service` (routine repair) | `Result=success` |
| `dev.preview.down` | `omctl preview local remove ID`, the local half; the edge route is `edge.preview.remove`'s, or expires | The record is gone and the unit is not active |
| `dev.journal` | Up to 500 redacted lines of `om-hermes`, `om-telegram-relay`, `orca-serve`, `om-project-audit`, `om-preview-local-expire`, `om-monitor`, `tailscaled`, `sshd` or `nginx` | The text |

- **A release** installs only from a protected copy of the exact commit the plan records
  ([SECURITY.md](../secure/SECURITY.md#root-installs-only-a-protected-copy-of-one-commit)). Distinguish governed
  typed enforcement from the operating rule: `dev.release.install` enforces the sealed `Ship it`
  card (`oq-…`), merged non-fork PR and explicit merged 40-hex `sha` through `om-govr-…` (never implicit
  latest `main` or check overrides), and by operating rule agents must use it for post-merge `main` dev
  installs rather than direct Director CLI sudo, even though raw `sudo omctl host update apply` enforces
  only the exact protected checkout copy rather than the `host admin` SSH principal guard.
  `sudo omctl host admin` has no `dev.release.install` subcommand (a typed planner contract does not create
  an owner CLI subcommand). Separate from that Director flow, j3w1's own owner SSH apply is
  `omctl host update plan` and `sudo omctl host update apply --commit FULL_COMMIT`.
- **Maintenance binds its inputs:** the sync database, the installed packages, the full package
  transaction with versions and SHA-256, tool versions and artifact digests, the npm lock, the Hermes
  build and the installer recipes. Apply never refreshes the database; a pre-transaction hook
  rechecks the selection while pacman holds its lock.
- **Pin publication** refuses the command and the equivalent capability before any work. Publishing will require a pull request.
- Nothing reboots by itself: a pending reboot (a newer kernel installed) is reported as your
  decision, and Director invokes the admitted reboot only when you ask. Previews are published with `omctl preview plan`
  and `apply` through `owner.exec`.

### Hermes preference transaction

`dev.hermes.configure` refuses without changing anything while a chat is open or a new release
is staged; activate it first through `dev.hermes.restart`. The same admitted restart runs before
the relay restart for `busy_messages`. After accepted activation, a later boundary failure keeps
the new value and reports failure. Otherwise OS restores the previous `hermes.json` and renders
managed configuration again; after rollback the running process may keep the new value until
its next restart. A preference restored to default leaves `hermes.json` for rollback compatibility.

### Orca maintenance

`dev.orca.maintain` replaces 4.0's `dev.orca.restart`, which pre-answered DRAINED over whatever ran.
One root operation does what you would do by hand, and the request that started it can end (a
Hermes restart included) without stopping it:

1. pause Orca's enabled scheduled automations, remembering which, and on `drain` also hold Pod
   coordinator dispatch (`om-drain`). Orca itself has no admission switch for plain terminals,
   so new plain terminals are not blocked and the gate in step 4 reads everything again;
2. read every terminal and active worker, probing actual coordinator turns and foreground jobs.
   Registration alone and an open observe/message/reconcile operation are not busy startup.
   Genuine starts count as startup; unresolved creation or delivery intents hold maintenance as
   unknown with their reason and reconciliation action, even when Orca was fully observed or is
   stopped; this does not report Orca as unreadable or executing. Intentional owner waits are shown as waits;
   unreadable execution or OS records are unknown, never "nothing";
3. wait until nothing OS can see is busy (`wait_minutes`, 30 by default). For updates, the same
   deadline covers the hold, the census, retries, preparation and the last check before the first
   native stop. OS reports progress during those checks. On expiry before a stop, OS gives
   back this operation's pause and settles any provisional update journal, restoring the previous
   receipt. It reports that nothing restarted when the stop was ruled out and the journal is settled.
   An interrupted or unreadable journal leaves the outcome unknown. An earlier adopted drain keeps
   its hold. Once the native stop is attempted, completion, rollback and readback use the existing
   lifecycle checks;
4. restart, or update through the Orca updater with that gate at the moment Orca stops. An update to
   the release Orca already runs returns at once ("already at X: nothing to install, nothing was
   paused or restarted"), one to an older release is refused before anything is paused ("OS does
   not downgrade Orca"), and an interrupted earlier update is rolled back first, then the requested
   one runs (if it then cannot, the failure says the rollback restarted Orca and the update did not
   run);
5. verify what runs. Maintenance itself brings no seat back: `om-orca-restart-report.service` does, once for
   every Orca start ([the common recovery path](../agents/ORCA.md#restore-agent-sessions-after-maintenance));
6. reopen the paused automations, except one you changed meanwhile. One that cannot be re-enabled
   stays in the hold for a freshly authorized resume. The monitor reports it and never reopens it;
7. that service sends j3w1 one Telegram report: every seat is BACK, or each held seat with its reason and its exact
   command. A seat still missing after five minutes: `sudo omctl host orca resume-owed apply`. `sudo omctl tasks
   roles report` also lists any stale recorded pane with its one fix command.

Busy means an agent whose turn runs, a foreground job that is not the terminal's own idle interactive
shell (so `bash script.sh`, `exec bash -c` scripts or CPU-active loops, live foreground process-group
members whose pipeline leader exited, and any `set +m` child sharing the foreground process group), an
active Orca worker, and agent-like programs (`node` and similar) beyond the number of agent terminals.
Recent output on a plain shell tab does not block maintenance on its own; only a running provider turn,
active worker, or foreground job counts as busy. Because confined admission units run with
`CAP_DAC_READ_SEARCH` only (without `CAP_SYS_PTRACE`), the foreground census inspects `/proc/<pid>/stat`
and `/proc/<pid>/cmdline` rather than `wchan` or `fd/*`: only a lone sleeping (`S`) session-leader shell
whose argv uses standard zero-operand interactive startup flags (`-i`, `-l`, `-f`, `--login`, `--norc`,
`--noprofile`, `--noediting`, `--no-rcs`, `--no-globalrcs`, `--interactive`) counts as idle. Any other
shell flag or operand (such as `-c`/`+c`, `-s`/`--stdin`, `-o`/`-O`, `-b`, `+i`, or a script path) fails
closed as busy. Within that `stat`+`cmdline` boundary, a sleeping interactive shell builtin (such as
`read` or a loop blocked on a full PTY output buffer) or an implicit-stdin shell with no non-interactive
flag and no child process cannot be distinguished from an idle interactive prompt and counts as idle,
while external commands, pipelines (including exited leaders), `set +m` foreground-group children,
non-allowlisted shell invocations, and CPU-active loops stay busy. An agent CLI whose process
name is not its own is recognised from the process itself: Node names its process `MainThread`,
so Codex (`node …/bin/codex`) is recognised from its executable and script name; the installed
Claude binary by its executable identity (started by its versioned path, its name is the
version); and OS's coordinator launcher while its listed provider runs as its child. Any other
program, or one OS cannot read, is a job. An agent session in Orca's service that has no Orca
terminal (such as a Claude background session) is beyond the agent terminals, so it is busy.
A job sent to the background in a shell with job control enabled (`cmd &`, in its own process group)
is not seen and ends at the restart; a `set +m` child that shares the foreground process group fails
closed and holds maintenance.

For a typed update from the verified requesting Director, OS excludes that exact terminal from
the idle census and reports the exclusion. Foreground jobs, active workers, other running turns and
unverified identities still hold the gate.

One hold governs at a time. `drain` pauses enabled scheduled automations, holds Pod coordinator
dispatch (`om-drain`, preserving active independent holds while ignoring expired foreign entries,
writing durable intent before the native Pod write, rechecking authority and deadline immediately
before the write and before recording phase `held`, re-running the busy census after the hold is
active, refreshing coverage to span the full reported `hold_minutes` window after waiting, refusing
if preserved holds expire earlier or if an active `DRAINED` confirmation card governs Pod dispatch,
and running the final verified idle census and coverage check after refresh), stops after step 3
and keeps both holds until a freshly authorized `resume` or a later maintenance operation adopts
them and performs its own guarded cleanup. `DRAINED` confirmation cards continue to refuse while an active standalone `om-drain` hold is
present, and a retained expired standalone entry can also require a fresh `resume` to clear before
issuing a `DRAINED` card. `hold_minutes`
records the intended hold time: scheduled automations never reopen automatically on expiry, while
Pod's native `soft_drained_agents` TTL governs coordinator hold expiry unless released earlier. The
monitor never reopens automations or calls `--unpause`; `dev.orca.status` distinguishes active
native Pod coverage, active `DRAINED` card coverage, expired receipts, and unknown readback. The
sweep only reports leftovers (including Pod-only and combined automation + Pod holds, refreshing
persisted notices as held resources change, and a failed enable after an otherwise successful
restart). The notice and needs-you row tell the owner to ask the Director (for example on Telegram:
"resume Orca automations"); it invokes the existing typed `dev.orca.maintain` resume with fresh
owner approval. The displayed request shape supplies no authority itself. Non-maintenance records remain outside this sweep. `resume` with nothing held
is claimed only after a successful strict inventory read. Unreadable or invalid records instead
report an explicit unknown inventory and a count; no release follows from that unknown state.
The notice and needs-you row say that Orca automations may still be paused and point to
`sudo omctl host orca status --json`. A healthy empty inventory alone says nothing is held.
`resume` with a known empty inventory
succeeds and says so ("Nothing was held by OS; new Orca work is already open."). A failure after
the gate is definite when Orca still runs the same invocation (nothing restarted); otherwise the
readback decides. The notice is "Orca maintenance: " followed by what Orca runs now and what OS will
do, with the recorded hold time for a drain. Details are in [ORCA.md](../agents/ORCA.md#through-om-hermes).

The manifest beside each authorized window is a receipt. After readiness, OS records the new
runtime; its captured entries stay held for manual recovery and start nothing (see the
[maintenance manifest](../agents/ORCA.md#restore-agent-sessions-after-maintenance)). Most seats come back
[by themselves](../agents/ROLES.md#orca-restart-and-reboot-recovery) ([which do not](#manual-role-recovery)). Director and repository leads
keep their exact existing role recovery authority. Pod owns worker and reviewer retry
(`pod dispatch --retry ASSIGNMENT`).

The first live caller binding stays unchanged, repeated after capture waits and at the final stop
gate. Once this operation seals its window and positively proves its own dispatched stop returned
and crossed, its subsequent fixed lifecycle effects use the sealed pre-stop admission rather than
requiring the Director it deliberately ended to stay live. The private grant binds the exact
operation, args/plan/source, epoch, original window, fixed updater targets and the same native root
unit/invocation. It covers only start, acceptance, rollback, final stop and prior-release restore,
each claimed once. Read-only acceptance probes share that claim. Same-operation compensating stops
advance the current window carrying only unconsumed IDs; old-window, foreign-executor/operation,
changed-target, later foreign-boundary, final-settle and new-epoch redemption refuse. An intent,
unrelated native exit or orphaned unknown claim cannot establish an own crossing or authorize replay.
This seal grants no new action, public principal, other-unit effect, role child or tab input power.

Project-policy preparation runs before that first seal under the live caller and the pinned root
executor. Unit, drop-in, ledger, directory, permission, removal and reload effects have their final
guards after preparation reads. Unattended drift refuses before any stop or REPLACE prompt. After
the boundary, forward and prior starts only verify generated, on-disk and loaded policy; the
policy writer itself refuses post-stop use. A mismatch follows the existing guarded rollback,
without minting a policy-repair permission. Pending-marker cleanup is separately guarded factual
bookkeeping, not a unit or drop-in rewrite.

Automation writes share a final port guard, including post-recovery pauses and cleanup enables.
After a completed own window, cleanup checks the current protected source, epoch and cancellation.
Revoked cleanup keeps its exact hold.

The Director submits a typed `dev.orca.maintain` update under `director-standing-delegation`. A standalone
restart requires an owner confirmation card. Both actions use the same busy gate, including a fresh census
at the moment Orca stops. A job-controlled background job (`cmd &`, as qualified above) is outside the census. Neither idle action needs DRAINED.
Adding `drain:true` to `restart` or `update` always requires j3w1's verified drain confirmation card listing
every live session by plain name and count and binding the exact stable session identity digest (15-minute
tap window, re-read at the actual stop; any changed or unreliable census fails closed and requires a new card).
A drain ends panes only by stopping Orca. It never parks, retires or edits a role record or receipt, so every
ended seat becomes owed and #684 resumes it in its same session.

### Orca windows

Once Orca runs under `KillMode=process`, an Orca-only stop or restart keeps live terminals and agents
running (before that first restart, under `KillMode=mixed`, and on any reboot, every live terminal ends).
When the owner authorized a stop or restart, OS records the
step as an **Orca window**; OS's own Orca recovery binds what it restores to that record. A window
is recorded for:

- the owner-typed `sudo omctl host orca stop|restart|activate|pair|pair-complete|update|update-recover apply`
  once DRAINED is answered and Orca actually stops (`stop` is kind `stop`, the others `restart`);
- `sudo omctl host update apply --orca|--all` under the run's one DRAINED: the activation restart,
  the `--all` stop for the package transaction (kind `stop`; the start after it fills its next runtime)
  and the Orca update;
- `dev.orca.maintain restart|update` when Orca actually restarts, authorized by that operation's
  owner admission.

Nothing is recorded for a drain or a hold, an update that found Orca current, a stop of an Orca that
was positively not running, or a restart nobody authorized. Authorized interrupted recovery and
compensating rollback stops record their own sealed windows under the current operation.
A step that stopped nothing (refused after the gate, or a stop that did not complete) keeps its
first part only: it is no complete window.

The records are root's: `/var/lib/om/admin/orca-windows/` (`0700`, inside the admin store;
its modes are unchanged), one event with write-once files (`0400`), each created once by
linking an fsynced temporary file and never rewritten or removed:

| Part | Written | Holds |
|---|---|---|
| `<key>.<win-id>.intent.json` | after the owner's authorization, immediately before the stop | operation (the OS op id, or the host command's own `host-…` id), effect (the step, e.g. `host.orca.stop`, `orca:update`), kind, the authorization (DRAINED typed or pre-answered at an owner admin shell, or the op's admission) with its time, OS epoch, mode and admin-store instance, Orca's `_meta.runtimeId` being stopped, every terminal handle a complete local inventory lists as connected and not orphaned, and the systemd invocation and its processes (pid and start time) that answered this final read |
| `….stopped.json` | only with proof the step ended that invocation: systemd no longer runs it; none of the processes recorded at the final read is alive (same pid and start time); after a stop the unit's cgroup (now and as recorded) is empty, and after a restart nothing in the unit is older than the new main process. An unreadable process or record is unproved, never absent | `stopped_at` (when OS saw that proof) |
| `….after.json` | once the next ready server is known | `after_runtime` |

`host update` records the time, epoch and mode of its one DRAINED when the run is given it, and every
Orca step of that run carries that decision. The final read is bound to one systemd invocation (read
before and after; one retry): if Orca's invocation changes under it, the event records neither runtime
nor live set. If the final read fails or is partial (not an explicitly complete, untruncated local
inventory), the stop goes ahead as before and the event says the live set is unknown; if the record
itself or its required sealed companion cannot be written, the fixed boundary refuses the stop. A damaged administration source supplies no lifecycle continuation authority. Either way that window is incomplete, never a false one.

A window stands only while its authorization does: one completed event for that runtime, authorized
by DRAINED at an owner admin shell with administration running, or by a `dev.orca.maintain` admitted
from a verified owner source (never the monitor, and never cancelled, whatever it later settled as),
with the epoch unchanged since and the same admin-store instance. Pod's read-only `orca_window`
question (pod#110) went with its verifier: Pod 0.22 does not ask it.

## Gateway operations

The optional gateway uses a restricted key (`gateway-key`) and a pinned host for routine
operations. For the three restricted operations (`edge.health`, `edge.preview.list`,
`edge.preview.remove`), one SSH session carries one `ce-edge/v1` request on standard input and the
caller sends no remote command. The host key and address come from the accepted policy.

| Operation | What the result establishes |
| --- | --- |
| `edge.health` | Current gateway observations. A null field means unknown. The expiry timer covers gateway previews only. |
| `edge.preview.list` | Registered previews keyed by full hostname. An entry alone does not establish reachability. |
| `edge.preview.remove` | A check verifies the owner's grant and route kind. After closure the caller verifies absence with a new listing. |
| `edge.release.install` | Verifies a `j3w1/ce-edge` GitHub release locally (tag-to-commit ref, archive SHA-256, public build attestation bundle), installs it on the gateway inside a detached runner with automatic self-undo on step failure, and verifies the live `edge.health` version. |
| `edge.release.undo` | Rolls back a live `j3w1/ce-edge` release to the directly preceding version (`expected_previous`) after verifying live version and unit quiescence, then confirms `edge.health` matches `expected_previous`. |

Exact reservations override zone grants. Only a preview with a verified binding may be closed.
If a connection fails during a change, inspect the list and the live route before retrying.
The gateway operator handles permanent sites through a separate approval channel.
See [public previews](PREVIEWS.md) and [gateway access](SSH.md#create-dev--edge-access).

### Governed gateway release install (`edge.release.install`)

`edge.release.install` and `edge.release.undo` are disabled until the owner adds
`edge_release: {"user": "<owner-login>"}` to `/etc/om/admin.json` (reusing the pinned `edge.address`
and `edge.host_key`) and registers `gateway-owner-key` in the secrets catalog. `omctl host admin setup`
does not provision `gateway-owner-key`. Without `edge_release`, both release operations refuse cleanly
and the three restricted gateway operations continue unchanged.

Every install requires a fresh owner confirmation card (1-hour expiry) bound to `tag`, `commit`,
`archive_sha256`, `test_hostname`, and `test_target`. The Telegram card states in plain words what
gets updated, the target release, and what happens on failure, omitting `test_hostname` and
`test_target` (and refusing reasons that repeat them). The agent preparing the confirmation card
starts a disposable local HTTP test server on this machine matching `test_target` (a non-loopback
IPv4 address of this machine and port) for `test_hostname` before proposing the card, and stops it
once the install settles; j3w1 is never asked to start or stop a test server. Host interface
membership for `test_target` is enforced in the host-network launcher before any download or
gateway connection.

Rolling back a live release uses `edge.release.undo` with its own fresh 1-hour owner confirmation
card binding **both** versions: the release that must be live now (`tag`) and the directly
preceding version it returns to (`expected_previous`). If the live gateway version does not match
`tag`, `edge.release.undo` refuses immediately with no change. If `edge.release.undo` times out,
loses SSH, or ends without confirming `expected_previous`, it stays `unknown` for manual
verification (verify live `edge.health`, nginx health, and absence of `pending.json` /
`rollback.json` on the gateway, then lift the blocked operation with `admin.resolve`).

Each install attempt uses an attempt-specific directory and unit name on the gateway
(`/var/lib/ce-edge/releases/<version>-<commit[:12]>-<op_id>/` and
`ce-edge-release-<version>-<commit[:12]>-<op_id>.service`), persisting `attempt_id`, `commit`, and
`target_version` in `status.json`. The detached runner runs `scripts/install.py`,
`scripts/check.py`, and `scripts/switch-on.py`. It invokes `scripts/undo.py` automatically **only**
when the runner itself observes a non-timeout release step failure (and for `install.py`, only when
`pending.json` positively belongs to this attempt). Timeouts, bookkeeping errors, lost connections,
gateway restarts, or unclear unit states never trigger automatic undo: the operation stays `unknown`
and blocks the next `edge.release.install`. Readback reconciles `unknown` installs automatically
only when `status.json` matches the exact `attempt_id`, `commit`, and `target_version` and agrees
with `edge.health`. After a gateway restart, readback settles an interrupted install as not
installed (`failed`) **only** when it provably never switched anything on (own attempt, unit
affirmatively stopped, `changed=false`, no `pending.json`, and live `edge.health` equals
`before_version`); everything else stays `unknown` for manual inspection with no automatic undo.

**Manual recovery and lifting a blocked `unknown` install:**

1. Connect to the gateway as the owner over SSH and first establish **affirmative quiescence** of
   the detached unit: run `systemctl show -p LoadState,ActiveState -- ce-edge-release-<version>-<commit[:12]>-<op_id>.service`.
   If `ActiveState` is `active`, `activating`, `deactivating`, or `reloading`, wait for it to
   finish — never run manual undo while the runner is live. If `systemctl show` fails or returns an
   unclear state, stop and leave the operation unresolved until the unit state is clear.
2. Only after confirming the unit is affirmatively stopped (`LoadState=not-found` or
   `ActiveState=inactive` / `failed`), check the live `edge.health` version and inspect
   `/var/lib/ce-edge/releases/<version>-<commit[:12]>-<op_id>/status.json` and
   `/var/lib/ce-edge/release-state/pending.json`. A stale `running` status alone does not prove a
   failed switch (for example, writing the final status can fail after `switch-on.py` succeeded);
   if the live version and status disagree, stop and leave the operation unresolved until reconciled.
3. If `status.json` reports `pending_owner_unclear`, or if `/var/lib/ce-edge/release-state/pending.json`
   belongs to another attempt or its owner is unclear, **do not run manual undo** — another attempt
   may own the shared state even when this unit has stopped; inspect all active units and leave the
   operation unresolved until clear. Otherwise, if this release did not finish cleanly and live
   `edge.health` does not show the completed target release, run `scripts/undo.py` as root on the
   gateway using `/usr/bin/python3 -I` from
   `/var/lib/ce-edge/releases/<version>-<commit[:12]>-<op_id>/ce-edge-<version>`, and verify
   `edge.health` reports the previous version.
4. If the interrupted attempt left a stale `running` `status.json` in
   `/var/lib/ce-edge/releases/<version>-<commit[:12]>-<op_id>/status.json` (which preflight blocks
   on), clear or update that stale `status.json` only after confirming the unit is stopped and the
   gateway is clean.
5. Once the gateway state is affirmatively confirmed clean, lift the blocked `unknown` operation in
   OS with `admin.resolve`, which requires its own owner confirmation card. Leave unclear cases
   unresolved.

Old unpacked release directories under `/var/lib/ce-edge/releases/` are not pruned automatically;
remove unneeded older folders manually on the gateway once no longer needed.
## Monitoring and reports

Workboard → System → Needs a look lists a local Orca entry when two consecutive monitor sweeps
find its folder missing and neither check lists a terminal for it. The check uses the entry's exact
workspace incarnation and resets after an incomplete read or Orca restart. The lead's installed
sweep owns any later removal. If an entry is still visible in Orca after both its worktree and terminal
lists are empty for that entry, capture the discrepancy and file it with Orca.

The dependent `om-projection.timer` (120s) and `om-projection.path` (`PathExists=` on the durable
pending latch `/run/om-admin/om/wake.pending` and explicit refresh request
`/run/om-admin/om-refresh/refresh.req`) start the oneshot hot OM snapshot projector
(`om-projection.service` → `om-monitor project-status`, `om_work/projection.py`).
Under its exclusive `om` lock, `om-monitor project-status` clears pending wake latches once before
sampling inputs (and clears them before returning when monitoring is inactive so `PathExists=` never
loops), ensuring any later event that arrives mid-build stays pending on disk through exit and triggers
an immediate follow-up run when the projector is healthy.
Before rebuilding, the hot projector computes a bounded local fingerprint over real files and
generations with zero SQLite connections (never opening Orca's `orchestration.db` or creating root
`-shm` sidecars) — admin store (`state.json`, `board.json`, `steps.json`, `watch.json`, `roles/`, `ops/`,
`owner-requests/`, `requests/`, `orca-resume/`), bounded Pod state and `objectives/<repo>/*.jsonl` plus
`pod/config.yaml`, the semantic worker/route generation from the existing bounded `roster.json` producer
(filtering volatile message-only `said`/`said_at` fields), installed dev `release.json` and
`release-update-status.json` receipt, observed Usage quota cache/history, and a bounded canonical hash
of slow-input content and its current freshness (excluding unrelated monitor `state.json` sweep updates).
When metadata or directory scans are
missing while Orca's DB exists, inaccessible, oversize, malformed, unavailable/replaced, or at/above
their scan/roster caps, the
fingerprint is marked incomplete and refuses to claim authoritative `unchanged`. When all inputs are
complete, unchanged, and `/run/om-admin/om/om.json` (`root:j3w1 0640`) is still fresh, it skips rebuilds
with zero subprocesses. When inputs change (or an explicit `refresh.req` was cleared), it runs live native
Pod/Orca/roles/ops/dev reads and reads cached GitHub and Git observations from
`/var/lib/om/monitor/om-inputs-cache.json` with zero `gh` or `git` subprocesses. The fingerprint,
status generation, and publication use the same loaded cache snapshot so replacements during a rebuild
are picked up on a later run.
An incomplete fingerprint delays the next native batch for 180 seconds after a successful attempt.
A native-read halt or a projection error uses a 120-second delay. The projector records a deadline
under `/run/om-admin/om/` before consuming path latches. An interrupted unit leaves a retry, and a failed deadline write leaves the
request pending. An unreadable control record reports an error and defers native reads.
While deferred, the projector consumes path latches and reports the remaining delay. The next eligible
pass rebuilds, covering deferred explicit refreshes and sampling the current inputs. The fixed
two-minute timer runs independently of path activations, so repeated wakes cannot postpone that recovery check.
When the coordinator lookup reaches its page limit, the tab-title refresh can continue from its
validated historical Orca Run inventory pages within that projection. Each phase keeps its read
budget. The title phase requires a complete inventory and rereads every page containing a listed
Pod objective's Run before updating the board or tab.
`om-monitor project-status` reports per-stage wall timings in `stages_s` (`fingerprint`, `inputs_load`,
`native_refresh`, `publish`) alongside `projection_wall_s` (the elapsed total); `stages_s` durations
may overlap (`native_refresh` contains the board and Pod reads) and must not be summed.
A separate projection timer schedules expensive GitHub searches and sleeping-work Git scans.
It starts `om-projection-inputs.service`
(`om-monitor refresh-inputs`, `om_work/slow_inputs.py`), adopted by `om-monitor.timer` and `om-monitor.service`
under its own `om-inputs.lock` outside `om.lock`. It never writes
`om-status.json` or `om.json`; it retains the last good observation for each slow source across transient
failures (surfacing stale or unavailable gaps when cold, aged, or degraded), and keeps observation and
attempt timestamps in the same atomic `om-inputs-cache.json` swap (`fsync` + `os.replace`). The hash
ignores refresh timestamps at the cache and source-entry levels and preserves timestamps inside source
rows. While monitoring is active, the producer writes the durable wake latch after committing a change
to slow content or effective freshness. The resident watcher ignores slow-cache writes. The projection
timer detects aging, out-of-band replacements, and commits made before an interrupted producer could
write the latch. The projector reads one cache sample with a 12 MiB file limit.
GitHub open and closed readings age after 15 minutes. Sleeping work, release notes, and the release
catalog age after 30 minutes.
Separately, the dependent resident `om-comms.service` (`om-monitor comms-daemon`, `om_work/live_feed.py`,
`Type=simple`, `Nice=15`, `MemoryMax=64M`) reuses its kernel inotify watcher (75ms first-event bounded
debounce, re-arming
moved/recreated directories and WAL) to tail Orca's `orchestration.db-wal` (read-only metadata, never raw
message bodies). The tailer responds to DB/WAL changes and ignores close-only SQLite events, which
also occur when its own read-only connections close. It observes Pod objective repo files, admin store inputs, dev release stamp/receipt, and
monitor quota caches. It appends scrubbed `<=140`-char
summaries into the bounded ring `/run/om-admin/om/comms.ndjson` (`root:j3w1 0640`, 100 events), and writes
`/run/om-admin/om/wake.pending` (only while monitoring is active) when observed projection inputs or the
semantic worker/route generation changes — ignoring message-only WAL traffic and unrelated monitor sweep
writes. The first wake after quiet uses the short debounce. Within 35 seconds of a successful watcher
latch write, signals containing only `pod`, `pod-objectives`, `admin:ops` or healthy `orca-roster` tags
queue for the fixed monotonic deadline 35 seconds after that write. Mixed or other signals use
the short debounce and carry any queued bulk tags. Failed latch writes retry while monitoring is active.
The 120-second projector timer checks the authoritative inputs if the watcher exits with bulk tags still
queued. Replay of a 10-minute 5.0.57 trace estimates 6–18 fewer builds per hour, with at most 35 seconds
of extra latch delay on the normal path. After each read the watcher republishes, only when it changed,
the live roster `/run/om-admin/om/roster.json`
(`root:j3w1 0640`): the Orca dispatches still running (context pending or dispatched, worker not settled),
each with its creator's terminal, task role and observed launch route (or the
model Orca's worker dock recorded), its worktree, its presence and its latest message subject. The roster is published
before the new messages are appended, so a message to a worker that just started finds its card. Any live seat tab
(coordinator, builder, reviewer, scout, analyst, challenger — including `pod_owned` seats) with a real task id that
still has Orca's default title for its own task (`worker-<task id>`) or one of that pane's verified worktree path
titles is renamed once, as j3w1 through OS's root-to-j3w1 Orca path (`om_admin_fam_pod.Native`, off
the event loop), to `<Role> │ <model>/<effort> │ <job, at most 34 characters>`. It renames only while
administration is set up and in mode `normal` (read once per naming run), so `/os_stop` stops these writes too. Standing
roles and any custom or Pod-set title are never touched. Naming runs only when the roster changed or a failed tab's
backoff ran out; a failed read or rename is logged once and retried with exponential backoff (5 s doubling to 5 minutes),
and given up after 8 failures.
On startup it seeds its sequence and message cursors from the existing ring so restarts never
duplicate events, and release upgrades `try-restart` it when its code or unit changes. While running, it pins
the orchestration DB inode with a read-only descriptor — holding one descriptor in steady state and two
briefly across a DB swap between acquiring the new descriptor and rewriting the companion so the old claimed
inode cannot be reused before the companion supersedes it. After a successful graceful stop (stop event or
cancellation), the daemon writes an `unavailable` companion before closing the pin and the consumer returns
unavailable, leaving no stale-roster risk. The residual window exists only while an `ok` companion survives:
after a crash (`SIGKILL`, OOM), a failed `unavailable` write, or a service stop by an untrapped `SIGTERM`
(the deployed unit's default stop, where the process dies without running the graceful path); in that case a
replacement DB that reuses the last inode is undetectable until the daemon restarts and rewrites the companion
(follow-up issue #612 adds a liveness heartbeat covering `SIGTERM` and `SIGKILL` alike). The authenticated SSE
endpoint `GET /api/om/comms/stream` in `om_browser_ui/server.py` opens with one `roster` event, sends
another whenever `roster.json` changes, and sends each new ring message; it watches both files only while at
least one Workboard tab is connected (zero subprocesses, zero idle work). The health timer owns all four
dependent units and adopts them on the next health trigger after an upgrade.
The projection writes `/var/lib/om/monitor/om-status.txt` and the shared `om-status.json`
snapshot. `/os_work` reads its short digest through the existing authenticated relay. The
`omctl tasks status [--json]` command reads its text through the owner-request socket's
`work.status` path, the same read the Workboard uses. Health checks run independently. A snapshot older
than six minutes, or dated in the future after a clock change, says STALE and gives its age.
An unreadable source stays unknown.
Sources are GitHub open issues, `pod status --all --json`, Orca's public worktree activity,
OS role and operation records, and pending question and decision cards.
An observed gateway version is independent of the development host release. Missing evidence stays unknown.
Generated files grant no operation authority.
The same refresh projects the Workboard's work, release and agent rows into `om-status.json`, with the same reading
gaps, adding one read of the issues closed in the last seven days. Agent assignment labels and launch evidence
come from the exact objective row in the same bounded `pod status --all --json` read. Pod 0.23.27 and later
provide the typed records. An older response or incomplete assignment detail leaves a gap. Orca still verifies
the exact Task, Dispatch and worker pane before Workboard attaches that evidence. Current structured Pod waits
(`release`, `owner`, `designer`, `issue`, `parked`) are projected from that same bounded `pod status --all --json`
read (Pod 0.23.45+) and shown on the Dashboard with objective, type, exact value, human-readable age, and an
age-based stale mark once a wait is older than 30 minutes (wait age only, never a claim that the wait is
satisfied). For an active `owner:<oq>` wait whose owner-request record says `answered` without verified Telegram
answer evidence, the Workboard flags `answer not verified`; verified, open, and unavailable records remain
distinguishable, and an unverified answer never wakes a seat or grants authority. Coordinators record and clear
waits in their own objective worktree with repeatable
`pod record --wait TYPE:VALUE` and `pod record --clear-wait TYPE:VALUE` (run separately from `pod record --note TEXT`).
A valid response omitting `waits` (Pod 0.23.45 when empty) means no waits. An unreadable, partial, stale,
or ambiguous snapshot shows **Waits unavailable** with no stale marks. The same applies when the reply
cannot fit all waits. j3w1's steps
live in `/var/lib/om/admin/board.json` (root, 0600). `omctl tasks board build --json` reads both through
the owner-request socket and writes diagnostic datasets through `om_work.board.page` to `~/.cache/om/board/`.
The private Workboard at `/` reads that same conversion directly (`board.read` with fixed `part: page`), with no dataset
transfer by agents. A step command supplies just the changed id's arguments; the existing locked board store stays
the same. The seven-call local page shim and pinned D3 are served same-origin under the existing CSP.
Work rows show short China-time dates, the verified holder and observed route when available, and GitHub's
explicit Why with credential-bearing text omitted. A work report shows its own time beside the recorded phase.
The snapshot rotates through exact open Pod Runs, using Pod's public objective list and a fresh selected objective
read (`pod status --objective <id> --local --json`), with the coordinator pane verified in Orca. Silent since appears after ten minutes with the same exact idle
or ended evidence and no recorded explanation. An ended pane also needs a verified OS start receipt.
An unread observation leaves a gap. Activity, an explanation or closure clears the marker. The
projection passes the private proof to its silence courier in memory after both snapshot writes
succeed. The health sweep handles the other Watch notices. Both update their keys under the existing
Watch lock. Reading the board does not queue mail.

OS watches its own fleet with one deterministic sweep. A healthy sweep calls no model and sends no
message.

**Watch** is the model-free continuation step of this sweep. It runs no AI model, starts and restarts
nothing and types nothing into any terminal: each event is one direct Orca orchestration mail to a Run
(`orca orchestration send --to run:<RUN> --from service:om --retry-request <id>`), with no PTY
courier. Orca owns the wake pointer of its own mail, so OS never types a wake itself. Orca once typed
that pointer into a plain shell ([Orca #41840](https://github.com/stablyai/orca/issues/41840), fixed since 1.4.282).

- **A finished operation.** When a typed operation ends and the reply to its request was not already
  the final answer (it was still running or waiting when OS answered), the requester's Run is
  mailed its id and final state, once. A read, or anything else answered inside its request, is never mailed.
  An operation that ends with its own step sends this mail itself, right after j3w1's notice, and spends about
  15 seconds on it at most. If Orca does not confirm it, the next Watch sweep sends the same request again, so it
  never arrives twice. Other endings, such as a role change or a handover, are mailed by the next Watch sweep.
  The operation's result never depends on the mail.
  When a later role binding settles the operation, the mail says `settled as superseded by` and names the
  proof operation recorded on the settlement receipt.
  When a request was cut off before OS answered, the same request sent again returns the same
  operation and its result is still mailed, once.
  An operation admitted from a [confirmation card](#confirmation-cards) is mailed the same way, to the Run of
  the agent that asked for the card.
- **Unread requests.** Watch checks the Runs of open Pod jobs and standing seats. After 15 minutes
  from creation, an unread question, handoff, dispatch, decision gate, worker result or escalation
  gets one notice to its sender. If the sender has gone, the project lead or Director gets it.
  The lead reminder keeps its own schedule for the questions it covers. Watch sends no extra wake
  to the reader. Service mail from `service:om` (and pre-update `service:ce-dev` mails, which stay readable), including CI handoffs, is excluded.
  A partial read leaves delivery unknown.
  For an open job without a reader, even a status message counts. Watch groups these by Run and
  sender within each sweep. New messages from the same sender can trigger a new notice. Watch
  forgets individual message marks after a complete read shows the message was read or the job closed.
  A failure affecting one seat leaves other checks running. Common read failures and due notices
  with no available recipient use the existing `monitor/watch` warning threshold. The first complete
  sweep treats overdue messages as known. Younger messages stay eligible.
  Even after a refused release, Watch discovers panes first, then reads open jobs, standing seats
  and unread mail again just before each send. The final read and send are separate operations.
  Mail can still be read in the milliseconds between them.
  Watch reserves the last 50 seconds of the sweep. If new unread records would take Watch state
  above 3 MiB, it reports a capacity problem and defers them. Existing records remain usable.
  A queued warning cannot cross an administration Stop. Only a verified receipt counts as delivery.
  An absent receipt alone cannot move an attempted notice to a new recipient or a changed batch; unlike
  ordinary Watch mail, an unread-request notice stays queued beyond three sweeps until its receipt is
  resolved or the underlying mail is read or closed.
- **Unread mail in a former mailbox.** When a Director, lead or Analyst got a new terminal or Run, or a coordinator
  a new terminal, Watch looks at the old one, reading only, and mails the running agent once how many messages wait
  there and the command to read them; it never quotes them. Former terminals of a running coordinator come from the launch
  receipts of the same worktree and objective, the newest eight. Those receipts are in the cache folder
  `~/.cache/om/claude-status`: once they are deleted, Watch no longer knows the old terminals.
  After three consecutive failed reads, `monitor/watch` names one failing mailbox and its cause.
  An earlier problem takes priority. A failure stays visible for one hour after the last failed read,
  even if a scan skips that mailbox.
  A successful read clears the warning and resets the count. Watch forgets the count after seven days without a read.
  Watch reads the least recently checked addresses first across Runs and terminals.
  With less than two seconds left it defers the next read without counting a failure.
  A parked lead receives no standstill mail. Watch sends findings about its open jobs to the Director.
  If the terminal list is unavailable, reminders for previously read questions from senders without a Run
  wait for a complete read. Unread mail remains visible.
- **An idle agent with unread mail.** A running lead, or the coordinator of an objective Pod lists as
  open, whose mail has been unread for ten minutes while its terminal has shown no output for ten
  minutes: one mail per stuck episode to the next role up (a coordinator's repository lead; a lead's
  Director, the `director` role record), with read-only facts, ending "Read its screen first; send it
  input only if an agent composer is idle." More mail for the same stuck agent, Watch's own included,
  tells nobody again; the episode ends when the agent reads its mailbox. Nobody is above the Director,
  and Pod and Orca own workers: Watch reports neither. A coordinator's terminal is the one Orca's Run
  names as its coordinator: mail to the Run or to that terminal counts, and no other terminal in the
  same worktree stands for it. Watch reads the Run only when a coordinator may be stuck or was reported;
  each read about one agent gets six seconds, all of them about eighteen seconds of a sweep, and the next
  sweep begins with the first agent this one had to put off, so every agent gets its whole turn: an Orca
  read that hangs delays notices about agents, never mail.
- **An ended terminal.** When Orca reports such an agent's terminal ended, and ten minutes have
  passed, the same next role up is told once what ended and how. A terminal handle from before an Orca
  restart is not an ended terminal (Orca calls it stale), so a restart reports no exit; such an agent is
  out of Watch's view until its recorded terminal is the new one. For a coordinator that is its Run: it
  runs `orca orchestration run-use --id RUN` in its new terminal. For a lead it is the role record, which
  the owner can rebind with `reconcile apply` after OS verifies the restored pane, exact route,
  launch fences and retained Run. A native restore missing that proof stays held. The normal
  [bring-back](#switch-or-bring-back-roles) requires an authorized exit and positive exit proof.
  An agent that drops to a shell in a terminal that stays open is reported as idle once mail waits for it.
  While another terminal is open in a coordinator's worktree, its ended terminal is reported only once
  mail has waited there for ten silent minutes as well.
- **Silent work.** After ten minutes of the same verified quiet evidence for an exact open Pod
  objective, Watch can mail the project's verified running lead once. A connected coordinator can
  qualify on its exact Pod 0.22 and Orca binding. An ended coordinator also needs its retained, verified
  OS start. An explained wait, report, owner request, wake or recovery stops the notice. The lead's
  protected Run mailbox belongs to the role across pane changes. The message is informational and grants
  no operation or reply authority.
  The projection courier handles one Silent candidate or pending notice per successful refresh, rotating between them.
  It saves a notice and its episode mark together once it proves both the subject and recipient.
  Before each courier starts, Watch reads both again. An incomplete read leaves a pending notice eligible
  for bounded retry with the same identity. Activity, an explanation, closure, replacement or a Stop
  fences a fresh send. The projection also holds a write lock on the request until its attempt finishes.
  The launch and each relay send check that lease. When the projection exits, Orca's receipt still
  settles any attempt already made under the same retry ID. The pending notice stays addressed to
  its original Run. Once the 4,096 retained episode marks are full, Watch reports the limit and
  keeps the marks to prevent duplicate notices.
- **An agent's own one-shot wake.** `omctl tasks wake --at 2026-11-14T09:00:00+08:00` (an explicit
  timezone, within seven days), `omctl tasks wake --ci-run 123456789 [--repo OWNER/REPO]` (a GitHub
  Actions run in the caller's registered repository, or an explicit registered OS project/repository via
  `--repo`), or `omctl tasks wake --dispatch ctx_… [--title TEXT]` (one helper Dispatch; separate cap of eight waiting
  helper wakes per Run, reporting `done`, `failed`, `did not start`, `stopped without a report`, `ended, reason unknown`, or
  `end unknown, look at it` at seven days) submits `work.wake` over the authenticated native Orca admission socket into `watch.json`. When
  the time has come or the CI run has completed with any conclusion (success, failure, cancelled, or
  otherwise), Watch mails the caller's own bound Orca Run once via direct Orca orchestration mail
  (`service:om`); CI completion wakes send `--type handoff` with run id, SHA (read in the status call),
  conclusion, and failing jobs (or `Failing jobs: unavailable.` when the best-effort job lookup is skipped or
  unreadable); a CI wake that sees no completed result in seven days mails "expired" once. Only
  an agent with its own bound Orca Run can set one (a Pod worker, non-Orca caller, or a coordinator before its Run
  exists, cannot). After an Orca restart a Run still names the agent's old terminal until the agent runs
  `orca orchestration run-use --id RUN` once in its new one; until then the wake is refused and the
  refusal says so. At most four wait per Run, not counting CI runs that have finished (at the limit,
  `omctl tasks wake` reads them on GitHub); there is no list and no cancel. A timed wake fires on the first
  sweep after it is due (typically up to about six minutes late), before the CI-wake reads. Only the standing
  `os` lead's timed wake waits for overlap and duplicate findings later in the pass. The CI-wake reads run next
  (before slow watchers) so long sweeps cannot starve them, and once more at the end of the sweep when it has
  time left, so a run that ends during a sweep is usually mailed by that sweep (measured over 313 mails on
  5.0.597+: 1.3 minutes median delay, 8.8 minutes maximum, one over 5 minutes). Watch has 150 seconds a sweep and starts no mail in the
  last 50. It sends the mails it already owes before the slow tab checks, and what those checks add after them. Mails
  left over wait for the next sweep; the journal line `Watch left N owed mail(s) for the next round` says so. Each repository with several waiting runs gets one
  `gh run list` call first, in each of the two looks, for all of them. Then `gh run view` reads a single wake, a run outside the
  newest 100 or one whose list call failed, the least recently asked first. A read may take six seconds; three failed
  reads end the turn, and single reads stop at half of it so the mail still fits. Failed-run job lookups are optional:
  only within the first three reads and with no unrelated mail queued.
  Asking again for a wake that still
  waits or is sending changes nothing and says so. For a CI completion wake, transient Orca outages and
  receiptless or unproved replies keep the sending intent under the same `--retry-request` id for bounded
  retries; timed wakes and CI expiry notices keep Watch's standard mail delivery, except that a send Orca did not
  answer in time, or answered with an outage such as during a planned restart, goes again under the same id on the next
  passes, for at most three tries. After the third, Watch reads the request back once; without proof of delivery
  it drops the wake and the pass reports it. Once a CI completion wake's
  mail is confirmed delivered (a nonempty Orca mailbox message id or exact `request-show` readback), asking
  again for that same observed attempt answers `fired` and mails nothing; a CI completion wake dropped before
  any send attempt or refused outright on its first attempt writes no mark, while any attempted CI completion
  wake dropped without confirmed delivery proof — including retry exhaustion or a later refusal when
  `request-show` is unreadable, unproved, or `absent` (which can mean a pruned receipt) — records a separate
  dropped mark so asking again for that same attempt answers `dropped` (never `fired`) and never issues a
  fresh retry id or sends a duplicate. Watch also rechecks both marks under lock before queueing a
  completion send. After a re-run, a new attempt of the same run ID can be set again. A run that completed more
  than seven days ago is refused: read its result yourself. Retries keep the exact persisted body unchanged.
- **Seats blocked by a modal prompt (#1124).** The same Watch pass checks live seat panes for an agent
  feedback survey or similar interactive modal prompt that blocks Orca mail delivery, and sends one
  receipt-verified `--type handoff` wake to that seat's lead naming the seat, pane handle, and bounded
  redacted prompt text. Detection only.
- **Claude's limit menu after a reset (#1304).** A Claude seat that reached its limit stands on the menu "Stop and wait
  for limit to reset", and Orca mail does not wake it. When a limit reading taken after that stop shows something left
  in the weekly limit and no used-up five-hour period, Watch sends one Escape to the tab and then one mail to go on. It chooses
  no option: "Switch to usage credits" costs money. It touches only the holder of a Run or a running worker, only when
  the tab is quiet and its screen ends in exactly this menu. This can take two passes. If the menu stays, no second key
  follows and the os lead gets one mail (the Director, when it is the lead's own tab). While the limit is
  healthy, the automatic provider switch leaves such a coordinator alone, also after its menu was closed. After "continue automatically" was
  chosen the screen is another one: that seat waits for the date in the menu, also after a reset.
- **Waiting issues.** Once a day from 09:00 China, Watch mails each running lead its waiting issues with passed or missing recheck dates; once an hour, day and night, it also mails each newly closed blocker (including `owner/repo#N`, naming any still-open blockers) without editing issues or starting work.

The unread mail notice requires unread mail. An event whose recipient is parked, stopped,
retired, done or cancelled, or that predates an administration Stop, is dropped: never held, never
mailed later; Watch reads this again immediately before each send, so a Stop or a parking
that lands during a sweep still counts. While administration is stopped Watch does nothing.

Waiting wakes and unfinished mail live in one small record, `watch.json` in the administrator store.
The send intent (including its stable `--retry-request` id and `service:om` sender) is saved before
Watch calls `orca orchestration send`. An unproved ordinary mail retries under the same retry id so at most one
message lands; after three sweeps without proof the mail
is dropped (unread-request notices keep their own reconciliation rule above); every sweep counts, also one that fails before the send. A malformed row is dropped
when the record is read, the rows beside it are kept, and the record as found is copied to
`watch.json.unreadable`. A record unreadable as a whole is set aside under that name and Watch starts
fresh from that moment: waiting wakes are lost and nothing older is mailed. A sweep in which Watch
fails or drops a mail raises the `monitor/watch` finding, and `sudo omctl host admin monitor --json`
shows the last sweep's counts under `watch`.

Watch records a missed weekly observation immediately in `watch.json` and retries from the monitor state if that write fails. If neither file can be written, the sweep reports the failure on standard error and the weekly count can miss the gap.

`om-monitor.timer` starts `om-monitor.service` about three minutes after boot, then about every five
minutes; a failure of `om-telegram-relay.service` or `om-hermes.service` starts one at once. The
lead and work upkeep inside a sweep still runs at most every ten minutes. The monitor follows no Pod
objective: its Pod 0.21 objective observations, notices, follow-ups and its Pod doctor and Orca Run-list
checks are removed (#403). Install
enables nothing; setup's last phase turns monitoring on, and upgrades and reboots leave it as it is.
A stop of administration does not stop the sweeps or the reports; it holds repairs.

During each sweep, `om-monitor` also runs per-pool Antigravity quota upkeep (`agy-gemini` and
`agy-claude` independently) through the confined `j3w1` owner runtime targeting `~/.config/pod/config.yaml`:
active holds and owner metadata are read and verified via bounded `pod config --json` (exact target path,
failing closed on absent or malformed responses), and writes are restricted to exact AGY pool keys with
explicit `--owner` (`pod models --drain/--pause/--unpause <pool> --owner om-quota`, plus `--ttl` when a
timed 5-hour reset is known). A fresh weekly reading of exactly 0% sets an
automation-owned pause, blocking new dispatches only without stopping running workers or
running automatic `WIP(handoff)`. A pool that Antigravity already refuses while its reading still says a few
percent counts as empty too: each sweep reads the new lines of `~/.gemini/antigravity-cli/log/cli-*.log`, and a
quota refusal whose reset time equals the pool's weekly reset pauses that pool until then. A short limit, the
5-hour window and quoted text do not. Watch's state keeps pool, time and reset only, and
`quota_handoff_last.agy_log` says `ok`, `missing`, `unreadable` or `unknown_wording`. Separately, when a pool's fresh 5-hour window reads empty (0%
remaining) and no weekly pause applies, `om-monitor` pauses that pool with reason `agy 5-hour window empty`
and `--ttl` set to the window's reset time (or with no expiry when the reset is a placeholder/unknown,
lifting it on the first later fresh reading above 0%); if a weekly pause also applies, the weekly hold wins
and stays. Manual, foreign, config-changed, and provider-wide holds stay intact, missing or stale readings
never act or clear, and active pool holds (with reason and expiry) appear on the Usage page.
When a fresh provider reading confirms a weekly rollover for `claude-max`, `codex`, `agy-gemini`
or `agy-claude`, the monitor records it and calls the confined Pod reset hook. Pod ends matching
overlays set strictly before the provider's observation time rounded down to a whole second. If the hook fails, the next sweep retries with
the original observation time and reading ID.

| Area | Source |
|---|---|
| Development host | Monitored probes from `omctl host check` (medium cadence), the `omctl host update status --json` report, and every-sweep host `statvfs` and memory PSI reads: disk space (`dev/disk:/`, `dev/disk:/home`, `dev/disk:/boot`: filesystem identity and capacity read from the same open directory; independent `/` and `/home` round used percentage to one decimal before checking WARN >= 80% and FAIL >= 95%, while a distinct `/boot` filesystem compares unrounded for exact WARN >= 80% and FAIL >= 95%; confirmed shared mounts deduplicated to one primary finding; current `statvfs` owning every checked mount—including `UNKNOWN` for unreadable mounts—rather than falling back to `host check` rows without current identity; and persisted incident state reconciled by filesystem identity so a filesystem still observed at another tracked mount keeps its incident across aliases, split, rejoin and swap without double-notifying, while a replacement filesystem starts fresh and opens its own incident without inheriting pending or open state), memory pressure (`dev/pressure:memory`) and its observation blind spot (`dev/observed:pressure-memory`), memory, the browser's memory (`dev/browser-memory:browser`), failed units, sshd, firewall, DNS, clock, integrity, a release waiting, drift, tool pins, a failed transaction, a pending reboot |
| Hermes | The Hermes lifecycle: an outage, a conflict, a chat that does not hand the home back |
| Telegram relay | Telegram, the token, the bot, custody, messages waiting, a stale poll |
| Orca | Host check's Orca service, IPC and listener rows, and the generated Orca policy in update status |
| Gateway | `edge.health` and named route probes |
| Tailscale | The daemon, its state and address |
| Secrets | `omctl secrets status`, the last recorded sign-in to Infisical (`secrets/infisical-sign-in`, FAIL with its HTTP status) and how many accounts their last sync did not save (`secrets/infisical-sync`, WARN). Both come from the broker's own records: the monitor never signs in, and names no account. A failed sign-in covers the sync finding, which clears after a good `omctl secrets sync now ALIAS ACCOUNT apply` (or `sync off`) |
| OS administrator | A restored store, an operation with an unknown outcome, one running for over an hour |

The monitor runs the host probes it reports in its own process. The full host report is available on
demand. The monitor saves health notices before delivery and saves the delivery result before lead and work upkeep.

- Each condition has a stable key, such as `edge/certificate`. **FAIL** notifies at once; **WARN**
  and **UNKNOWN** on the fourth sweep in a row (twenty minutes). DNS (`dev/dns`) opens an incident
  after two consecutive bad samples at every severity, including **UNKNOWN**. At the five-minute
  cadence, a sustained DNS fault is reported within about ten minutes of onset. Repeated timeouts
  stay **UNKNOWN**. Good samples reset the count, so isolated timeouts do not open a flapping incident.
  The DNS probe reports **TIMEOUT** or **SPAWN_ERROR** with elapsed seconds and the error. A probe
  with no child exit has a null exit code. A nonzero exit without a DNS status line keeps any
  diagnostic output. Dig waits up to three seconds per configured resolver when none replies, or
  about nine seconds for three resolvers, and a truncated UDP answer can trigger a TCP retry
  within the fifteen-second process limit.
  A fault is reported once, and again
  when it gets worse or recovers (four good sweeps); one that changes five times in twenty-four
  sweeps (two hours) is reported as **flapping**. A check that cannot answer is a blind spot, an incident of its own.
- **Host memory pressure (`dev/pressure:memory`) and its observation blind spot (`dev/observed:pressure-memory`).**
  Each sweep reads `/proc/pressure/memory` `avg60` (CPU and I/O pressure never warn). Separate
  streaks track `some avg60 >= 10%` and `full avg60 > 1%`: **WARN** opens once per sustained
  episode when either `some` or `full` qualifies on **two consecutive observed sweeps** in the same
  boot (overlapping qualifying samples count; alternating some-only/full-only sequences and any
  good or unavailable gap cannot qualify), without generic flapping, and honors ordinary quiet
  recovery after **four consecutive good sweeps** in the same boot. Each warning is attribution-free
  and includes the read-only diagnostic command (`systemd-cgtop -m -b -n1`). The memory-pressure
  `boot_id` marker is persisted atomically with the incident record on the first save; rebooting
  resets memory warning state without inventing a recovery so a new boot opens after two qualifying
  samples. Unavailable or malformed `/proc/pressure/memory` readings open a separate blind-spot
  incident (`dev/observed:pressure-memory`, or `dev/observed:pressure` on collector failure;
  `UNKNOWN`, non-investigable) while resetting streaks without bridging opening or clearing an
  active pressure warning.
- A dominant fault speaks for the checks behind it: an unreachable edge for its nginx and
  certificate, a relay that is down for its backlog, a Hermes outage for its other checks, a
  stopped Orca for its other checks. Your own `omctl host hermes chat` reads **Paused**;
  maintenance OS can prove (a held lock, an administrator operation on that
  resource) reads **Maintenance**, though a full disk is still reported. For Orca maintenance that
  is only while Orca restarts and is verified, not while OS waits for busy work.
- Each changed sweep queues one Telegram message in the monitor's outbox. A confirmed send failure
  stays queued for retry while later notices can go through. If the monitor loses the delivery reply,
  it retries once with the original text and delivery key. If the relay records delivery as
  uncertain, the monitor stops retrying that notice. After one hour, it skips a queued notice if every incident in it
  has a confirmed recovery. Notices about an open incident stay eligible for delivery. A notice that
  remains undelivered for a day expires.
- **Routine repair** runs while OS is set up and running: a failed `om-project-audit.service` or
  `om-preview-local-expire.service` gets `dev.unit.start`. After three unsuccessful attempts OS
  stops, says so once, and asks you to look.
- **Observation routing.** The monitor stays model-free. For a problem that an agent has to handle (so far
  `secrets/infisical-sign-in` and `secrets/infisical-sync`) it sends one mail per problem to the existing current Director's
  Run, through Watch's sender and journal, before the Telegram message goes out. The message says "The Director has been told"
  only when Orca accepted that mail; otherwise it asks you to forward the message. An unconfirmed mail keeps
  its request number, also after a restart, so the same problem never gives a second one; after a good reading nothing is sent. The mail is data and grants no authority. The monitor starts no
  Director and no transient Hermes investigator. A checkout that stays newer than the installed release is
  mailed to the os lead. No other monitor finding is mailed to an agent.

Read it with `sudo omctl host admin monitor` (one line per area; `--json` adds incidents, the
outbox and historical counters), `journalctl -u om-monitor.service` (one JSON line per sweep, and one line with the seconds each step took),
or `/var/lib/om/monitor/state.json` (root 0600; a damaged one is kept as
`state.json.unreadable-*`). The words are **PASS**, **INFO**, **WARN**, **FAIL**, **UNKNOWN** (never
healthy), **MAINTENANCE**, **PAUSED** and **DEFERRED**, marked ✅ ℹ️ ⚠️ ❌ ❔ 🔧 ⏸ ◌ on Telegram, always
beside the words. If dev or its network is down, nothing on dev can report it: use the out-of-band
routes in [SECURITY.md](../secure/SECURITY.md#remote-access).

If the monitor cannot read its state because of an I/O or permission error, it keeps the file
and pending notices intact, records a weekly gap and fails the sweep. The next sweep tries
again. While ordinary monitor alerts are blocked, the monitor asks the relay to warn you
directly. The relay suppresses repeats for 24 hours. Check the unit with
`systemctl status om-monitor.service`. A missing file still starts a fresh state and malformed
content is still set aside for diagnosis.

## The boundary probe

`sudo omctl host admin probe` shows what the executor confinement does on this machine, with
synthetic values only. It starts one target unit confined exactly like a `om-govx-…` executor, with
a synthetic credential and environment value, then asks:
1. inside the target: a dynamic uid, no capabilities, NoNewPrivileges, no home, no other process
   visible, and no route to the LAN or the tailnet;
2. from a process confined like the Hermes gateway: can it read the target's environment or
   credentials, attach to it, or reach the credential socket, the admission socket or the store?
3. from a process confined like a coding worker: the same.

Every one of 2 and 3 must be refused. A check that could not run is `NOT_TESTED`, never PASS, and
makes the verdict `PARTIAL`. The probe reads no real credential and changes nothing but its own
transient units, so it takes no `apply`. Exit 0 only for PASS. `--evidence DIR` writes
`DIR/admin-probe-<UTC time>.json` and never overwrites one. Setup's bring-up runs it and stops
unless it passes.

The probe covers `om-govx-…` units. Root steps (`om-govr-…`) run as root by design, over OS's own
installed code and protected copies; `om-admin-…` units run as you, with sudo, and are not confined.

## Capability table

<!-- BEGIN GENERATED CAPABILITY TABLE -->

_Generated by `tools/render-capabilities.py` from `kit/lib/om_admin_capabilities.py`. Edit the table, not this block._

90 typed operations: 89 built, 1 deferred. They are what OS runs reliably and natively; work they do not describe runs through `owner.exec`. Nothing waits for approval; a D row first tells the owner its consequence (Notice).

#### Observations (`O`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `ce.update_status` | OS release, configuration, policy and tool-pin status. | O | owner-confined | — | — | required, built |
| `ce.projects` | Registered projects and their on-disk state. | O | owner-confined | — | — | required, built |
| `ce.tasks` | Task worktrees of one project. | O | owner-confined | — | — | required, built |
| `ce.previews` | Local preview records; an empty inventory is a valid answer. | O | broker-read | — | — | required, built |
| `ce.evidence` | Recorded evidence and OS reports (redacted listing). | O | owner-confined | — | — | required, built |
| `ce.orca` | Orca service, policy and runtime status as OS sees it. | O | owner-confined | — | — | required, built |
| `ce.host_check` | Machine health as the confined observer sees it; dev.host.check is the full check. Slow. | O | owner-confined | — | — | required, built |
| `ce.net` | Network overview across dev and edge. Slow. | O | owner-confined | — | — | required, built |
| `admin.ops` | Hermes's operations: status, progress and, for one, its result (redacted). | O | broker-read | — | — | required, built |
| `admin.capabilities` | This table with live readiness: setup, mode and implementation. | O | broker-read | — | — | required, built |
| `dev.journal` | Recent journal lines of one allowlisted unit, redacted. | O | govx | — | — | required, built |

#### GitHub, through the owner's existing login (`G`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `github.identity` | Which GitHub account the executor acts as, and its token scopes (names only). | O | govx | `github-native` | — | required, built |
| `github.main` | Read the exact current GitHub main commit for a registered work programme. | O | govx | `github-native` | — | required, built |
| `github.read` | Read a repository, issue, pull request, comments, reviews, review comments, a file at a ref, checks or Actions runs. | O | govx | `github-native` | — | required, built |
| `github.issue.comment` | Comment on an issue or pull request. | M | govx | `github-native` | — | required, built |
| `github.issue.create` | Open an issue (no labels, assignees, milestones or Project fields). | M | govx | `github-native` | — | required, built |
| `github.issue.edit` | Edit an issue's title, body or open/closed state. | M | govx | `github-native` | — | required, built |
| `github.pr.create` | Open a pull request from a pushed branch. | M | govx | `github-native` | — | required, built |
| `github.pr.merge` | Merge a pull request at the head OS planned, when its checks pass. | M | govx | `github-native` | — | required, built |
| `github.labels.delete` | Archive and delete exact repository labels. | M | govx | `github-native` | — | required, built |
| `github.actions.rerun_failed` | Re-run the failed jobs of one Actions run. | M | govx | `github-native` | — | optional, built |
| `github.attribution` | Who GitHub says wrote one issue, pull request, comment or review. | O | govx | `github-native` | — | required, built |

#### Git pushes (`git`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `git.push` | Push one exact commit to a protected task branch, fast-forward only. | M | govx | `github-native` | — | required, built |

#### This machine (`D`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `dev.release.plan` | Plan an OS release install for one exact commit. | O | root | — | — | required, built |
| `dev.release.auto_install_on` | Turn automatic OS release installs on after j3w1 taps its confirmation card (refused before Jan 11 China time). | M | root | — | — | required, built |
| `dev.release.install` | Install a reviewed OS release on dev once in an OS root unit: propose an explicit candidate SHA for j3w1's Ship it card, then after merge request the exact checked merged SHA on main (no check overrides or implicit latest for the Director); global release/transaction records alone do not settle a lost ship result. | M | root | — | — | required, built |
| `dev.system.maintain` | Install the planned package and tool updates. | D | root | — | dev updates its packages and tools; Orca keeps running. An update that moves OM Hermes (a full one, or only hermes) restarts Hermes once its new release is built. | required, built |
| `dev.pins.publish` | Publishing tool versions is not set up yet; it comes with a pull request in part 6. | M | root | — | — | deferred |
| `dev.hermes.restart` | Restart OM Hermes (activates a staged release; never Orca). | M | root | — | — | required, built |
| `dev.hermes.configure` | Change one of the owner's Hermes preferences and restart Hermes with it. | D | root | — | OM Hermes restarts if the setting changes; that ends this turn, and OS reports the result. | required, built |
| `dev.unit.start` | Start one allowlisted oneshot unit (routine repair). | R | root | — | — | required, built |
| `dev.preview.down` | Stop one local preview. | M | root | — | — | required, built |
| `dev.host.check` | The full host check as root, with every row's meaning and next step (redacted). | O | root | — | — | required, built |
| `dev.orca.status` | Orca now: live and busy work, OS's hold, policy, installed, reviewed and latest stable versions. | O | root | — | — | required, built |
| `dev.config.replace` | Replace or retire hand-edited managed configuration files under j3w1's verified REPLACE confirmation card and exact attached diff. | M | root | — | — | required, built |
| `dev.orca.maintain` | Orca maintenance as one operation: drain, resume, restart or update. | D | root | — | Orca maintenance: | required, built |
| `dev.reboot` | Reboot this machine. | D | root | — | Orca, Hermes and the relay start at boot. See [Orca restart and reboot recovery](../agents/ROLES.md#orca-restart-and-reboot-recovery). | required, built |

#### Gateway (`E`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `edge.health` | Edge reachability, nginx, TLS renewal, certificate expiry and a pending reboot. | O | govx | `gateway-key` | — | required, built |
| `edge.preview.list` | Edge preview routes. | O | govx | `gateway-key` | — | required, built |
| `edge.preview.remove` | Remove one edge preview route. | M | govx | `gateway-key` | — | required, built |
| `edge.release.install` | Verify a j3w1/ce-edge GitHub release locally and install it on the gateway with automatic self-undo on step failure. | M | govx | `gateway-owner-key`, `gateway-key` | — | required, built |
| `edge.release.undo` | Roll back a j3w1/ce-edge release on the gateway to the directly preceding version. | M | govx | `gateway-owner-key`, `gateway-key` | — | required, built |

#### The administrator's own controls (`A`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `admin.op.cancel` | Stop one operation: a run ends at its next safe boundary, an owner.exec unit is stopped. | O | internal | — | — | required, built |
| `admin.stop` | Stop all administration: nothing new starts, running work ends at safe points. | O | internal | — | — | required, built |
| `admin.resume` | Resume administration after a stop. | O | internal | — | — | required, built |
| `admin.resolve` | Settle an operation whose outcome is unknown, from what was checked natively. | O | internal | — | — | required, built |

#### Owner-level execution (`X`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `owner.exec` | Run a command or script as the owner, with sudo, the owner's logins and the vault secrets: anything the typed rows do not cover. | M | owner | — | — | required, built |
| `secrets.reveal` | Send one vault secret straight to the owner's Telegram DM, exact and copyable. | M | root | — | — | required, built |
| `secrets.tree` | List ordinary domains live, including empty folders and unmapped keys, without values. | O | root | — | — | required, built |
| `secrets.plan` | Plan a create, set, delete or restore against the live vault without a value or write. | O | root | — | — | required, built |
| `secrets.input` | Create or set one ordinary value the owner types to OS in Telegram; Hermes never sees it. | M | root | — | — | required, built |
| `secrets.delete` | Delete exactly one ordinary key, keeping its value recoverable for 30 days. | D | root | — | OS deletes this vault key; it stays recoverable for 30 days. This does not revoke it at the provider or remove copies elsewhere. | required, built |
| `secrets.recovery` | List ordinary recovery items and their purge dates, without values. | O | root | — | — | required, built |
| `secrets.restore` | Restore one ordinary recovery item to its original exact target. | M | root | — | — | required, built |
| `secrets.pm.tree` | The Password Manager's accounts and which fields they hold, without values. | O | root | — | — | required, built |
| `secrets.pm.search` | Find Password Manager accounts by label, site, origin, username, path or note text; never a note, only has_note. | O | root | — | — | required, built |
| `secrets.pm.show` | One Password Manager account in full, without values: its history entries and which is the Default, sync state, its pending proposal and its recent audit. | O | root | — | — | required, built |
| `secrets.pm.value` | Read one Password Manager value into your own context (the Default unless entry names a history entry); returned once in `ephemeral`, never kept. | O | root | — | — | required, built |
| `secrets.pm.password` | Save a password or TOTP seed the owner types in reply to OS's Telegram request: an account's first password becomes its Default, a later one a history entry. | M | root | — | — | required, built |
| `secrets.pm.entry.add` | Add a password the owner gave you to an account (sent in `ephemeral`): its first password becomes the Default, a later one a history entry. | M | root | — | — | required, built |
| `secrets.pm.entry.remove` | Remove a history entry (not the Default) from an account; it stays restorable for 30 days. | D | root | — | OS removes this saved password from the account's history; it stays restorable for 30 days. | required, built |
| `secrets.pm.restore` | Restore a removed account (with its own Default) or history entry (as a history entry, never the Default). | M | root | — | — | required, built |
| `secrets.pm.account.move` | Move an account to another path; a synced account's Infisical copy follows. | M | root | — | — | required, built |
| `secrets.pm.note` | Set an account's note (the whole note, sent in `ephemeral`) or clear it. | M | root | — | — | required, built |
| `secrets.pm.default.propose` | Propose a Default change: OS shows the owner the old and new passwords on the private UI's Passwords page and, when delivered, in its own Telegram message. Only the owner's confirmation applies it. Returns both passwords once in `ephemeral`. Keep both passwords out of agent chat. Report the account, proposal ID and actual confirmation channels. | M | root | — | — | required, built |
| `secrets.pm.proposal` | A Default proposal's state (pending, applied, declined, expired, stale, undelivered), waiting up to wait_seconds while it is pending. Undelivered is a legacy delivery failure; new relay rate-limit refusals retain no proposal. | O | root | — | — | required, built |
| `secrets.pm.sync` | Turn sync to Infisical on or off, or sync now, for named sites or accounts: one result per account (bulk sync, R7). seed-on and seed-off switch the TOTP seed of a synced account. | M | root | — | — | required, built |
| `secrets.pm.import` | Import an Edge-style CSV file the owner names: preview it, then apply exactly that file. | M | root | — | — | required, built |
| `secrets.pm.audit` | The Password Manager's audit trail, newest first: who read, filled, wrote, proposed or confirmed what, without values. | O | root | — | — | required, built |
| `secrets.pm.removed` | Removed accounts and history entries that can still be restored, and when each is purged. | O | root | — | — | required, built |
| `secrets.pm.cert.list` | Private-host certificate exceptions, per account: the host, the SHA-256 of the leaf certificate that was accepted, by whom and when. | O | root | — | — | required, built |
| `secrets.pm.cert.revoke` | Revoke every certificate exception of one private host on one account; an OM Browser tab still on that host closes at its next load. | D | root | — | OS revokes this certificate exception: OM Browser warns about that host again until one is accepted. | required, built |
| `secrets.pm.account.add` | Add an account to the Password Manager: its path and metadata, no secret. | M | root | — | — | required, built |
| `secrets.pm.account.edit` | Change an account's metadata (label, site, username, origins, login URL, sign-in method, TOTP setting); not to replace a login's Default (replaces_account). | M | root | — | — | required, built |
| `secrets.pm.account.remove` | Remove an account from the Password Manager; it stays restorable for 30 days. | D | root | — | OS removes this account from the Password Manager (restorable for 30 days); a synced account's Infisical copy is removed first. | required, built |
| `secrets.pm.field.remove` | Remove an account's TOTP seed; its Default password is never removed here (propose remove_default). | D | root | — | OS deletes this saved secret from the Password Manager. | required, built |
| `owner.file.send` | Send one of the owner's files to the owner's Telegram DM. | M | root | — | — | required, built |

#### Fixed OS roles (`R`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `dev.roles.start` | Start the Director or one repository lead. | M | owner-confined | — | — | required, built |
| `dev.roles.status` | Status the Director or one repository lead. | O | broker-read | — | — | required, built |
| `dev.roles.park` | Park the Director or one repository lead. | M | owner-confined | — | — | required, built |
| `dev.roles.resume` | Resume the Director or one repository lead. | M | owner-confined | — | — | required, built |
| `dev.roles.retire` | Retire the Director or one repository lead. | M | owner-confined | — | — | required, built |
| `dev.roles.reconcile` | Reconcile the Director or one repository lead. | M | owner-confined | — | — | required, built |
| `dev.roles.reestablish` | Reestablish the Director or one repository lead. | M | owner-confined | — | — | required, built |
| `dev.roles.switch` | Switch or bring back the Director or repository leads. | M | owner-confined | — | — | required, built |
| `dev.roles.park_idle` | Park one idle lead whose repository has no open work. | R | owner-confined | — | — | required, built |

#### Work overview and decisions (`W`)

| Capability | Does | Class | Runs as | Credentials | Notice | Status |
|---|---|---|---|---|---|---|
| `work.overview` | Read the cross-project work and delivery overview | O | broker-read | — | — | required, built |
| `work.decisions` | Read requirement-bound decisions, including stale decisions | O | broker-read | — | — | required, built |
| `work.handover` | Record and hand over one verified owner request | M | owner-confined | — | — | required, built |
| `work.how_decided` | Answer current decisions or ask the exact project lead | M | owner-confined | — | — | required, built |

#### Legend

| Class | Meaning |
|---|---|
| O | observe |
| R | routine repair |
| M | change |
| D | disruptive |

| Runs as | Means |
|---|---|
| broker-read | the Hermes broker itself, reading root-owned OS records; no unit, no credential |
| owner-confined | a transient unit as j3w1 under the worker invariant (NoNewPrivileges, no ~/.ssh, no bus) |
| govx | a transient om-govx unit: a dynamic uid of its own, credentials only via LoadCredential |
| root | a transient root unit running root-owned OS code over protected bytes |
| internal | the admission service itself: records only |
| owner | a transient om-admin unit as the owner, with sudo: owner-level authority, not a sandbox |

<!-- END GENERATED CAPABILITY TABLE -->
