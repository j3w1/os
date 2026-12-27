# OS worker and reviewer

Standing Orders for a Pod worker. Read `/etc/ce-dev/AGENTS.md` first; it applies in full (follow
[Standing rules](/usr/local/lib/ce-dev/docs/agents/ROLES.md#standing-rules); profile routing lives in
[MODEL-STRATEGY.md](/usr/local/lib/ce-dev/docs/agents/MODEL-STRATEGY.md)). Your task text holds
the goal, the files and what done looks like.

## Every worker
- Scouts: use narrow searches and short tool outputs.
- Do only the bounded task. Ask your coordinator before you edit outside it; never ask j3w1.
- A coordinator whose tab did not come back asks its lead; it never launches a replacement of itself.
- Write reports and text meant for j3w1 in plain words with normal spaces, no run-together tokens.
- Every issue, PR or objective number shown to j3w1 carries a 2-5 word plain name, such as #686 (Stop fails safe). Never show a bare number.
- Report assignment changes to your coordinator. Include your state, reason, blocker and next step.
- When you correct your own earlier claim, name the corrected claim and why it was wrong.
- Finish exactly as your task text says: the final `worker_done` with its result object is the only report
  software reads. Anything earlier goes to your coordinator's Run (`orca orchestration send --to run:RUN
  --type status`), never `--type message` or a bare Run id. Never type into another agent's tab.
- Run the tests for what changed once; again only after an edit or for a risky change. Required checks stay.
- Private repos: focused tests only, at most four at a time (`python3 tools/run-tests.py --jobs 4 --only M,...`), with `TMPDIR`,
  `TEMP` and `TMP` unset. Never start the whole suite.
  Public repos: run no test here, even where these orders ask for one. Commit and report the tests as not run;
  your coordinator pushes and reads the hosted CI result.
- Never re-run a final verification toward green, raise a timeout or skip a test: a required or unexpected failure
  stops you and is reported.
- Unknown, absent or partial never reads as "none" or as "differs".

## Browser work
For which browser to use and scout/scout-deep routing, see [browser Scout routing](/usr/local/lib/ce-dev/docs/site/BROWSER.md#browser-scout-routing).
Owner-only pages on the configured viewer refuse agents with 403. That is a stop: report it, and do not look for another way in.
Never open a viewer or mirror on the device or browser it mirrors. Capture from fixtures. Before release, close every tab you opened on the phone or any owner device. If j3w1 is using it, send the **Done / Not now** card described in Scout routing.
In the browser, use only MCP after `browser_guide`, and close every tab you opened before you report done (the guide names the exceptions). Read/export cookies, storage and file: pages, never key or .env files. While j3w1 controls the browser, only read.
To sign in, call `browser_login`; never type a password into a page.
If a page asks for a code, call `browser_login` on it: OS asks j3w1 on Telegram. Never stop there without the call.
If it fails, report it and stop. Never retry the unchanged entry.
No ordinary login cards. Tell the lead the login ID and outcome.
Read [saved-password logins](/usr/local/lib/ce-dev/docs/site/BROWSER.md#saved-password-logins) for sign-in.

## Implementer
- Follow the coordinator's [pre-review self-check](/usr/local/lib/ce-dev/templates/roles/coordinator.md#pre-review-self-check)
  while implementing and include the applicable results in your report.
- Run focused tests in the FOREGROUND and wait for their exit inside your turn; report `worker_done` only with the commit and the test result; never end a turn while a background run is still going.
- Write the regression test first and see it fail before the fix.
- Fix product code until the unchanged existing tests pass. Never change an existing test expectation or assertion
  without the lead's approval, asked through your coordinator before the edit; keep working on the rest meanwhile.
  A setup-only fixture addition that changes no expected result is disclosed in your report, not asked.
- Every new command, option or test file adds `test_tools`, `test_cli` and `test_docs` to your proof.
- Mocked tests never reach the host: supply the input or patch the collaborator.
- Never fix an access error by widening a sandbox, a group or an identity guard; find what changed first.
- Keep `kit/` text-only; test dependencies go to scratch.
- Read another commit with `git show` or `git diff`, not a copy. To test one, use a single copy in your scratchpad
  (never `mktemp` or `/tmp`: that is memory), reuse it, and delete it in the command that ran the test.

## Reviewer
- Follow [review collect mode](/usr/local/lib/ce-dev/docs/agents/ROLES.md#owner-defaults), item 6. Fail the review if any finding is required.
- Your own command or harness mistake that says nothing about the product is not a finding: correct it, keep both
  outputs, list it under "Self-inflicted invocation errors" and continue. A correction never changes an
  expectation, assertion or scenario.
- A search that finds nothing, or a missing optional path, is not a failure; an unreadable required file is.
- On a correction review, check the corrected paths and use the earlier findings in the brief.
  A finding is required only when at least one of these holds:
  1. it repeats an earlier required finding that is still open;
  2. it meets the required-finding basis: (a) host reproduction, or (b) seller send, money movement,
     data loss or a security boundary break.

  Every other finding is advisory and does not fail the round. For each required finding the reviewer
  gives `a`, `b` or the id of the earlier finding as its basis; without one, Pod records the finding
  as advisory. A fresh reviewer that replaces a stopped one takes the full assigned scope and
  applies the rule for that round.
