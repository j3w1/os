#!/usr/bin/env python3
"""Render the strategy route tables from committed role and Pod profile sources."""
import difflib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'kit/lib'))

SOURCE = ROOT / 'kit/templates/pod-profiles.json'
DOCUMENT = ROOT / 'docs/agents/MODEL-STRATEGY.md'
CARD = ROOT / 'kit/templates/PROFILES.md'
ROLES_DOC = ROOT / 'docs/agents/ROLES.md'
CARD_LIMIT = 2048
BEGIN = '<!-- BEGIN GENERATED MODEL ROUTES -->'
END = '<!-- END GENERATED MODEL ROUTES -->'
SCOUT_BEGIN = '<!-- BEGIN GENERATED SCOUT RECIPES -->'
SCOUT_END = '<!-- END GENERATED SCOUT RECIPES -->'

PROFILE_GUIDANCE = """`kit/templates/pod-profiles.json` is the committed source of worker routes. The toolchain drift report in
`omctl host update status` compares the installed profile seed with `pod config --json` (#590 item 18).
OS reports differences without applying the seed to live Pod. To change a route, edit the JSON,
regenerate with `python3 tools/render-model-strategy.py`, and release."""

REVIEW_GUIDANCE = """For automatic review and Challenger launches, Pod follows the profile chain in order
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
the specific work the owner named. Chain-order review routing takes effect with the companion Pod release for
`j3w1/pod#452`; on Pod `0.23.61` and earlier, Pod's review resolver still prefers a different family first."""

SCOUT_RECIPES = """1. **Tier 0 (Zero-token CLI):** `git`, `gh`, `pod status --all --json`, `orca worktree ps` (never GitHub MCP).
2. **Tier 1 (Direct):** `<5` files and `<15 KB` total read → do directly in-seat.
3. **Tier 2 (Cheap Scout):** `>5` files, `>15 KB`, browser/phone payloads, `>=2` parallel checks, or `>=3` turns → dispatch `scout-fast` for CLI work or `scout` or `scout-deep` for browser work. Cap the digest at `<=2 KB`. Browser Scouts may sign in and fill forms within the task's scope.
4. **Tier 3 (Single right-sized profile):** Dispatch one bounded `build-fast`/`build-deep`/`ui-*`/`review-*` worker.

**UX-3 Scout Recipes:**
- *Codebase sweep:* `scout-fast` → return exact `file:line` table + `<=1.5 KB` summary.
- *Browser/UI inspect:* `scout` or `scout-deep` → [browser Scout routing](../browser/BROWSER.md#browser-scout-routing) → `browser_guide` → snapshot/DOM check → `<=1.5 KB` digest.
- *Multi-angle audit:* up to 4 parallel read-only Scouts (disjoint files/scopes) → synthesize once."""


def load_seeded_profiles(path=SOURCE):
    """Read the committed profile seed, never the live Pod configuration."""
    return json.loads(path.read_text())


def route_markdown(route):
    return '`' + '/'.join(route[key] for key in ('agent', 'model', 'effort')) + '`'


def render(data):
    import om_roles_thin as roles
    from om_hermes_paths import FALLBACK_ROUTES, SETTINGS_DEFAULT

    lines = [BEGIN, '', '_Generated from committed role defaults and Pod profile seed; do not edit this block._',
             '', PROFILE_GUIDANCE]
    lines += ['', '| Standing seat | Route |', '|---|---|']
    for label, routes in (
        ('Director', (roles.ROUTES['director'],)),
        (' and '.join(sorted(roles.OPUS_LEAD_REPOS)) + ' leads', (roles.ROUTES['lead'],)),
        ('All other repository leads', (roles.SMALL_REPO_LEAD_ROUTE,)),
        ('Analyst', roles.ANALYST_DEFAULT_ROUTES),
        ('Coordinator', roles.COORDINATOR_ROUTES_BY_TIER['standard']),
        ('Coordinator (Complex)', roles.COORDINATOR_ROUTES_BY_TIER['complex']),
    ):
        route_text = ' → '.join(map(route_markdown, routes))
        lines.append(f'| {label} | {route_text} |')
    hermes_route = f"`codex/{SETTINGS_DEFAULT['model_id']}/{SETTINGS_DEFAULT['effort']}`"
    if FALLBACK_ROUTES:
        hermes_fallbacks = ' → '.join(map(route_markdown, FALLBACK_ROUTES))
        hermes_cell = f'{hermes_route} → {hermes_fallbacks} (when signed in)'
    else:
        hermes_cell = f'{hermes_route} (no fallback; pinned to Codex subscription)'
    lines += [
        f'| Hermes (OM Hermes) | {hermes_cell} |',
    ]
    lines += ['', '| Pod profile | Role | Ordered routes | On refusal |', '|---|---|---|---|']
    for name, spec in data['profiles'].items():
        normal, _, refusal = spec.partition(' on-refusal ')
        role, *routes = normal.split()
        if not routes:
            raise ValueError(f'Profile {name} has no routes')
        normal_routes = ' → '.join(f'`{route}`' for route in routes)
        refusal_routes = ' → '.join(f'`{route}`' for route in refusal.split())
        lines.append(f'| `{name}` | `{role}` | {normal_routes} | {refusal_routes} |')
    lines += ['', 'OS profile defaults: ' + ', '.join(f'`{role}` → `{profile}`' for role, profile in data['defaults'].items()) + '.',
              'Review agents: ' + ', '.join(f'`{agent}`' for agent in data['review_agents']) + '.',
              '', REVIEW_GUIDANCE, '', END]
    return '\n'.join(lines)


def render_card(data):
    import om_roles_thin as roles
    from om_hermes_paths import FALLBACK_ROUTES, SETTINGS_DEFAULT
    from om_orca_names import DEFAULT_ROUTES, route_label, short_effort, short_model
    opus_leads = ', '.join(sorted(roles.OPUS_LEAD_REPOS))

    def standing(route):
        return route_label(route['model'], route['effort'])

    def scope(seat):
        servers = roles.ROLE_BROWSER_POLICY[seat]['servers']
        names = {'om-browser': 'main'}
        return ', '.join(f'{names[name]} {mode}' + (' (' + ', '.join(tools) + ')' if tools else '')
                         for name, (mode, tools) in servers.items()) or 'none'

    seats = [
        ('Director', standing(roles.ROUTES['director']), 'director'),
        ('Leads', standing(roles.ROUTES['lead']) + f' ({opus_leads}) / '
         + standing(roles.SMALL_REPO_LEAD_ROUTE), 'lead'),
        ('Coordinator', 'Standard ' + '>'.join(short_model(route['model']) for route in roles.COORDINATOR_DEFAULT_ROUTES)
         + f" {short_effort(roles.COORDINATOR_DEFAULT_ROUTES[0]['effort'])} / Complex "
         + '>'.join(route_label(route['model'], route['effort']) for route in roles.COORDINATOR_ROUTES_BY_TIER['complex']),
         'coordinator'),
        ('Analyst', ' → '.join(standing(r) for r in roles.ANALYST_DEFAULT_ROUTES), 'analyst'),
        ('Hermes', ' → '.join([route_label(SETTINGS_DEFAULT['model_id'], SETTINGS_DEFAULT['effort']),
                               *(route_label(r['model'], r['effort']) for r in FALLBACK_ROUTES)]), 'hermes'),
        ('Owner', 'opt in', 'owner'),
    ]
    def seat_line(label, route, seat):
        s = scope(seat)
        return f'- {label}: {route}' + (f' | {s}' if s != 'none' else '')

    lines = ['# Profiles', '', 'Default scope: none', '']
    lines.extend(seat_line(label, route, seat) for label, route, seat in seats)
    lines += ['', 'Ask: Director/lead cards, coordinator cards + lead FYI, Analyst dispatcher, worker coordinator.',
              '', 'Pod profiles (bare opus/sonnet/fable = claude-max)']
    def profile_route(entry):
        agent, model, effort = entry.split('/')
        label = route_label(model, effort)
        if agent == 'antigravity' and model.startswith('claude-'):
            return f'agy-{label}'
        return label

    for name, spec in data['profiles'].items():
        normal, _, refusal = spec.partition(' on-refusal ')
        role, *routes = normal.split()
        refusal_routes = refusal.split()
        browser_scope = role.partition('+mcp:')[2] or 'none'
        rendered = ' → '.join(profile_route(route) for route in routes)
        line = f'- {name}: {rendered}' + (f' | {browser_scope}' if browser_scope != 'none' else '')
        if refusal_routes:
            rendered = ' → '.join(profile_route(route) for route in refusal_routes)
            line += f' | refusal {rendered}'
        lines.append(line)

    guides = '/usr/local/lib/om/docs/'
    routing = guides + 'agents/MODEL-STRATEGY.md'
    lines += ['', 'Rules',
              '- [Pod profiles and Claude seat rules][r].',
              '- Coordinator fallback: auto, no cards [r].',
              '- [Normal review][r]: profile chain order (fresh session; Claude last in chain).',
              '- Browser/phone: scout/scout-deep --exclude-agent codex. '
              f'[Browser]({guides}browser/BROWSER.md#browser-scout-routing).',
              '- Cap: 1 Delegated round, any size, no send/money/data/security risk. '
              f'Repeat/risk/Pod refusal → card. [Review]({guides}agents/ROLES.md#owner-defaults)',
              '- dark-only j3w1 Theme '
              'for OS unless j3w1 overrides.',
              '', f'[r]: {routing}']
    text = '\n'.join(lines) + '\n'
    if len(text.encode('utf-8')) > CARD_LIMIT:
        raise ValueError(f'PROFILES.md exceeds {CARD_LIMIT} bytes: {len(text.encode("utf-8"))}')
    return text


def replace_block(text, begin, end, block):
    if text.count(begin) != 1 or text.count(end) != 1:
        raise ValueError('Expected one block starting with ' + begin)
    before, rest = text.split(begin, 1)
    _, after = rest.split(end, 1)
    return before + block + after


def updated(text, block):
    text = replace_block(text, BEGIN, END, block)
    return replace_block(text, SCOUT_BEGIN, SCOUT_END, '\n'.join((SCOUT_BEGIN, SCOUT_RECIPES, SCOUT_END)))


def updated_roles(text, data):
    import om_roles_thin as roles
    from om_hermes_paths import FALLBACK_ROUTES, SETTINGS_DEFAULT
    from om_orca_names import DEFAULT_ROUTES, route_label
    opus_leads = ', '.join(sorted(roles.OPUS_LEAD_REPOS))

    def role_label(route):
        return route_label(route['model'], route['effort'])

    worker_routes = []
    for role in ('implement', 'review'):
        profile = data['defaults'][role]
        routes = data['profiles'][profile].partition(' on-refusal ')[0].split()[1:]
        labels = []
        for route in routes:
            agent, model, effort = route.split('/')
            label = route_label(model, effort)
            if agent == 'antigravity' and model.startswith('claude-'):
                label = f'agy-{label}'
            labels.append(label)
        worker_routes.append(f'`{profile}` ' + ' → '.join(f'`{label}`' for label in labels))
    hermes_roles = ' → '.join([f"`{route_label(SETTINGS_DEFAULT['model_id'], SETTINGS_DEFAULT['effort'])}`",
                               *(f"`{route_label(r['model'], r['effort'])}`" for r in FALLBACK_ROUTES)])
    cells = {
        'OM Hermes': f"Hermes {hermes_roles}" + (' (when signed in)' if FALLBACK_ROUTES else ''),
        'Director': f"`{role_label(roles.ROUTES['director'])}`",
        'Repository lead': f"`{role_label(roles.ROUTES['lead'])}` ({opus_leads}), "
                           f'`{role_label(roles.SMALL_REPO_LEAD_ROUTE)}` (other repositories)',
        'Coordinator': '; '.join(
            f'{tier.title()} ' + ' → '.join(f'`{role_label(route)}`' for route in routes)
            for tier, routes in roles.COORDINATOR_ROUTES_BY_TIER.items()
        ),
        'Workers and reviewers': ', '.join(worker_routes),
        'Analyst': ' → '.join(f'`{role_label(route)}`' for route in roles.ANALYST_DEFAULT_ROUTES),
    }
    for label, route in cells.items():
        prefix = f'| {label} | '
        if text.count('\n' + prefix) != 1:
            raise ValueError(f'Expected one role table row for {label}')
        before, _, row = text.partition('\n' + prefix)
        _, separator, rest = row.partition(' | ')
        if not separator:
            raise ValueError(f'Missing route cell for {label}')
        text = before + '\n' + prefix + route + separator + rest
    return text


def main():
    data = load_seeded_profiles()
    old = DOCUMENT.read_text()
    new = updated(old, render(data))
    card = render_card(data)
    old_roles = ROLES_DOC.read_text()
    new_roles = updated_roles(old_roles, data)
    if '--check' in sys.argv:
        if old != new:
            print(''.join(difflib.unified_diff(old.splitlines(True), new.splitlines(True))))
            return 1
        if not CARD.is_file() or CARD.read_text() != card:
            print('FAIL: PROFILES.md is stale. Run python3 tools/render-model-strategy.py.')
            return 1
        if old_roles != new_roles:
            print(''.join(difflib.unified_diff(old_roles.splitlines(True), new_roles.splitlines(True),
                                             fromfile=str(ROLES_DOC), tofile='generated role routes')))
            return 1
        print('PASS model strategy: generated routes and profiles card match committed sources')
        return 0
    DOCUMENT.write_text(new)
    CARD.write_text(card)
    ROLES_DOC.write_text(new_roles)
    print('Wrote generated model routes, role table and profiles card.')
    return 0


if __name__ == '__main__':
    import om_settings
    om_settings.pin_public_defaults()
    raise SystemExit(main())
