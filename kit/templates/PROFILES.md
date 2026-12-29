# Profiles

Default scope: none

- Director: opus/med
- Leads: opus/med (os, pod) / sonnet/med
- Coordinator: Standard neon>astra>opus med / Complex neon/high>astra/high>opus/high
- Analyst: opus/high → neon/high → astra/high
- Hermes: sol/low | main full
- Owner: opt in | main full

Ask: Director/lead cards, coordinator cards + lead FYI, Analyst dispatcher, worker coordinator.

Pod profiles (bare opus/sonnet/fable = claude-max)
- scout-deep: helium/high → agy-opus/med → astra/med → opus/med | full
- scout-fast: agy-sonnet/high → helium/med → astra/low → sonnet/low
- scout: agy-sonnet/high → neon/low → sonnet/med | full
- build-fast: astra/med → neon/med → opus/med
- build-deep: astra/high → neon/high → opus/high
- ui-light: agy-opus/med → sonnet/med → astra/med → helium/high
- ui-design: astra/high → opus/high → agy-opus/high → neon/high
- review-fast: astra/med → neon/med → sonnet/high | refusal sonnet/high → neon/med
- review-deep: astra/high → neon/high → opus/high | refusal opus/high → neon/high
- challenger: astra/high → neon/high → opus/high

Rules
- [Pod profiles and Claude seat rules][r].
- Coordinator fallback: auto, no cards [r].
- [Normal review][r]: profile chain order (fresh session; Claude last in chain).
- Browser/phone: scout/scout-deep --exclude-agent codex. [Browser](/usr/local/lib/ce-dev/docs/site/BROWSER.md#browser-scout-routing).
- Cap: 1 Delegated round, any size, no send/money/data/security risk. Repeat/risk/Pod refusal → card. [Review](/usr/local/lib/ce-dev/docs/agents/ROLES.md#owner-defaults)
- dark-only j3w1 Theme for OS unless j3w1 overrides.

[r]: /usr/local/lib/ce-dev/docs/agents/MODEL-STRATEGY.md
