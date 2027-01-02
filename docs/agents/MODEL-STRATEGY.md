# OS Model Strategy (Agent-Only Authority)

Authoritative model-routing, quota-pool, escalation, and delegation law for OS status & Pod review routing.
Targets calibrated against `snapshot.json` (`2026-11-18`).

## Quota Pool Key & Recorded Tags

- **Quota Hold / Pause Key = Pool**: `claude-max`, `codex`, `agy-gemini`, `agy-claude`.
  `pod models --pause agy-gemini` leaves eligibility for `antigravity/claude-*` (`agy-claude`) unchanged.
- **Review Routing**: Reviews and the Challenger follow the profile chain in order (1st, 2nd, 3rd, …), always in a fresh session and never reusing the author's own session. Same-family routes are not skipped.
- **Recorded Tag**: `review_independence` may remain as a recorded tag only (for example `cross_provider`, `same_provider`, `unknown_author`, or historical Pod fallback tags).

## Seats and worker routes

For per-seat browser access, see `/etc/om/PROFILES.md`. The card uses the same short model and effort labels as Orca tabs.

<!-- BEGIN GENERATED MODEL ROUTES -->

_Generated from committed role defaults and Pod profile seed; do not edit this block._

`kit/templates/pod-profiles.json` is the committed source of worker routes. The toolchain drift report in
`omctl host update status` compares the installed profile seed with `pod config --json` (#590 item 18).
OS reports differences without applying the seed to live Pod. To change a route, edit the JSON,
regenerate with `python3 tools/render-model-strategy.py`, and release.

| Standing seat | Route |
|---|---|
| Director | `claude/claude-opus-5-6/medium` |
| os and pod leads | `claude/claude-opus-5-6/medium` |
| All other repository leads | `claude/claude-sonnet-5-6/medium` |
| Analyst | `claude/claude-opus-5-6/high` → `antigravity/gemini-4-neon/high` → `codex/gpt-6.3-astra/high` |
| Coordinator | `antigravity/gemini-4-neon/medium` → `codex/gpt-6.3-astra/medium` → `claude/claude-opus-5-6/medium` |
| Coordinator (Complex) | `antigravity/gemini-4-neon/high` → `codex/gpt-6.3-astra/high` → `claude/claude-opus-5-6/high` |
| Hermes (OM Hermes) | `codex/gpt-6.2-sol/low` (no fallback; pinned to Codex subscription) |

| Pod profile | Role | Ordered routes | On refusal |
|---|---|---|---|
| `scout-deep` | `investigate+mcp:full` | `antigravity/gemini-helium/high` → `antigravity/claude-opus-5-5/medium` → `codex/gpt-6.3-astra/medium` → `claude/claude-opus-5-6/medium` |  |
| `scout-fast` | `investigate` | `antigravity/claude-sonnet-5-5/high` → `antigravity/gemini-helium/medium` → `codex/gpt-6.3-astra/low` → `claude/claude-sonnet-5-6/low` |  |
| `scout` | `investigate+mcp:full` | `antigravity/claude-sonnet-5-5/high` → `antigravity/gemini-4-neon/low` → `claude/claude-sonnet-5-6/medium` |  |
| `build-fast` | `implement` | `codex/gpt-6.3-astra/medium` → `antigravity/gemini-4-neon/medium` → `claude/claude-opus-5-6/medium` |  |
| `build-deep` | `implement` | `codex/gpt-6.3-astra/high` → `antigravity/gemini-4-neon/high` → `claude/claude-opus-5-6/high` |  |
| `ui-light` | `implement` | `antigravity/claude-opus-5-5/medium` → `claude/claude-sonnet-5-6/medium` → `codex/gpt-6.3-astra/medium` → `antigravity/gemini-helium/high` |  |
| `ui-design` | `implement` | `codex/gpt-6.3-astra/high` → `claude/claude-opus-5-6/high` → `antigravity/claude-opus-5-5/high` → `antigravity/gemini-4-neon/high` |  |
| `review-fast` | `review` | `codex/gpt-6.3-astra/medium` → `antigravity/gemini-4-neon/medium` → `claude/claude-sonnet-5-6/high` | `claude/claude-sonnet-5-6/high` → `antigravity/gemini-4-neon/medium` |
| `review-deep` | `review` | `codex/gpt-6.3-astra/high` → `antigravity/gemini-4-neon/high` → `claude/claude-opus-5-6/high` | `claude/claude-opus-5-6/high` → `antigravity/gemini-4-neon/high` |
| `challenger` | `investigate` | `codex/gpt-6.3-astra/high` → `antigravity/gemini-4-neon/high` → `claude/claude-opus-5-6/high` |  |

OS profile defaults: `investigate` → `scout`, `implement` → `build-fast`, `review` → `review-fast`.
Review agents: `codex`, `antigravity`, `claude`.

For automatic review and Challenger launches, Pod follows the profile chain in order
(1st, 2nd, 3rd, …), skipping only unusable routes (quota, paused, drained, or earlier provider refusal)
and always starting a fresh session rather than reusing the author's own session. Same-family routes are
eligible in their normal chain position, with no different-family-first reordering and no `--words`
requirement for a same-family Pin.

Claude-family routes stay last by their position in the chain: because `review_agents` includes `codex`,
`antigravity`, and `claude`, both AGY Claude (`antigravity/claude-*`) and direct `claude-max`
(`claude/claude-*`) remain eligible in chain order when earlier routes are unusable, without per-dispatch
`--words`. `review_independence` may remain as a recorded tag only.
After a settled provider refusal, Pod follows the existing `on-refusal` routing during the pending hop.
A manual `Pin` or explicit `--route` selecting Claude-family review still requires `--words` covering
the specific work j3w1 named. Chain-order review routing takes effect with the companion Pod release for
`j3w1/pod#452`; on Pod `0.23.61` and earlier, Pod's review resolver still prefers a different family first.

<!-- END GENERATED MODEL ROUTES -->

For Designer work (`ui-light` or `ui-design`), specify the
j3w1 Theme by default for every artifact or page
about os or OS. The j3w1 theme is dark only and has no light mode. Use another theme
only when j3w1 names it.

<a id="claude-seat-rules"></a>

Direct `claude-max` is used for the Director, repository leads, Analysts (by j3w1's choice), UI mockups and UI building (`ui-design` and `ui-light` fallbacks), refusal reviewers (`review-fast` on Sonnet high and `review-deep` on Opus high under the Pod rule below), the final `claude-max` fallback routes in j3w1's permanent Pod profile table above (`scout`, `scout-fast`, `scout-deep`, `build-fast`, `build-deep`, `review-fast`, `review-deep`, `challenger`), the permanent step-3 coordinator fallback (`claude/claude-opus-5-6/medium` under [Direct coordinator launch](../run/ADMIN.md#direct-coordinator-launch), automatic with no owner card), or a specific seat named by j3w1. Short-job Scouts (`scout`, `scout-fast`) default to `agy-claude` (`antigravity/claude-sonnet-5-5/high`), `ui-light` to `antigravity/claude-opus-5-5/medium`, `scout-deep` to `antigravity/gemini-helium/high`, and `ui-design` to `codex/gpt-6.3-astra/high` (falling back to direct `claude-max` Opus high, then `agy-claude` Opus high, then Neon high), per the table above. Direct Claude Challenger, non-UI builder and helper launches outside those profile fallbacks require a seat named by j3w1.
Use the [Pod skill’s provider refusal rule](https://github.com/j3w1/pod/blob/main/skills/pod/SKILL.md#review).
UI building uses an approved design artifact. For UI work, hand over the picture itself, with “whatever is not marked stays as it was”. A fresh reviewer looks at the result, two rounds at most. Precise mouse work, such as dragging, goes to direct Opus 5.6, not `agy-claude`, which is still 5.5.
If Claude Code drops a 5.6 session to an older Opus, the seat returns to 5.6 at its next idle turn. OS never saves the fallback as its route.
A route j3w1 names for a specific seat wins over these defaults. It is not a precedent for other seats. No Analyst runs at xhigh.
Reviews follow the profile chain in order (Codex first in `review-fast`/`review-deep`, then Neon, then Claude); same-family routes are used in their chain position without skipping. Haiku and Luna remain enabled by j3w1; coordinators never select them.
Analysts default to Claude Opus 5.6 high (`claude/claude-opus-5-6/high`), falling back to Gemini 4 Neon high (`antigravity/gemini-4-neon/high`), then GPT-6.3 Astra high (`codex/gpt-6.3-astra/high`), one plan per Analyst. The dispatcher selects the fallback route before launch when appropriate without auto-retrying after seat claim; seats j3w1 names explicitly keep their routes. An Analyst's Designer, Scouts and Challenger run in the Analyst's own folder workspace via `--profile`; placement follows the [Sidebar rule](ORCA.md#sidebar). Use the right model and effort for the right task. Keep reasoning effort to what the task really needs.
Coordinators write and fix their jobs and send them to reviewers. The Coordinator row above is the Standard tier. The Complex row uses Astra high at step 2 and Opus high on `claude-max` at step 3. The issue's `deep` label selects the Complex tier at reservation. OS's coordinator launcher picks the first available step of the reserved tier (not paused or drained in Pod, quota or credits not exhausted, and no quota or provider content refusal on its last turn), keeps an eligible recorded route on idle resume, and resumes a quota-refused or content-refused coordinator in the same worktree and objective (`pod resume`) on the next eligible step of the reserved tier (never an earlier step on content refusal) with no card. Each tier has three automatic steps with no owner cards. Start and resume refuse work explicitly marked Complex that needs an issue with the `deep` label. See [direct coordinator launch](../run/ADMIN.md#direct-coordinator-launch) for the accepted markers.
For a lead-ordered route switch of an idle coordinator on the same objective and Run, only the verified live repository lead runs `om-coordinator-launch resume --worktree WT --route AGENT/MODEL/EFFORT (--owner-card oq-... | --words "...")`: the route must be enabled in Pod, any route outside the issue's reserved tier chain requires a verified `--owner-card oq-...` or explicit `--words "..."` from j3w1 (never both), and the launcher records the route, `lead_route_switch` reason, and owner evidence in the launch receipt and continuation `pod record --decision` ([#1095](https://github.com/j3w1/os/issues/1095)). For `--words`, the lead reads j3w1's wish and names the route; if model or level is unclear, the lead asks once — the program never guesses and nobody asks j3w1 to type it again.

**Decision amendments.** [#1083](https://github.com/j3w1/os/issues/1083) amends D9 (Sol medium for Standard), [#863](https://github.com/j3w1/os/issues/863) (one chain becomes two), and [#1027](https://github.com/j3w1/os/issues/1027) (Sol high was the intended Complex route). j3w1 chose “Sol high chain” and “Yes, always deep”, keeping the earlier “no 4th no cards no astra no terra, just set these fallbacks” rule. [#1101](https://github.com/j3w1/os/issues/1101) amends #1083: coordinators start on Neon and fall back to Sol second and Opus third in both tiers, while review profiles stay Codex-first. [#1241](https://github.com/j3w1/os/issues/1241) set the Complex chain to Neon high → Astra medium → Opus high, and [#1288](https://github.com/j3w1/os/issues/1288) raises its Astra step to high; Astra medium stays readable in older records. #1288 carries the tables j3w1 accepted on Dec 22 (“i accept hte model tables”): where an older amendment names another route, the tables above win. [#1108](https://github.com/j3w1/os/issues/1108) amends #872: reviews and the Challenger follow profile chain order directly without same-family avoidance (fresh session required; Claude stays last by chain position). [#1120](https://github.com/j3w1/os/issues/1120): `ui-design` starts on `codex/gpt-6.3-astra/high` and falls back to `claude/claude-opus-5-5/high`, then `antigravity/claude-opus-5-5/high` (`ui-light` unchanged).

- **Memory and pressure holds, and `start-ready` fallback ([#1058](https://github.com/j3w1/os/issues/1058), [#1350](https://github.com/j3w1/os/issues/1350)):** The number of working coordinators is not limited. PSI pressure holds (1% memory `some`, 0.1% memory `full`, 2% I/O `full`) block new starts from the first install on until 60s of healthy recovery with 16/10 GiB host/workload headroom. `omctl tasks start-ready --dry-run` previews eligible ready issues; `omctl tasks start-ready --issue <number>` enforces the 12 GiB available-memory floor, pressure holds, and the Pod build-slot brake (`>= 2` free build slots) and launches on the first eligible step of the reserved tier when Codex is paused or unavailable rather than refusing `codex_paused`.
Every worker, including browser and sign-in jobs and workers the Director or a lead starts outside a Pod objective, is started with `pod dispatch --profile <name>`. For browser and phone work, follow [browser Scout routing](../browser/BROWSER.md#browser-scout-routing). No agent hand-picks a worker model or effort; a raw `--route` only when no profile fits, with the reason recorded. Use build-fast by default; build-deep only for security boundaries, concurrency or ordering, migrations, cross-cutting work, or a second round after a failed review. Escalate only within the review cap. Mechanical work uses medium. Effort never stands in for a better-fitting model.
Coordinators explicitly select the first-review profile under the [coordinator brief](../../kit/templates/roles/coordinator.md#reviews). Reviews follow the profile chain order above. Apply the [review cap and Delegated round](ROLES.md#owner-defaults) without changing the review profile rules. No extra review-automation infrastructure; reviews are Pod-dispatched workers. Hermes OM Hermes (`codex/gpt-6.2-sol/low` default; nonempty owner setting wins) is used only when j3w1 talks to Hermes directly (plain text, cards, buttons, photos, album photos, owner-reply photos, documents and voice notes route without a model), and has no backup model; when Codex quota runs out, the relay holds direct Hermes chat messages with one plain-words China-time notice until quota resets ([HERMES.md](HERMES.md)).

Pod refuses `--exclude-agent` for an `implement` dispatch when it matches an agent or pool
in the resolved profile's routes. Use the full `build-fast` or `build-deep` chain and let Pod
apply the review routing order above. For a mixed Designer profile, pass `--route` with `--reason`
to select the route explicitly.
Keep `--exclude-agent codex` for browser and phone scout dispatches.


## Challenger routes

The [helper rule](ROLES.md#second-opinion) says when a Challenger runs. It gets no browser tools and always a fresh session (never reusing the author's session). The launcher follows the `challenger` profile chain in order without excluding the plan author's family:

`codex/gpt-6.3-astra/high` → `antigravity/gemini-4-neon/high` → `claude/claude-opus-5-6/high`

## `agy-claude` Pool Policy

The Antigravity Claude-and-GPT quota pool (`agy-claude`, covering `antigravity/claude-*` and Antigravity GPT models — distinct from direct Anthropic `claude-max`) is for short jobs only; standing and long work stay on direct Anthropic `claude-max`.

## Quota

Quota reading, `omctl agents quota`, 0%-per-pool / Codex-credits policy, conditional pauses, and the boundary with
token-counting modules live in [ADMIN.md#quota-handover](../run/ADMIN.md#quota-handover).

- **Disable dominated `xhigh` routes in live Pod `config.yaml`** (keep `registry.json` truthful):
  `codex/gpt-6.1-terra/xhigh`, `codex/gpt-6.2-sol/xhigh`, `claude/claude-sonnet-5-5/xhigh`, `claude/claude-fable-5-2/xhigh`. Sol and Terra xhigh are disabled; GPT-6.3 Astra is on at `low`, `medium` and `high` only (`xhigh` and `max` are off; no persistent mode), GPT-6.2 Astra is removed everywhere with no rollback, and Sol ultra remains an open question for j3w1.
- **Keep `xhigh` on the Pareto-frontier tier:** `gemini-4-neon/xhigh`, plus any explicit seat override j3w1 names.

The profile chains above are the ones accepted in [#1288](https://github.com/j3w1/os/issues/1288). Follow the next eligible route when the current route reads empty after accounting for available credits, or when the provider refuses for quota. No pre-emptive slowdown, rerouting or stop while a quota has anything left. The Helium and direct Claude 5.6 routes require Pod `0.23.75+`.


Earlier decisions, kept as history: #1288 replaced the chains named in #836, #860 and #1045 below. The two Codex steps from #1024 still stand.

j3w1 made the earlier fallback table permanent on Dec 5 (#836): `"then change the 'scout' to terra high for the codex fallback and thats it , make the updated table permanent in rules and codebase"`, and refined `build-deep`'s final fallback: `"for build-deep on the fable fallback change it from able high toto fable medium"`.

j3w1 updated `scout-deep` in [#860](https://github.com/j3w1/os/issues/860):
`"change scout deep 1st to agy opus med and 4th to claude opus med and also 2nd to hydrogen high , make it permanent"`.

The final `build-deep` and `challenger` fallbacks moved from Fable to Claude Opus 5.5 high in [#1045](https://github.com/j3w1/os/issues/1045).

j3w1 updated `build-deep` and `build-fast` in the #836 permanent fallback table via card `astra3` (`oq-ce5ec0f87144b46641c6a598`, [#1024](https://github.com/j3w1/os/issues/1024)): Q7 A `"deep builds one Codex step, 6.3 high"` and Q10 A `"build-fast's backup Codex step 6.3 medium"`. `gpt-6.3-astra` routes require Pod `0.23.52+`. Revisit trigger: if Codex stops running out, or the 3x included-usage boost ends, re-run the `review-deep` and coordinator rows with the same method (benchmarks plus real usage).

## Scouts

<!-- rule:lean-delegation -->
<!-- BEGIN GENERATED SCOUT RECIPES -->
1. **Tier 0 (Zero-token CLI):** `git`, `gh`, `pod status --all --json`, `orca worktree ps` (never GitHub MCP).
2. **Tier 1 (Direct):** `<5` files and `<15 KB` total read → do directly in-seat.
3. **Tier 2 (Cheap Scout):** `>5` files, `>15 KB`, browser/phone payloads, `>=2` parallel checks, or `>=3` turns → dispatch `scout-fast` for CLI work or `scout` or `scout-deep` for browser work. Cap the digest at `<=2 KB`. Browser Scouts may sign in and fill forms within the task's scope.
4. **Tier 3 (Single right-sized profile):** Dispatch one bounded `build-fast`/`build-deep`/`ui-*`/`review-*` worker.

**UX-3 Scout Recipes:**
- *Codebase sweep:* `scout-fast` → return exact `file:line` table + `<=1.5 KB` summary.
- *Browser/UI inspect:* `scout` or `scout-deep` → [browser Scout routing](../browser/BROWSER.md#browser-scout-routing) → `browser_guide` → snapshot/DOM check → `<=1.5 KB` digest.
- *Multi-angle audit:* up to 4 parallel read-only Scouts (disjoint files/scopes) → synthesize once.
<!-- END GENERATED SCOUT RECIPES -->

## Pod Concurrency & Prompt-Cache Prefix Stability

- **Pod Concurrency:** Scouts `<=4` parallel · Reviewers `<=2` parallel · **1 Builder per worktree** (`worktree_busy`; 2nd Builder needs `--worktree new-child`).
- **Prompt-Cache Prefix Stability:** Keep static system, role, and tool prefixes immutable mid-session; append dynamic state cards (FF-2) and rule diffs strictly at the tail.
- **Replace-Not-Append Law:** When a rule changes, replace it in its single home (`docs/agents/MODEL-STRATEGY.md`, `docs/agents/ROLES.md`, `kit/templates/AGENTS.md`) instead of appending contradictory addenda.

## Rule Home Map

| Rule Domain | Single Authoritative Home |
|---|---|
| Host standing orders (`<=6336B`) | `kit/templates/AGENTS.md` → `/etc/om/AGENTS.md` |
| Model routing, Option A defaults, pools, Lean Delegation, Pareto escalation | `docs/agents/MODEL-STRATEGY.md` |
| Role ownership, decision authority, Analyst standard, Agent Map | `docs/agents/ROLES.md` |
| Owner-facing format | [Standing rules](ROLES.md#standing-rules) |
| Typed admin operations, confirmation cards, quota handover | `docs/run/ADMIN.md` |
| Release and cutover | `docs/run/MAINTAIN.md` |
