# Development network

## OS Network

This example uses two workstations, a development host called `forge` and an optional gateway.
Replace documentation addresses and example domains with the verified values for your network.

| Path | Access |
| --- | --- |
| Workstation to forge | Tailnet SSH with an independently verified host key |
| Owner to the private viewer | Tailnet HTTPS with owner identity and session checks |
| Forge to gateway | Restricted SSH with a dedicated key and one JSON request |
| Gateway to temporary preview | Granted IPv4 address and port 20000–20999 |

Use [workstation enrollment](../run/SSH.md#workstation-enrollment) for each computer. The gateway
has its own installation and firewall. Keep the SSH private key, DNS service credentials and
site configuration outside the repository. The private viewer does not run through a public preview.

## Public previews

Use one label under the granted preview zone. An exact reservation always wins over a zone.
A route needs a reviewed deployment manifest, an accepted plan, a healthy local application and
a verified gateway response. See [public previews](../run/PREVIEWS.md).

## Verification

Use `omctl net status --json` and `omctl host check --edge` to inspect available observations.
Verify remote access from both registered workstations. A missing observation means unknown.
Before applying a firewall change, keep a second authenticated session available and review the rollback plan.
