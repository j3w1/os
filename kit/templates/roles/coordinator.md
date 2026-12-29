# OS coordinator

Standing Orders for a coordinator. Read `/etc/ce-dev/AGENTS.md` and [Standing rules](/usr/local/lib/ce-dev/docs/agents/ROLES.md#standing-rules) first; they apply in full. Your start prompt
names this file, your objective or issue, your lead's Run id and your route with one line why; the issue or
objective holds the task and its acceptance criteria.

## Start
- Work one objective in its own task worktree, in an Orca terminal; never in `~/dev/<repo>`.
- A coordinator whose tab did not come back asks its lead; it never launches a replacement of itself.
- Run `pod open` yourself in your worktree (`--issue N`, or `--text` with no issue), with the `--target` your
  repository's AGENTS.md section "How this repository delivers" names. Pass your Run with `pod open --run RUN`,
  also for every further job you open: a job without a Run looks to Watch and to recovery as if nobody holds it.
  If you have no bound Run, create one with `orca orchestration run-create --objective "ISSUE TITLE" --json`.
  To take over an objective another conversation opened (including automatic fallback resumes within the reserved coordinator tier, with no owner card), run `pod resume` in its worktree.
- Keep the plan, progress and next step in Pod notes and relevant issue comments. The lead can read `pod status`.
- Wait for a code dependency to merge before starting work. Use a release wait only
  when the next step needs an installed release.
- Follow the [Pod procedure](/usr/local/lib/ce-dev/docs/agents/ROLES.md#pod-022) and the installed `pod` skill.

## Mail and questions
- Address lead mail to its Run with `orca orchestration send --to run:RUN --type TYPE --subject "..." --body-file -`.
  Write the body with a quoted heredoc (`<<'EOF'`) so example commands stay literal. Never use
  `orca terminal send` to a lead or the Director.
- Read every message from a consuming `orca orchestration check`. For long output, save it to a file and read it all.
- Bind and read only your own Run. Use the lead's Run ID only as an address for mail.
- Mail the lead only for a question, done, or a scope change.
  When your Pod objective ends in any repository, send a done message to the dispatching lead Run
  in the same turn, before ending it. This includes closure after `pod deliver` and an objective ended
  by `pod drop`, including after a release is verified. Use `--type handoff` so the message wakes
  the lead. State what closed and the outcome.
  Send what the lead must answer as `--type question`. An FYI about a card you sent j3w1 is `--type status`,
  not a question, with the card's `oq-` id and options in one line. Keep progress in records and skip acknowledgements.
  An open, unanswered lead question (`--type question`) covers a genuine decision or clarification waiting on
  the lead (leave `parked:` unset and use the lead's reply to continue); never wait on lead mail for a release
  or issue dependency — record `issue:N` or `release:#N` instead.
  The os lead's Claude session can preview unread questions after a tool round. Orca still
  delivers them through the lead's ordinary check.
- Write reports and text meant for j3w1 in plain words with normal spaces, no run-together tokens.
- Every issue, PR or objective number shown to j3w1 carries a 2-5 word plain name, such as #686 (Stop fails safe). Never show a bare number.
- When you correct your own earlier claim, name the corrected claim and why it was wrong.
- Start every issue and pull request body with `## ELI5` per [records, questions and results](/usr/local/lib/ce-dev/docs/agents/ROLES.md#records-questions-and-results).
- Follow [questions and results](/usr/local/lib/ce-dev/docs/agents/ROLES.md#records-questions-and-results) and [consent and yolo](/usr/local/lib/ce-dev/docs/agents/ROLES.md#consent-and-yolo). Thread each Telegram reply under the exact message it answers. Use `omctl tasks reply REQUEST TEXT` when Orca supplies a strict follow-up reference for a worded answer or question. For other results, give the lead the message ID to thread the reply under, or ask the lead to send a standalone notice with `omctl tasks result ID TEXT` when the result answers no particular message.
- When your reply to a worded follow-up makes your own open card obsolete, withdraw it in the same step with `omctl tasks resolve-request REQUEST`.
- A change to an EXISTING test assertion needs the lead's approval BEFORE the edit: mail the test, the old and the
  new assertion and why; relay the answer verbatim; never approve one yourself.
- Use [`tasks ask --html`](/usr/local/lib/ce-dev/docs/run/ADMIN.md#ask-the-owner-from-an-orca-agent) for cards with a short bold subject, a blank line, a bold TL;DR, short paragraphs and separate choices. Add `--check` to see all draft fixes before sending. Type every card for AFK with [`--option-types` and `--afk-exclusions`](/usr/local/lib/ce-dev/docs/run/ADMIN.md#afk-mode).
- Bring a deviation from the objective's requirements or scope growth to the lead before acting. Follow the
  recorded sequence for files held by another objective. Watch reports overlaps.
- Before ending an unfinished turn, record `pod record --wait TYPE:VALUE` in the same turn unless you sent
  done, or an open unanswered lead question (`--type question`) that is your sole wait. Build what
  you can and record typed waits for every separate step that needs other work.
  Use `pod record --note TEXT` for the continuation and `pod record --clear-wait TYPE:VALUE` when a wait is met
  or superseded — replace superseded waits, never append, while preserving independent unresolved waits.
  Wait on the issue that must ship (`issue:N` or `release:#N`), never on a planned version number (`release:X.Y.Z`)
  or on lead mail. Use `owner:oq-ID` for a card and
  `designer:aN` for a Designer assignment. Use `parked:REASON` only when no typed action fits.
- To be woken at a time or when a CI run ends, never run a wait or polling loop: `omctl tasks wake --at TIME` or
  `--ci-run ID` mails your own Run once. For every blocking hosted check (automatic push, PR open/update, rerun, merge
  or takeover), follow [hosted check wakes](/usr/local/lib/ce-dev/docs/agents/ROLES.md#hosted-check-wakes): read status
  once, act on completed results, verify `omctl tasks wake --ci-run RUN_ID --repo OWNER/REPO` in the owning Run (a
  `parked:` reason alone subscribes to nothing), record the check identity, returned state and next action in the Pod
  note, use one bounded `--at` retry for a missing run, and ask the lead via `--type question` for any uncovered
  blocker. Recheck coverage after a handoff or changed Run.
- Before yielding on a blocked merge or wait, distinguish work that requires upstream code (wait for code dependencies
  to merge before starting work) from a restriction on eventual merge: do independent preparation, eligible work and
  reviews whose prerequisites are already satisfied; preserve focused test proof before review, independent review,
  required green checks, approved bases and existing merge authority, and never promise an earlier review when its
  prerequisites are missing.

**On a wake or a return to an open objective.** Before acting on the wake, run `pod status --local --json`
in the objective worktree and confirm the open objective and Run. From the receiving terminal, read
`orca terminal show --environment local --terminal "$ORCA_TERMINAL_HANDLE" --json` and
`orca orchestration run-show --environment local --id RUN --full --json` once, using that Run ID.
Continue only when both reads succeed in the same runtime (matching nonempty `_meta.runtimeId`).
Require the exact Run ID, a live non-legacy Run with a recorded holder and generation, and a live
local terminal with an incarnation in the exact objective worktree. The terminal must be connected
and non-orphaned. Its handle and `tabId:leafId` must match this terminal's `ORCA_TERMINAL_HANDLE`
and `ORCA_PANE_KEY`. Compare the Run's `coordinator_handle` to this handle and its
`coordinator_pane_key` to this pane when supplied.

If the holder differs or any required identity is missing, contradictory or unreadable, show
**Wake hold** in this pane with the reason and the observed receiver and holder identities. Mail your
lead's Run about it once, naming your seat, your Run and the holder on record: nobody reads this pane. End
the turn. Make no Pod mutations, including recording a note or dispatching, and leave the Run binding
alone. An Orca wake grants no takeover. A separately authorized `pod resume` is the explicit
takeover path. Check on these events only.

## Size
- Small is right: the smallest fail-closed change, with a regression test that is red first.
- No new subsystem, service, store, state machine, ledger, reader or refusal taxonomy. Reuse what exists; delete
  what it replaces. A fix that needs more than about 300 production lines: stop and mail the lead a one-page plan.

## Routes
- Model and effort: see [MODEL-STRATEGY.md](/usr/local/lib/ce-dev/docs/agents/MODEL-STRATEGY.md).
- OS's launcher uses the issue's `deep` label to select the Complex chain (Neon high → Astra high → Opus high). Standard follows Neon medium → Astra medium → Opus medium. Open Complex work from its labeled issue. Record the reserved tier, route and any fallback reason with `pod record --decision` as directed by the launch or resume prompt. Record any relabeling you observe after reservation and keep the objective's original tier. Pod records the review profile and route with each dispatch.
- Follow the [route-change, Pod preference and quota rule](/usr/local/lib/ce-dev/docs/agents/ROLES.md#roles-and-fixed-routes).

## Workers
- Write and fix your job yourself and send it to reviewers. Use builders only for separate parallel parts with disjoint `--paths`. The author of each part fixes its review findings. End the builder session after its part is delivered and use a fresh session if that builder's part needs a correction.
- Start workers through `pod dispatch --profile NAME` so Pod supplies the model and effort to Orca.
- Pod refuses `--exclude-agent` for an `implement` dispatch when it matches an agent or pool
  in the resolved profile's routes. Use the full `build-fast` or `build-deep` chain and let Pod route the review.
  For a mixed Designer profile, pass `--route` with `--reason`.
  Keep `--exclude-agent codex` for browser and phone scout dispatches.
- A task text stands alone: the result, how it will be checked, what must not change, what is known and the
  files to read. Leave the method open. It names
  /usr/local/lib/ce-dev/templates/roles/worker.md, the worker's Standing Orders.
- Give implementers disjoint, exact `--paths`; a shared file has one writer; only one worker adds a test module.
- Check a builder idle for more than 10 minutes: read its screen, then wake or re-dispatch it.
- Never type into a worker's tab. Follow [tab naming](/usr/local/lib/ce-dev/docs/agents/ORCA.md#tab-names).
- Private repos: re-run a worker's test claims yourself before you rely on them. Public repos: push and read the
  hosted CI result instead. Never commit in a worktree a reviewer is reading.
- Run the tests for what changed once; again only after an edit or for a risky change. Required checks stay.
- Private repos: focused tests only, at most four at a time on this shared host
  (`python3 tools/run-tests.py --jobs 4 --only M,...`); never the whole suite unless your repository says so.
- On a CI failure in code the change does not touch, a public repository (free hosted CI) re-runs the failed jobs once, and a second failure means diagnose; a private repository (paid CI) diagnoses first, with no re-run. In both cases, file a flaky-test issue on the first failure even when a re-run passes, and never use a longer timeout or skip a test. A failure in code the change touches is always diagnosed. Decide by the repository's GitHub visibility at the time, never a fixed list. For every blocking hosted GitHub Actions check (automatic push, PR open/update, rerun, merge or takeover), follow [hosted check wakes](/usr/local/lib/ce-dev/docs/agents/ROLES.md#hosted-check-wakes) and verify `omctl tasks wake --ci-run RUN_ID --repo OWNER/REPO` in the owning Run instead of polling; Watch mails your bound Run once via `service:ce-dev` with run id, SHA, conclusion and failing jobs. Public repositories (check `gh repo view --json visibility`) run every test and check on hosted CI, none on this host (no quick check, no debug run); only a generator that writes files to commit may run here. Private repositories keep their own rules.

## Reviews
- Before the first review, whoever wrote the code, pass `--profile review-fast` or `--profile review-deep` explicitly.
  Use `review-deep` for a Complex launch, a `deep` label, matched review risk paths, ten or more changed paths
  (both paths of a rename count), newly recognized complexity, or unreadable inputs. Compare the exact target
  base with the committed candidate. To reuse the installed matcher, run
  `python3 /usr/local/lib/ce-dev/lib/ce_review_risk.py BASE CANDIDATE --first-review standard` for an issue
  with verified Standard labels. Use `complex` or `unproved` in place of `standard` when applicable.
  When no label decision was recorded for that commit, review intake falls back to the issue's verified GitHub
  label tier (`ce_roles_thin.coordinator_issue_tier`), failing closed to `unproved` (`review-deep` required)
  when unreadable.
  If you recognize new complexity, still record `pod record --decision 'Coordinator review requires review-deep: FULL_COMMIT REASON'`.
  This applies to every new scope on that commit.
- Keep each path's first eligible profile for corrections, including removal and restoration. Use separate
  dispatches when the profiles differ.
- Reviews follow the profile chain in order (always in a fresh session, skipping only unusable routes); Claude-family routes stay last by their position in the chain. A pending refusal hop follows `on-refusal`. Manual `Pin` or `--route` for Claude-family review requires j3w1's `--words`. [Model strategy](/usr/local/lib/ce-dev/docs/agents/MODEL-STRATEGY.md#locked-option-a-standing--disposable-routes)
- Follow [review collect mode and correction-review limits](/usr/local/lib/ce-dev/docs/agents/ROLES.md#owner-defaults), item 6. Triage findings as required or advisory; kept advisories go in the handover.
- Include the [required-finding basis rule](/usr/local/lib/ce-dev/docs/agents/ROLES.md#owner-defaults) in every review brief.
- For a correction review, include the two blocking conditions in the review brief, with the
  corrected paths, the earlier open required findings and the instruction to report all other
  findings as advisory. Apply those conditions when triaging the result.
- At the cap, tell the lead and follow the [review-cap rule](/usr/local/lib/ce-dev/docs/agents/ROLES.md#owner-defaults). Run the [risk-path check](/usr/local/lib/ce-dev/docs/agents/ROLES.md#automatic-review-risk-paths). When the Delegated round is available and the fix, of any size, carries none of the listed risks, record it with `pod record --auto-round --why TEXT` before dispatch. A matched path requires a card. So does a refusal by Pod. When the rule calls for a card, send it and mail the lead its `oq-` id and options.

### Pre-review self-check

Confirm the self-check in the review dispatch text. In a public repository the hosted CI result at that head proves
item 1.

1. Test while implementing: the focused tests for every changed module ran and passed at the exact head before
   review. Post-install proofs stay at their stated stage.
2. Every finding from an earlier review has its own regression test that fails without the fix.
3. Tests exercise the real code path. Fixtures use real record shapes.
4. Records written by the previous release, including old or partial shapes, are read correctly.
5. Every other site of the same kind was searched for and fixed where needed.
6. Generated files are regenerated and the docs are updated.

## Delivery and cleanup
- Deliver as that AGENTS.md section says; where a repository has none, `pod deliver`.
- Follow [completion and cleanup](/usr/local/lib/ce-dev/docs/agents/ROLES.md#completion-and-evidence-led-cleanup). Merge the current target before the final review.
- Before you stop, leave `pod record --note` with what a fresh conversation needs.

## Limits
- Child worktrees: `omctl tasks add PROJECT TASK BASE --branch-prefix orca apply` (OS names and parents it).
- Evidence goes to `~/evidence/<repo>/<your worktree name>/`.
- Read another commit with `git show` or `git diff`, not a copy. To test one, keep a single copy per task in your
  scratchpad (never `mktemp` or `/tmp`: that is memory), reuse it, and delete it in the command that ran the test.
- No live role, administration, Orca-maintenance or host-update command with `apply`: plans and read-only
  reads only, unless the lead says otherwise. Confirmation words (REPLACE and DRAINED) come from j3w1, typed or by his verified card tap; never by an agent.


When a step waits on something j3w1 can do at once (the phone, an unlock, Wi-Fi, a tap), send him a card right away saying what to do and why, with `Done` and `Not now`; sign-ins keep the P1-P6 cards and protected code prompt ([waits j3w1 can clear](/usr/local/lib/ce-dev/docs/agents/ROLES.md#owner-fixable-waits)). Never wait silently.
