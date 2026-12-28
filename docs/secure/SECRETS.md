# Secrets discovery, writes and runtime injection

The secrets commands use a root-managed catalog and one machine identity for the five ordinary
Infisical domains. The owner, Hermes and authorized coding contexts can discover them live and
create, set or delete exact keys where the owner has granted Member and recorded that grant.
The [Password Manager](#password-manager) keeps its own local store and sync project. No ordinary
write rotates or revokes a provider credential, propagates a value, creates an alias or admits a
workload to runtime injection.

```bash
omctl secrets status                     # metadata only; connectivity reads NOT_TESTED
omctl secrets list <alias>
omctl secrets info <alias> <KEY>
omctl secrets get <alias> <KEY>          # owner-only provider alias; capture/pipe
omctl secrets run <alias> -- /usr/bin/true # a coding profile's reviewed variables, injected
omctl secrets tree --json                # ordinary domains, live metadata; never values
omctl secrets tree password-manager      # Password Manager accounts; never values
```

- **`status`, `list` and `info`** read nonsecret local catalog metadata only and never authenticate. On the
  Password Manager's reserved aliases, `list` and `info` ask the broker for account metadata from its local
  store, which reaches no vault.
- **`get`** returns exact UTF-8 bytes without an added newline, for private capture or a pipe, never
  displayed output, argv, logs or evidence. Owner and coding contexts read ordinary catalog aliases.
  Exact ordinary targets from `tree` also work: `omctl secrets get DOMAIN:ENVIRONMENT:/PATH/KEY`
  or `omctl secrets get --target REF`. Add `--field NOTE` for the exact Infisical comment or
  `--field TAGS` for its JSON tag list; the default is `VALUE`. A note or tags are private values too.
  The target's domain and environment must be recorded; no write grant is needed for a read.
  Provider-domain credentials, registry names, PAT and provider-prefixed key/token/secret/PAT names (Neon included),
  SSH/private-key names and raw or up to three nested base64/hex payload layers, the historical-exposure-review domain,
  protected admin aliases, held/nonadmitted/historical/retired bindings, owner-recovery, reserved bootstrap
  keys and native placements stay excluded from these new reads, even by a second alias or exact target.
  Existing owner-only admin alias reads keep their access. The broker checks the pinned peer, UID,
  NoNewPrivileges and cgroup before authentication; unknown contexts get nothing. The in-module alias guard
  also runs before catalog reads. An unconfined process in an owner session has owner authority; this is
  cooperative separation for trusted Orca with sudo. Password Manager fields follow their
  [own matrix](#who-may-call-what).
- **`run`** resolves exactly a coding profile's nonempty, reviewed variable-to-secret allowlist.
  - Before launching it refuses admin-audience aliases, which have no runtime allowlist; missing,
    held, native, historical or retired values; and collisions with inherited variables.
  - The environment keeps only HOME, USER, LOGNAME, LANG, LC_ALL, TERM, TZ and TMPDIR, with a fixed
    system PATH, then adds the admitted values. No shell or temporary .env file is used, and exec
    preserves the child's exit and signals.
  - An authorized child can print its own injected values; review its logging.
  - Core dumps are disabled before any authentication or retrieval. Network failures are sanitized
    and time-bounded, are never retried, and never launch a partially configured child.

## Who reaches what

There are no per-capability admission lists on placements or admin aliases. What a process reaches
depends on its kernel context alone:

| Context | Coding aliases | Admin aliases | Native placements |
|---|---|---|---|
| Owner contexts: the owner's login shell, and a CE ADMIN AGENT unit (OM Hermes's owner executor, `owner.exec`) | `get`, `run` | `get` | Not through these commands; the files are the owner's own |
| Coding contexts: Orca terminals and agents, and coding workers (CE CODING SANDBOX) | Ordinary `get`, reviewed `run` | Refused | Refused |
| The `om-hermes` account and ambiguous contexts | Refused | Refused | Refused |
| A typed executor step (`om-govx`) | Refused | Refused | Per step, from the credential service ([below](#what-each-family-needs)) |
| The OM Browser controller (CE BROWSER CONTROLLER) | Refused | Refused | Refused |
| The browser and its children (CE BROWSER) | Refused | Refused | Refused |

Trusted Orca's OS authority does not widen this API's ordinary alias audiences: it remains a coding
caller. Both `ORCA TRUSTED OWNER` (NNP clear) and `ORCA CONFINED — ACTIVATION PENDING` (old descendants,
NNP set) remain `orca_agent` for Password Manager operations. Neither gets the owner's direct Default
shortcut. Sudo can change local policy or stores, so caller separation is cooperative for trusted Orca.

The [Password Manager](#who-may-call-what) has its own table: the reserved aliases are not coding or
admin aliases, and there agents read and write values.

- **Use a value inside the command.** Hermes reads `owner.exec` output, so in it a value is used,
  never printed: `TOKEN="$(omctl secrets get ALIAS NAME)" some-cli …`, or
  `omctl secrets run ALIAS -- COMMAND` for a coding alias. OS redacts the output it keeps, but
  it cannot recognise every value: a command that prints one puts it in front of Hermes.
- **Showing a value to the owner.** When the owner asks to see one, `secrets.reveal`, a root step
  of the administrator, reads the value and sends it through the relay to the owner's Telegram DM.
  It never reaches Hermes or the operation record; the message stays until the owner deletes it.
  The value arrives exact and copyable: plain text with one `code` entity, sent without content
  protection (as are the documents `owner.file.send` delivers), checked against the copy Telegram returns. Password Manager names
  (`password-manager GITHUB_J3W1_PASSWORD`) work the same way, through the broker, with an optional
  history `entry`, and a reply to or quote of the message reaches Hermes only as a placeholder.

## Ordinary domains: discover, select, plan, apply

The [annotated Infisical tree](#infisical-secrets) is a dated snapshot. Start with the live tree:

```bash
omctl secrets tree
omctl secrets tree example dev --json
```

The human tree and `ce-vault-tree/v1` JSON carry the same metadata: domain, environment, empty
folders, keys, object ids and versions, exact targets, opaque `target_ref`, alias bindings (or
`unmapped`), class, admission, runtime variables, audience and the caller's available operations.
`source: live` and `observed_at` identify freshness; there is no cache. No value, value-derived
fingerprint, comment, tag or secret metadata is returned. `owner-recovery` is one excluded line;
reserved bootstrap keys are hidden, with only a count.

A result is partial, exits 1 and gives reasons when pagination, the 20-level depth limit, a rate
limit, a missing environment, denied project or unavailable service prevents a complete answer.
Older catalogs without recorded environments use the environments their aliases name and report
`environments_unrecorded`; writes remain refused. A failure in one domain leaves the others visible.
When the sign-in to Infisical itself failed, `sign_in` says so with the bare HTTP status, such as `failed (403)`, or
`failed (no answer)`. It is tried once per request.

Pick exactly one target form; none defaults to root, to `prod` or to another project:

- `example:dev:/om-fixtures/pes-148/EXAMPLE` is `DOMAIN:ENVIRONMENT:/PATH/KEY`.
- `--target REF` takes the opaque reference returned by tree or info.
- `ALIAS NAME` resolves an existing static alias's exact binding. `info ALIAS NAME` also shows its
  canonical target and reference without authenticating. A legacy unaddressable binding has a null
  reference; no path is renamed or guessed.

Caller-supplied project ids, ambiguous forms, unknown targets, `owner-recovery` and reserved
`INFISICAL_*`, `OM_SECRETS_*`, `VAULT_*`, `clientId` and `clientSecret` keys are refused before
authentication. Folder segments use letters, digits, dash and underscore, at most 64 characters,
starting with a letter or digit, at most 20 levels. Keys use letters, digits, underscore, dot and
dash, at most 255 characters, starting with a letter, digit or underscore. Existing keys outside
that grammar are shown as unaddressable.

```bash
omctl secrets create example:dev:/om-fixtures/pes-148/EXAMPLE --create-folders
omctl secrets create example:dev:/om-fixtures/pes-148/EXAMPLE --create-folders apply
omctl secrets set example:dev:/om-fixtures/pes-148/EXAMPLE --expect-version 1
omctl secrets set example:dev:/om-fixtures/pes-148/EXAMPLE --expect-version 1 --stdin apply
omctl secrets delete example:dev:/om-fixtures/pes-148/EXAMPLE --expect-version 2
omctl secrets delete example:dev:/om-fixtures/pes-148/EXAMPLE --expect-version 2 apply
```

Without `apply`, writes show a live plan and read no input value. `create` refuses an existing key
and only creates missing folders with `--create-folders`; `set` refuses an absent key and patches
only its value, privately checking that comments, tags and metadata remain equal. `delete` removes
exactly one key; there is no wildcard, recursive or folder deletion. Plan output includes caller
authority, existence/version, expected-version match, missing folders, recovery room and blocking
journal entries; a refusal is a fixed code and message. `--expect-version 0` means absent, and
create accepts no other expected version. Omit an expected version only when the current value's
version is not part of the instruction.

With `apply`, create and set take exact UTF-8 bytes from `--stdin`, including any final newline,
or ask twice at a hidden terminal prompt. Without a terminal or `--stdin` they refuse. Agents pipe
an approved source directly into `omctl secrets create TARGET --stdin apply` or
`omctl secrets set TARGET --stdin apply`; they never put a value in argv, a URL, model output,
a temporary file or evidence. Hermes uses the `secrets.input` row for an owner-typed value and
pipes approved sources within `owner.exec` for other writes ([ADMIN.md](../run/ADMIN.md#typed-operations-and-admin_run)).
A value is nonempty UTF-8 without NUL, at most 64 KiB. OS uses the Password Manager's exact-value
encoding when Infisical would trim or expand it, and decodes it on `get`, `run` and reveal too.
A malformed encoding is refused. `tree` without arguments now means the ordinary domains;
Password Manager forms explicitly name `password-manager` or `password-manager-dev`.

Find ordinary secrets with `omctl secrets tree --json` (live metadata; the annotated tree is a snapshot). Select
its exact DOMAIN:ENVIRONMENT:/PATH/KEY or `--target` reference, or an existing ALIAS NAME; never guess a
project, environment or path. In a domain with an owner-made Member grant recorded in the catalog, `omctl
secrets create TARGET` refuses an existing key, `set TARGET` requires one, and `delete TARGET` removes one
key. Without `apply` each shows a plan; with `apply`, pipe an approved source directly to create/set with
`--stdin` (exact bytes, including the newline), never a value in argv, output, logs or evidence. Use
`--create-folders` on create only when required; pin a known version with `--expect-version N`. Raw ordinary
get reads an eligible exact target or alias privately; run keeps its reviewed allowlists. An unknown write is
never replayed: inspect tree/recovery and the native outcome, then explicitly use `--acknowledge-unknown` on a new write. `omctl
secrets recover --json` lists 30-day recovery items; the owner or an admitted recovery caller restores them
with `omctl secrets recover ITEM apply`. No write creates an alias or runtime admission; delete does not
revoke the provider credential or remove other copies. Owner-recovery and bootstrap keys stay excluded. See
`<home>/dev/os/docs/secure/SECRETS.md` for the caller matrix and limits.

### Ordinary caller matrix

| Kernel-classified caller | Tree, plan, recovery metadata | Create, set, delete in recorded writable domains | Restore | Early purge | Raw get |
|---|---|---|---|---|---|
| Owner's login shell | Yes | Yes | Yes | Yes | Ordinary exact targets and existing catalog aliases |
| CE ADMIN AGENT (`owner.exec`, admin agents) | Yes | Yes | Yes | No | Ordinary exact targets and existing catalog aliases |
| Hermes typed rows | Yes | Yes | Yes | No | Broker admits reads, but no typed read row exists; use `owner.exec`. `secrets.reveal` sends to the owner |
| Orca terminals/agents and coding workers | Yes | Yes | Yes | No | Eligible ordinary exact targets and coding aliases |
| Controller/owner UI, relay, bare om-hermes account, browser/children, typed executor steps, ambiguous contexts | No | No | No | No | No |

The broker decides from the pinned peer, uid, cgroup and NoNewPrivileges. A request's label never
grants authority. Write receipts remain value-free: the broker compares privately and reports equality.
Use an explicit private `get` for a value, note or tags. The same-UID owner-authority limits described above
still apply.

### Ordinary write journal and recovery

Ordinary writes and Password Manager writes share one local lock. OS reads the version again
immediately before writing, compares an optional expected version, reads back exact decoded bytes
privately and detects version jumps afterwards. Infisical has no compare-and-swap here: a remote
edit in the narrow read/write window can still be overwritten. Set also compares metadata privately.

Before overwrite or delete, OS durably saves the exact stored form and private metadata in the
root-only `vault-recovery.json` under `/var/lib/om-secrets-broker`. It is not encrypted at rest:
root can read it, with the bootstrap's protection. Recovery retains each item for 30 days; expired
items are purged on the next ordinary write. At 32 MiB or 5000 items, a write needing more recovery
room refuses before changing the vault. This local mechanism does not depend on paid Infisical
history or deleted-secret restoration. Its behavior still needs live fixture verification.

```bash
omctl secrets recover --json
omctl secrets recover example --json
omctl secrets recover v0123456789abcdef          # plan only, recorded item id
omctl secrets recover v0123456789abcdef apply    # any ordinary writer restores
omctl secrets recover purge v0123456789abcdef apply  # owner login shell only
```

Restore writes to the item's original target: create if absent, set if present, retaining the
current value first when overwriting. It is journaled under the same contract. Deleting a vault
object does not revoke or rotate its provider credential or remove copies elsewhere. Fixture
cleanup must verify the recorded object identity before deleting anything; folders remain.

`vault-journal.json` retains every open entry and the newest 1000 settled entries, without values
or fingerprints: principal/context, target, operation, instruction label, timestamps, versions and
outcome. A pending entry left by interruption, a lost or invalid write answer, a 5xx or failed
readback blocks that target. A failure saving the post-write journal or recovery state is also
unknown; OS keeps the recovery copy and a blocking pending/unknown intent. A lost or malformed
broker answer after dispatch is unknown to the caller, including a timeout; it must inspect
before submitting a new acknowledged write. `tree` shows unresolved entries; `recover` lists recovery
metadata.
A 4xx or 429 is definite non-application of that request. If an earlier folder creation already
succeeded, a later failure leaves the overall operation unknown. An unknown write is never replayed.
Inspect its live
metadata, recovery and native outcome first, then deliberately submit a new write with
`--acknowledge-unknown`; Hermes also resolves its unknown administrator operation before a new
one. An acknowledged create can use that flag too. CLI refusals exit 3; an unknown write outcome
exits 4. No journal, status, result, error or OS log may contain the value.

### Ordinary Member grants and API policy

The owner chose all five ordinary projects for Member. Their domains are the configured
`secrets.main_project` (for example, `example`) and four fixed names, `j3w1`, `providers`,
`infrastructure-runtime` and `historical-exposure-review`. The owner makes and reads back those
grants in Infisical from an independent device, with organization role No Access and no
`owner-recovery` membership. Only then record each project's observed environments and writable
status in [catalog schema 5](#catalog-schema-5); a missing recorded grant refuses before authentication.
A documented choice is not evidence that the live grant has been made.

Member is broader than secret CRUD: it can also change project settings, environments and
identities. Record the owner's observed UI permissions for each granted project; do not infer
those live grants from a passing mocked test. Anyone who reads the root-only bootstrap holds
Member on every granted project. Authorized coding contexts can overwrite or delete any key in
a granted domain; the local recovery copy is the safety net. The broker's call allowlist is OS's
policy, and on ordinary projects it makes only:

| Method and path | Purpose |
|---|---|
| `POST /api/v1/auth/universal-auth/login` | Existing machine bootstrap login |
| `GET /api/v2/folders` | Folder discovery/existence |
| `POST /api/v2/folders` | Missing folders, only with create-folders |
| `GET /api/v4/secrets` | Shared key metadata, values disabled |
| `GET /api/v4/secrets/{key}` | Private get, old-value and readback reads |
| `POST /api/v4/secrets/{key}` | Create only |
| `PATCH /api/v4/secrets/{key}` | Existing value only |
| `DELETE /api/v4/secrets/{key}` | One key only |

The owner’s 2026-10-17 readback of the platform’s built-in Member role also showed secret
imports, dynamic-secret root credentials and leases, native integrations, webhooks, service
tokens and secret syncs (including trigger,
import-from-destination and remove-from-destination), plus machine-identity and environment
management, adding users and Settings Modify. These permissions exceed OS’s ordinary-secret operations.
The UI noted that folder-level access can override roles; those grants were not audited in
that readback. OS’s broker allowlist remains the operation policy regardless of that broader
provider role. Neither the role observation nor a successful fixture proves unobserved
folder-level access.

Secret calls use shared type, reads disable reference expansion and imports. No ordinary call
changes members, identities, roles, environments, settings, integrations, webhooks, imports or
syncs; OS never deletes a folder. No write changes a runtime map or alias: a new key is `unmapped`
and cannot be injected by `run` until a reviewed `secrets configure` admits that workload.

## Configuration contract

**The broker.** The installed socket broker is the only process that authenticates or fetches
values, and the only one that opens the Password Manager's store. One exception: the root
`secrets.reveal` step fetches the one catalog value the owner asked to see and hands it straight to
the relay for the owner's DM. A Password Manager reveal and every `secrets.pm.*` row ask the broker,
as the caller `hermes`.
- Its bootstrap is root:root 0600; unprivileged owner, Orca, worker and Hermes processes cannot read it.
  Trusted Orca can become root, which bypasses that local custody; the independent owner-recovery
  domain remains outside this machine identity.
  The root-managed catalog holds metadata only.
- One bounded request names an operation and a catalog alias and name; callers cannot supply
  unregistered project ids, authentication or commands. Ordinary `vault.*` requests accept only
  validated exact targets in the domain registry; it never executes a caller command as root.
- It validates the kernel connection and each message's sender credentials, pins the original peer
  with Linux `SO_PEERPIDFD` (unsupported kernels refuse), and rechecks UID, cgroup, NoNewPrivileges
  and the peer's lifetime before fetching and before replying. Admission and runtime bindings are
  enforced on the server side.
- The Hermes account and ambiguous contexts are refused. `get` serves owner contexts and recognized Orca/coding
  workers; new ordinary reads exclude protected credentials. Admin alias reads remain owner-only. `runtime` keeps
  coding aliases and reviewed allowlists. An owner context must have
  NoNewPrivileges clear, as does trusted Orca; confined coding workers and the OM Browser controller
  have it set. Old Orca descendants keep their confined agent principal while activation is pending. Native placements are
  not addressable through the broker at all.
- The `pm.*` operations reach the Password Manager's local store, through its two reserved aliases
  and the account paths they validate; only adoption and sync reach the `password-manager` project
  ([who may call what](#who-may-call-what)). A failure answer is `{"ok":false}`; a `pm.*` failure
  may add one nonsecret `code` (for example `conflict`, `ambiguous`, `absent`, `rate_limited`,
  `refused`, `confirmation_required`, `store_corrupt`, `clock_unsynchronized`: the clock is not
  synchronized, so OS gives no TOTP code and nothing was read), which the CLI turns into a fixed
  message. Request and answer bounds are in [exact values and limits](#exact-values-and-limits).
- Its unit has one private state folder, `/var/lib/om-secrets-broker` (root, 0700), for the
  Password Manager's store, audit and shared write lock, its journal and record cache, and the
  ordinary domains' separate vault-journal.json and vault-recovery.json, and the separate bounded
  `window-fence.json` certificate permit record (root 0600) and its `window.lock`. It also
  holds the groups `om-admin` and `om-browser-auth`, to reach the Telegram relay
  ([sockets and groups](#the-brokers-sockets-and-groups)); every other confinement setting is
  unchanged.

**Configure.** Plan, then apply:

```bash
sudo omctl secrets configure /root/private-vault-bundle.json
sudo omctl secrets configure /root/private-vault-bundle.json apply
```

The input is root-owned 0600 JSON holding `catalog` and `bootstrap`. The plan prints only change
booleans and alias names. Apply serializes changes with a protected lock, keeps the previous
catalog, verifies the exact readback, and starts only the new broker socket. Different existing
authentication is refused. An interrupted transaction leaves `.configure.pending`: reconcile its
actual state before any retry. No secret bytes belong in arguments or in this repository. The
release installs the units inactive through normal generated-file handling, which restarts neither
Orca nor Hermes.

**The bootstrap** is exactly a `clientId` / `clientSecret` JSON object, read privately for
Universal Auth over verified HTTPS: no redirects, ambient proxies, CLI credentials, persistent
session-token cache or child authentication inheritance. Retrieval uses the v4 API with shared type,
literal expansion and imports disabled, and the exact environment, path and key. Names, paths, the
schema, duplicate keys and reserved authentication variables are checked. Bootstrap and vault access
are not installation tasks of the read-only commands.

### Catalog schema 2

- Required: `schema_version`, `endpoint`, `aliases`, `domains` (the five ordinary domain-to-project
  bindings) and `owner_recovery_project_id`. Every binding must match that approved domain map, and
  the recovery ID cannot appear in it.
- Optional nonsecret `organization_id` and `machine_identity_id` record the reviewed account
  binding; missing identity metadata is reported as unknown, never inferred. Authentication and
  token expiry stay untested or unknown in metadata-only status.
- `endpoint` is an explicitly reviewed Infisical Cloud HTTPS regional origin.
- Each alias holds `secrets` and `runtime` maps. Each secret binds `domain`, `project_id`,
  `environment`, `path`, `key`, `class`, `admitted`, `purpose`, `owner` (the value of `linux_user`), `logical_id` and
  `recovery`. Optional `consumers` and `placements` are lists of reviewed nonsecret references;
  `source_reference` and `source_observed_utc` describe where a source came from and how fresh it is.
  Aliases may share exact bindings. Fields hold metadata only; values never belong in this file or
  repository.
- Each runtime map binds an environment variable to a secret in the same alias. Admission is
  explicit, and false for held records.
- Generate exact bindings from a separately approved batch manifest, review their capabilities and
  verify project IDs against domain ownership. No fallback, expansion, imported secrets or
  personal-secret precedence is allowed.

### Catalog schema 3

`"schema_version": 3` keeps every schema 2 rule and adds audiences; a catalog may be either schema.

- An alias without `audience` serves coding contexts.
- An `"audience": "admin"` alias needs an empty `runtime` map and `admin-executor` in every
  binding's `consumers`, and carries no capability list (a `capabilities` key is refused). No coding
  alias may name that consumer or bind the same vault target, and the owner-recovery project ID may
  appear nowhere in an admin alias, dashed or compact. `get` serves admin aliases in owner contexts
  only; `run` and every coding context refuse them before authentication.
- Optional top-level `native_placements` maps an id (`^[a-z][a-z0-9-]{0,47}$`) to a file owned by
  the configured owner user. The admin executor may use the file where it is:
  - `kind` `gh-hosts` (only `<home>/.config/gh/hosts.yml`) or `ssh-key` (only a
    `<home>/.ssh/id_*` private key, with its `SHA256:` `fingerprint`);
  - `owner` set to the value of `linux_user`, class `NATIVE_NONEXPORTABLE`, `purpose`, `logical_id`,
    `consumers` including `admin-executor`, and optional source metadata, with no capability list;
  - a plain absolute path with no `.`, `..`, empty or unusual components. Any component containing
    workstation identity directories, age identities and age folders, OS's own credentials (the vault bootstrap, the Hermes
    deploy key and bot token, `/etc/om/telegram/`) and `~/.orca` are refused.
- The alias name `native` is reserved: `omctl secrets list native` and
  `omctl secrets info native ID` print placement metadata. `list` and `info` on an admin alias
  add its audience, and `status` lists admin aliases and counts placements. None of them
  authenticates or reads a placement.
- The 4.0.0 release removes the retired `admitted_capabilities` from placements and `capabilities`
  from admin aliases in place, keeping the bootstrap.

`om_secrets.admit(catalog, capability_id, credential_id)` is how the administrator's credential
service uses either. It is a pure function with no IO, which the root credential service calls
before it opens anything. `credential_id` is a placement id or the `ALIAS/NAME` of an admin binding.
It returns a copy of that placement or binding when it is the owner's, of an admissible class and
names `admin-executor`, and refuses unknown ids, coding aliases and held bindings. Which row uses
which credential is the capability table's `audience`, not a list kept in the catalog. The service
delivers native placements only; an admin vault binding reaches an owner context through `get`.
It still opens a placement without following links and checks its owner, mode and shape when it
uses it. Coding contexts gain nothing: native placements are never exported, copied into the vault,
or served by `get`, `run` or `runtime`.

### Catalog schema 4

`"schema_version": 4` keeps every schema 3 rule and adds an optional top-level `password_manager`
binding; a catalog may be any of the three schemas, and schemas 2 and 3 behave exactly as before.

```json
"password_manager": {"project_id": "<the password-manager project UUID>", "environments": ["prod", "dev"]}
```

- `environments` is `["prod"]` or `["prod", "dev"]`. The project must differ from every `domains`
  binding and from `owner_recovery_project_id`, so no static binding can reach it.
- The alias names `password-manager` (prod) and `password-manager-dev` (dev, only when listed) are
  reserved in every schema: a static alias with either name is refused.
- `omctl secrets status` adds the binding (project, environments, aliases) for a schema 4
  catalog, with no authentication.
- Set or change it with `sudo omctl secrets password-manager PROJECT_ID [--with-dev]`, then the
  same with `apply`. It goes through the configure transaction: lock, previous catalog kept, exact
  readback, bootstrap unchanged. A full bundle through `secrets configure` may carry schema 4 too.

### Catalog schema 5

`"schema_version": 5` preserves schemas 2–4 and adds optional `domain_access`. Each key is one of
`domains`, never `owner-recovery`; each value has `environments` (1–8 unique lowercase slugs),
`writable` (boolean), and optional nonsecret `reference` (at most 256 characters).

```bash
sudo omctl secrets domain example --environments dev,staging,prod --writable yes
sudo omctl secrets domain example --environments dev,staging,prod --writable yes apply
```

Use only the environments and grants actually read back from Infisical; the example is not a live
grant. An optional `--reference TEXT` identifies that readback. This migrates the catalog through
the configure transaction, with its lock, previous catalog and exact readback; bootstrap, aliases,
runtime maps, native placements and Password Manager binding are preserved. A full configure
bundle may carry schema 5. Recording a grant does not make it in Infisical. Schemas 2–4 still load,
but have no ordinary write grants. `status` reports the recorded grants without authenticating.

### Owner recovery

`owner-recovery` is never a machine domain or alias. The owner uses a separate human session on an
independent owner device. The machine organization role must be No Access, with no ability to
self-enroll or grant access. Ordinary project writes require the owner-made Member grants and
schema-5 records described above; `password-manager` has its separate Member binding
([below](#member-is-broad-the-broker-is-the-policy)). Owner-recovery material (private owner SSH,
recovery and age identities, and confinement-bypass credentials) never transits dev, and is never
an admin binding or a native placement.

### Workstation SSH encrypted recovery

The workstation migration requires an independent owner recovery path **before generating any
live migration SSH identity**. Ordinary `omctl secrets create`, `set`, `get` and runtime
injection cannot deposit or retrieve owner recovery. Keep the machine organization role **No
Access**, with no owner-recovery membership, self-enrollment or grant. A scoped authorization to
copy an encrypted payload grants no access to the recovery project.

Check the organization, recovery project and excluded machine identity against the current catalog.
Verify the public recovery recipient from the approved configuration and confirm the matching identity
on an independent owner device. Local configuration alone cannot prove remote roles or owner access.
No final migration destination is selected here. Those missing facts block live acceptance;
do not repair the block by granting dev access or importing an age identity to dev.

**Bounded owner procedure.** On an independent owner Windows device, sign in to the configured
Infisical Cloud origin as the owner, completing any human MFA there. Verify the organization and
owner-recovery project IDs, current environment slug and exact folder. Read back the dev machine's
No Access organization role and absence of recovery membership/self-grant privileges. Select an
exact, unused recovery key and record only its nonsecret location. Preserve all existing keys;
the annotated tree’s historical SSH locations are context, never new deposit targets.

On that owner device, derive the public recipient from the existing recovery identity:

```powershell
age-keygen -y $OwnerIdentityPath
```

Compare it with the configured candidate through the owner's independent record. Keep the identity
on that device; do not paste it into chat, a command argument, a repository or evidence. If the
recipient differs or its independent custody cannot be established, stop and report the mismatch.
Return only the verified public recipient and exact target metadata through the coordinator.

The offline helpers require Python 3 with `cryptography`, and native `age`/`age-keygen`, already
installed on the relevant device. They install nothing. They currently support existing,
unpassphrased Ed25519 OpenSSH private identities only. A passphrase-protected or other key is a
hold for another reviewed mechanism: never remove its passphrase or stage an unlocked copy to
make this helper accept it. The default `user` source stays in its origin user's `.ssh` folder,
directly or within at most four existing subfolders. Each subfolder name is 1–64 ASCII letters,
digits, hyphens or underscores, beginning with a letter or digit. The filename is `id_ed25519`
or `id_ed25519_SUFFIX` with letters, digits, hyphens or underscores in the suffix. For example,
an existing workstation identity might be at `C:\Users\example\.ssh\laptop-2-dev\id_ed25519`. Never rename it
or copy its plaintext to make a validator accept it. Inputs must be absolute paths, without dot
traversal or ambiguous Win32 names. The origin hostname must be one lowercase DNS label and match the workstation that owns the key. No key generation is implemented.

On Windows the helper obtains the current process user's profile through native
[`SHGetKnownFolderPath`](https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/nf-shlobj_core-shgetknownfolderpath),
not `HOME` or `USERPROFILE`. Private files must be owned by that user's SID, with a nonempty
DACL containing only understood effective allow entries for that user, SYSTEM and Administrators.
Broad, null or unsupported ACLs refuse before key bytes are read. The helper reads the ACL and
normalized final path from the same native file handle, without write/delete sharing, and checks
the single-file/link rules before reading. It changes no ACLs or privileges and uses no shell.
If these native facts are unavailable, stop; environment overrides supply no fallback.

Create a nonsecret metadata JSON file outside the repository using all and only these fields.
Replace the placeholders with the owner's actual readback; placeholders intentionally fail
validation. File content and a Windows platform check are not proof of owner authority or of an
independent physical device.

```json
{
  "schema": "ce-workstation-ssh-recovery-target/v1",
  "endpoint": "https://app.infisical.com",
  "organization_id": "<owner-verified-organization-uuid>",
  "project_id": "<owner-verified-recovery-project-uuid>",
  "project_name": "owner-recovery",
  "environment": "<owner-verified-environment>",
  "path": "<owner-verified-existing-folder>",
  "key": "<owner-verified-unused-key>",
  "recipient": "<independently-verified-age1-recipient>",
  "origin": "<origin-hostname>",
  "purpose": "<public-key-purpose>"
}
```

Retain the source SSH public fingerprint independently (`ssh-keygen -lf PATH.pub -E sha256` reads
only the public key). For an already existing identity on its origin Windows workstation:

```powershell
.\machines\windows\Protect-WorkstationSSHRecovery.ps1 -PrivateKey $OriginSSHKeyPath `
  -Metadata $MetadataPath -Fingerprint $PublicFingerprint -Out $NewEnvelopePath
# Review the plan; the same command with -Apply writes a new encrypted envelope.
```

**Windows machine host key: explicit opt-in.** `-SourceKind windows-host` accepts only the
existing `ssh_host_ed25519_key` directly inside the native ProgramData `ssh` directory, normally
`C:\ProgramData\ssh\ssh_host_ed25519_key`. It resolves ProgramData through its fixed native
known-folder ID; a caller's `ProgramData` environment value is ignored. It requires a local
drive, an elevated administrator, SYSTEM or Administrators ownership, and a nonempty DACL
containing only effective allow entries for SYSTEM and Administrators. An ordinary user's
identity or ownership is not sufficient for host mode. Other platforms, locations, filenames,
subfolders and unknown ACL/native facts refuse. These principals and the host-key location follow
[Windows OpenSSH's security rules](https://github.com/PowerShell/Win32-OpenSSH/wiki/Security-protection-of-various-files-in-Win32-OpenSSH).
The helper neither discovers keys nor changes service configuration:

```powershell
.\machines\windows\Protect-WorkstationSSHRecovery.ps1 -SourceKind windows-host `
  -PrivateKey $ExistingNativeHostKeyPath -Metadata $HostMetadataPath `
  -Fingerprint $IndependentHostFingerprint -Out $NewHostEnvelopePath
# Elevated origin workstation; add -Apply only to write the reviewed new ciphertext.
```

Use a distinct owner-verified unused destination and purpose for each host or user key. The
same origin and independently retained fingerprint checks apply to both kinds. Host mode is
available only for `protect` (Python: `--source-kind windows-host`); the default remains `user`.
The envelope and owner-verification formats are unchanged. This option authorizes no host-key
initialization or sshd start: establish the independent recovery boundary before any authorized
new key generation, then deposit, read back and verify its encrypted recovery before first use.

For an origin identity on dev, use the same core locally:

```bash
python3 tools/workstation-key-recovery.py protect --private-key "$origin_ssh_key_path" \
  --metadata "$metadata_path" --fingerprint "$public_fingerprint" --out "$new_envelope_path"
# End the command with apply only to write the reviewed new encrypted envelope.
```

The envelope binds public metadata and the SSH public key to one age X25519 ciphertext. Its
encrypted inner payload repeats that binding. Only encrypted bytes may leave the origin. Retain
the printed whole-envelope SHA-256 and public fingerprint independently before transport.
`inspect --metadata FILE --fingerprint FINGERPRINT --envelope FILE --sha256 HASH` checks that
binding and ciphertext size/hash without a recovery identity. It does not prove decryption.
All helper subcommands use `python3 tools/workstation-key-recovery.py` (Windows: `python`).
Both Windows entrypoints and the native test harness resolve `python` as an Application and use
the first executable in the process's PATH order, as reported by
[`Get-Command`](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/get-command).
Additional installations or Store aliases never become a joined command name. A missing executable
or a failed startup stops the command; it does not try another installation, edit PATH or install Python.

**Deposit remains an owner operation.** In the independent authenticated Infisical UI, create the
exact unused key in the verified project/environment/folder with the complete encrypted envelope
JSON as its value. Do not paste a private key, use an upsert, replace an existing value, create
unreviewed folders, or change roles. If existence is conflicting or a submission result is
uncertain, inspect that exact object's metadata and ciphertext first; never automatically retry.
Readback must preserve the envelope's exact UTF-8 bytes (no added newline). Record the actual
object ID/version and nonsecret target metadata.

`prepare-deposit --metadata FILE --fingerprint FINGERPRINT --envelope FILE --sha256 HASH
--out NEWFILE` prepares a plan; ending the command with `apply` writes a request artifact containing ciphertext only.
It describes `POST /api/v4/secrets/{key}`, explicit project/environment/path, shared type and
`skipMultilineEncoding: true`. It submits nothing and has no credentials or login flow. The
[current Create API](https://infisical.com/docs/api-reference/endpoints/secrets/create) supplies
that request shape; the [current API authentication guide](https://infisical.com/docs/api-reference/overview/authentication)
documents machine identity authentication. That does not establish a human API credential for
this recovery project. No owner API/CLI deposit session has been verified here; do not use the dev
bootstrap, create a replacement identity or assume a CLI `set` is create-only.

**Readback and decryption.** On the independent owner device, obtain only the deposited encrypted
envelope through the owner's authenticated UI and save its exact bytes to a new file. Compare
its whole-envelope SHA-256 with the independently retained source digest, then run:

```powershell
.\machines\windows\Restore-WorkstationSSHRecovery.ps1 -Envelope $ReadbackEnvelopePath `
  -Metadata $MetadataPath -Fingerprint $PublicFingerprint -SHA256 $EnvelopeSHA256 `
  -Identity $OwnerIdentityPath
# Review the plan; the same command with -Apply performs in-memory verification only.
```

Despite its compatible recovery-oriented name, this entrypoint verifies recovery only: it never
installs or exports a private key. It admits exactly one native age identity through the guarded
private-file read, then passes those same immutable bytes to both `age-keygen -y` and
`age --decrypt --identity -` through stdin. Neither consumer reopens the identity pathname;
later replacement, ACL changes or added identities cannot change their input. The decrypt command
reads only ciphertext from a new exclusive temporary `.age` file, removed after the child ends.
Cleanup checks that the file is still the same regular file with one link; changed paths or
cleanup failures refuse and retain the temporary ciphertext for inspection, without recursive
deletion. No plaintext identity is staged. These stdin modes follow the
[age command](https://github.com/FiloSottile/age/blob/main/cmd/age/age.go) and
[age-keygen command](https://github.com/FiloSottile/age/blob/main/cmd/age-keygen/keygen.go).
It checks the derived age recipient, compares the authenticated inner metadata, derives the
SSH public key with `cryptography` and compares its fingerprint with the independent pin.
It writes no plaintext file and prints no
private key, identity, token or child diagnostics. Linux verification refuses before reading a
recovery identity. Python memory is not securely erased; native Windows ACL, paging and crash
behavior still need owner-device acceptance. Keep the original SSH folder's permissions intact.

Complete a synthetic end-to-end owner-device deposit/readback/decryption preflight before live
migration key generation. Then repeat deposit, exact readback and decryption verification for
each authorized new identity before treating its recovery as accepted. Record target IDs,
object/version, envelope digest, public fingerprint and owner-device verification result only.
No local success is proof that Infisical accepted or retained the object.

The helpers refuse unknown fields, changed targets, extra recipient stanzas, fingerprint/hash
mismatches, symlinks/reparse points and existing outputs. An interrupted output is retained for
diagnosis and blocks reuse of that filename. They never overwrite or delete it. POSIX private
inputs also require current-user ownership, no group/other access and one hard link. Both
platforms require a single regular file and reject hard links. Native Windows support has not
yet been accepted on an actual migration identity or service-generated host key.

Verification layers stay separate: `tests/test_workstation_key_recovery.py` runs mocked boundary
checks; setting `OM_RECOVERY_CRYPTO_FIXTURES=1` runs disposable local age/Ed25519 fixtures as well.
The latter simulates the Windows platform check on Linux and proves no native Windows behavior.
With `OM_PWSH` naming an available PowerShell executable, the same test module also checks actual
Application selection with one, multiple and missing dummy applications, and the fixture descriptor
builder with native types replaced by test doubles. It executes no wrapper body or native ACL API.
`tests/windows-recovery/Test-RecoverySyntax.ps1` is a native Windows parsing/startup check.
Its optional `-SyntheticNativeInputs` exercises native known-folder discovery, nested user
admission, file ACL admission/refusal and (when elevated) standard host admission using only
new disposable TEMP files. It also checks the two consumer inputs after a synthetic identity
rewrite, using an actual native private read with mocked cryptography. It mocks origin roots
and reads no live SSH identities. Normal-user fixtures keep the file creator's owner and group,
write only the DACL, and check owner/group readback after each write. The private fixture grants
the current user FullControl with inheritance disabled; the broad fixture adds Everyone Read
and must be refused by the real native private-file reader. Fixture writes use
[`FileSystemAclExtensions.SetAccessControl`](https://learn.microsoft.com/en-us/dotnet/api/system.io.filesystemaclextensions.setaccesscontrol),
which [persists the descriptor's modified sections](https://github.com/dotnet/runtime/blob/v9.0.0/src/libraries/System.IO.FileSystem.AccessControl/src/System/Security/AccessControl/FileSystemSecurity.cs).
Each user descriptor is fresh and modifies access only, without assigning owner, group or audit
state. This avoids the [PowerShell provider's full-descriptor copy and privilege fallback](https://github.com/PowerShell/PowerShell/blob/v7.6.0/src/System.Management.Automation/namespaces/FileSystemSecurity.cs).
It is an explicit fixture design, never a retry after a permission denial. WriteDACL and other
native denials terminate; the harness enables no privilege and performs no elevation or fallback.
The optional host fixture requires an already elevated administrator and intentionally assigns
Administrators ownership plus a SYSTEM/Administrators DACL, without modifying group or audit.
An ordinary run reports host SKIPPED, separately from the user and broad-refusal phase results.
The fixtures delete only their invocation's temporary folder. They never change the real SSH
folders, identities, service or installed PowerShell.

An earlier native normal-user run reached user/native-folder/consumer success and host SKIPPED,
then stopped on a `Set-Acl` SeSecurityPrivilege denial before the broad-refusal probe. That is
partial evidence, not a passing native fixture run. The revised DACL persistence path still needs
an independently reviewed Windows rerun; portable tests cannot establish native success.
Neither layer is an actual owner session, grant denial, deposit, recovery readback or
migration acceptance. The [age format](https://age-encryption.org/v1) defines its authenticated
ciphertext; the real fixture check also rejects corruption after an attacker recomputes the
unauthenticated outer hashes.

## Password Manager

The owner's accounts live in one local store of record owned by the root secrets broker. Every read, fill, TOTP
code, private-UI action, CLI command, agent call and Hermes row is a request to the broker; no other process opens
the store. The Infisical `password-manager` project, bound in [schema 4](#catalog-schema-4), holds only what sync
writes for the accounts someone marked ([sync](#sync-to-infisical)). The OM Browser controller fills logins with
`pm.fill` and `pm.totp` ([BROWSER.md](../browser/BROWSER.md#saved-password-logins)), the owner's private UI reads and writes
through the controller ([BROWSER-UI.md](../browser/BROWSER-UI.md)), and OM Hermes uses typed rows
([ADMIN.md](../run/ADMIN.md#typed-operations-and-admin_run)). The viewer panel's live TOTP codes (`POST /api/pm/code`) are
the controller's: it reads the seed as a value read (`pm.get` of `TOTP_SEED` as `owner_ui`, in the reads audit with
the label `totp_code`), computes the code and drops the seed, so only the six-digit code and its seconds left (1 to
30 of a 30-second period) reach the page; an unknown account is `unknown_account`, one without a seed `no_totp`, and
a clock that is not synchronized `clock_unsynchronized`, as for `pm.totp`, before the seed is read. Every command's
syntax, options and exit codes are in the generated [command reference](../reference/COMMANDS.md#secrets); this section says what
they do.

### The local store

- **Where.** `/var/lib/om-secrets-broker/pm/` (root, 0700): `store.json` (root 0600), the [audit](#the-audit)'s three
  streams, the `initialized` marker written once the first store exists, and `backup.json`, the generation last
  [backed up](#backups).
- **Protection.** The vault bootstrap's protection: root-only files on dev, and nothing more. The store is not
  encrypted at rest; a key kept on the same machine would add no protection. Root on dev reads it, and so does
  every caller the [caller matrix](#who-may-call-what) serves.
- **Safe writes.** The broker's one write lock serializes every store write and every Infisical write. A write
  replaces the whole document atomically (a temporary file, fsync, rename, fsync of the folder), so an interruption
  leaves the complete previous store or the complete new one. Each committed write raises the store's
  `generation` by one, and a digest covers its contents.
- **Refusals.** OS never replaces a store it cannot use with an empty or fresh one. Every request is refused with
  the store's state instead:

  | Code | Means | What to do |
  |---|---|---|
  | `store_not_initialized` | No store and no marker: adoption has not run | `sudo omctl secrets adopt apply` |
  | `store_missing` | The marker is there and the store is not | Restore it from a [backup](#backups) |
  | `store_corrupt` | Unparseable, the wrong format, a digest mismatch, or contents that fail validation | Restore it from a backup |
  | `store_newer` | Written by a newer release | Install that release again |

- **Independent of Infisical.** Logins, fills, TOTP codes, `get`, `secrets.reveal`, agents' operations and the
  private UI use the local store only, so they keep working while Infisical is unreachable. Only sync reports
  `unavailable`.

**Adoption** moves the accounts Infisical already holds into the store, once. `om-pm-adopt.service`, a root
oneshot with the broker's sandbox, reads every account of each bound environment: exact values, the `ACCOUNT`
records, notes and TOTP seeds, with their ids kept. Accounts holding a `PASSWORD` are marked synced, with the Infisical
versions it read as their recorded identity. It changes nothing in Infisical, and it reports, without values, the
accounts it could not adopt and the keys sync will not manage (foreign keys, and `TOTP_SEED`, whose switch starts
off here).
- It starts by itself in the release's migration on dev when the Password Manager is bound and no store exists,
  and after a new or changed binding (`secrets password-manager ... apply`). By hand:
  `sudo omctl secrets adopt` shows the plan, `sudo omctl secrets adopt apply` runs it.
- A second run changes nothing already adopted, not even the generation, and never brings back an id the store
  holds or lists as removed. A rate limit ends a run `incomplete` and the next run continues. An incomplete
  adoption shows in `secrets tree password-manager` (a partial listing) and in the status, and blocks nothing else.
- An adopted account without a `PASSWORD` is not marked, so its `ACCOUNT` record stays in Infisical: removing it
  here says so (`infisical_copy` names its path), and OS keeps the ids of purged accounts so a later adoption run
  never brings it back. Delete that record in Infisical yourself if you want it gone.
- A folder in the account layout that holds neither `ACCOUNT` nor `PASSWORD` (the TOTP seed an unmark leaves, or an
  empty folder) is reported unmanaged, not as a failure, and does not keep adoption incomplete.
- Adoption takes the room left under the store's 8 MiB bound; accounts that do not fit are reported `store_full`
  and the run is `incomplete`.

### Accounts

The two reserved aliases are the store's two partitions: `password-manager` is `prod`, the owner's accounts, and
`password-manager-dev` is `dev`, for fixtures. A partition holds at most 5000 accounts. An account is a site plus a
username:

- `id`, a UUIDv4 that never changes (adopted ids are kept); `label` and `service`; `username`, which may be empty;
  `site`, the text it was saved or imported with, which may be empty and gives no fill origin of its own.
- `origins`, at most 16 [fill origins](#private-hosts-and-origins); an optional `login_url` on one of them; `auth`
  (`password`, `sso`, `passkey` or `other`); an optional `idp_account`, the account an SSO login goes through.
- An optional TOTP seed (uppercase base32) and `totp_auto`, false unless the owner enrolls it
  (`--totp-auto yes`).
- A note, the password history and its Default, the sync setting with its last result, and `last_use` (the last
  login OS recorded: when, by whom, which operation).
- Its [certificate exceptions](#certificate-exceptions) (`cert_exceptions`, at most 64): the private hosts of its
  origins whose self-signed certificate was accepted, each with the leaf's SHA-256.

**Paths.** Every account has a unique path `/<category>/<service>/<account>/`, each segment
`[a-z0-9][a-z0-9_-]{0,62}`: Infisical's folder names allow no dots, `@` or spaces, so an email address is the
username, not a folder. A browser save offer or an import puts a new account at `/web/<host>/<username>/`: the host
without `www.` and with `-PORT` for a port, the username as a slug (`default` when empty), then `-2`, `-3`, … when
the path is taken. A path can change at any time (`secrets account move`), before or after sync.

**History and the Default.**
- The history is an ordered list of at most 100 entries. Each has an id (`e` and 16 hex digits), its exact value,
  when and by whom it was added (`source`: `import`, `owner`, `owner_ui`, `browser_save`, `infisical`, `adopted`,
  `hermes`, `admin_agent`, `orca_agent` or `coding_worker`) and the last login outcome OS recorded for it. An
  account never holds the same value twice, compared byte for byte (`duplicate_value`).
- An account that holds a password has exactly one Default entry. Fills, `browser_login`, `get` and
  `secrets.reveal` use the Default unless an entry is named, and every caller allowed to use a password may name
  one (`--entry`, `entry`).
- **Default not confirmed.** An imported account with several passwords gets the first one in file order as a
  provisional Default until a Default is [chosen](#default-changes). An entry restored into an account with no
  password, and a value sync finds in Infisical for such an account, become a provisional Default the same way.

**Notes** are multi-line UTF-8, at most 16384 bytes, stored exactly and handled like passwords: a note is a value,
never an argument, never listed, never in OS's logs, journals, events or evidence, kept in Infisical only while its account is
[synced](#sync-to-infisical), and returned only to callers who may read values. Set one with `secrets note ALIAS ACCOUNT apply` (a hidden prompt, or
`--stdin`), clear it with `--clear-note`, read it with `secrets get ALIAS SERVICE_ACCOUNT_NOTE`. A note over the
limit is refused and named, never cut.

**Search** (`secrets search ALIAS QUERY`) is a case-insensitive, Unicode-aware substring match over label,
service, site, origins, username, path and notes. It says which fields matched and whether an account has a note
(`has_note`), and never returns the note itself, to any caller. To read one, name the account:
`secrets get ALIAS SERVICE_ACCOUNT_NOTE`.

### Private hosts and origins

An origin is where an account may be filled: `https://HOST[:PORT]` for any host, `http://HOST[:PORT]` only for a
private host, and in the dev partition `http://localhost` and `http://127.0.0.1` as before. An origin holds no
path, user, query, default port or zone index, and its host is in lowercase canonical form.
- A private host is an address in `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `fd00::/8` or
  `fe80::/10`, or a name ending in `.local`, `.lan` or `.home.arpa`. Everything else is public, including other
  single-label names and the tailnet's `100.64.0.0/10`.
- A name is checked when a page is filled: the controller fills a plain-http page only when the address Chromium
  reports for that frame's document is private ([BROWSER.md](../browser/BROWSER.md#saved-password-logins)).
- A public `http://` URL is never a fill origin: saving or editing an account with one is refused, an import keeps
  it as site text only, and a browser save offer from it is refused.

### Certificate exceptions

PES #149 R12 c. A device on the owner's network with a self-signed certificate is used through an exception of the
account it belongs to; OM Browser lets nobody click through a certificate warning otherwise
([BROWSER.md](../browser/BROWSER.md#private-host-certificate-exceptions)).
- A record is `{host, sha256, error, accepted_by, accepted_at}`: `host` a [private host](#private-hosts-and-origins)
  of one of the account's origins, lowercase and canonical, without a port (Chromium's decision covers every port
  and scheme of a host, so an exception does too); `sha256` the SHA-256 of the leaf certificate's DER, 64 lowercase
  hex digits; `error` Chromium's net error name as it reported it (`net::ERR_CERT_AUTHORITY_INVALID`), or null;
  `accepted_by` the principal, the client's label and, for the controller, whom it accepted for (the agent whose tab
  showed the certificate). At most 64 per account.
- **Accept** (`pm.cert accept`) adds a record; the same host and leaf again is `exists`; a public host, or one that
  is not among the account's origins, is `refused`; a full list is `too_large`. A `.local`, `.lan` or `.home.arpa`
  name is accepted only when the broker resolves it, itself, to private addresses alone: one pointed at a public
  address is `address_public`, one that does not resolve `address_unknown`. A new certificate of a host keeps
  the older records, so the history shows. **Revoke** (`pm.cert revoke`) removes every record of that host from the
  account (`not_found` when it holds none). An edit that removes the account's last origin on a host revokes that
  host's exceptions with it (the write's answer names them, `revoked_exceptions`). Neither is a Default change, and
  nobody is asked: the owners, the agents, Hermes and the controller (for the agent whose tab shows the
  certificate) may do both.
- **The check** (`pm.cert_check {host, sha256}`, the controller and the owner's UI only) answers whether any account
  of either partition holds exactly that host and leaf. A removed account holds none until it is restored.
- **The policy window** (`pm.cert_window`, the controller and the owner's UI only) uses a single-use permit:
  `prepare {host, sha256}` binds a new permit to an accepted private host and leaf and writes CLOSED;
  `open {host, sha256, permit}` consumes that ready permit before writing OPEN; `close {host, sha256, permit}`
  retires it before writing CLOSED, even if open is still queued. Each request includes its `state`.
  `reset {state: "reset"}` invalidates every old permit and writes CLOSED before acknowledging. A new controller
  must complete that reset before recovering policy and admitting input. Only the already-kernel-admitted exact
  reset needs no vault catalog or initialized account document; prepare/open still require the current ledger,
  private resolution and caller checks. A duplicate, consumed or replaced permit cannot reopen or affect a newer
  flow, regardless of broker queue delay. The bounded root-only permit record is atomically replaced and fsynced
  under the window lock in `/var/lib/om-secrets-broker/window-fence.json`; it is outside the Chromium policy folder.
  OPEN writes `/etc/om/browser-policies/om-cert-window.json` as exactly
  `{"SSLErrorOverrideAllowedForOrigins": [host]}` (an IPv6 literal in brackets); CLOSED writes `[]`. One host at a
  time. A window older than 60 s is closed by the next broker request of any kind (one `stat` while none is open)
  and, with no request at all, by `om-browser-cert-window.service` within a second of its deadline (a root guard
  OM Browser's setup enables, looking once a second while a window is open, every 5 s while none is). It takes the
  window's own lock, never the store's lock, so a long store write such as a sync never delays it; it looks at the
  file again under that lock before writing, so a window opened since stays open and a write in progress is tried
  again the next second.
  An open file timestamp more than 5 s ahead of the wall clock is expired too, so a backwards clock correction
  cannot extend the deadline; the launcher refuses it. OM Browser also does not start while a window has held a host
  for more than 75 s. Chromium can keep honouring a closed window for about 10–12 s more. The controller's agents'
  backstop starts before the first window request and lasts until at least 20 s after a successful close. That
  reload margin is a measured allowance, not Chromium acknowledgement. An unknown or interrupted close/reset
  keeps input held without a timer escape until broker reconciliation succeeds; a safe old policy read or later
  scan alone does not settle it. Reconciliation shares the whole-flow lock. A new connection or later certificate
  flow can retry a failed barrier; `fence_ready`/`fence_error` diagnose it and `unresolved_open_remaining_s` is null
  while it is unresolved. The backstop refuses agents' raw CDP, page-acting engine tools and desktop input
  throughout, using a monotonic clock. A named host opens a window only while every address it resolves to is
  private (`address_public`, `address_unknown`). The policy file is written atomically (a temporary file in the
  same folder, fsync, rename), root 0644; it is the only file the broker writes there and holds no other key.
  Every release writes it closed. First activation of this protocol also requires the administrator to drain and
  verify absence of already-running legacy broker writers before activating the new controller
  ([the transition](../browser/BROWSER.md#private-host-certificate-exceptions)); a new fence cannot constrain an old loaded writer.
- The CLI: `secrets cert list ALIAS [ACCOUNT]`; `secrets cert accept ALIAS ACCOUNT HOST[:PORT]` plans by reading the
  certificate HOST:PORT (443 by default) presents now, from your own context, private hosts only (every address a
  name resolves to must be private, else nothing is contacted), with a 10 s timeout and no verification, and prints
  its SHA-256, subject, issuer, validity and names; `... --sha256 HEX apply` records it only when a fresh read still
  shows that certificate; `secrets cert revoke ALIAS ACCOUNT HOST apply`.
- OM Hermes: `secrets.pm.cert.list {alias, account}` and `secrets.pm.cert.revoke {alias, account, host}` (OS sends the
  owner its notice), with no approval. Hermes and agents accept one with OM Browser's `browser_cert_accept` on the
  tab that shows the warning, so the exception names exactly the certificate the browser saw.

### Names

`omctl secrets get password-manager NAME` resolves `NAME` = `<SERVICE>_<ACCOUNT>_<FIELD>`
(uppercase, `-` as `_`) to the one account at that path; `<CATEGORY>_<SERVICE>_<ACCOUNT>_<FIELD>` is
accepted the same way and is the form to use when the short one is ambiguous, although it is ambiguous
too when another account's short name spells it. `FIELD` is `PASSWORD` (the Default), `TOTP_SEED`, `NOTE`,
`USERNAME` or `ACCOUNT` (the nonsecret record as JSON). A name that matches more than one account is refused as
ambiguous, never guessed. For example `/personal/example/demo/` answers to `EXAMPLE_DEMO_PASSWORD` and
`PERSONAL_EXAMPLE_DEMO_PASSWORD`. Commands that take an ACCOUNT take its path, its id or `SERVICE_ACCOUNT`. No
account is named in OS's code or catalog, and `run` and coding `runtime` never resolve one.

### Who may call what

Callers are classified from the kernel only: the uid, NoNewPrivileges, the cgroup and the place systemd starts
each served unit, and the peer pinned with `SO_PEERPIDFD`. No request field, environment variable, marker or file
grants authority.

| Caller | Metadata and search | Values: Default, history, notes, TOTP seeds | Writes other than the Default | Default change |
|---|---|---|---|---|
| The owner's login shell (`owner`) | Yes | Yes | Yes | Yes, directly |
| The OM Browser controller for the owner's private UI (`owner_ui`) | Yes | Yes, and `pm.fill` | Yes | Yes, directly |
| The controller performing a login for another caller (`controller`) | Yes | `pm.fill`, `pm.totp` and `pm.login_result` only | Certificate exceptions only (`pm.cert`, for the agent whose tab shows the certificate; `pm.cert_check`, `pm.cert_window`) | No |
| A CE ADMIN AGENT unit: OM Hermes's `owner.exec` (`admin_agent`) | Yes | Yes | Yes | Only with the owner's confirmation, through the broker (it also has sudo: below) |
| OM Hermes's typed rows, root steps (`hermes`) | Yes | Yes | Yes | Only with the owner's confirmation |
| Orca terminals and agents (`orca_agent`) | Yes | Yes | Yes | Only with the owner's confirmation |
| Coding workers, CE CODING SANDBOX (`coding_worker`) | Yes | Yes | Yes | Only with the owner's confirmation |
| The Telegram relay, on its own socket only (`relay`) | No | No | No | Records the owner's Telegram answer (`pm.confirm`), nothing else |
| The `om-hermes` account and its units; OM Browser and its children, the native-messaging host included; typed executor steps (`om-govx`); any other root; ambiguous contexts | No | No | No | No |

- **Agents have full control (OD4, OD5).** The four agent callers read every value of every account, synced or
  not, and run every operation the owner can: create, edit, move, remove and restore accounts; add, read and
  remove history entries; edit notes, origins, usernames, labels, sign-in methods and TOTP settings; import; sync;
  permanently purge named removed items and reuse a removed account's slot.
  None of it asks anyone. The one refusal is a direct Default change (`confirmation_required`).
- **Only the owner confirms a Default change.** A confirmation is recorded only by the relay, from the owner's
  reply-bound Telegram answer, or by the controller for the owner's private UI (channel `ui`), from the proposal's
  card on the Passwords page. Whichever answer comes first decides, once. No agent context can make one.
- **The controller** is OS's root-installed code in its own unit (`om-browser-controller.service` in
  `om.slice/om-browser.slice`, as the configured owner user with NoNewPrivileges set). It is trusted to
  say whether it acts for the owner's UI (`on_behalf: owner_ui`) or for a login's requester, so a
  compromise of that unit equals owner-level Password Manager access, and nothing else of the broker's.
  Any other `on_behalf` or `label` is a label in the audit, never authority.
- The browser and its native-messaging host get nothing: the native host asks the controller, which decides.
- Each operation has an exact field set (`kit/lib/om_pm_api.py`). Nothing is executed, and no caller names a
  project, environment or key.

### Default changes

**The owner's own changes** take effect at once, with no question:
- In the login shell: `secrets default ALIAS ACCOUNT ENTRY apply`; `secrets password add ALIAS ACCOUNT --default
  apply`; `secrets set ALIAS SERVICE_ACCOUNT_PASSWORD apply`; and removing the Default with
  `secrets remove ALIAS SERVICE_ACCOUNT_PASSWORD --successor ENTRY apply` or
  `secrets password remove ALIAS ACCOUNT ENTRY --successor ENTRY apply` (the successor is needed while other
  entries remain). `secrets default` naming the provisional Default confirms it.
- In the private UI: setting a password on the Passwords page makes it the Default
  ([BROWSER-UI.md](../browser/BROWSER-UI.md#password-manager-page)).

**Agents propose, and the owner confirms (OD14).** Through the broker, Hermes, admin agents, Orca agents and coding
workers never change a Default themselves, even when the owner asked in advance or as a condition ("if it logs in,
make it my default"). The broker enforces this for its callers, not for root: an admin agent also has the owner's
sudo, which reaches the store file itself, and an agent started in the owner's own login session is the owner
([SECURITY.md](SECURITY.md#the-administrator)). Trusted Orca has the owner's sudo and can bypass local policy, so this API boundary is cooperative.
Explicit coding workers remain confined. The same commands in an
agent context submit a proposal instead:

| Proposal | Made by |
|---|---|
| `switch` | `secrets default ALIAS ACCOUNT ENTRY apply` |
| `add_default` | `secrets password add ALIAS ACCOUNT --default apply`, or `secrets set ... PASSWORD apply` on an account that has a password. The value waits in the proposal and joins the history, as the Default, only when the owner confirms; a decline, an expiry or a stale proposal leaves the account as it was. An unavailable relay or oversized Telegram message leaves it on the Passwords page's card; a relay rate limit refuses it. A value already there proposes switching to it |
| `remove_default` | `secrets remove ... PASSWORD apply`, or `secrets password remove ALIAS ACCOUNT ENTRY apply` naming the Default, with `--successor ENTRY` while other entries remain |
| `confirm_provisional` | `secrets default` naming the provisional Default, or another entry to replace it |

1. The broker records the proposal and asks the relay to show it to the owner. An account has at most one pending
   proposal (`proposal_pending`), and a proposal must change something. Across both partitions and every delivery
   channel, at most ten nonexpired proposals wait at once. An eleventh is refused (`proposal_limit`) before the
   store changes or the relay is contacted. Existing larger queues stay readable and decidable; nothing is deleted
   to meet this admission limit. When Telegram cannot be reached
   (`relay_unavailable`) or the two values do not fit in one message (`too_long`), the answer says so and the proposal
   waits on the Passwords page's card only ([BROWSER-UI.md](../browser/BROWSER-UI.md#password-manager-page)), within that same
   cap. A relay `rate_limited` answer is a refusal, with no UI fallback: that never-delivered proposal and its held
   new password are removed, the nonsecret audit keeps the refusal's diagnosis, and the Default and history stay
   unchanged. Legacy `undelivered` records remain readable. The retained map holds at most 2,000 records across both
   partitions: after insertion, before committing, only the oldest closed records are evicted as needed. Every
   still-unexpired pending legacy proposal survives; closed records otherwise age out after 30 days.
2. The initial CLI proposal response may contain the labelled old and new passwords in plaintext. In chat,
   report only the account (site and username), proposal ID and confirmation channel. Keep both passwords
   out of agent chat.
3. The owner answers OS's own Telegram message ([below](#the-telegram-confirmation)), or the proposal's card on the
   Passwords page, which shows the same account and values. Whichever answer comes first decides, once.
4. On a confirmation the broker applies the change itself, in one write: the new entry becomes the Default (for
   `remove_default` the old entry goes to the removed items and the successor becomes the Default), confirmed, and a
   marked account syncs afterwards with no further question. A decline, an expiry or a stale proposal changes
   nothing. The agent reads the outcome from the proposal.

The owner's Password Manager is yours to use fully, with no approval: find accounts with `omctl secrets
tree password-manager --json` or `omctl secrets search password-manager QUERY --json`, then read, add,
edit, move, remove, restore, import and sync (`omctl help secrets`). The one exception is a Default
password change, which you never make yourself, even when the owner asked in advance: propose it without
waiting (`omctl secrets default password-manager ACCOUNT ENTRY --wait 0 --json apply`; `password add
--default` and removing the Default propose too). Report the account and proposal ID without copying either
password into chat. Tell the owner where to confirm using
the proposal's actual `channels`: Telegram and the private UI, or UI only; for UI-only fallback, direct them
to the Passwords page. Then run `omctl secrets proposal wait password-manager PROPOSAL`; only the owner's
bound reply to OS's Telegram message or confirmation on the authenticated private-UI card lets OS
apply it. No agent can confirm. At most ten nonexpired pending proposals wait across both partitions and all
channels (`proposal_limit` refuses another); a relay `rate_limited` refusal has no UI fallback. Report a
refusal as such, never as a pending proposal or a delivered Telegram message.

Propose without waiting so you can report the proposal ID and where to confirm before waiting for the outcome.

```bash
omctl secrets default password-manager EXAMPLE_DEMO e0123456789abcdef --wait 0 --json apply
# Report the account, proposal ID and actual confirmation channel without copying either password.
omctl secrets proposal wait password-manager p0123456789abcdef --wait 600
```

`--wait` takes 0 to 900 seconds (300 by default). After an accepted proposal, or on `proposal show` / `proposal wait`,
the exit code is the outcome: 0 applied, 4 still pending when the wait ended, 5 declined, 6 expired, 7 stale,
8 undelivered. An admission or relay rate-limit refusal returns an error instead of a pending proposal. Hermes uses
`secrets.pm.default.propose` and `secrets.pm.proposal`; its verdict names the actual channels. A UI-only verdict
directs you to the Passwords page and does not claim a Telegram message was sent.

<a id="the-telegram-confirmation"></a>

**The Telegram confirmation.** The relay sends the owner's DM one plain-text message, copyable (without content
protection) and without buttons:
- a fixed first line, `Password Manager: a Default password change needs your answer`, then who asks and
  what ("An Orca agent asks to make another saved password the Default."). A copy of a confirmation sent before
  the OS rename, whose first line still begins `Password Manager:`, is recognised by that line the same way;
- the account's label, site and username, each on its own line after a fixed caption, at most 100 characters, with
  anything that could break, hide or pad a line shown as a visible escape;
- `Old (current Default):` (or `Old (provisional Default, not confirmed):`) and `New (proposed Default):`, each
  followed by the exact value alone on its line as one copyable code span, or by `(none: the account keeps no
  password)`;
- the expiry time, and the fixed last line `Reply YES to this message to confirm, or NO to decline.`

The first and last lines and the Old and New captions are bold, and each label is in italics; no account label can be
bold, so text in bold is always OS's own.

Reply to that message (Telegram's Reply) with `yes`, `y` or `confirm`, or `no`, `n` or `decline`, in any case.
Anything else gets "Reply YES or NO to the request message. Nothing changed." and the proposal stays open. OS then
edits its message to the outcome, without the passwords, and deletes your reply where it can; at expiry it closes
the message the same way. A proposal expires 15 minutes after it was made. The broker's ten-pending cap spans both
partitions and Telegram and UI-only proposals together; the relay also admits at most ten confirmations at once.
[SECURITY.md](SECURITY.md#the-administrator) has what makes the answer the owner's.

**What counts as a Default change (R4).**
- Default changes, which an agent only proposes: choosing another entry as the Default; adding a password as the
  Default; confirming or replacing a provisional Default; removing the Default entry from an account that stays,
  including leaving it with no password.
- Not Default changes, with no confirmation: creating an account with its first password (`secrets account add
  ... --with-password`, an import, or `password add` or `set ... PASSWORD` on an account with no password);
  removing a whole account, which is recoverable; restoring a removed account, which comes back with its own
  Default; restoring an entry, which comes back as a history entry.
- Never a Default change: an import into existing accounts; any login outcome, including a successful login with
  another entry; sync; a browser save offer's Update; anything an agent does without the owner's confirmation.
- A stand-in, which only the owner makes. An account fills as an identity: its username at each of its fill origins
  and at its site text. An account fills a password when it has a Default, or, for an SSO account, when its identity
  provider's account is set: an SSO login fills the provider account's Default. An agent's write may not leave such an
  account where another account fills, in either partition (a login resolves across both):
  - at a place a live account holds with the same username, compared as most sites compare them (without case,
    edge spaces or invisible characters);
  - at any origin or site text a live account left in the last 30 days by an
    edit, whatever the username: a login alias such as your email address is the same identity to
    most sites, and a login that names no account resolves by origin alone. Changing or clearing an account's
    username leaves every place it answered at;
  - at the path a live account moved away from in the last 30 days, in its own
    partition (a login that names that path counts them in either partition: `ambiguous_path`).

  Which password a login fills is yours as well: an agent may not change the sign-in method or the identity provider
  of an account whose login fills a password (an SSO account's provider counts while it can still be restored). It may
  set them where the login fills nothing, and you change them freely.

  Agents may reuse a removed account's slot, including by creation, import, move or edit, while the
  removed item remains restorable. An occupied path still refuses restoration (`exists`). This does not
  permit replacing a live account's Default: moving, renaming or editing a live account aside retains its
  holds, and direct Default changes and confirmations keep their existing rules. Your own writes are not
  limited. The places left by live accounts are kept for 30 days, per partition
  in two shares: at most 8,000 left by agents (beyond that an agent's edit that would leave another is
  `too_large`) and 2,000 left by you and OS (beyond that your edit drops your own oldest). A login that names no
  account also counts the accounts that held its origin in those 30 days, so one standing in there is never picked
  by origin alone ([OM Browser](../browser/BROWSER.md#saved-password-logins)).

### CSV import

`secrets import ALIAS FILE` sends the file to the broker for a preview; `secrets import ALIAS FILE --sha256 HEX apply`
imports exactly that file. Hermes uses `secrets.pm.import`.
- **Format.** Microsoft Edge's password export, `name,url,username,password,note`; Chrome's export of the same
  columns reads the same. A header row may be there (its names matched exactly but case-insensitively; `note` may
  be missing). Without one every record has 4 or 5 fields, and the preview says which reading it used.
- **Parsing (RFC 4180).** Quoted fields, doubled quotes, commas, quotes and line breaks inside quotes, CRLF or LF, a
  UTF-8 byte-order mark, an empty last line and an empty `note`. Values are kept exactly: nothing is trimmed,
  normalized or case-folded.
- **Refusals.** A file over 1 MiB or over 10,000 records, the header included (`too_large`), not UTF-8 (UTF-16, for
  example: `not_utf8`) or with no valid row (`no_valid_row`) is refused whole. An answer lists the first 200 refused
  rows; its counts hold the total. An unbalanced quote can make the rows after it read wrongly, so a preview that
  refused a row as `bad_quoting` says to check the rows after it in the export. Otherwise a bad row is refused alone, named by its row number (records count
  from 1 with the header, as a spreadsheet shows them) and a reason, never by its content: `bad_quoting`,
  `field_count`, `invalid_utf8`, `nul`, `no_site`, `url_credentials`, `ambiguous_account`, `password_too_long`,
  `username_too_long`, `site_too_long`, `note_too_long`, `history_full` or `too_many_accounts`.
- **Grouping.** Rows with the same site (the normalized origin of `url`, otherwise the exact URL text) and the same
  exact username are one account. Each distinct password is one history entry, in file order; identical rows
  collapse; a row with an empty password only creates or updates the account record.
- **Sites.** An `https://` URL and a private-network `http://` URL give a fill origin. A public `http://` URL and a
  non-web URL (`android://…`) are kept as the account's site text with no fill origin.
- **Existing accounts** (same partition, the site's origin among its origins or the same site text, the exact same
  username) gain only the passwords and note text they lack; a note is appended after a blank line. Their Default,
  label, path and sync never change.
- **New accounts** get the slug path and the row's name (or the host) as label. One password becomes the Default;
  with several, the first in file order becomes a provisional Default (OD8).
- **Preview, then apply.** The preview gives counts only (records, valid and refused rows, new and updated
  accounts, new history entries, duplicates skipped, notes added, provisional Defaults, and the sites by kind:
  `https`, `private_http`, `public_http`, `non_web`, `invalid`), the refused rows and the file's sha256. Apply sends
  the same bytes with that digest, plans again against the current store, and writes everything or nothing in one
  store write. Importing the same file again changes nothing. Import never deletes and never syncs.
- **Sources.** The CLI reads the file with the caller's own rights. Hermes reads it as the owner, only under
  `~/archive`, `~/evidence`, `~/dev`, `~/worktrees` or task scratch, so move a file out of `~/Downloads` first. OS
  keeps no copy of the file, and every import ends with a reminder to delete the export from the device it came
  from. OS never claims to erase a file it did not create.

### Sync to Infisical

Sync is chosen per account, typically for development accounts (`github.com`, `vercel.com`) and not for others. The
owner marks an account, or Hermes and agents do, with no confirmation: `secrets sync on|off|now|seed-on|seed-off ALIAS NAME...
apply`, or Hermes's `secrets.pm.sync`. An account that is not marked is never written to Infisical by any path, and
`now` on it is refused.
- **Target.** The account's own partition's environment: `password-manager` accounts go to Infisical `prod`,
  `password-manager-dev` fixtures to `dev`, at the account's path, within the [allowlist](#member-is-broad-the-broker-is-the-policy).
  A "development account" is the owner's choice of what to sync, not Infisical's `dev` environment. No new Infisical
  permission is needed.
- **Payload (OD9).** `PASSWORD` holds the current Default (in the [exact-value encoding](#exact-values-and-limits)).
  `ACCOUNT` holds the nonsecret record, schema 2: `schema_version`, `id`, `label`, `service`, `username`, `origins`,
  `login_url` and `auth`. `NOTE` holds the note; an account without one has no such key. Never history,
  certificate exceptions or audit data.
- **The TOTP seed is a separate choice.** `secrets sync seed-on ALIAS NAME apply`, or the switch in the account's TOTP
  section, keeps the seed of a synced account in `TOTP_SEED`; `seed-off` deletes that key. The switch is off for every
  account until someone turns it on, and turning sync off turns it off too. While it is on, whoever can read the
  project has both the password and the code. A `TOTP_SEED` OS did not write stays a foreign key while the switch
  is off.
- **Following the Default.** While an account is marked, every Default change (an agent's confirmed one included),
  every change to a synced field or the note, every move and an entry restored as its Default sync it, after the change;
  so does a seed change while its switch is on. The
  change itself marks the account `pending`, so until Infisical holds it the account never reads synced. An import
  never syncs: a marked account that gained its first password or note text from one stays `pending`, the import's answer counts
  it (`sync_pending`), and `secrets sync now` updates Infisical.
- **Moves.** A synced account's move writes its keys at the new path, then removes the old ones. While that cleanup
  has not finished (a rate limit, say), another move is refused (`move_pending`): run `secrets sync now` first, so no
  copy is left at a path nothing records.
- **A first sync that dies.** Before each write sync saves the path and which keys it may have written, so after a
  broker crash `off`, `secrets sync now` or a move still finds that copy and cleans it up. A folder whose `ACCOUNT` is
  another account's is never touched. A first sync that died under a release before this one recorded nothing: run
  `secrets sync now` before `off` or a move, or its copy stays. Sync replaces an `ACCOUNT` key someone made by hand in the
  account's folder, and `off` deletes it; unlike a password, its text is not kept.
- **Compare before writing.** Sync reads what Infisical holds, decodes it and compares it privately; it writes only
  what differs, then verifies by a private readback. A value Infisical holds that the history lacks (edited in
  Infisical's web interface, for example) is first added to the history, source `infisical`, never as the Default,
  and reported in `history_added`; only then is it replaced.
- **A note edited in Infisical** is merged into the local note before anything replaces or deletes it, and reported
  (`merged`): the longer text when it contains the other, else both, the local one first. A merged note over the limit
  is `refused`, and Infisical keeps its text.
- **A seed changed in Infisical** is never overwritten or deleted, because an account holds only one. Everything else
  of the account syncs; the result is `conflict` with `seed_left` and says what to do: set the right seed here, or
  delete `TOTP_SEED` there. Turning the switch or sync off still works and leaves that seed in Infisical.
- **Accounts synced before notes were:** the release writes the waiting note of each marked account once, in its
  migration on dev (`om-secrets-broker sync-notes`), and reports counts only. Accounts that are not synced, and every
  seed, are left alone. A note that did not get through is tried again by the next release or `secrets sync now`.
  From then on a release older than this one refuses the store as `store_corrupt`: install a current one again.
  Until a sent note or seed is confirmed, the store also keeps its sha256 (`sync.sent`), so a lost answer is never
  taken for an edit made in Infisical.
- **Unmarking** (`off`) deletes exactly what sync manages, by its recorded identity: `PASSWORD`, `NOTE`, `TOTP_SEED`, `ACCOUNT`, then
  the folder if it is empty, never with `forceDelete`. Foreign keys and their folder stay and are reported. The local
  account keeps everything. Removing a synced account unsyncs it first; if that fails, the removal is refused with
  the sync's code and the account stays.
- **One result per account**, without values: `unchanged`; `added`; `updated`, naming what changed (the password
  and which fields, `path` for a move) with the Infisical versions before and after; `removed`; or a failure
  (`unavailable`, `rate_limited`, `conflict`, `refused`, `unknown`) that leaves the account marked, its sync state
  `failed`. A failed sign-in to Infisical adds its bare HTTP status or `no answer` (`sign_in`). After any failure the next sync reads and compares again before it writes, so a lost answer is
  reconciled, never replayed, and needs no acknowledgement.
- **Bulk (R7).** Each name matches accounts by case-insensitive substring over label, service, site, origin hosts and
  path. A name matching several is `ambiguous`, with its candidates, unless the command says `--all`; a name matching
  nothing is `not_found`. The plan shows this resolution. Apply syncs each account on its own: one failure neither
  stops nor undoes the others.
- The first sync of an adopted account rewrites its older `ACCOUNT` record (schema 1) as schema 2, so it reports
  `updated` even when the password already matched.
- Infisical has no compare-and-swap, and its update takes no precondition. An edit made in Infisical between sync's
  read and its update is overwritten; the readback reports `conflict`, and the next sync keeps that value in the
  history before it writes. After an unknown outcome, a removed Default that is still in Infisical comes back into
  the history, source `infisical`, never as the Default. Nothing is lost either way.

### Member is broad; the broker is the policy

OS's one machine identity gets the built-in Member role on `password-manager` only. Member is much
broader than reading and writing secrets: on that project it can also delete environments
(including `prod`), change settings, manage identity memberships, service tokens, webhooks,
integrations and secret syncs, and invite members. Free plans cannot narrow it. The broker's
allowlist is therefore the real policy. Only adoption and sync reach Infisical, and they make only these calls,
all on that project, and every secret call with `type=shared` (reads also with `expandSecretReferences=false` and
`includeImports=false`):

| Call | Used for |
|---|---|
| `GET /api/v2/folders` | The structure, recursively; a parent's children, to see whether a folder exists (an unknown base lists as empty) |
| `GET /api/v4/secrets` | Keys and versions, `viewSecretValue=false` |
| `GET /api/v4/secrets/{key}` | One value, or one `ACCOUNT` record |
| `POST /api/v4/secrets/{key}` | Create only (the vault refuses an existing key) |
| `PATCH /api/v4/secrets/{key}` | Update only, the value and nothing else |
| `DELETE /api/v4/secrets/{key}` | Remove one field |
| `POST /api/v2/folders` | An account folder, after its full path is checked against the layout (the vault creates missing parents) |
| `DELETE /api/v2/folders/{id}` | An empty account folder; `forceDelete` is never sent |

No batch upsert and no move endpoint: a synced account's move writes its keys at the new path, verifies them, then
deletes the old keys and the folder if it is empty. The residual risk is the bootstrap itself: anyone who reads the
root-only bootstrap holds Member on this one project. Other projects and owner recovery are unaffected.

### The audit

Every value read, fill, login result, write, restore, import, sync result, proposal, confirmation, decline, expiry
and refusal adds one line to `audit.jsonl`: the time; the caller's principal and kernel mode; the unit (an Orca, admin
or root-step unit) and the client's own label where given; the operation, partition, account, entry ids and
outcome; for a Default change, the proposal, the confirmation channel and its Telegram ids when present. An import
records counts only. A certificate exception's accept, and every policy window opened or closed, record the host and the leaf's
SHA-256 (a certificate's public digest, not a value); a revoke records the account and the host, since it removes
every exception of that host; the guard's expiry of a window records only that one expired.
- It never holds a value, a note, a seed or anything derived from one, not even a hash.
- Successful listings (`pm.tree`, `pm.accounts`, `pm.status`, `pm.audit`, `pm.removed`, `pm.proposal`,
  `pm.cert_check`) are not
  recorded, because the private UI and the native host read them all the time; their refusals are. Searches are
  recorded.
- It is bounded, in three streams that each keep their 20,000 newest entries (10,000 lines, then one rotated file):
  what changed (`audit.jsonl`), which values were used (`audit-reads.jsonl`: reads, fills, TOTP codes, login
  results and certificate windows), and the rest (`audit-other.jsonl`: searches, import previews, refusals, writes and syncs that changed
  nothing). Only a change that took effect, a sync that wrote, and OS's own events (expiry, adoption, backups) reach
  the first, so a flood of reads or refusals pushes out only its own kind, never the record of a change. A flood of
  real reads can still push out earlier reads. Older entries are gone. `secrets audit` reads the three together, in
  the order they were written, and keeps only the entries it shows, so it, `secrets status` and Hermes's account
  row stay small however full the streams are. A client's label is kept to 64 characters in the audit.
- It never prompts, waits or refuses: a failed audit write never fails or delays the operation, and is counted in
  the status (`audit.write_failures`).
- The sync that follows a Telegram confirmation is recorded under the relay, with the proposal it follows.

Read it with `secrets audit ALIAS [ACCOUNT] [--limit N] [--json]`, newest first; `secrets show` lists an account's
last use, and Hermes uses `secrets.pm.audit` and `secrets.pm.show`.

### Removal and restore

- Any writer removes a history entry or a whole account without a question; Hermes's removal rows send the owner a
  notice first and never wait for an answer. Removing the Default entry is a [Default change](#default-changes).
- A removed entry or account (an item, `r` and 16 hex digits) stays restorable for 30 days, removals by agents
  included, and is purged at the first write after that. `secrets removed ALIAS` lists the items and when each is
  purged.
- The owner, Hermes or an agent restores with `secrets restore ALIAS ITEM apply` (Hermes: `secrets.pm.restore`). An
  entry comes back as a history entry, never as the Default. An account comes back with its own history and
  Default, which is not a Default change; restoring to a path that is taken is refused (`exists`).
- `secrets restore` restores one removed item. `sudo omctl secrets backup restore` restores the whole store from
  a [backup](#backups).
- Any Password Manager writer, including agents and Hermes, purges removed items at once with
  `secrets purge ALIAS ITEM... apply`. `secrets purge ALIAS --all` plans every item removed now and prints their digest;
  `--all --digest HEX apply` purges exactly those, and refuses when the removed items changed since. This digest
  binds this command to its plan; another writer may independently purge named items. A purged item cannot be restored. Purging
  frees the room removed items hold under the store's bound.

### Exact values and limits

One exact-value contract covers every path: CSV, the private UI, the hidden prompt, stdin, Telegram, Hermes,
agents and sync. A value is UTF-8 text without NUL; its bytes are kept, and every limit counts UTF-8 bytes. Values
cross every socket exactly: as base64 of their UTF-8 bytes in requests and in the answers of `pm.propose` and
`secrets.reveal`, and as an exact JSON string in the answers of `pm.get` and `pm.fill` (NUL and lone surrogates are
refused there). They never travel in command arguments, URLs, OS's logs, journals, events, status or error answers.

| Limit | |
|---|---|
| A password | 4096 bytes |
| A note | 16384 bytes |
| A TOTP seed | 256 base32 characters |
| Label, service, username | 1024 bytes each |
| Site text | 4096 bytes |
| Login URL | 2048 bytes |
| Origins | 16 per account |
| History | 100 entries per account, removed ones not counted |
| Accounts | 5000 per partition |
| The store | 8 MiB, so every instance loads it within its 128M: agents' writes (a certificate exception the controller accepts for an agent's tab included) stop 1 MiB below it and the owner's and OS components' 256 KiB below it (`too_large`); OS's own record of a sync or a confirmed change may use the rest, and a sync that writes Infisical first needs 32 KiB of room under the caller's limit (`too_large`, nothing sent or marked; unmarking is exempt) |
| An imported CSV | 1 MiB, and 10,000 records, the header included |
| A request | 4096 bytes; `pm.write` 64 KiB, `pm.propose` 16 KiB, `pm.confirm` 8 KiB, `pm.import` the base64 of 1 MiB plus 4 KiB |
| An answer | 16 MiB |
| A Default proposal | 15 minutes |
| Recovery of a removed item | 30 days |

Infisical trims the edges of every value it stores and expands `${...}` on read unless told not to, so sync and
adoption use one encoding:

- A value is stored in Infisical verbatim unless it begins or ends with a character JavaScript's
  `String.prototype.trim` removes (Unicode whitespace including NBSP, the BOM, U+2028, U+2029 and line terminators;
  OS also counts anything Python calls whitespace), contains `${`, or begins with `om-enc:`. Such a value is stored
  as `om-enc:b64:` + base64 of its UTF-8 bytes, and the Infisical web interface shows that form.
- Every OS read decodes exactly. A malformed `om-enc:` value (unknown scheme, noncanonical base64, invalid UTF-8,
  NUL) is refused, never passed through.

`--stdin` takes the exact bytes it reads, newline included: use
`printf '%s' "$VALUE" | omctl secrets set password-manager EXAMPLE_DEMO_PASSWORD --stdin apply`. Without
`--stdin` a value is asked twice on a hidden prompt. A value is never an argument.

`--expect-version N` is the account's revision, which `secrets tree password-manager --json` shows (0: the field must not exist yet);
any other revision is a `conflict` and nothing is written. `--acknowledge-unknown` is still accepted, so 4.4
command lines keep working; a local write has no unknown outcome. `secrets tree password-manager` lists writes the 4.4 releases left
unresolved in Infisical (`unresolved_writes`).

### The broker's sockets and groups

- `/run/om-secrets/broker.sock` (`root:<linux_user> 0660`) serves every caller in the [matrix](#who-may-call-what) except
  the relay. Each connection runs the broker in its own short-lived root unit (`om-secrets-broker@.service`: 90
  seconds, `MemoryMax=128M`, no capabilities).
- **The relay socket**, `/run/om-secrets/relay.sock` (root:om-telegram 0660, `om-secrets-relay@.service`), runs the
  same program for one caller: the relay's own unit (uid `om-telegram`, NoNewPrivileges set). It serves only
  `pm.confirm` with channel `telegram`; the broker socket never serves the relay.
- **Groups, not capabilities.** To show a proposal, the broker connects to the relay's control socket
  (`/run/om-telegram/control.sock`, `om-telegram:om-admin` 0660, inside the 0710 folder of group `om-browser-auth`).
  The broker's unit has no capabilities, so it is given those two groups (`SupplementaryGroups=om-admin
  om-browser-auth`). The alternative, `CAP_DAC_READ_SEARCH`, would let it read every file. The relay admits uid 0
  only there, and every other socket open to those groups classifies its peer from the kernel and serves the broker
  nothing.
- `om-pm-adopt.service` runs adoption as root with the broker's sandbox and no `[Install]`: only the release, a
  binding and `secrets adopt apply` start it.
- **One writable folder outside its state.** The request unit may write `/etc/om/browser-policies`
  (`ReadWritePaths=-`, the rest of `/etc` stays read-only) for the one [certificate window](#certificate-exceptions)
  file; the relay and adoption units may not.

<a id="backups"></a>

### Backups

The store is the only copy on dev of every password that is not synced, so it has its own backup: the third lane of
the existing preservation arrangement, beside OM Hermes's and OM Browser's. A backup runs only when the owner runs it
(OD10); nothing schedules one. Run it whenever `secrets tree password-manager` shows "changes not backed up".

```bash
sudo omctl secrets backup                       # the plan: store, last backup, changes since, repository
sudo omctl secrets backup apply                 # encrypt, publish, read back
```

- **Before the first one.** `age_recipient` in `/etc/om/hermes.json` must hold the public `age1…` line of the
  age recovery identity. OM Hermes, OM Browser and Password Manager backups all use this one recipient. The
  existing identity is [kept in Infisical](#age-recovery-identity).
  Make a new one only if none exists
  ([Hermes setup, step 6](../agents/HERMES.md#set-it-up)). The plan shows what is missing (the deploy key,
  `lfs_cap_bytes`) as ✕ lines.
- **What it does.** Under the broker's write lock it takes a snapshot of `store.json` and streams it from memory
  through `zstd` and `age`, encrypted to that recipient; nothing unencrypted reaches the disk. The payload goes to
  the private repository configured in `state_repo`, branch `om-password-manager` (no history), as
  `om-password-manager/payload/<UTC>.tar.zst.age` in Git LFS beside a numbers-only record, with Hermes's deploy
  key, its pinned host key and the shared LFS cap. It counts only after a fresh clone reads it back; then
  the backup takes the broker's write lock again and updates `backup.json` only if the live store still
  matches the snapshot. A live restore holds the same lock until it updates the receipt. A backup skips publication only
  when the current branch still contains the payload and matching record for this exact snapshot
  and recipient. A restore can reuse a generation number. To distinguish snapshots, the private
  local commit record keeps a digest of the entire store. That digest stays out of Git, status,
  the broker audit and the receipt. An older commit record without this proof requires a fresh backup.
  [Configure the destination](../agents/HERMES.md#preservation-and-restore) before backup or restore.
- **What it refuses.** A store that is not adopted, missing, corrupt or from a newer release; an unresolved 4.4
  write in the broker's journal; no recovery recipient; and a payload over the LFS cap. The lane has no reserved
  share of that cap, so OM Browser backups can fill it first, and a Password Manager backup is then refused with
  the cap message.
- **Not in it:** the audit trail. The backup holds the store, and a restore keeps the live audit.
- **The count.** `secrets tree password-manager` prints the changes not backed up yet, and the JSON of `pm.tree` and `pm.status`
  carries `backup` (`generation`, `backed_up_generation`, `pending_changes` and, when needed, `backup_warning`).
  After a file restore with no verified publication here, `backed_up_generation` is null. The count starts
  at the restored generation. The Passwords page shows the count, including zero, alongside the warning
  until a backup is verified at this destination. A receipt without a repository or branch gives
  a warning and no count. Reading status leaves it untouched. The next successful backup replaces it.

**Restore** works like OM Browser's ([BROWSER.md](../browser/BROWSER.md#restore-re-encrypt-on-laptop-1-import-here)): the recovery
identity never comes to dev. On each Windows workstation, set your GitHub account once in advance in
`%USERPROFILE%\.config\om\settings.toml` (`New-Item -ItemType Directory -Force "$env:USERPROFILE\.config\om" | Out-Null; [IO.File]::WriteAllText("$env:USERPROFILE\.config\om\settings.toml", 'github_user = "YOUR_GITHUB_USER"')`) so `Export-BrowserRestore.ps1` only accepts repositories under that account.

1. `sudo omctl secrets backup restore` lists the published backups, newest last, and the steps.
2. `sudo omctl secrets backup restore --import-prepare` makes a one-use transport key, root-only and valid 24
   hours, and prints only its recipient.
3. First [save the recovery identity as a file](#age-recovery-identity) on your workstation. There,
   `pwsh -NoProfile -File .\machines\windows\Export-BrowserRestore.ps1 -Store password-manager -Repository OWNER/REPO -Recipient
   <recipient> -Identity <recovery.txt> -Out <file> [-Payload NAME]` re-encrypts the chosen backup to that
   recipient. Use the configured Hermes `state_repo` for `OWNER/REPO`. Without `-Apply` it shows the plan; with it, it writes the file and prints `IMPORT SHA-256`. Copy the
   file to dev (`scp <file> YOUR_MACHINE_NAME:Downloads/password-manager-import.age`).
4. `sudo omctl secrets backup restore --import ~/Downloads/password-manager-import.age --target scratch`
   decrypts it in memory and prints the same SHA-256 to compare. It checks every member against the manifest, the
   store's own integrity check, its store id and generation, and compares it with the live store ("identical",
   "N changes ahead", another store). `apply` records only the verdict.
5. To replace the live store, prepare and re-encrypt again, then `... --target live apply`. It asks the owner to
   type `RESTORE-PASSWORD-MANAGER` at the terminal (an agent never types it), and says so in capitals when the live
   store is ahead. Then, under the broker's write lock, it copies the live store to
   `/var/lib/om/password-manager/restore-rollback/<UTC>/store.json` (never deleted: a whole store, root-only,
   that keeps what the 30-day purge removes from the live one), replaces it atomically
   and reads it back, putting the previous one back if the read-back differs. A live store from a newer release is
   refused before the question; an identical one is left as it is.

The transport key is destroyed after any apply that decrypted. Synced accounts are compared with Infisical at their
next `omctl secrets sync now NAME apply`. On a rebuilt machine the release adopts the bound environments first,
so the live restore sees another store and replaces it after the word, keeping the adopted one in the rollback
folder.

<a id="age-recovery-identity"></a>

**Where the age recovery identity is.** The owner keeps the identity in the protected recovery project
and a second copy on a separate device. Only the owner opens that project. Verify the public line
against the configured recipient before relying on either copy. Agents never handle either identity.

**To compare again,** the owner saves the identity from Infisical as a file on a registered workstation,
runs `age-keygen -y <recovery.txt>` there, and compares the printed `age1…` line with `age_recipient`
in `/etc/om/hermes.json` on dev (reading it needs `sudo`). If the lines ever differ, never change
`age_recipient`: stop and report it, because existing backups open only with the identity they were encrypted to.

**For a restore,** the owner first saves the identity as a file on the workstation; `-Identity <recovery.txt>` names that
file. Delete this temporary file after each comparison or restore; the copy in Infisical and the second copy stay. The
identity never goes to dev, into a chat or into a repository.

**Warning:** if dev is lost, the owner must be able to sign in to Infisical without OS's Password Manager. The backup opens
only with the age recovery identity, so an identity or an Infisical sign-in kept only inside this Password Manager
would leave the backup unreadable exactly when it is needed. Keep a second copy of the identity off dev, in a place
the owner controls.

### Honest limits

These are facts of the owner's decisions, not reasons to refuse anything.

- Any process in an Orca terminal or a coding worker can read and change every Password Manager password, note and
  TOTP seed, synced or not, except the Default, which needs the owner's confirmation (OD4, OD5). That includes code
  that runs there incidentally, such as a dependency's install script.
- A value that reaches Hermes or a coding agent stays in that agent's session history, the old and new values of a
  Default proposal included. Hermes's history is preserved, age-encrypted, in the configured state repository; Claude and
  Codex keep transcripts on dev; the model provider keeps its own records.
- Telegram messages, reveals and Default proposals included, are ordinary cloud messages: OS cannot erase what
  Telegram or a device keeps.
- The Default confirmation stops an agent from changing the Default by itself. It does not hide the values, which
  agents can read anyway.
- An agent may still log in with any entry of an account's history (R8). What it cannot do without you is change
  which password is the Default, by a proposal or by standing another account in for it.
- Plain HTTP sends passwords unencrypted. LAN access depends on the development host network.
  An example subnet is `192.0.2.0/24`.
- A certificate exception trusts whichever device presents the accepted certificate on that host, on every port and
  scheme of it. Chromium keeps its decision about 7 days and OS applies it again from the ledger; a revoke takes
  effect at the next load, when OM Browser's guard closes the tab.
- The store has the bootstrap's protection: root-only files, no encryption at rest.
- An account adopted without a password keeps its `ACCOUNT` record in Infisical after you remove it here; OS says so
  and never adopts it again, but deleting that record is yours to do ([adoption](#the-local-store)).
- The store is backed up only when the owner runs `secrets backup apply`; between backups the store on dev is the
  only copy of unsynced passwords. Anyone holding the recovery identity can read every password, note and TOTP seed
  in a backup. GitHub meters LFS storage and never frees it: every backup adds its size for good.

### Commands

```bash
sudo omctl secrets password-manager PROJECT_ID --with-dev apply
sudo omctl secrets adopt apply
omctl secrets tree {password-manager | password-manager-dev} [--json]
omctl secrets search password-manager example --json
omctl secrets show password-manager EXAMPLE_DEMO
omctl secrets account add password-manager /personal/example/demo/ --label Demo \
    --username demo --origin https://example.com --with-password apply
omctl secrets get password-manager EXAMPLE_DEMO_PASSWORD [--entry e0123456789abcdef]
omctl secrets password add password-manager EXAMPLE_DEMO apply      # hidden prompt, twice
omctl secrets default password-manager EXAMPLE_DEMO e0123456789abcdef apply
omctl secrets note password-manager EXAMPLE_DEMO apply
omctl secrets import password-manager ~/passwords.csv
omctl secrets sync on password-manager github.com vercel neon apply
omctl secrets audit password-manager EXAMPLE_DEMO --limit 20
omctl secrets removed password-manager
omctl secrets restore password-manager r0123456789abcdef apply
omctl secrets cert accept password-manager /lan/nas/admin/ nas.home.arpa:8443   # prints the leaf's sha256
omctl secrets cert accept password-manager /lan/nas/admin/ nas.home.arpa:8443 --sha256 HEX apply
omctl secrets cert revoke password-manager /lan/nas/admin/ nas.home.arpa apply
sudo omctl secrets backup apply
```

Every change prints a plan unless the command ends with `apply`. `account` takes `--label`, `--service`,
`--username`, `--site`, `--origin` (repeatable; on edit it replaces the list), `--login-url`, `--auth-method`,
`--idp-account` and `--totp-auto yes|no`; add also takes `--with-password`, edit `--clear FIELD` and
`--expect-version N`. A note is never an account option: use `secrets note`. `set USERNAME` changes the account's
username. `account remove` removes the account, restorable for 30 days.

## What each family needs

The OS administrator's executors ([ADMIN.md](../run/ADMIN.md)) use two native placements, by these ids.
`sudo omctl host admin setup apply` writes both through the configure transaction, with no
bundle file. The credential service delivers a placement to a step once, only when the step's row
lists it in the capability table (`audience` in `omctl host admin capabilities --json`), the
catalog admits it, setup is recorded and administration is not stopped. Otherwise the step gets
nothing and does not run.

| Placement id | `kind` and path | Rows that need it |
|---|---|---|
| `github-native` | `gh-hosts`, `<home>/.config/gh/hosts.yml` | Family G: `github.identity`, `github.read`, `github.issue.comment`, `github.issue.create`, `github.issue.edit`, `github.pr.create`, `github.pr.merge`, `github.labels.delete`, `github.actions.rerun_failed`, `github.attribution`. Family git: `git.push`. Family D: `dev.pins.publish` |
| `gateway-key` | `ssh-key`, explicitly configured restricted identity with a verified fingerprint | Gateway observations and preview closure |

No other row receives one: Pod starts, the other rows of this machine and task
work use none. `owner.exec` runs as the owner with the owner’s own logins,
and `secrets.reveal` reads a catalog value as root and a Password Manager value through the broker.

- `github-native`: gh must keep the token in `hosts.yml`, for `github.com` and the configured GitHub
  account alone. A login kept in a system keyring is refused at delivery. Every step proves the
  login matches `linux_user` before it acts. The step 1 lock keeps `linux_user` and `github_user`
  at the same built-in value until step 2b.
- `gateway-key` must be a dedicated forced-command identity. Verify the public key fingerprint
  independently. The owner's file must have no group or other permissions, one link and no symlink in its path.
- Any other placement change goes through the reviewed `sudo omctl secrets configure FILE` plan
  and apply, with the bootstrap unchanged. The credential service reads the catalog at every
  delivery, so a change applies from the next step.
- Never place a dev → registered workstation key, a recovery or age identity, OS's own credentials or the bot token:
  the validator refuses them, as above.

A placement in the catalog is metadata only; the file stays where it is and is read at effect time.
This example uses `alex` and `/home/alex` for the configured Linux login and home directory.

```json
"native_placements": {
  "github-native": {"kind": "gh-hosts", "path": "/home/alex/.config/gh/hosts.yml", "owner": "alex",
                    "class": "NATIVE_NONEXPORTABLE", "purpose": "...", "logical_id": "...",
                    "consumers": ["admin-executor"]}
}
```

## Acceptance

- `tests/test_secrets.py` covers, with synthetic mocked inputs, refusal before authentication, exact
  literal bytes, metadata-only output, alias validation, runtime allowlists, collisions and
  sanitized outage handling.
- `tests/test_secrets_admission.py` covers a schema 2 catalog shaped like the live one, every schema
  3 refusal, the `admit()` matrix and the broker's audience rule in every runtime mode: owner
  contexts reach both audiences, coding contexts never reach an admin alias.
- `tests/test_password_manager.py` covers schema 4 and the reserved aliases, the encoding contract
  through a simulated trimming vault, names and ambiguity, and adoption's reads.
  `tests/test_pm_store.py` covers every operation for every caller, the store's refusal states and
  crash safety, history, proposals and their confirmation, restore and the audit;
  `tests/test_pm_csv.py` and `tests/test_pm_sync.py` the import and sync engines;
  `tests/test_pm_cli.py` the commands; `tests/test_pm_integration.py` the CLI, broker, store,
  engines, controller and a stand-in relay wired together. They are mocked: PoD-level proof that
  Member on the real project allows these calls, that OS makes no others, and that the relay and
  the units behave live needs live evidence.
- Run the repository development gate. Live cgroup launches, real Infisical denial and
  cross-project reads need separate recorded evidence; unit success does not prove them.
- The recovery baseline is the provider-supported account and MFA recovery status and the retained
  native copies, plus the Password Manager's own [backups](#backups), which the owner runs. They
  are encrypted to the age recovery identity, so a copy of that identity must stay off dev.
- Real-value admission, installation or release, and credential healing stay separately authorized.

## Infisical secrets

Define the project and environment for each domain explicitly. Use the ordinary-domain discovery
and selection flow above. Never infer a project, path or identity from an example. Use an independent
recovery identity and keep it outside the native placement catalog.
