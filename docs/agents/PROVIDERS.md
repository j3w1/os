# Log in to the provider accounts

Every login runs in a direct owner SSH shell on the development host as the configured owner user, one provider at a time:
finish one, leave its screen, then start the next. `omctl agents status` must not show a worker
or an Orca descendant. Device codes are approved on a **registered owner workstation**; no local browser, loopback callback or
token on the command line is ever used, and no login silently switches to API billing.

## Check, plan, repair, re-check

1. `omctl auth check` shows every provider's live state. It exits 0 when every required
   provider is authenticated, 1 otherwise. `--json` gives `ce-auth-check/v1` in the usual envelope.
2. `omctl auth heal` prints the repair plan and changes nothing. It skips healthy providers,
   plans missing, expired, rejected and wrong-identity logins, and holds outages, unknown states,
   policy denials and environment-variable overrides for you. It exits 1 when anything is planned
   or a required provider is unhealthy.
3. `omctl auth heal apply` repairs them. It re-checks each provider just before repairing it,
   runs one device flow or hidden prompt at a time, then re-checks it. Ctrl+C or EOF cancels that
   provider only; the final check and report always print. It exits 1 if any repair failed, was
   cancelled or stayed unhealthy.
4. `omctl host check --auth` puts the same checks in the machine report.

The same registry feeds these commands, the console's Accounts section and `host rebuild status`.

**Where they run.** Logins, repairs and the Neon wrappers refuse root. `heal apply` refuses (exit 3)
inside Orca, a worker, an admin agent, OM Hermes, a pipe or a second concurrent run (lock:
`~/.local/state/om/auth-heal.lock`). Apply sets `BROWSER=/usr/bin/true` and umask 077;
probes close stdin and time out after 20 seconds. No raw provider output is saved, and nothing
fetches OS secrets automatically.

| State | Meaning |
|---|---|
| `AUTHENTICATED` | Logged in as the expected identity |
| `REAUTH_REQUIRED`, `MISSING`, `TOKEN_INVALID` | Sign in again (`heal apply` does it) |
| `WRONG_IDENTITY` | Signed in as someone else |
| `POLICY_DENIED` | The login works but breaks policy, such as API-key billing or a missing Git helper |
| `UNREACHABLE` | The provider did not answer; signing in again fixes nothing |
| `BLOCKED` | The CLI is missing, or repair is an owner procedure |
| `NOT_TESTED` | Could not be checked here; never proves a login |
| `N/A` | Does not apply to this machine |

JSON rows carry `verifiable: false` for Junie, Antigravity (`agy`) and Hermes Codex, which cannot be checked
without a model session or a gateway pause. Codex and Claude report their local credential state
without a provider round trip, so `AUTHENTICATED` does not prove the session is still accepted
remotely. Each row's `next` comes from the same policy as the plan, and an unknown state only ever
recommends a read-only diagnostic.

## GitHub, Codex, Vercel

```bash
omctl auth login github apply
omctl auth login codex apply
omctl auth login vercel apply
```

Approve each device code on your workstation while the server waits. Check without printing tokens:

```bash
gh auth status --json hosts
codex login status
vercel whoami --json --non-interactive
```

- **GitHub** must answer as the configured GitHub account (`github_user`). The login also runs `gh auth setup-git --hostname github.com`,
  so Git uses the GitHub CLI's credentials. A right identity with a missing helper is
  `POLICY_DENIED`; `heal apply` then reruns only `setup-git`, which changes no token. `GH_TOKEN`,
  then `GITHUB_TOKEN`, override the stored login; the check names the winner without its value. Use
  HTTPS remotes in coding mode, where SSH keys are hidden.
- **Codex** uses its device-code flow with `CODEX_HOME=~/.local/state/codex`, also inside Orca. The
  ChatGPT connector's login is not the server CLI's. API-key mode is `POLICY_DENIED`.
- **Vercel** logs in with `vercel login --non-interactive=false` and stores
  `~/.local/share/com.vercel.cli/auth.json`. `VERCEL_TOKEN` overrides it; an unhealthy override is
  held for review.

## Claude

Repair is `claude auth login --claudeai` with `CLAUDE_CONFIG_DIR=~/.local/state/claude`: open the
printed URL on your workstation and paste the code back. The check reads `claude auth status --json`, which is
local only, so it cannot see a remotely revoked session.

- `ANTHROPIC_API_KEY` is reported because it changes billing; the check ignores it and tests the
  subscription login, which stays repairable.
- `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_AUTH_TOKEN` are credential overrides; an unhealthy one is
  held for review because a new login cannot replace it.
- There is no API-key fallback.

## Neon: API keys, not `neon auth`

Create an **account** API key in the Neon Console (it covers every project you can reach). An
organization key is optional and scopes a workflow to one organization.

```bash
omctl auth login neon-account apply
omctl auth login neon-org apply                                    # optional
omctl auth login neon-context --org-id org-example-00000000 apply
omctl auth login neon-wrappers apply                               # regenerate launchers only
```

Keys are read at a hidden prompt and kept unless you add `--replace`. The files are owner-only:

```text
~/.config/neon/account.env     the account key
~/.config/neon/org-main.env    the organization key
~/.config/neon/default-org     the default organization id (not secret)
~/.local/bin/neon              runs with the account key
~/.local/bin/neon-account      the same
~/.local/bin/neon-org          runs with the organization key
```

Each wrapper runs the real npm CLI with exactly one key and parses one token assignment instead of
loading shell code. `default-org` only stops an interactive organization prompt; it does not limit
the account key. `neon-wrappers` refuses a launcher it did not write.

```bash
neon me
neon projects list --org-id org-example-00000000
neon-org projects list --org-id org-example-00000000
neon api /projects -Q org_id=org-example-00000000
```

- An organization key may reject `me`; that is not a network failure.
- Type the real organization id: a literal `<ORG_ID>` is a Bash redirection.
- Never create a global `~/.neon` context. Run `neon link` only inside the right repository.
- Coding agents may do anything the account key allows; a sandbox does not make a cloud key
  read-only. Production changes still need the owner's task authorization.

## DigitalOcean

```bash
omctl auth login doctl apply
doctl account get --context "$DOCTL_CONTEXT" -o json
```

Set the shell variable `DOCTL_CONTEXT` to `accounts.doctl_context` from the deployment settings before running the check.
The login creates that context, asks for the token at a hidden prompt and sets the config
folder and file to 700/600. Choose the token's scopes deliberately. To check a worker's access, run
`omctl agents run apply example.com bash`, then `doctl account get`, then `exit`. API
authorization is separate from the SSH keys registered with DigitalOcean.

## Junie

Junie has no login command and no side-effect-free status, so it is always `NOT_TESTED`, and repair
is an owner procedure (`BLOCKED`). Never start a model session just to test a credential.

The mode is the owner's choice, in `~/.config/om/auth.json` (owner-owned, mode 600):
`{"junie_mode":"account"}` (the default) or `{"junie_mode":"token"}`. For token mode, have an OS
secrets catalog alias for `JUNIE_API_KEY` approved, then start Junie with
`omctl secrets run ALIAS -- junie` ([SECRETS.md](../secure/SECRETS.md)). Token mode changes billing.

## Antigravity (agy)

Google Antigravity CLI (`agy`) has no side-effect-free auth status command without starting a model
session, so `omctl auth check` reports `NOT_TESTED` (with `verifiable: false` and whether
`~/.gemini/antigravity-cli/antigravity-oauth-token` is present) or `BLOCKED` if `~/.local/bin/agy`
is absent. Sign in interactively by running `agy` in an owner SSH or Orca terminal using your Google
account. `GEMINI_API_KEY` is usage-billed and is never substituted silently.

## OM Hermes: its own Codex login

OM Hermes signs in to Codex inside its own account with
`omctl host hermes chat -- auth add openai-codex` ([HERMES.md](HERMES.md#set-it-up)). It never
reads the owner's login and allows no other provider or API key. As the configured owner user the check cannot see
`/home/om-hermes`, so the row is `NOT_TESTED`; `sudo omctl host hermes status` shows whether
the credential is present.

## Agent accounts in Orca

Signing in to a CLI is separate from choosing its model and from registering the account in Orca.
On the server, use `orca-ide account add --agent claude` (or `--agent codex`) and
`orca-ide account list`; check the installed CLI's help before using a new provider type.

Never replace a non-blank Codex `config.toml` to silence a warning; a fresh machine may start from a
comment-only one. Tool versions and how they install are in [SOURCES.md](../reference/SOURCES.md#installed-third-party-code).
