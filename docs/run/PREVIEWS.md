# Public preview applications

The gateway grants the restricted caller either an exact preview name or a zone. A zone accepts one free label below its suffix, except reserved labels and names with exact grants. An exact reservation blocks the name even inside a zone. A successful check grants no permission to change a permanent site. Use the granted IPv4 address and port. The caller sends the manifest health path during planning and publication. For an exact grant that path must match the configured value. A different path in the plan stops publication. Configure the dedicated account, IdentityFile and verified host key under Host gateway in the protected /etc/ce-edge/client.conf before planning. No general login key is used. Why previews are deliberately unauthenticated is in [SECURITY.md](../secure/SECURITY.md).

The owner-selected policy is **public, no HTTP Basic Auth**. Mandatory `.om/deploy.yaml` makes that explicit. It does not authorize putting credentials, a repository root, Orca or a production database on the internet.

## Contract

| Field | Allowed values |
|---|---|
| Deployment type | `ephemeral` or `canary` |
| Target | The development host in `machine_name` |
| Hostname | One single-label name under the configured `preview.address`. The label `browser` is reserved. |
| Port | 20000–20999 |
| Lifetime (`ttl_minutes`) | 60–10080 minutes in whole hours |

There is no production host. Dev runs only temporary previews.

A complete sample manifest is in [kit/templates/deploy.yaml](../../kit/templates/deploy.yaml).

The configured `web_address` is the private viewer name. Its DNS points only to dev's tailnet address. The old browser label stays reserved. [Private viewer setup](../browser/BROWSER-UI.md#the-private-name).

`command` is an argument array, not a shell string. `working_directory` is a relative project path. Optional `writable_paths` explicitly grants existing project subdirectories; no absolute paths, symlink escapes, `.git`, root, arbitrary environment or inherited cloud credentials.

Public applications run with a separate runtime HOME and a small clean environment (PATH to system tools, PORT/HOST and application hostname). Other developer-home state is hidden; source is bound read-only except explicitly granted paths. Build/install dependencies in the coding project first. Launch `/usr/bin/node`, `python` or `php` against prepared project artifacts—not a global pnpm/agent executable hidden inside the developer's private home.

Applications that need writable Laravel `storage`/`bootstrap/cache` must list exactly those directories and be reviewed. Database/environment secret injection is **not implemented in this public-preview schema**; do not bypass it by adding arbitrary host paths. These controls share the trusted developer UID and are not a hostile-code container boundary.

Deployments REQUIRE a reviewed `.om/deploy.yaml` in the canonical checkout or its task worktree. Use
`omctl preview plan PATH`, then `omctl preview apply PATH` from an administration session: the owner's
own, or an admitted native caller's owner executor under the recorded request. Development preview routes are
intentionally public; do not add authentication unless the owner explicitly changes that policy. Only
ephemeral/canary deployments run on the development host. Preview expiry
stops the service and removes its edge route; it must never remove Git worktrees or evidence.

## Smoke test

On dev owner SSH:

```bash
sudo omctl projects add ce-preview-smoke
sudo omctl projects add ce-preview-smoke apply
cd /home/j3w1/dev/ce-preview-smoke
git init -b main
mkdir -p .ce public
printf 'forge preview OK\n' > public/index.html
vim .om/deploy.yaml
```

Use this example YAML. Substitute your `machine_name`, `preview.address` and `dev_lan` before applying it:

```yaml
schema_version: 1
project: ce-preview-smoke
deployment:
  id: ce-preview-smoke
  type: ephemeral
  target: forge
  hostname: ce-preview-smoke.dev.example.com
  port: 20001
  ttl_minutes: 60
  health_path: /
  working_directory: .
  command:
    - python
    - -m
    - http.server
    - "20001"
    - --bind
    - 192.0.2.66
    - --directory
    - public
  access: public
```

```bash
omctl preview plan /home/j3w1/dev/ce-preview-smoke/.om/deploy.yaml
omctl preview apply /home/j3w1/dev/ce-preview-smoke/.om/deploy.yaml
omctl preview list
```

On your workstation PowerShell:

```powershell
curl.exe -i https://ce-preview-smoke.dev.example.com/
```

Expect HTTP 200, the page text, no `WWW-Authenticate` header, and the `noindex` and `nosniff` headers. **Do not add `-u USER` to curl**: the password prompt that follows comes from curl itself and does not prove the server asks for one. Noindex is a search-engine instruction, not access control.

On dev:

```bash
omctl preview down ce-preview-smoke apply
omctl preview down ce-preview-smoke apply
omctl preview list
```

The first call resolves the hostname from the local registration, stops the service and checks the gateway after closing the route. A repeat with no local mapping reports that the remote state is unknown. Inspect the route list before any retry. Missing systemd unit after cleanup is expected. A genuine stop failure retains local registration and produces an error instead of hiding a running app. Application/source files are never recursively deleted by `down`.

To test expiry, set `ttl_minutes: 60`, apply again and do not remove it by hand. After the deadline plus two timer intervals, check that both preview lists are empty, nothing listens on port 20001, and the public address no longer answers. Source remains. Record the timers' last exit results if cleanup fails; merely having an active timer does not prove an expiry occurred.

## Conflict/rollback rules

A duplicate deployment ID does not silently redeploy or reset TTL; review then `down` followed by `apply`. A claimed port or hostname stops before publication. The gateway checks a route plan before local startup. This can create the empty runtime lock file. On apply, the gateway confirms the existing public binding or explicit absence locally before writing, tests the public change on its own HTTPS listener (`nginx, gateway`), and returns the saved entry in `after`. After a confirmed set, `omctl preview apply` opens the real HTTPS address at `after.health_path` and checks for a trusted certificate, a 2xx response and a matching `X-Gateway-Route` header. If that check fails, it reads `route.list` and sends one `route.undo` only when the entry still matches `after` exactly. Dev serializes gateway preview mutations across `omctl preview apply`, `omctl preview down` and `edge.preview.remove` under `/run/om-preview-edge.lock` so a concurrent close cannot be reversed by a pending undo. The lifetime is never rounded. Local health, gateway checks and the caller's real-address check are required for publication.

If edge publication fails, local cleanup is attempted and its failure is reported separately. An uncertain edge outcome is not called successful; independent expiry is the fallback. Do not remove a registry record simply to make a broken cleanup invisible.

## Health and local/edge state observation

The Workboard's Previews page shows the running count in its shared top bar. It reads the registry
on open, when returning to the page and every 30 seconds while visible. Cards show the hostname,
type, repository and time left. The preview drawer opens with Technical details collapsed.

`om-monitor` observes preview health during its existing sweep and publishes bounded, allowlisted read-only fields inside `monitor-storage.json` (`/run/om-admin/om/monitor-storage.json`). No probes run per page request.

- **Local unit state**: one bounded `systemctl show` read for validated `om-preview-<id>.service` units.
- **Local HTTP health probe**: fixed-address `GET` probe via `curl` (`--disable`, no proxy, no redirects, body discarded to `/dev/null`) to `<dev_lan>:<port><health_path>` with validated `Host: <hostname>`, hard wall-clock per-probe and total sweep deadlines, and no response body stored or shown.
- **Gateway state** comes from the ce-edge/v1 summary and route list. A matching preview also needs a fresh gateway probe (`edge.health`) for its hostname. A missing observation stays unknown. The gateway computes its own expiry in whole hours. The local service stops at its own deadline. The expiry observation covers only `gateway-expire.timer`. Until older previews move, their expiry timer remains unknown without a separate observation.
- **Identity matching and freshness**: `/api/previews` matches published observations against the current local preview record (`id`, `project`, `type`, `hostname`, `port`, `access`, `ttl_minutes`, `expires_at`) and expires stale local, probe, and edge observations independently so a reused ID or stale sweep never inherits `healthy`.

## Cleanup the smoke repository

The test repository is nonempty. `omctl projects unregister` will correctly refuse it. The
lead disposes of completed-objective task resources under [Owner defaults](../agents/ROLES.md#owner-defaults),
without a backup or confirmation. Deleting unfinished source outside that task or the canonical
checkout still needs the owner's explicit scope; only unregister empty roots. Do not weaken the
unregister guard for a temporary test.
