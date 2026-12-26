#!/usr/bin/env python3
"""Vendor the pinned j3w1-theme export and derive the kit's theme artifacts from it.

Two jobs, both checked:

  --vendor --from GITDIR   copy the consumed exports out of a j3w1/theme clone's GIT OBJECTS
                           at the pinned revision (never its working tree, which may be
                           dirty), verify each one against that revision's
                           exports/digests.json, and record the digests in theme.lock.json.
  (default) / --check      derive kit/lib/ce_dev/theme.py, the shell palette
                           kit/templates/ce-theme.sh, OM Hermes's skin
                           kit/templates/hermes-seed/skins/j3w1.yaml and OM Browser's private UI
                           stylesheet kit/browser/ui/static/theme.css from the vendored copy; --check
                           fails on any drift and re-verifies every vendored digest offline.
  --deviation-report       print the browser UI's deviation report in the format of the vendored
                           agents/consume.md, for a pull request body.

Consumes semantic roles only (never --color-primitive-*), per the theme's consumption
contract. Every colour in theme.css is var(--color-<role>) of a role the component JSON
names for that part or state, never a literal.
Credit: j3w1 UI Theme Spec, https://github.com/j3w1/theme (exports MIT).
"""
import base64, hashlib, json, pathlib, re, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
VENDOR = ROOT / 'vendor/j3w1-theme'
TOKENS = VENDOR / 'exports/tokens.css'
LOCK = ROOT / 'theme.lock.json'
OUT_PY = ROOT / 'kit/lib/ce_dev/theme.py'
OUT_SH = ROOT / 'kit/templates/ce-theme.sh'
OUT_SKIN = ROOT / 'kit/templates/hermes-seed/skins/j3w1.yaml'
OUT_UI_CSS = ROOT / 'kit/browser/ui/static/theme.css'
# Consumed role groups; terminal.* feeds only the shell palette (the console's 24-bit
# output bypasses the ANSI slots) and code/diagnostic are not drawn by the console.
GROUPS = ('surface', 'text', 'border', 'interaction', 'action', 'status', 'chart', 'icon', 'diff')
#: The components the console maps. Their JSON is vendored so the tests can hold each
#: declared state's computed colour to the specification, not to a copy of it.
CONSOLE_COMPONENTS = ('badge', 'button', 'card', 'chart', 'command-palette', 'dialog', 'empty-state',
                      'loading-indicator', 'progress', 'radio-group', 'sidebar-nav', 'table', 'tabs',
                      'text-field', 'toolbar')
#: The components OM Browser's private UI draws (kit/browser/ui/static/theme.css). Chart and the
#: command palette are the console's only.
UI_COMPONENTS = ('alert', 'badge', 'button', 'card', 'checkbox', 'dialog', 'empty-state', 'file-input',
                 'icon-button', 'link', 'list', 'loading-indicator', 'progress', 'radio-group',
                 'scrollbar', 'search-field', 'select', 'sidebar-nav', 'switch', 'table', 'tabs',
                 'text-field', 'textarea', 'toast', 'toolbar')
COMPONENTS = tuple(sorted(set(CONSOLE_COMPONENTS) | set(UI_COMPONENTS)))
DIGESTED = ('exports/tokens.css', 'exports/theme.compact.md') + tuple(
    'exports/components/%s.json' % c for c in COMPONENTS)
#: The digest list itself: pinned in the lock by its own sha256 (it cannot list itself).
DIGEST_LIST = 'exports/digests.json'
#: Files digests.json does not cover, pinned by their Git blob id at the pinned revision.
#: A new pin changes these deliberately: --vendor refuses and prints the ids it found.
#: agents/consume.md holds the deviation-report format --deviation-report prints.
PINNED_BLOBS = {
    'LICENSE.md': '5710d0e41261a1e5fc57f1fb118434d25f7988fd',
    'agents/consume.md': '2d317fdf9f6e76d644347fd2fdff827315c682ee',
    'schemas/json/theme.lock.schema.json': 'bbee2c0f3d7ed8c0a707ddbdae5aedc71c223583',
}
LOCK_SCHEMA = VENDOR / 'schemas/json/theme.lock.schema.json'


def digest(data: bytes) -> str:
    """The theme's algorithm: sha256 over the file bytes with LF line endings, base64."""
    return 'sha256-' + base64.b64encode(hashlib.sha256(data.replace(b'\r\n', b'\n')).digest()).decode()


def blob_id(data: bytes) -> str:
    """Git's object id for a blob, computed without git."""
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def roles():
    css = TOKENS.read_text()
    root = css.split(':root', 1)[1].split('}', 1)[0]
    out = {}
    for name, value in re.findall(r'--color-([a-z0-9-]+):\s*([^;]+);', root):
        if name.startswith('primitive-'):
            continue
        group = name.split('-', 1)[0]
        if group in GROUPS:
            out[name] = value.strip()
    if len(out) < 100:
        raise SystemExit('Vendored tokens.css yielded too few roles; refusing to regenerate.')
    return out


TERMINAL = ('bg', 'fg', 'cursor', 'selection-bg', 'selection-text') + tuple('ansi-%d' % n for n in range(16))


def terminal_roles():
    """The default profile's terminal roles (status observed, eligibility use).

    Only the :root block: the heritage profile is historical-only and the extended one is
    not an approved profile, so neither may be delivered."""
    css = TOKENS.read_text()
    root = css.split(':root', 1)[1].split('}', 1)[0]
    found = dict(re.findall(r'--color-terminal-([a-z0-9-]+):\s*(#[0-9a-fA-F]{6});', root))
    missing = [name for name in TERMINAL if name not in found]
    if missing:
        raise SystemExit('Vendored tokens.css lacks terminal roles ' + ', '.join(missing) + '; refusing to regenerate.')
    return {name: found[name].lower() for name in TERMINAL}


# ---------------------------------------------------------------- renderers

def render_sh(t, lock):
    """A POSIX snippet that sets the terminal's own palette from the terminal roles.

    OSC 4 (the 16 colours), 10/11/12 (text, background, cursor) and 17/19 (selection) on
    xterm-compatible terminals; ESC ] P on the Linux console, which has no OSC palette."""
    osc = ''.join('\\033]4;%d;%s\\007' % (n, t['ansi-%d' % n]) for n in range(16))
    special = ''.join('\\033]%s;%s\\007' % (code, t[name]) for code, name in
                      (('10', 'fg'), ('11', 'bg'), ('12', 'cursor'), ('17', 'selection-bg'), ('19', 'selection-text')))
    console = ''.join('\\033]P%x%s' % (n, t['ansi-%d' % n][1:]) for n in range(16))
    return f'''# GENERATED by tools/gen-theme.py from vendor/j3w1-theme {lock['ref']} ({lock['revision'][:12]}) — do not edit.
# Installed as /etc/profile.d/ce-theme.sh; the generated ~/.zshrc sources it too.
#
# j3w1 UI Theme Spec, https://github.com/j3w1/theme: the default profile's terminal roles.
# It sets the terminal's own palette, so everything that draws with the 16 ANSI colours
# (the prompt, ls, git, vim) draws in j3w1 colours. Only an interactive shell on a
# terminal is themed: never a pipe or a script, TERM=dumb, tmux or screen, a NO_COLOR
# session, or one with CE_THEME=off. The palette is not reset on logout, because a
# nested ssh would otherwise take it from the shell that is still open.
ce_theme_apply() {{
  case $- in *i*) ;; *) return 0 ;; esac
  [ -t 1 ] || return 0
  [ -z "${{NO_COLOR:-}}" ] || return 0
  [ "${{CE_THEME:-}}" != off ] || return 0
  [ -z "${{TMUX:-}}${{STY:-}}" ] || return 0
  [ "${{CE_THEME_SET:-}}" != "$$" ] || return 0
  case "${{TERM:-dumb}}" in
    dumb|unknown) return 0 ;;
    linux) printf '{console}' ;;
    *) printf '{osc}'
       printf '{special}' ;;
  esac
  CE_THEME_SET=$$
}}
ce_theme_apply
unset -f ce_theme_apply
'''


#: OM Hermes's skin: each colour key its skin engine reads (hermes_cli/skin_engine.py, and the
#: full-screen TUI's extra keys) from one semantic role. Branding, spinner and emoji stay Hermes's.
HERMES_SKIN = {
    'banner_border': 'border-strong', 'banner_title': 'text-bright', 'banner_accent': 'border-active',
    'banner_dim': 'text-muted', 'banner_text': 'text-default', 'ui_accent': 'border-active',
    'ui_label': 'text-muted', 'ui_ok': 'status-success-text', 'ui_error': 'status-danger-text',
    'ui_warn': 'status-warning-text', 'prompt': 'text-default', 'input_rule': 'border-default',
    'response_border': 'border-active', 'status_bar_bg': 'surface-chrome', 'status_bar_text': 'text-default',
    'status_bar_strong': 'text-bright', 'status_bar_dim': 'text-subtle', 'status_bar_good': 'status-success-text',
    'status_bar_warn': 'status-warning-text', 'status_bar_bad': 'status-danger-text',
    'status_bar_critical': 'status-danger-fill', 'session_label': 'text-muted', 'session_border': 'border-default',
    'completion_menu_bg': 'surface-overlay', 'completion_menu_current_bg': 'interaction-selection-bg',
    'selection_bg': 'interaction-text-selection-bg', 'shell_dollar': 'text-accent',
    'voice_status_bg': 'surface-chrome',
    # Read only by the full-screen TUI.
    'background': 'surface-canvas', 'ui_primary': 'text-bright', 'ui_text': 'text-default',
    'ui_border': 'border-default', 'ui_tool': 'text-muted', 'ui_thinking': 'text-subtle',
    'diff_added': 'diff-added-emphasis', 'diff_removed': 'diff-removed-emphasis',
}


def render_skin(tokens, lock):
    """OM Hermes's skin: YAML its skin engine loads from ~/.hermes/skins/j3w1.yaml.

    The j3w1 theme is dark only, so the light-terminal overlay repeats the same colours rather
    than falling back to Hermes's default goldenrod on a light background."""
    missing = [role for role in HERMES_SKIN.values() if not re.fullmatch(r'#[0-9a-fA-F]{6}', tokens.get(role, ''))]
    if missing:
        raise SystemExit('Hermes skin roles are missing or not plain colours: ' + ', '.join(missing))
    body = ''.join('  %s: "%s"\n' % (key, tokens[role].lower()) for key, role in HERMES_SKIN.items())
    return (f'# GENERATED by tools/gen-theme.py from vendor/j3w1-theme {lock["ref"]} ({lock["revision"][:12]}) — do not edit.\n'
            '# Installed as ~/.hermes/skins/j3w1.yaml by an OM Hermes start or restart, and selected by the\n'
            '# managed configuration (display.skin). j3w1 UI Theme Spec, https://github.com/j3w1/theme.\n'
            'name: j3w1\n'
            'description: "j3w1 UI Theme Spec, default profile: true black, rose text, red accents"\n'
            'colors:\n' + body + 'light_colors:\n' + body)


def render_py(tokens, lock):
    lines = [
        '"""GENERATED by tools/gen-theme.py from vendor/j3w1-theme — do not edit.',
        '',
        f"j3w1 UI Theme Spec {lock['ref']} ({lock['revision'][:12]}), https://github.com/j3w1/theme",
        'Semantic roles only; deviations recorded in theme.lock.json.',
        '"""',
        f"PIN = {lock['ref']!r}",
        f"REVISION = {lock['revision']!r}",
        f"PROFILE = {lock['profile']!r}",
        '# Non-colour channel: status must never be colour-only.',
        "GLYPHS = {'ok': '\\u2713', 'fail': '\\u2715', 'warn': '!', 'info': 'i',",
        "          'neutral': '\\u00b7', 'busy': '\\u22ef', 'added': '+', 'removed': '\\u2212', 'changed': '~'}",
        'ROLES = {',
    ]
    for k in sorted(tokens):
        lines.append(f'    {k!r}: {tokens[k]!r},')
    lines.append('}')
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- OM Browser's private UI
#
# theme.css holds the role custom properties and foundations on :root, a base layer, and one
# class family per component in UI_COMPONENTS with every state its JSON declares. States are
# native pseudo-classes and ARIA attributes (:hover, :focus-visible, :active, :disabled,
# :checked, aria-selected, -current, -pressed, -checked, -invalid, -busy), so a page needs no
# state class and no inline style (the UI's CSP is style-src 'self'). A colour is only ever
# var(--color-<role>) of the role the component JSON names for that part (its tokens) or that
# state (its stateRules, or a role its visual text names), and the role's value in tokens.css
# must equal the JSON's, or the generator refuses.

#: Role groups the private UI draws. Code, diagnostic, diff, terminal and chart are not drawn,
#: except the caret role of the text fields, the diff gutter and emphasis colours of the
#: Workboard's change rows (#755) and the four chart series of the Releases chart's bars and legend.
UI_GROUPS = ('surface', 'text', 'border', 'interaction', 'action', 'status', 'icon')
UI_EXTRA_ROLES = ('code-caret', 'diff-added-gutter', 'diff-added-emphasis',
                  'diff-removed-gutter', 'diff-removed-emphasis',
                  'chart-series-1', 'chart-series-2', 'chart-series-3', 'chart-series-4',
                  'chart-grid', 'chart-label', 'diagnostic-warning-underline')
#: Foundations delivered on :root, by custom-property prefix. The focus ring is rebuilt from its
#: roles; the floating shadow is not delivered (elevation is a 1px border, and the components
#: list a shadow among their non-examples).
UI_FOUNDATIONS = ('space-', 'border-width-', 'radius-', 'font-family-mono', 'font-weight-', 'font-size-',
                  'font-line-height-', 'density-', 'motion-duration-', 'z-', 'icon-size-',
                  'layout-content-max', 'layout-app-max')
STATUSES = ('danger', 'warning', 'success', 'info', 'neutral')
#: The non-colour channel of each status (theme.compact.md, "Never colour-only"). The stylesheet
#: draws the glyph itself, with empty alternative text, so a status cannot lose it.
STATUS_GLYPHS = {'danger': '\\2715', 'warning': '!', 'success': '\\2713', 'info': 'i', 'neutral': '\\00B7'}
#: Spec surfaces the private UI cannot or does not express, for the deviation report.
UI_UNSUPPORTED = (
    ('select: the theme-owned listbox popup', 'a native <select> opens the host\'s own picker (a sheet on '
     'Android); option colours apply only where the host draws options itself'),
    ('text-field: the number variant\'s stepper', 'the private UI has no number field'),
    ('toolbar: the overflow menu', 'the menu component is not consumed; the More button is styled, its list is '
     'the page\'s own'),
    ('chart and command-palette', 'the console draws them; the private UI has neither'),
)
ND = ':not(:disabled):not([aria-disabled="true"])'
BW, BE = 'var(--border-width-default)', 'var(--border-width-emphasis)'
UI_LOCK_COMPONENT = 'browser-ui'
#: Colours the spec does not give, each the applied value of one substituted browser-ui deviation in the
#: lock (role -> the deviation's target); the lock says why. They are delivered on :root as --color-<role>.
UI_LOCK_ROLES = {'ce-input-hover-bg': 'input hover background',
                 'ce-pending-edge': 'pending sign-in card and badge chrome'}


def lock_colour(lock, target):
    """The #rrggbb a substituted browser-ui deviation of the lock applies, or the generator refuses."""
    rows = [d for d in lock.get('deviations') or [] if d.get('component') == UI_LOCK_COMPONENT and d.get('target') == target]
    applied = rows[0].get('applied') if len(rows) == 1 else None
    if len(rows) != 1 or rows[0].get('kind') != 'substituted' or not re.fullmatch(r'#[0-9a-fA-F]{6}', str(applied)):
        raise SystemExit(f'theme.lock.json needs one substituted {UI_LOCK_COMPONENT} deviation "{target}" '
                         'whose applied value is a #rrggbb colour; refusing to regenerate.')
    return applied


def ring(colour, kind='control'):
    """The focus ring: 1px dashed at -2px on controls and rows, 2px solid at -3px on
    containers, and the control form at -4px inside a 2px invalid border."""
    width, style, offset = {
        'control': ('--focus-ring-width', '--focus-ring-style', '--focus-offset'),
        'container': ('--focus-ring-container-width', '--focus-ring-container-style', '--focus-offset-container'),
        'invalid': ('--focus-ring-width', '--focus-ring-style', '--focus-offset-invalid'),
    }[kind]
    return {'outline': f'var({width}) var({style}) {colour}', 'outline-offset': f'var({offset})'}


def root_properties():
    """tokens.css :root in order: (name, value) for every custom property of the default profile."""
    css = TOKENS.read_text()
    return re.findall(r'--([a-z0-9-]+):\s*([^;]+);', css.split(':root', 1)[1].split('}', 1)[0])


def ui_roles():
    out = {}
    for name, value in root_properties():
        if name.startswith('color-') and not name.startswith('color-primitive-'):
            role = name[len('color-'):]
            if role.split('-', 1)[0] in UI_GROUPS or role in UI_EXTRA_ROLES:
                out[role] = value.strip()
    if len(out) < 100:
        raise SystemExit('Vendored tokens.css yielded too few UI roles; refusing to regenerate.')
    return out


class UISheet:
    """theme.css as blocks: ('rule', selectors, declarations), ('hover', [rules]) or ('comment', text)."""

    def __init__(self, lock):
        self.roles = ui_roles()
        self.lock_roles = {role: lock_colour(lock, target) for role, target in UI_LOCK_ROLES.items()}
        self.spec = {c: json.loads((VENDOR / 'exports/components' / (c + '.json')).read_text()) for c in UI_COMPONENTS}
        self.decisions, self.blocks = set(), []

    # -- colours, each one checked against the component JSON and tokens.css
    def role(self, name):
        if name not in self.roles:
            raise SystemExit(f'theme.css names the role {name}, which the vendored tokens.css lacks.')
        return 'var(--color-%s)' % name

    def _var(self, token, where):
        alias = token.get('alias') or ''
        eligibility = token.get('eligibility') or {}
        if not alias.startswith('color.') or token.get('deprecated') or \
                eligibility.get('action') not in ('use', 'use-and-report'):
            raise SystemExit(f'{where}: {alias or token!r} is not a colour role the default profile lets us use.')
        name = alias[len('color.'):].replace('.', '-')
        if self.roles.get(name, '').lower() != str(token.get('value', '')).lower():
            raise SystemExit(f'{where}: {alias} is {token.get("value")} in the component JSON but '
                             f'{self.roles.get(name)} in tokens.css; refusing to regenerate.')
        self.decisions.update(eligibility.get('decisionIds') or [])
        return self.role(name)

    def tok(self, cid, part):
        token = self.spec[cid]['tokens'].get(part)
        if not isinstance(token, dict):
            raise SystemExit(f'{cid}.json has no token {part}.')
        return self._var(token, f'{cid} {part}')

    def state(self, cid, state, slot):
        for r in self.spec[cid]['stateRules']:
            if r['state'] == state and slot in (r.get('tokens') or {}):
                return self._var(r['tokens'][slot], f'{cid} {state}.{slot}')
        raise SystemExit(f'{cid}.json declares no {slot} for the state {state}.')

    def named(self, cid, state, role):
        """A role the state's visual text names ({color.<role>}), for a state or variant the
        JSON describes without a token; its eligibility is taken from a token with that alias."""
        rule = next((r for r in self.spec[cid]['stateRules'] if r['state'] == state), None)
        if rule is None or '{color.%s}' % role not in rule['visual']:
            raise SystemExit(f'{cid} {state}: the visual text does not name color.{role}.')
        for spec in self.spec.values():
            for token in list(spec['tokens'].values()) + [t for r in spec['stateRules'] for t in (r.get('tokens') or {}).values()]:
                if isinstance(token, dict) and token.get('alias') == 'color.' + role:
                    return self._var(token, f'{cid} {state} (visual)')
        raise SystemExit(f'color.{role} has no token in any consumed component to take its eligibility from.')

    def input_hover(self, cid):
        """A text input's hover fill: the spec's role is still checked, the lock's neutral colour is drawn (D83)."""
        self.state(cid, 'hover', 'bg')
        return 'var(--color-ce-input-hover-bg)'

    # -- blocks
    def rule(self, selectors, declarations):
        self.blocks.append(('rule', selectors, declarations))

    def hover(self, *rules):
        """Hover changes, drawn only for hover-capable pointers."""
        self.blocks.append(('hover', rules))

    def supports(self, condition, rules):
        """Rules drawn only where the engine matches the @supports condition."""
        self.blocks.append(('supports', condition, rules))

    def media(self, condition, rules):
        """Rules drawn only where the engine matches the @media condition."""
        self.blocks.append(('media', condition, rules))

    def comment(self, text):
        self.blocks.append(('comment', text))


def ui_base(s):
    r = s.role
    s.comment('base: the page, type, text selection and the default focus ring')
    s.rule('*, *::before, *::after', {'box-sizing': 'border-box'})
    s.rule('html', {'background-color': r('surface-canvas'), 'color': r('text-default'),
                    'font-family': 'var(--font-family-mono)', 'font-size': 'var(--font-size-ui-md)',
                    'line-height': 'var(--font-line-height-ui-md)'})
    s.rule('body', {'margin': '0', 'background-color': r('surface-canvas'), 'color': r('text-default')})
    s.rule('button, input, select, textarea', {'font': 'inherit'})
    s.rule('code, kbd, pre, samp', {'font-family': 'var(--font-family-mono)', 'font-size': 'inherit'})
    s.rule('pre', {'background-color': r('surface-code'), 'color': r('text-default')})
    for n in (1, 2, 3):
        s.rule('h%d' % n, {'color': r('text-bright'), 'font-size': 'var(--font-size-h%d)' % n,
                           'line-height': 'var(--font-line-height-h%d)' % n, 'font-weight': 'var(--font-weight-bold)'})
    s.rule('::selection', {'background-color': r('interaction-text-selection-bg'),
                           'color': r('interaction-text-selection-text')})
    s.rule(':focus-visible', {'outline': 'var(--focus-ring)', 'outline-offset': 'var(--focus-offset)'})
    s.rule(':focus:not(:focus-visible)', {'outline': 'none'})
    s.rule('.visually-hidden', {'position': 'absolute', 'width': '1px', 'height': '1px', 'padding': '0',
                                'margin': '-1px', 'overflow': 'hidden', 'clip': 'rect(0 0 0 0)',
                                'white-space': 'nowrap', 'border': '0'})
    s.comment('roles as plain classes, for text and surfaces outside a component')
    for name in ('bright', 'default', 'prose', 'muted', 'subtle', 'accent'):
        s.rule('.text-' + name, {'color': r('text-' + name)})
    for name in ('canvas', 'desktop', 'chrome', 'default', 'raised', 'overlay'):
        s.rule('.surface-' + name, {'background-color': r('surface-' + name)})


def ui_button(s):
    t = lambda p: s.tok('button', p)
    s.comment('button (button.json): .button, .button.secondary, .button.tertiary, .button.destructive, '
              '.button.destructive-filled; loading is aria-busy="true", disabled is :disabled or aria-disabled')
    s.rule('.button', {'display': 'inline-flex', 'align-items': 'center', 'justify-content': 'center',
                       'gap': 'var(--space-4)', 'min-height': 'var(--density-control-height)',
                       'padding': '0 var(--density-control-padding-x)', 'margin': '0',
                       'border': f'{BW} solid {t("root.border")}', 'border-radius': 'var(--radius-none)',
                       'background-color': s.state('button', 'default', 'bg'),
                       'color': s.state('button', 'default', 'fg'), 'font': 'inherit',
                       'text-decoration': 'none', 'white-space': 'nowrap', 'cursor': 'pointer'})
    s.rule('.button.secondary', {'background-color': t('secondary.bg'), 'color': t('secondary.text'),
                                 'border-color': t('secondary.border')})
    s.rule('.button.tertiary', {'background-color': 'transparent', 'color': t('tertiary.text'),
                                'border-color': 'transparent'})
    s.rule('.button.destructive', {'background-color': 'transparent', 'color': t('destructive.text'),
                                   'border-color': t('destructive.border')})
    s.rule('.button.destructive-filled', {'background-color': t('destructive.bg-filled'),
                                          'color': t('destructive.text-filled'), 'border-color': t('destructive.border')})
    on = ':hover' + ND + ':not([aria-busy="true"])'
    s.hover(('.button' + on, {'background-color': s.state('button', 'hover', 'bg'), 'color': s.state('button', 'hover', 'fg')}),
            ('.button.secondary' + on, {'background-color': t('secondary.bg-hover'), 'color': t('secondary.text')}),
            ('.button.tertiary' + on, {'background-color': t('tertiary.bg-hover'), 'color': t('tertiary.text')}),
            ('.button.destructive' + on + ', .button.destructive-filled' + on,
             {'background-color': t('destructive.bg-hover'), 'color': t('destructive.text-hover')}),
            ('.button.destructive' + on + ':focus-visible',
             {'outline-color': s.named('button', 'focus-visible', 'action.destructive.hover-text')}))
    press = ':active' + ND + ':not([aria-busy="true"])'
    s.rule('.button' + press, {'background-color': s.state('button', 'active', 'bg'), 'border-color': t('root.border-active')})
    s.rule('.button.secondary' + press, {'background-color': t('secondary.bg-active'), 'border-color': t('secondary.border-active')})
    s.rule('.button.tertiary' + press, {'background-color': t('tertiary.bg-active'), 'border-color': t('tertiary.border-active')})
    s.rule('.button.destructive' + press + ', .button.destructive-filled' + press,
           {'background-color': t('destructive.bg-active'), 'color': t('destructive.text-hover'),
            'border-color': t('destructive.border-active')})
    s.rule('.button[aria-busy="true"]', {'cursor': 'progress'})
    s.rule('.button[aria-busy="true"]::before', {'content': '"\\22EF" / ""'})
    s.rule('.button[aria-busy="true"] .button-icon', {'display': 'none'})
    s.rule('.button:disabled, .button[aria-disabled="true"]',
           {'background-color': t('root.bg-disabled'), 'color': t('root.text-disabled'),
            'border-color': t('root.border-disabled'), 'cursor': 'not-allowed'})
    s.rule('.button:focus-visible', ring(s.state('button', 'focus-visible', 'outline')))
    s.rule('.button.secondary:focus-visible, .button.tertiary:focus-visible, .button.destructive:focus-visible',
           {'outline-color': t('secondary.ring')})
    s.rule('.button.destructive-filled:focus-visible', {'outline-color': t('destructive.text-filled')})
    s.rule('.button-icon', {'flex': 'none', 'width': 'var(--icon-size-md)', 'height': 'var(--icon-size-md)'})


def ui_icon_button(s):
    t = lambda p: s.tok('icon-button', p)
    s.comment('icon button (icon-button.json): .icon-button with aria-label; a toggle carries aria-pressed')
    s.rule('.icon-button', {'display': 'inline-flex', 'align-items': 'center', 'justify-content': 'center',
                            'min-width': 'var(--density-control-height)', 'min-height': 'var(--density-control-height)',
                            'padding': '0', 'margin': '0', 'border': f'{BW} solid transparent',
                            'border-radius': 'var(--radius-none)', 'background-color': t('root.bg'),
                            'color': t('root.text'), 'font': 'inherit', 'cursor': 'pointer'})
    s.rule('.icon-button svg', {'width': 'var(--icon-size-md)', 'height': 'var(--icon-size-md)',
                                'stroke': t('icon.stroke'), 'fill': 'none'})
    s.hover(('.icon-button:hover' + ND, {'background-color': t('root.bg-hover')}))
    s.rule('.icon-button:active' + ND, {'background-color': t('root.bg-active'), 'border-color': t('root.border-active')})
    s.rule('.icon-button[aria-pressed="true"]', {'background-color': t('root.bg-toggled'), 'color': t('root.text-toggled'),
                                                 'border-color': t('root.border-toggled')})
    s.rule('.icon-button[aria-pressed="true"] svg', {'stroke': 'currentColor'})
    s.rule('.icon-button:disabled, .icon-button[aria-disabled="true"]',
           {'background-color': t('root.bg-disabled'), 'color': t('root.text-disabled'),
            'border-color': t('root.border-disabled'), 'cursor': 'not-allowed'})
    s.rule('.icon-button:disabled svg, .icon-button[aria-disabled="true"] svg', {'stroke': 'currentColor'})
    s.rule('.icon-button:focus-visible', ring(t('root.ring')))
    s.rule('.icon-button[aria-pressed="true"]:focus-visible', {'outline-color': t('root.ring-toggled')})


SCROLLBAR_FORCED = ('*', {'scrollbar-color': 'auto'})


def ui_scrollbar(s):
    """The generated sheet supplies a thin native fallback. Live kit pages draw the ★98 overlay."""
    t = lambda p: s.tok('scrollbar', p)
    track = t('track.bg')
    thumb, hover = t('thumb.bg'), t('thumb.hover-bg')
    contract = {'color-scheme': 'dark'}
    s.comment('scrollbar (scrollbar.json): thin native fallback for pages without the kit overlay')
    s.rule('html, *', contract)
    s.rule('.scrollbar', {'box-sizing': 'border-box', 'display': 'block', 'max-width': '100%', 'max-height': '11rem',
                          'overflow': 'auto', 'padding': 'var(--space-8) var(--space-12)',
                          'background-color': t('root.bg'), 'color': t('root.text'),
                          'border': f'{BW} solid {t("root.border")}', 'border-radius': 'var(--radius-none)', **contract})
    s.rule('.scrollbar:focus-visible', ring(s.state('scrollbar', 'focus-visible', 'outline'), 'container'))
    s.supports('selector(::-webkit-scrollbar)', (
        ('::-webkit-scrollbar', {'width': '4px', 'height': '4px', 'background': 'transparent'}),
        ('::-webkit-scrollbar-track, ::-webkit-scrollbar-corner', {'background': 'transparent'}),
        ('::-webkit-scrollbar-thumb', {'background-color': thumb}),
        ('::-webkit-scrollbar-thumb:active', {'background-color': hover}),
        ('@media (prefers-contrast: more)', (
            ('::-webkit-scrollbar-track', {'background': track}),
        )),
        ('@media (hover: none)', (
            ('::-webkit-scrollbar', {'width': 'auto', 'height': 'auto', 'background': 'initial'}),
            ('::-webkit-scrollbar-thumb, ::-webkit-scrollbar-thumb:active', {'background-color': 'initial'}),
        )),
    ))
    s.supports('not selector(::-webkit-scrollbar)', (
        ('*', {'scrollbar-width': 'thin', 'scrollbar-color': thumb + ' transparent'}),
    ))
    s.media('(hover: none)', (('*', {'scrollbar-width': 'auto', 'scrollbar-color': 'auto'}),))


def ui_link(s):
    t = lambda p: s.tok('link', p)
    s.comment('link (link.json): a.link, a.link.standalone; the current page is aria-current="page"')
    s.rule('.link', {'color': t('root.text'), 'text-decoration-line': 'underline', 'text-decoration-color': t('root.underline'),
                     'text-decoration-thickness': BW, 'text-underline-offset': 'var(--space-2)',
                     'border-radius': 'var(--radius-none)', 'cursor': 'pointer'})
    s.rule('.link:visited', {'color': t('root.text-visited')})
    s.rule('.link.standalone', {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-4)'})
    s.rule('.link.standalone::after', {'content': '"\\2192" / ""', 'color': t('icon.stroke')})
    s.hover(('.link:hover:not([aria-current="page"])',
             {'background-color': t('root.bg-hover'), 'color': t('root.text-hover'),
              'text-decoration-color': 'currentColor', 'text-decoration-thickness': BE}))
    s.rule('.link[aria-current="page"]', {'color': t('root.text-current'), 'text-decoration-line': 'none',
                                          'border-bottom': f'{BE} solid {t("root.indicator")}'})
    s.rule('.link:focus-visible', ring(t('root.ring')))


def ui_fields(s):
    """The parts every form control shares: label, required mark, help and message."""
    t = lambda p: s.tok('text-field', p)
    s.comment('field parts (text-field.json): .field-label, .required-mark, .field-help, .field-message')
    s.rule('.field-label', {'color': t('label.text'), 'font-size': 'var(--font-size-ui-sm)',
                            'line-height': 'var(--font-line-height-ui-sm)'})
    s.rule('.required-mark', {'color': t('label.required-mark')})
    s.rule('.field-help', {'margin': '0', 'color': t('help.text'), 'font-size': 'var(--font-size-ui-sm)',
                           'line-height': 'var(--font-line-height-ui-sm)'})
    s.rule('.field-message', {'margin': '0', 'color': t('message.text'), 'font-size': 'var(--font-size-ui-sm)',
                              'line-height': 'var(--font-line-height-ui-sm)'})
    s.rule('.field-message::before', {'content': '"\\2715" / ""', 'margin-inline-end': 'var(--space-4)'})


def ui_text_field(s):
    t = lambda p: s.tok('text-field', p)
    box, inp = '.text-field', '.text-field-input'
    s.comment('text field (text-field.json): the box .text-field holds input.text-field-input and optionally '
              '.text-field-affix, .text-field-glyph (shown while the box is aria-busy) and button.text-field-action; '
              'states come from the input: :focus-visible, aria-invalid, readonly, :disabled')
    s.rule(box, {'display': 'flex', 'align-items': 'stretch', 'min-width': '0',
                 'min-height': 'var(--density-control-height)', 'background-color': s.state('text-field', 'default', 'bg'),
                 'color': s.state('text-field', 'default', 'fg'),
                 'border': f'{BW} solid {s.state("text-field", "default", "border")}',
                 'border-radius': 'var(--radius-none)', 'cursor': 'text'})
    s.rule(inp, {'flex': '1 1 auto', 'min-width': '0', 'margin': '0', 'padding': '0 var(--density-control-padding-x)',
                 'background-color': 'transparent', 'color': t('input.text'), 'border': '0',
                 'border-radius': 'var(--radius-none)', 'font': 'inherit', 'caret-color': t('input.caret')})
    s.rule(inp + ':focus-visible', {'outline': 'none'})
    s.rule(inp + '::placeholder', {'color': t('input.placeholder'), 'font-style': 'italic', 'opacity': '1'})
    s.rule(inp + '::selection', {'background-color': t('input.selection-bg'), 'color': t('input.selection-text')})
    s.rule(inp + '.numeric', {'text-align': 'end', 'font-variant-numeric': 'tabular-nums'})
    s.rule('.text-field-affix', {'display': 'inline-flex', 'align-items': 'center', 'padding': '0 var(--space-8)',
                                 'white-space': 'nowrap', 'color': t('affix.text'),
                                 'border-inline-end': f'{BW} solid {t("affix.border")}'})
    s.rule('.text-field-affix.suffix', {'border-inline-end': '0', 'border-inline-start': f'{BW} solid {t("affix.border")}'})
    s.rule('.text-field-glyph', {'display': 'none', 'align-items': 'center', 'padding': '0 var(--space-8)',
                                 'color': t('loading.glyph')})
    s.rule('.text-field-action', {'padding': '0 var(--space-8)', 'margin': '0', 'background-color': 'transparent',
                                  'border': '0', 'border-inline-start': f'{BW} solid {t("affix.border")}',
                                  'border-radius': 'var(--radius-none)', 'color': t('action.text'), 'font': 'inherit',
                                  'white-space': 'nowrap', 'cursor': 'pointer'})
    s.hover((box + ':hover:not(:has(' + inp + ':disabled)):not(:has(' + inp + '[readonly]))',
             {'background-color': s.input_hover('text-field')}),
            ('.text-field-action:hover' + ND, {'background-color': t('action.bg-hover')}))
    s.rule(box + ':has(' + inp + ':focus-visible)',
           dict(ring(s.state('text-field', 'focus-visible', 'outline')),
                **{'border-color': s.state('text-field', 'focus-visible', 'border')}))
    s.rule(box + ':has(' + inp + '[aria-invalid="true"])',
           {'border-color': s.state('text-field', 'invalid', 'border'), 'border-width': BE})
    s.rule(box + ':has(' + inp + '[aria-invalid="true"]:focus-visible)',
           dict(ring(s.state('text-field', 'invalid+focus-visible', 'outline'), 'invalid'),
                **{'border-color': s.state('text-field', 'invalid+focus-visible', 'border')}))
    s.rule(box + ':has(' + inp + '[readonly])',
           {'background-color': s.state('text-field', 'read-only', 'bg'), 'border-color': 'transparent',
            'border-bottom': f'{BW} dotted {t("root.border-readonly")}', 'cursor': 'default'})
    s.rule(box + ':has(' + inp + '[readonly]:focus-visible)',
           dict(ring(t('root.ring')), **{'border-color': 'transparent', 'border-bottom-color': t('root.border-readonly')}))
    s.rule(box + '[aria-busy="true"] .text-field-glyph', {'display': 'inline-flex'})
    s.rule(box + ':has(' + inp + ':disabled)', {'background-color': t('root.bg-disabled'),
                                               'border-color': t('root.border-disabled'), 'cursor': 'not-allowed'})
    s.rule(inp + ':disabled', {'color': t('input.text-disabled'), 'cursor': 'not-allowed'})
    s.rule('.text-field-action:focus-visible', ring(t('root.ring')))


def ui_textarea(s):
    t = lambda p: s.tok('textarea', p)
    s.comment('textarea (textarea.json): textarea.textarea, with an optional .textarea-count (.over past the limit)')
    s.rule('.textarea', {'display': 'block', 'min-width': '0', 'min-height': 'calc(var(--font-line-height-ui-md) * 3)',
                         'margin': '0', 'padding': 'var(--space-4) var(--density-control-padding-x)',
                         'background-color': s.state('textarea', 'default', 'bg'),
                         'color': s.state('textarea', 'default', 'fg'),
                         'border': f'{BW} solid {s.state("textarea", "default", "border")}',
                         'border-radius': 'var(--radius-none)', 'font': 'inherit', 'caret-color': t('input.caret'),
                         'resize': 'vertical'})
    s.rule('.textarea::placeholder', {'color': t('input.placeholder'), 'font-style': 'italic', 'opacity': '1'})
    s.rule('.textarea::selection', {'background-color': t('input.selection-bg'), 'color': t('input.selection-text')})
    s.hover(('.textarea:hover:not(:disabled):not([readonly])', {'background-color': s.input_hover('textarea')}))
    s.rule('.textarea:focus-visible', dict(ring(s.state('textarea', 'focus-visible', 'outline')),
                                           **{'border-color': s.state('textarea', 'focus-visible', 'border')}))
    s.rule('.textarea[aria-invalid="true"]', {'border-color': s.state('textarea', 'invalid', 'border'), 'border-width': BE})
    s.rule('.textarea[aria-invalid="true"]:focus-visible',
           dict(ring(s.state('textarea', 'invalid+focus-visible', 'outline'), 'invalid'),
                **{'border-color': s.state('textarea', 'invalid+focus-visible', 'border')}))
    s.rule('.textarea[readonly]', {'background-color': t('root.bg-readonly'), 'border-color': 'transparent',
                                   'border-bottom': f'{BW} dotted {t("root.border-readonly")}', 'resize': 'none'})
    s.rule('.textarea[readonly]:focus-visible', {'border-color': 'transparent', 'border-bottom-color': t('root.border-readonly')})
    s.rule('.textarea:disabled', {'background-color': t('root.bg-disabled'), 'color': t('input.text-disabled'),
                                  'border-color': t('root.border-disabled'), 'resize': 'none', 'cursor': 'not-allowed'})
    s.rule('.textarea-count', {'color': t('count.text'), 'font-size': 'var(--font-size-ui-sm)',
                               'line-height': 'var(--font-line-height-ui-sm)'})
    s.rule('.textarea-count.over', {'color': t('count.text-over')})
    s.rule('.textarea-count.over::before', {'content': '"\\2715" / ""', 'margin-inline-end': 'var(--space-4)'})


def ui_search_field(s):
    t = lambda p: s.tok('search-field', p)
    box, inp = '.search-field', '.search-field-input'
    s.comment('search field (search-field.json): the box .search-field holds .search-field-icon, '
              'input.search-field-input (type=search), .search-field-glyph (while aria-busy), '
              'button.search-field-clear and an optional kbd.search-field-kbd; .search-field-status below it')
    s.rule(box, {'display': 'flex', 'align-items': 'stretch', 'min-width': '0',
                 'min-height': 'var(--density-control-height)', 'background-color': s.state('search-field', 'default', 'bg'),
                 'color': s.state('search-field', 'default', 'fg'),
                 'border': f'{BW} solid {s.state("search-field", "default", "border")}',
                 'border-radius': 'var(--radius-none)', 'cursor': 'text'})
    s.rule('.search-field-icon, .search-field-glyph', {'display': 'inline-flex', 'align-items': 'center',
                                                       'padding-inline-start': 'var(--space-8)', 'color': t('icon.stroke')})
    s.rule('.search-field-icon svg', {'width': 'var(--icon-size-md)', 'height': 'var(--icon-size-md)',
                                      'stroke': 'currentColor', 'fill': 'none'})
    s.rule('.search-field-glyph', {'display': 'none', 'color': t('loading.glyph')})
    s.rule(inp, {'flex': '1 1 auto', 'min-width': '0', 'margin': '0', 'padding': '0 var(--density-control-padding-x)',
                 'background-color': 'transparent', 'color': t('input.text'), 'border': '0',
                 'border-radius': 'var(--radius-none)', 'font': 'inherit', 'caret-color': t('input.caret'),
                 'appearance': 'none'})
    s.rule(inp + '::-webkit-search-cancel-button, ' + inp + '::-webkit-search-decoration',
           {'appearance': 'none', 'display': 'none'})
    s.rule(inp + ':focus-visible', {'outline': 'none'})
    s.rule(inp + '::placeholder', {'color': t('input.placeholder'), 'font-style': 'italic', 'opacity': '1'})
    s.rule('.search-field-clear', {'padding': '0 var(--space-8)', 'margin': '0', 'background-color': 'transparent',
                                   'border': '0', 'border-radius': 'var(--radius-none)', 'color': t('clear.text'),
                                   'font': 'inherit', 'cursor': 'pointer'})
    s.rule(box + ':has(' + inp + ':placeholder-shown) .search-field-clear', {'display': 'none'})
    s.rule('.search-field-kbd', {'align-self': 'center', 'margin-inline-end': 'var(--space-8)', 'padding': '0 var(--space-4)',
                                 'color': t('kbd.text'), 'border': f'{BW} solid {t("kbd.border")}',
                                 'font-size': 'var(--font-size-ui-sm)', 'line-height': 'var(--font-line-height-ui-sm)'})
    s.rule('.search-field-status', {'margin': '0', 'color': t('status.text'), 'font-size': 'var(--font-size-ui-sm)',
                                    'line-height': 'var(--font-line-height-ui-sm)'})
    s.hover((box + ':hover:not(:has(' + inp + ':disabled))', {'background-color': s.input_hover('search-field')}),
            ('.search-field-clear:hover' + ND, {'background-color': t('clear.bg-hover')}))
    s.rule(box + ':has(' + inp + ':focus-visible)',
           dict(ring(s.state('search-field', 'focus-visible', 'outline')),
                **{'border-color': s.state('search-field', 'focus-visible', 'border')}))
    s.rule(box + ':has(' + inp + ':focus-visible) .search-field-kbd', {'display': 'none'})
    s.rule(box + '[aria-busy="true"] .search-field-icon', {'display': 'none'})
    s.rule(box + '[aria-busy="true"] .search-field-glyph', {'display': 'inline-flex'})
    s.rule(box + ':has(' + inp + ':disabled)', {'background-color': t('root.bg-disabled'),
                                               'border-color': t('root.border-disabled'), 'cursor': 'not-allowed'})
    s.rule(box + ':has(' + inp + ':disabled) .search-field-icon', {'color': t('input.text-disabled')})
    s.rule(box + ':has(' + inp + ':disabled) .search-field-clear', {'display': 'none'})
    s.rule(inp + ':disabled', {'color': t('input.text-disabled'), 'cursor': 'not-allowed'})
    s.rule('.search-field-clear:focus-visible', ring(t('root.ring')))


def ui_select(s):
    t = lambda p: s.tok('select', p)
    box, sel = '.select', '.select-input'
    s.comment('select (select.json): the box .select holds a native select.select-input; the chevron is drawn '
              'after it, and a multiple select (an open list) has none')
    s.rule(box, {'display': 'flex', 'align-items': 'stretch', 'min-width': '0',
                 'min-height': 'var(--density-control-height)', 'background-color': s.state('select', 'default', 'bg'),
                 'color': s.state('select', 'default', 'fg'),
                 'border': f'{BW} solid {s.state("select", "default", "border")}', 'border-radius': 'var(--radius-none)'})
    s.rule(box + '::after', {'content': '"\\25BE" / ""', 'display': 'inline-flex', 'align-items': 'center',
                             'padding': '0 var(--space-8)', 'color': t('chevron.stroke'), 'pointer-events': 'none'})
    s.rule(box + ':has(' + sel + '[multiple])::after', {'content': 'none'})
    s.rule(sel, {'flex': '1 1 auto', 'min-width': '0', 'margin': '0', 'padding': '0 var(--density-control-padding-x)',
                 'background-color': 'transparent', 'color': t('control.text'), 'border': '0',
                 'border-radius': 'var(--radius-none)', 'font': 'inherit', 'appearance': 'none', 'cursor': 'default'})
    s.rule(sel + ':focus-visible', {'outline': 'none'})
    s.rule(sel + ' option', {'background-color': t('option.bg'), 'color': t('option.text')})
    s.rule(sel + ' option:checked', {'background-color': t('option.bg-selected'), 'color': t('option.text-selected')})
    s.rule(sel + ' optgroup', {'color': t('group.text')})
    s.hover((box + ':hover:not(:has(' + sel + ':disabled))', {'background-color': s.input_hover('select')}))
    s.rule(box + ':has(' + sel + ':focus-visible)', dict(ring(s.state('select', 'focus-visible', 'outline')),
                                                        **{'border-color': s.state('select', 'focus-visible', 'border')}))
    s.rule(box + ':has(' + sel + '[aria-invalid="true"])',
           {'border-color': s.state('select', 'invalid', 'border'), 'border-width': BE})
    s.rule(box + ':has(' + sel + '[aria-invalid="true"]:focus-visible)',
           dict(ring(s.state('select', 'invalid+focus-visible', 'outline'), 'invalid'),
                **{'border-color': s.state('select', 'invalid+focus-visible', 'border')}))
    s.rule(box + ':has(' + sel + ':disabled)', {'background-color': t('root.bg-disabled'),
                                               'border-color': t('root.border-disabled')})
    s.rule(box + ':has(' + sel + ':disabled)::after', {'color': t('control.text-disabled')})
    s.rule(sel + ':disabled', {'color': t('control.text-disabled'), 'cursor': 'not-allowed'})


def ui_choice(s, cid, family):
    """Checkbox and radio: a native input drawn as a 16px square that fills when checked."""
    t = lambda p: s.tok(cid, p)
    box, label, group = '.%s-input' % family, '.' + family, '.%s-group' % family
    kind = 'checkbox' if cid == 'checkbox' else 'radio'
    checked = box + ':checked' + (', ' + box + ':indeterminate' if kind == 'checkbox' else '')
    s.comment(f'{cid} ({cid}.json): label.{family} holds input.{family}-input (type={kind}) and its text; '
              f'fieldset{group} with a legend groups them')
    s.rule(group, {'margin': '0', 'padding': '0', 'border': '0', 'min-width': '0'})
    s.rule(group + ' legend', {'padding': '0', 'color': t('legend.text')})
    if cid == 'radio-group':
        s.rule(group + '.horizontal', {'display': 'flex', 'flex-wrap': 'wrap', 'gap': 'var(--space-8) var(--space-16)'})
    s.rule(label, {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-8)',
                   'min-height': 'var(--density-control-height)', 'color': t('text.default'), 'cursor': 'pointer'})
    s.rule(box, {'appearance': 'none', 'flex': 'none', 'display': 'inline-grid', 'place-content': 'center',
                 'width': 'var(--icon-size-md)', 'height': 'var(--icon-size-md)', 'margin': '0',
                 'background-color': s.state(cid, 'default', 'bg'),
                 'border': f'{BW} solid {s.state(cid, "default", "border")}', 'border-radius': 'var(--radius-none)',
                 'color': t('box.glyph' if kind == 'checkbox' else 'box.dot'), 'font': 'inherit',
                 'font-size': 'var(--font-size-ui-sm)', 'line-height': '1', 'cursor': 'pointer'})
    s.hover((label + ':hover ' + box + ':not(:disabled)', {'background-color': s.state(cid, 'hover', 'bg')}),
            (label + ':hover ' + box + ':checked:not(:disabled)' +
             (', ' + label + ':hover ' + box + ':indeterminate:not(:disabled)' if kind == 'checkbox' else ''),
             {'background-color': t('box.bg-checked-hover')}))
    s.rule(checked, {'background-color': s.state(cid, 'checked', 'bg'), 'color': s.state(cid, 'checked', 'fg'),
                     'border-color': t('box.border')})
    if kind == 'checkbox':
        s.rule(box + ':checked::before', {'content': '"\\2713" / ""'})
        s.rule(box + ':indeterminate::before', {'content': '"\\2013" / ""'})
    else:
        s.rule(box + ':checked::before', {'content': '""', 'width': 'var(--space-8)', 'height': 'var(--space-8)',
                                         'background-color': 'currentColor'})
    s.rule(box + '[aria-invalid="true"]', {'border-color': s.state(cid, 'invalid', 'border'), 'border-width': BE})
    s.rule(box + ':disabled', {'background-color': t('box.bg-disabled'), 'border-color': t('box.border-disabled'),
                               'color': t('box.glyph-disabled' if kind == 'checkbox' else 'box.dot-disabled'),
                               'cursor': 'not-allowed'})
    s.rule(label + ':has(' + box + ':disabled)', {'color': t('text.disabled'), 'cursor': 'not-allowed'})
    s.rule(box + ':focus-visible', ring(s.state(cid, 'focus-visible', 'outline')))
    s.rule(', '.join(sel + ':focus-visible' for sel in checked.split(', ')),
           {'outline-color': s.state(cid, 'checked+focus-visible', 'outline')})


def ui_switch(s):
    t = lambda p: s.tok('switch', p)
    s.comment('switch (switch.json): button.switch[role=switch][aria-checked] holding span.switch-thumb; '
              'a .switch-field row adds .switch-name before it and .switch-state (Off / On) after it')
    s.rule('.switch-field', {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-8)'})
    s.rule('.switch-name', {'color': t('name.text')})
    s.rule('.switch-state', {'color': t('state.text'), 'white-space': 'nowrap'})
    s.rule('.switch', {'display': 'inline-flex', 'align-items': 'center', 'justify-content': 'flex-start', 'flex': 'none',
                       'width': 'calc(var(--space-32) + var(--space-4))', 'height': 'calc(var(--space-16) + var(--space-4))',
                       'padding': 'var(--space-2)', 'margin': '0', 'background-color': s.state('switch', 'default', 'bg'),
                       'border': f'{BW} solid {s.state("switch", "default", "border")}',
                       'border-radius': 'var(--radius-none)', 'color': t('thumb.bg'), 'font': 'inherit', 'cursor': 'pointer'})
    s.rule('.switch-thumb', {'display': 'block', 'width': 'var(--space-12)', 'height': 'var(--space-12)',
                             'background-color': 'currentColor'})
    s.hover(('.switch:hover' + ND, {'background-color': s.state('switch', 'hover', 'bg')}),
            ('.switch[aria-checked="true"]:hover' + ND, {'background-color': t('track.bg-checked-hover')}))
    s.rule('.switch[aria-checked="true"]', {'justify-content': 'flex-end', 'background-color': s.state('switch', 'checked', 'bg'),
                                            'color': s.state('switch', 'checked', 'fg'), 'border-color': t('track.border')})
    s.rule('.switch:disabled, .switch[aria-disabled="true"]',
           {'background-color': t('track.bg-disabled'), 'border-color': t('track.border-disabled'),
            'color': t('thumb.bg-disabled'), 'cursor': 'not-allowed'})
    s.rule('.switch-field:has(.switch:disabled) .switch-name, .switch-field:has(.switch[aria-disabled="true"]) .switch-name',
           {'color': t('name.text-disabled')})
    s.rule('.switch:focus-visible', ring(s.state('switch', 'focus-visible', 'outline')))
    s.rule('.switch[aria-checked="true"]:focus-visible', {'outline-color': s.state('switch', 'checked+focus-visible', 'outline')})


def ui_file_input(s):
    t = lambda p: s.tok('file-input', p)
    native, button = '.file-input-native', '.file-input-button'
    s.comment('file input (file-input.json): .file-input holds input.file-input-native (type=file, kept in the '
              'tab order but visually hidden), label.file-input-button for it and .file-input-status; '
              '.file-input.drop-zone is a drop zone ([data-drop-target] while files are over it); '
              'ul.file-input-list of li.file-input-item; .file-input-progress shows while aria-busy')
    s.rule('.file-input', {'display': 'flex', 'flex-wrap': 'wrap', 'align-items': 'center', 'gap': 'var(--space-8)'})
    s.rule(native, {'position': 'absolute', 'width': '1px', 'height': '1px', 'padding': '0', 'margin': '-1px',
                    'overflow': 'hidden', 'clip': 'rect(0 0 0 0)', 'white-space': 'nowrap', 'border': '0'})
    s.rule(button, {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-4)',
                    'min-height': 'var(--density-control-height)', 'padding': '0 var(--density-control-padding-x)',
                    'background-color': t('button.bg'), 'color': s.state('file-input', 'default', 'fg'),
                    'border': f'{BW} solid {s.state("file-input", "default", "border")}',
                    'border-radius': 'var(--radius-none)', 'white-space': 'nowrap', 'cursor': 'pointer'})
    s.rule('.file-input-status, .file-input-hint', {'color': t('status.text')})
    s.rule('.file-input-hint', {'color': t('zone.hint')})
    s.rule('.file-input.drop-zone', {'padding': 'var(--space-16)', 'border': f'{BW} dashed {t("zone.border")}',
                                     'color': s.state('file-input', 'drop-target', 'fg')})
    s.hover((native + ':not(:disabled) + ' + button + ':hover', {'background-color': s.state('file-input', 'hover', 'bg')}),
            ('.file-input-remove:hover' + ND, {'background-color': t('remove.bg-hover')}))
    s.rule(native + ':not(:disabled) + ' + button + ':active', {'background-color': t('button.bg-pressed')})
    s.rule('.file-input.drop-zone[data-drop-target]', {'background-color': s.state('file-input', 'drop-target', 'bg'),
                                                       'border-color': s.state('file-input', 'drop-target', 'border')})
    s.rule(native + '[aria-invalid="true"] + ' + button,
           {'border-color': s.state('file-input', 'invalid', 'border'), 'border-width': BE})
    s.rule(native + ':disabled + ' + button, {'background-color': t('button.bg-disabled'), 'color': t('button.text-disabled'),
                                              'border-color': t('button.border-disabled'), 'cursor': 'not-allowed'})
    s.rule('.file-input.drop-zone:has(' + native + ':disabled)', {'border-color': t('button.border-disabled')})
    s.rule(native + ':focus-visible + ' + button, ring(s.state('file-input', 'focus-visible', 'outline')))
    s.rule('.file-input-progress', {'display': 'none', 'flex': '1 0 100%', 'height': 'var(--space-4)',
                                    'background-color': t('progress.track'),
                                    'background-image': f'repeating-linear-gradient(45deg, {t("progress.stripe")} 0 '
                                                        f'var(--space-4), {t("progress.track")} var(--space-4) var(--space-8))'})
    s.rule('.file-input[aria-busy="true"] .file-input-progress', {'display': 'block'})
    s.rule('.file-input-list', {'margin': '0', 'padding': '0', 'list-style': 'none'})
    s.rule('.file-input-item', {'display': 'flex', 'align-items': 'center', 'gap': 'var(--space-8)',
                                'min-height': 'var(--density-row-height)', 'color': t('list.text'),
                                'border-bottom': f'{BW} solid {t("list.divider")}'})
    s.rule('.file-input-size', {'color': t('list.size')})
    s.rule('.file-input-error', {'color': t('list.error')})
    s.rule('.file-input-error::before', {'content': '"\\2715" / ""', 'margin-inline-end': 'var(--space-4)'})
    s.rule('.file-input-remove', {'margin-inline-start': 'auto', 'padding': '0 var(--space-8)', 'background-color': 'transparent',
                                  'border': '0', 'border-radius': 'var(--radius-none)', 'color': t('remove.text'),
                                  'font': 'inherit', 'cursor': 'pointer'})
    s.rule('.file-input-remove:focus-visible', ring(t('button.ring')))


def ui_card(s):
    t = lambda p: s.tok('card', p)
    s.comment('card (card.json): article.card or section.card with .card-title and .card-meta; a.card is a link '
              'card; .card[role=option] inside a [role=listbox] is selectable through aria-selected')
    s.rule('.card', {'display': 'block', 'padding': 'var(--space-12)', 'background-color': s.state('card', 'default', 'bg'),
                     'color': s.state('card', 'default', 'fg'), 'border': f'{BW} solid {t("root.border")}',
                     'border-radius': 'var(--radius-none)'})
    s.rule('.card-title', {'margin': '0', 'color': t('title.text'), 'font-weight': 'var(--font-weight-bold)'})
    s.rule('.card-meta', {'color': t('meta.text')})
    s.rule('a.card', {'text-decoration': 'none', 'cursor': 'pointer'})
    s.rule('.card[role="option"]', {'cursor': 'pointer'})
    s.hover(('a.card:hover, .card[role="option"]:hover:not([aria-selected="true"]):not([aria-disabled="true"])',
             {'background-color': s.state('card', 'hover', 'bg'), 'border-color': s.state('card', 'hover', 'border')}))
    s.rule('.card[aria-selected="true"]', {'background-color': s.state('card', 'selected', 'bg'),
                                           'color': s.state('card', 'selected', 'fg')})
    s.rule('.card[aria-selected="true"] .card-title, .card[aria-selected="true"] .card-meta', {'color': 'inherit'})
    s.rule('.card:focus-visible', ring(s.state('card', 'focus-visible', 'outline'), 'container'))
    # Geometry stays the container ring's (width, style, offset) as before the 4.0.0 sync; only the colour follows the pin.
    s.rule('.card[aria-selected="true"]:focus-visible', {'outline-color': t('selected.ring')})


def ui_dialog(s):
    t = lambda p: s.tok('dialog', p)
    s.comment('dialog (dialog.json): a native dialog.dialog opened with showModal(), with .dialog-header, '
              '.dialog-title, button.dialog-close, .dialog-note and .dialog-actions; its buttons are .button')
    s.rule('.dialog', {'width': 'min(calc(var(--font-size-ui-md) * 40), calc(100vw - var(--space-32)))',
                       'max-height': 'calc(100vh - var(--space-32))', 'padding': 'var(--space-16)',
                       'background-color': s.state('dialog', 'default', 'bg'), 'color': s.state('dialog', 'default', 'fg'),
                       'border': f'{BW} solid {s.state("dialog", "default", "border")}',
                       'border-radius': 'var(--radius-none)', 'z-index': 'var(--z-dialog)'})
    s.rule('.dialog::backdrop', {'background-color': t('backdrop.bg')})
    s.rule('.dialog-header', {'display': 'flex', 'align-items': 'flex-start', 'justify-content': 'space-between',
                              'gap': 'var(--space-8)', 'margin-bottom': 'var(--space-12)'})
    s.rule('.dialog-title', {'margin': '0', 'color': t('title.text'), 'font-size': 'var(--font-size-h2)',
                             'line-height': 'var(--font-line-height-h2)', 'font-weight': 'var(--font-weight-bold)'})
    s.rule('.dialog-note', {'color': t('note.text')})
    s.rule('.dialog-actions', {'display': 'flex', 'flex-wrap': 'wrap', 'justify-content': 'flex-end',
                               'gap': 'var(--space-8)', 'margin-top': 'var(--space-16)'})
    s.rule('.dialog-close', {'flex': 'none', 'min-width': 'var(--space-24)', 'min-height': 'var(--space-24)',
                             'padding': '0 var(--space-4)', 'margin': '0', 'background-color': 'transparent', 'border': '0',
                             'border-radius': 'var(--radius-none)', 'color': t('close.text'), 'font': 'inherit',
                             'cursor': 'pointer'})
    s.hover(('.dialog-close:hover', {'background-color': s.state('dialog', 'hover', 'bg'),
                                     'color': s.state('dialog', 'hover', 'fg')}))
    s.rule('.dialog:focus-visible', ring(s.state('dialog', 'focus-trapped', 'outline'), 'container'))
    s.rule('.dialog-close:focus-visible', ring(s.state('dialog', 'focus-visible', 'outline')))


def ui_sidebar_nav(s):
    t = lambda p: s.tok('sidebar-nav', p)
    link = '.sidebar-nav-link'
    s.comment('sidebar nav (sidebar-nav.json): nav.sidebar-nav holds ul.sidebar-nav-list of a.sidebar-nav-link '
              '(aria-current="page" on the current one) or a group button.sidebar-nav-link[aria-expanded] followed '
              'by its own ul; .sidebar-nav-icon and .sidebar-nav-label inside; .sidebar-nav.collapsed is the icon rail')
    s.rule('.sidebar-nav', {'background-color': s.state('sidebar-nav', 'default', 'bg'), 'color': t('link.text'),
                            'border-inline-end': f'{BW} solid {t("root.border")}'})
    s.rule('.sidebar-nav-list', {'margin': '0', 'padding': '0', 'list-style': 'none'})
    s.rule('.sidebar-nav-list .sidebar-nav-list ' + link, {'padding-inline-start': 'calc(var(--density-control-padding-x) * 2)'})
    s.rule(link, {'display': 'flex', 'align-items': 'center', 'gap': 'var(--space-8)', 'width': '100%',
                  'min-height': 'var(--density-row-height)', 'padding': '0 var(--density-control-padding-x)', 'margin': '0',
                  'background-color': 'transparent', 'color': s.state('sidebar-nav', 'default', 'fg'), 'border': '0',
                  'border-inline-start': f'{BE} solid transparent', 'border-radius': 'var(--radius-none)',
                  'font': 'inherit', 'text-align': 'start', 'text-decoration': 'none', 'cursor': 'pointer'})
    s.rule('.sidebar-nav-icon', {'flex': 'none', 'color': t('icon.stroke')})
    s.rule('.sidebar-nav-icon svg', {'width': 'var(--icon-size-md)', 'height': 'var(--icon-size-md)',
                                     'stroke': 'currentColor', 'fill': 'none'})
    s.rule(link + '[aria-expanded]::after', {'content': '"\\203A" / ""', 'margin-inline-start': 'auto',
                                             'color': t('group.chevron')})
    s.rule(link + '[aria-expanded="true"]::after', {'transform': 'rotate(90deg)'})
    s.rule(link + '[aria-expanded="false"] + .sidebar-nav-list', {'display': 'none'})
    s.rule('.sidebar-nav.collapsed ' + link, {'justify-content': 'center', 'padding-inline': '0'})
    s.rule('.sidebar-nav.collapsed .sidebar-nav-label', {'position': 'absolute', 'width': '1px', 'height': '1px',
                                                         'overflow': 'hidden', 'clip': 'rect(0 0 0 0)', 'white-space': 'nowrap'})
    s.hover((link + ':hover:not([aria-selected="true"]):not([aria-disabled="true"])',
             {'background-color': s.state('sidebar-nav', 'hover', 'bg')}))
    s.rule(link + ':active:not([aria-disabled="true"])', {'background-color': t('link.bg-pressed')})
    s.rule(link + '[aria-current="page"]', {'color': s.state('sidebar-nav', 'current', 'fg'),
                                            'border-inline-start-color': s.state('sidebar-nav', 'current', 'border')})
    s.rule(link + '[aria-selected="true"]', {'background-color': s.state('sidebar-nav', 'selected+container-inactive', 'bg'),
                                             'color': s.state('sidebar-nav', 'selected+container-inactive', 'fg')})
    s.rule('.sidebar-nav:focus-within ' + link + '[aria-selected="true"]',
           {'background-color': s.state('sidebar-nav', 'selected', 'bg'), 'color': s.state('sidebar-nav', 'selected', 'fg')})
    s.rule(link + ':focus-visible', ring(s.state('sidebar-nav', 'focus-visible', 'outline')))
    s.rule(link + '[aria-selected="true"]:focus-visible', {'outline-color': t('selected.ring')})


def ui_tabs(s):
    t = lambda p: s.tok('tabs', p)
    s.comment('tabs (tabs.json): div.tabs[role=tablist] holds button.tab[role=tab][aria-selected]; panels are '
              '.tab-panel[role=tabpanel]; a strip with many tabs scrolls inside itself')
    s.rule('.tabs', {'display': 'flex', 'overflow-x': 'auto', 'background-color': t('list.bg'),
                     'border-bottom': f'{BW} solid {t("list.border")}'})
    s.rule('.tab', {'display': 'inline-flex', 'align-items': 'center', 'flex': 'none',
                    'min-height': 'var(--density-control-height)', 'padding': '0 var(--density-control-padding-x)',
                    'margin': '0', 'background-color': 'transparent', 'color': s.state('tabs', 'default', 'fg'), 'border': '0',
                    'border-bottom': f'{BE} solid transparent', 'border-radius': 'var(--radius-none)', 'font': 'inherit',
                    'white-space': 'nowrap', 'cursor': 'pointer'})
    s.rule('.tab-panel', {'background-color': t('panel.bg'), 'color': t('panel.text')})
    s.hover(('.tab:hover' + ND, {'background-color': s.state('tabs', 'hover', 'bg')}))
    s.rule('.tab:active' + ND, {'background-color': t('tab.bg-pressed')})
    s.rule('.tab[aria-selected="true"]', {'color': s.state('tabs', 'selected+container-inactive', 'fg'),
                                          'border-bottom-color': t('tab.indicator-inactive')})
    s.rule('.tabs:focus-within .tab[aria-selected="true"]', {'color': s.state('tabs', 'selected', 'fg'),
                                                             'border-bottom-color': s.state('tabs', 'selected', 'border')})
    s.rule('.tab:disabled, .tab[aria-disabled="true"]', {'color': t('tab.text-disabled'), 'cursor': 'not-allowed'})
    s.rule('.tab:focus-visible', ring(s.state('tabs', 'focus-visible', 'outline')))


def ui_table(s):
    t = lambda p: s.tok('table', p)
    row = '.table tbody tr'
    s.comment('table (table.json): table.table with caption, thead th and tbody rows; a row is selected through '
              'aria-selected; th[aria-sort] marks the sorted column (button.table-sort inside a sortable header); '
              'tr.table-empty and tr.table-loading are the one-cell empty and loading rows; '
              '.table.sticky-header keeps the header in view; .numeric aligns a column of numbers')
    s.rule('.table', {'width': '100%', 'border-collapse': 'collapse', 'background-color': s.state('table', 'default', 'bg'),
                      'color': t('row.text')})
    s.rule('.table caption', {'caption-side': 'top', 'padding': 'var(--space-8) var(--density-control-padding-x)',
                              'text-align': 'start', 'color': t('caption.text')})
    s.rule('.table th, .table td', {'height': 'var(--density-row-height)', 'padding': '0 var(--density-control-padding-x)',
                                    'text-align': 'start', 'border-bottom': f'{BW} solid {t("row.divider")}'})
    s.rule('.table thead th', {'background-color': t('header.bg'), 'color': t('header.text'),
                               'font-weight': 'var(--font-weight-bold)', 'border-bottom': f'{BW} solid {t("header.rule")}'})
    s.rule('.table.sticky-header thead th', {'position': 'sticky', 'top': '0', 'z-index': 'var(--z-raised)',
                                             'background-color': t('header.bg-sticky'), 'border-bottom-width': BE})
    s.rule('.table .numeric', {'text-align': 'end', 'font-variant-numeric': 'tabular-nums'})
    s.rule('.table-sort', {'padding': '0', 'margin': '0', 'background-color': 'transparent', 'border': '0',
                           'border-radius': 'var(--radius-none)', 'color': 'inherit', 'font': 'inherit', 'cursor': 'pointer'})
    s.rule('.table th[aria-sort="ascending"], .table th[aria-sort="descending"]', {'color': s.state('table', 'sorted', 'fg')})
    s.rule('.table th[aria-sort="ascending"]::after', {'content': '"\\25B2" / ""', 'margin-inline-start': 'var(--space-4)',
                                                       'color': t('sort.glyph')})
    s.rule('.table th[aria-sort="descending"]::after', {'content': '"\\25BC" / ""', 'margin-inline-start': 'var(--space-4)',
                                                        'color': t('sort.glyph')})
    s.rule('.table .table-empty td', {'color': s.state('table', 'empty', 'fg'), 'text-align': 'center'})
    s.rule('.table .table-loading td', {'color': t('loading.glyph'), 'text-align': 'center'})
    s.hover((row + ':hover:not([aria-selected="true"])', {'background-color': s.state('table', 'hover', 'bg'),
                                                          'color': s.state('table', 'hover', 'fg')}))
    s.rule(row + '[aria-selected="true"]', {'background-color': s.state('table', 'selected+container-inactive', 'bg'),
                                            'color': s.state('table', 'selected+container-inactive', 'fg')})
    s.rule('.table:focus-within tbody tr[aria-selected="true"]', {'background-color': s.state('table', 'selected', 'bg'),
                                                                  'color': s.state('table', 'selected', 'fg')})
    s.rule('.table-sort:focus-visible', ring(t('sort.ring')))
    s.rule(row + '[aria-selected="true"]:focus-visible', ring(s.state('table', 'selected+focus-visible', 'outline')))


def ui_list(s):
    t = lambda p: s.tok('list', p)
    opt = '.list-option'
    s.comment('list (list.json): ul.list[role=listbox] (aria-multiselectable for several) holds '
              'li.list-option[role=option][aria-selected] with an optional .list-meta; the check gutter is drawn')
    s.rule('.list', {'margin': '0', 'padding': '0', 'list-style': 'none', 'background-color': s.state('list', 'default', 'bg'),
                     'color': t('row.text'), 'border': f'{BW} solid {s.state("list", "default", "border")}',
                     'border-radius': 'var(--radius-none)'})
    s.rule(opt, {'display': 'flex', 'align-items': 'center', 'gap': 'var(--space-8)', 'min-height': 'var(--density-row-height)',
                 'padding': '0 var(--density-control-padding-x)', 'color': s.state('list', 'default', 'fg'), 'cursor': 'pointer'})
    s.rule(opt + ' + ' + opt, {'border-top': f'{BW} solid {t("row.divider")}'})
    s.rule(opt + '::before', {'content': '""', 'flex': 'none', 'width': '1ch'})
    s.rule(opt + '[aria-selected="true"]::before', {'content': '"\\2713" / ""', 'color': t('check.glyph')})
    s.rule('.list-meta', {'margin-inline-start': 'auto', 'color': t('meta.text')})
    s.rule(opt + '[aria-selected="true"] .list-meta', {'color': 'inherit'})
    s.hover((opt + ':hover:not([aria-selected="true"]):not([aria-disabled="true"])',
             {'background-color': s.state('list', 'hover', 'bg')}))
    s.rule(opt + '[aria-selected="true"]', {'background-color': s.state('list', 'selected+container-inactive', 'bg'),
                                            'color': s.state('list', 'selected+container-inactive', 'fg')})
    s.rule('.list:focus-within ' + opt + '[aria-selected="true"]', {'background-color': s.state('list', 'selected', 'bg'),
                                                                     'color': s.state('list', 'selected', 'fg')})
    s.rule(opt + '[aria-disabled="true"]', {'color': t('row.text-disabled'), 'cursor': 'not-allowed'})
    s.rule(opt + ':focus-visible', ring(s.state('list', 'focus-visible', 'outline')))
    s.rule(opt + '[aria-selected="true"]:focus-visible', {'outline-color': s.state('list', 'selected+focus-visible', 'outline')})


def ui_toolbar(s):
    t = lambda p: s.tok('toolbar', p)
    s.comment('toolbar (toolbar.json): div.toolbar[role=toolbar] holds button.toolbar-button (aria-pressed for a '
              'toggle), .toolbar-separator[role=separator] and an optional button.toolbar-more')
    s.rule('.toolbar', {'display': 'flex', 'flex-wrap': 'wrap', 'align-items': 'center', 'gap': 'var(--space-2)',
                        'background-color': s.state('toolbar', 'default', 'bg'), 'color': t('button.text'),
                        'border-bottom': f'{BW} solid {t("root.border")}'})
    s.rule('.toolbar-button', {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-4)',
                               'min-height': 'var(--density-control-height)', 'padding': '0 var(--density-control-padding-x)',
                               'margin': '0', 'background-color': 'transparent', 'color': s.state('toolbar', 'default', 'fg'),
                               'border': f'{BW} solid transparent', 'border-radius': 'var(--radius-none)', 'font': 'inherit',
                               'white-space': 'nowrap', 'cursor': 'pointer'})
    s.rule('.toolbar-separator', {'align-self': 'stretch', 'width': BW, 'margin': 'var(--space-4) var(--space-2)',
                                  'background-color': t('separator.color')})
    s.rule('.toolbar-more::after', {'content': '"\\25BE" / ""', 'color': t('more.chevron')})
    s.hover(('.toolbar-button:hover' + ND, {'background-color': s.state('toolbar', 'hover', 'bg')}))
    s.rule('.toolbar-button:active' + ND, {'background-color': t('button.bg-pressed')})
    s.rule('.toolbar-button[aria-pressed="true"]', {'background-color': s.state('toolbar', 'toggled', 'bg'),
                                                    'color': s.state('toolbar', 'toggled', 'fg'),
                                                    'border-color': s.state('toolbar', 'toggled', 'border')})
    s.rule('.toolbar-button:disabled, .toolbar-button[aria-disabled="true"]', {'color': t('button.text-disabled'),
                                                                              'cursor': 'not-allowed'})
    s.rule('.toolbar-button:focus-visible', ring(s.state('toolbar', 'focus-visible', 'outline')))


def ui_alert(s):
    t = lambda p: s.tok('alert', p)
    s.comment('alert (alert.json): div.alert (role=alert for danger, role=status otherwise) with a tone class '
              '.danger, .warning, .success, .info or .neutral; .alert-content holds .alert-title and .alert-text; '
              'button.alert-close dismisses; the glyph is drawn')
    s.rule('.alert', {'display': 'flex', 'align-items': 'flex-start', 'gap': 'var(--space-8)',
                      'padding': 'var(--space-8) var(--space-12)', 'background-color': s.state('alert', 'default', 'bg'),
                      'color': s.state('alert', 'default', 'fg'),
                      'border': f'{BW} solid {s.state("alert", "default", "border")}', 'border-radius': 'var(--radius-none)'})
    s.rule('.alert::before', {'content': '"%s" / ""' % STATUS_GLYPHS['danger'], 'flex': 'none'})
    for tone in STATUSES[1:]:
        s.rule('.alert.' + tone, {'background-color': t(tone + '.bg'), 'color': t(tone + '.text'),
                                  'border-color': t(tone + '.border')})
        s.rule('.alert.%s::before' % tone, {'content': '"%s" / ""' % STATUS_GLYPHS[tone]})
    s.rule('.alert-content', {'flex': '1 1 auto', 'min-width': '0'})
    s.rule('.alert-title', {'margin': '0', 'font-weight': 'var(--font-weight-bold)'})
    s.rule('.alert-text', {'margin': '0', 'color': t('body.text')})
    s.rule('.alert-close', {'flex': 'none', 'min-width': 'var(--space-24)', 'min-height': 'var(--space-24)',
                            'padding': '0 var(--space-4)', 'margin': '0', 'background-color': 'transparent', 'border': '0',
                            'border-radius': 'var(--radius-none)', 'color': t('close.text'), 'font': 'inherit',
                            'cursor': 'pointer'})
    s.hover(('.alert-close:hover', {'background-color': s.state('alert', 'hover', 'bg'), 'color': s.state('alert', 'hover', 'fg')}))
    s.rule('.alert-close:focus-visible', ring(s.state('alert', 'focus-visible', 'outline')))


def ui_toast(s):
    t = lambda p: s.tok('toast', p)
    buttons = ('.toast-action', '.toast-close')
    s.comment('toast (toast.json): div.toasts[role=region][aria-label=Notifications] stacks div.toast (role=status, '
              'role=alert with .danger) with .toast-text, button.toast-action and button.toast-close; tones '
              '.warning, .success, .info, .neutral and .danger; .toast-count shows the queued number; the glyph is drawn')
    s.rule('.toasts', {'position': 'fixed', 'inset-block-end': 'var(--space-8)', 'inset-inline-end': 'var(--space-8)',
                       'z-index': 'var(--z-toast)', 'display': 'flex', 'flex-direction': 'column', 'gap': 'var(--space-4)',
                       'width': 'min(24rem, calc(100vw - var(--space-16)))'})
    s.rule('.toast', {'display': 'flex', 'align-items': 'flex-start', 'gap': 'var(--space-8)',
                      'padding': 'var(--space-8) var(--space-12)', 'background-color': s.state('toast', 'default', 'bg'),
                      'color': s.state('toast', 'default', 'fg'),
                      'border': f'{BW} solid {s.state("toast", "default", "border")}', 'border-radius': 'var(--radius-none)'})
    s.rule('.toast::before', {'content': '"%s" / ""' % STATUS_GLYPHS['info'], 'flex': 'none', 'color': t('glyph.text')})
    for tone in ('warning', 'success', 'info', 'neutral'):
        s.rule('.toast.' + tone, {'background-color': t(tone + '.bg'), 'border-color': t(tone + '.border')})
        s.rule('.toast.%s::before' % tone, {'content': '"%s" / ""' % STATUS_GLYPHS[tone], 'color': t(tone + '.text')})
    s.rule('.toast.danger', {'background-color': t('danger.bg'), 'color': t('danger.text')})
    s.rule('.toast.danger::before', {'content': '"%s" / ""' % STATUS_GLYPHS['danger'], 'color': 'inherit'})
    s.rule('.toast-text', {'flex': '1 1 auto', 'min-width': '0', 'margin': '0'})
    s.rule('.toast-count', {'margin': '0', 'color': s.state('toast', 'stacked', 'fg')})
    s.rule(', '.join(buttons), {'flex': 'none', 'min-height': 'var(--space-24)', 'padding': '0 var(--space-4)', 'margin': '0',
                                'background-color': 'transparent', 'border': '0', 'border-radius': 'var(--radius-none)',
                                'font': 'inherit', 'cursor': 'pointer'})
    s.rule('.toast-action', {'color': t('action.text'), 'text-decoration-line': 'underline', 'text-decoration-thickness': BW})
    s.rule('.toast-close', {'color': t('close.text')})
    s.rule('.toast.danger .toast-action, .toast.danger .toast-close', {'color': t('danger.text')})
    s.hover(('.toast-action:hover', {'background-color': s.state('toast', 'hover', 'bg'), 'color': s.state('toast', 'hover', 'fg'),
                                     'text-decoration-thickness': BE}),
            ('.toast-close:hover', {'background-color': t('close.bg-hover')}),
            ('.toast.danger .toast-action:hover, .toast.danger .toast-close:hover',
             {'background-color': t('danger.button-bg-hover'), 'color': t('danger.text')}))
    s.rule('.toast-action:focus-visible, .toast-close:focus-visible', ring(s.state('toast', 'focus-visible', 'outline')))
    s.rule('.toast.danger .toast-action:focus-visible, .toast.danger .toast-close:focus-visible',
           {'outline-color': s.named('toast', 'focus-visible', 'status.danger.on-fill')})


def ui_badge(s):
    t = lambda p: s.tok('badge', p)
    s.comment('badge (badge.json): span.badge with a tone .danger, .warning, .success, .info or .neutral (the '
              'default); .badge.outline is the outline form, .badge.count a number, .badge.empty[role=img] a dot; '
              'the glyph is drawn')
    s.rule('.badge', {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-4)', 'padding': '0 var(--space-4)',
                      'background-color': t('neutral.bg'), 'color': t('neutral.text'),
                      'border': f'{BW} solid {t("neutral.border")}', 'border-radius': 'var(--radius-none)',
                      'font-size': 'var(--font-size-ui-sm)', 'line-height': 'var(--font-line-height-ui-sm)',
                      'white-space': 'nowrap'})
    s.rule('.badge::before', {'content': '"%s" / ""' % STATUS_GLYPHS['neutral']})
    for tone in STATUSES:
        fill = {'background-color': t(tone + '.bg'), 'color': t(tone + '.text'), 'border-color': t(tone + '.border')}
        if tone == 'danger':
            fill.update({'background-color': s.state('badge', 'default', 'bg'), 'color': s.state('badge', 'default', 'fg')})
        s.rule('.badge.' + tone, fill)
        s.rule('.badge.%s::before' % tone, {'content': '"%s" / ""' % STATUS_GLYPHS[tone]})
    s.rule('.badge.outline', {'background-color': 'transparent', 'color': t('neutral.outline-text')})
    for tone in STATUSES:
        s.rule('.badge.outline.' + tone, {'color': t(tone + '.outline-text')})
    s.rule('.badge.count', {'background-color': t('count.bg'), 'color': t('count.text'), 'border-color': t('count.bg'),
                            'font-variant-numeric': 'tabular-nums'})
    s.rule('.badge.count::before', {'content': 'none'})
    s.rule('.badge.empty', {'width': 'var(--space-8)', 'height': 'var(--space-8)', 'padding': '0', 'overflow': 'hidden',
                            'background-color': s.state('badge', 'empty', 'bg'), 'color': s.state('badge', 'empty', 'fg')})
    for tone in STATUSES[1:]:
        s.rule('.badge.empty.' + tone, {'background-color': t(tone + '.bg')})
    s.rule('.badge.empty::before', {'content': 'none'})


def ui_empty_state(s):
    t = lambda p: s.tok('empty-state', p)
    s.comment('empty state (empty-state.json): div.empty-state with .empty-state-glyph, .empty-state-heading and '
              '.empty-state-text; its action is a .button.secondary')
    s.rule('.empty-state', {'display': 'flex', 'flex-direction': 'column', 'align-items': 'center', 'gap': 'var(--space-8)',
                            'padding': 'var(--space-24) var(--space-16)', 'text-align': 'center',
                            'background-color': s.state('empty-state', 'default', 'bg'),
                            'color': s.state('empty-state', 'default', 'fg'), 'border': f'{BW} solid {t("root.border")}'})
    s.rule('.empty-state-glyph', {'color': t('glyph.text'), 'font-size': 'var(--font-size-h1)'})
    s.rule('.empty-state-heading', {'margin': '0', 'color': t('heading.text'), 'font-size': 'var(--font-size-h3)',
                                    'line-height': 'var(--font-line-height-h3)', 'font-weight': 'var(--font-weight-bold)'})
    s.rule('.empty-state-text', {'margin': '0', 'color': t('text.text')})


def ui_loading_indicator(s):
    t = lambda p: s.tok('loading-indicator', p)
    s.comment('loading indicator (loading-indicator.json): span.loading-indicator[role=status][aria-busy=true] '
              'holding its label, or div.loading-indicator.block; the static glyph is drawn')
    s.rule('.loading-indicator', {'display': 'inline-flex', 'align-items': 'center', 'gap': 'var(--space-4)',
                                  'color': s.state('loading-indicator', 'default', 'fg')})
    s.rule('.loading-indicator::before', {'content': '"\\22EF" / ""', 'color': t('glyph.text')})
    s.rule('.loading-indicator.block', {'display': 'flex', 'justify-content': 'center', 'padding': 'var(--space-16)',
                                        'background-color': t('block.bg'), 'border': f'{BW} solid {t("block.border")}'})


def ui_progress(s):
    t = lambda p: s.tok('progress', p)
    bar = '.progress'
    stripes = (f'repeating-linear-gradient(45deg, {t("stripe.a")} 0 var(--space-4), '
               f'{t("stripe.b")} var(--space-4) var(--space-8))')
    s.comment('progress (progress.json): .progress-field holds label.progress-label, a native progress.progress, '
              '.progress-value and .progress-detail; without a value it is busy (static stripes); '
              '.progress-field.error marks a failure')
    s.rule('.progress-field', {'display': 'grid', 'gap': 'var(--space-4)', 'min-width': '0'})
    s.rule('.progress-label', {'color': t('label.text')})
    s.rule('.progress-value', {'color': s.state('progress', 'default', 'fg'), 'font-variant-numeric': 'tabular-nums'})
    s.rule('.progress-detail', {'margin': '0', 'color': t('detail.text')})
    s.rule(bar, {'appearance': 'none', 'display': 'block', 'width': '100%', 'height': 'var(--space-8)', 'margin': '0',
                 'background-color': t('track.bg'), 'border': f'{BW} solid {s.state("progress", "default", "border")}',
                 'border-radius': 'var(--radius-none)', 'color': t('value.bg')})
    s.rule(bar + '::-webkit-progress-bar', {'background-color': t('track.bg')})
    s.rule(bar + '::-webkit-progress-value', {'background-color': t('value.bg')})
    s.rule(bar + '::-moz-progress-bar', {'background-color': t('value.bg')})
    s.rule(bar + ':indeterminate, ' + bar + ':indeterminate::-webkit-progress-bar', {'background-image': stripes})
    s.rule('.progress-field.error ' + bar, {'border-color': s.state('progress', 'error', 'border')})
    s.rule('.progress-field.error ' + bar + '::-webkit-progress-value', {'background-color': t('value.bg-error')})
    s.rule('.progress-field.error ' + bar + '::-moz-progress-bar', {'background-color': t('value.bg-error')})
    s.rule('.progress-field.error .progress-label::before', {'content': '"\\2715" / ""', 'margin-inline-end': 'var(--space-4)',
                                                              'color': t('error.text')})
    s.rule('.progress-field.error .progress-detail', {'color': s.state('progress', 'error', 'fg')})


def ui_pending_wait_compat(s):
    """The exact 5.0.148 chrome of the Passwords pending sign-in card, one reviewed lock deviation, referenced only here."""
    edge = 'var(--color-ce-pending-edge)'
    s.comment('pending sign-in card (passwords.js: article.alert.warning.pm-wait-card): the 5.0.148 border, and on its Code or '
              'Approval badge the 5.0.148 border and fill; the lock records why (deviation "pending sign-in card and badge chrome"). '
              'Every other alert and badge, and every label and error colour, follows the warning role')
    s.rule('.alert.warning.pm-wait-card', {'border-color': edge})
    s.rule('.pm-wait-card .badge.warning', {'background-color': edge, 'border-color': edge})


UI_FAMILIES = (ui_base, ui_scrollbar, ui_link, ui_button, ui_icon_button, ui_fields, ui_text_field, ui_textarea, ui_search_field,
               ui_select, lambda s: ui_choice(s, 'checkbox', 'checkbox'),
               lambda s: ui_choice(s, 'radio-group', 'radio'), ui_switch, ui_file_input, ui_card, ui_dialog,
               ui_sidebar_nav, ui_tabs, ui_table, ui_list, ui_toolbar, ui_alert, ui_toast, ui_badge, ui_pending_wait_compat, ui_empty_state,
               ui_loading_indicator, ui_progress)
#: Marks drawn as a fill, which forced colours would otherwise paint over with the canvas.
UI_FORCED_MARKS = ('.switch-thumb', '.radio-input:checked::before', '.badge.empty', '.toolbar-separator')
#: Classes whose hover, focus or open state may change a fill, within the motion budget.
UI_TRANSITIONS = ('.button', '.icon-button', '.link', '.text-field', '.textarea', '.search-field', '.select', '.tab',
                  '.sidebar-nav-link', '.list-option', '.table tbody tr', '.toolbar-button', '.card', '.file-input-button')


def ui_foundations():
    """The foundation custom properties, the density aliases and the focus ring rebuilt from roles."""
    props = dict(root_properties())
    out = [(n, v.strip()) for n, v in root_properties()
           if not n.startswith('color-') and n.startswith(UI_FOUNDATIONS)]
    for n, v in out:
        if n.startswith('motion-duration-') and float(v.rstrip('ms')) > 150:
            raise SystemExit(f'--{n} is {v}; the motion budget is 150ms.')
    roles = ui_roles()
    rings = []
    for name, role in (('focus-ring', 'interaction-focus-ring'), ('focus-ring-container', 'interaction-focus-ring-container')):
        m = re.fullmatch(r'(\d+px) (solid|dashed|dotted) (#[0-9a-fA-F]{6})', props.get(name, '').strip())
        if not m or m[3].lower() != roles[role].lower():
            raise SystemExit(f'--{name} in tokens.css is not a width, a style and the {role} colour.')
        rings += [(name + '-width', m[1]), (name + '-style', m[2]),
                  (name, f'var(--{name}-width) var(--{name}-style) var(--color-{role})')]
    for name in ('focus-offset', 'focus-offset-container', 'focus-offset-invalid'):
        rings.append((name, props[name].strip()))
    density = [('density-' + p, 'var(--density-comfortable-%s)' % p)
               for p in ('control-height', 'row-height', 'control-padding-x', 'icon', 'gap')]
    return out + [('radius-pill', '999px')] + rings + density


def block(selectors, declarations, indent=''):
    sel = (',\n' + indent).join(x.strip() for x in selectors.split(', '))
    body = ''.join(f'{indent}  {p}: {v};\n' if v is not None else f'{indent}  {p};\n'
                   for p, v in declarations.items())
    return f'{indent}{sel} {{\n{body}{indent}}}'


def render_ui_css(lock):
    s = UISheet(lock)
    for family in UI_FAMILIES:
        family(s)
    roles = s.roles
    decisions = sorted(s.decisions)
    lines = [
        f'/* GENERATED by tools/gen-theme.py from vendor/j3w1-theme {lock["ref"]} ({lock["revision"][:12]}) — do not edit.',
        '   OM Browser\'s private UI on the j3w1 UI Theme Spec, profile default (dark only).',
        '   https://github.com/j3w1/theme (exports MIT). Semantic roles only: no primitive, no other',
        '   profile, no font file, no @import and no url(). Selection is a fill; focus is a ring; status',
        '   always carries its glyph. Components follow the vendored exports/components/*.json;',
        '   deviations are recorded in theme.lock.json (component "browser-ui").',
        f'   Pending owner decisions these roles use-and-report: {", ".join(decisions)}. */',
        '',
        ':root {',
        '  color-scheme: dark;',
    ]
    lines += ['  --color-%s: %s;' % (name, value) for name, value in roles.items()]
    lines += ['  --color-%s: %s;' % (name, value) for name, value in s.lock_roles.items()]
    lines += ['  --%s: %s;' % (name, value) for name, value in ui_foundations()]
    lines += ['}', '[data-density="compact"] {']
    lines += ['  --density-%s: var(--density-compact-%s);' % (p, p)
              for p in ('control-height', 'row-height', 'control-padding-x', 'icon', 'gap')]
    lines += ['}']

    focus, selection = [], []
    for kind, *rest in s.blocks:
        if kind == 'comment':
            lines += ['', '/* ---- %s */' % rest[0]]
        elif kind == 'rule':
            lines.append(block(*rest))
            selectors, declarations = rest
            if any(p in declarations for p in ('outline', 'outline-color')) and declarations.get('outline') != 'none':
                focus += [x.strip() for x in selectors.split(', ')]
            if 'aria-selected="true"' in selectors and 'background-color' in declarations:
                selection += [x.strip() for x in selectors.split(', ')]
        elif kind == 'supports':
            lines.append('@supports %s {' % rest[0])
            for item in rest[1]:
                if isinstance(item[1], tuple):
                    lines.append('  %s {' % item[0])
                    lines += [block(selectors, declarations, '    ') for selectors, declarations in item[1]]
                    lines.append('  }')
                else:
                    lines.append(block(item[0], item[1], '  '))
            lines.append('}')
        elif kind == 'media':
            lines.append('@media %s {' % rest[0])
            lines += [block(selectors, declarations, '  ') for selectors, declarations in rest[1]]
            lines.append('}')
        else:
            lines.append('@media (hover: hover) {')
            for selectors, declarations in rest[0]:
                lines.append(block(selectors, declarations, '  '))
                if 'outline-color' in declarations:
                    focus += [x.strip() for x in selectors.split(', ')]
            lines.append('}')
    lines += ['', '/* ---- motion: opacity and fills only, 150ms at most, and only when the device allows motion */',
              '@keyframes theme-fade-in {', '  from {', '    opacity: 0;', '  }', '  to {', '    opacity: 1;', '  }', '}',
              '@media (prefers-reduced-motion: no-preference) {',
              block(', '.join(UI_TRANSITIONS), {'transition': 'background-color var(--motion-duration-fast)'}, '  '),
              block('.dialog[open], .toast', {'animation': 'theme-fade-in var(--motion-duration-slow) ease-out'}, '  '),
              '}',
              '', '/* ---- forced colours: the ring and a selection fill take Highlight; a mark drawn as a fill takes CanvasText */',
              '@media (forced-colors: active) {',
              block(', '.join([':focus-visible'] + focus), {'outline-color': 'Highlight'}, '  '),
              block(', '.join(selection), {'background-color': 'Highlight', 'color': 'HighlightText'}, '  '),
              block(*SCROLLBAR_FORCED, '  '),
              block(', '.join(UI_FORCED_MARKS), {'background-color': 'CanvasText'}, '  '),
              block('.progress::-webkit-progress-value', {'background-color': 'Highlight'}, '  '),
              '}']
    return '\n'.join(lines) + '\n'


#: component -> declared states the stylesheet does not draw (none today); the deviation report
#: counts the rest as implemented, and tests/test_browser_ui_theme.py holds every one of them to a
#: specimen whose colours match the JSON.
UI_UNSUPPORTED_STATES = {}


def ui_coverage():
    """component -> (implemented, declared) state counts."""
    out = {}
    for c in UI_COMPONENTS:
        states = json.loads((VENDOR / 'exports/components' / (c + '.json')).read_text())['states']
        out[c] = (len([x for x in states if x not in UI_UNSUPPORTED_STATES.get(c, ())]), len(states))
    return out


UI_INTEGRATION = "OM Browser's private UI: plain HTML and one generated stylesheet, no framework"
UI_HOST_RULES = (
    "the UI's Content-Security-Policy (style-src 'self', script-src 'self'): no inline style or script, so every "
    "style is in the generated kit/browser/ui/static/theme.css and every state is a pseudo-class or an ARIA attribute",
    'PES #149 R17: dark only (the light palette and its device-preference switch are dropped) and nothing external '
    '(no font file, CDN or @import; the monospace family is named, not bundled)',
)


def deviation_format():
    """The report skeleton: the lines of the fenced format block in the vendored agents/consume.md."""
    text = (VENDOR / 'agents/consume.md').read_text()
    return text.split('## Deviation report format', 1)[1].split('```', 2)[1].strip('\n').split('\n')


def deviation_report(lock):
    """The browser UI's deviation report, in the theme's format, from the lock and the coverage."""
    cell = lambda v: (v if v is not None else '—').replace('|', '\\|')
    out = ['## j3w1/theme deviation report',
           f"theme: {lock['theme']} {lock['version']} @ {lock['revision']} ({lock['ref']}) profile={lock['profile']}",
           f"integration: {lock['integration']['kind']} ({UI_INTEGRATION})",
           'implemented: ' + '; '.join(f'{c} ({n}/{m} states)' for c, (n, m) in ui_coverage().items()),
           'unsupported surfaces:']
    out += [f'- {surface} — {why}' for surface, why in UI_UNSUPPORTED]
    out += ['deviations:', '| component | state / property | spec value | applied | reason | kind |',
            '| --- | --- | --- | --- | --- | --- |']
    out += ['| %s |' % ' | '.join(cell(d[k]) for k in ('component', 'target', 'specValue', 'applied', 'reason', 'kind'))
            for d in lock['deviations'] if d['component'] == UI_LOCK_COMPONENT]
    out += ['host rules that took precedence: ' + '; '.join(UI_HOST_RULES), 'lock: theme.lock.json']
    return '\n'.join(out) + '\n'


# ---------------------------------------------------------------- vendoring

def git_bytes(src, rev, path):
    return subprocess.run(['git', '-C', str(src), 'show', f'{rev}:{path}'], check=True,
                          capture_output=True).stdout


def vendor(src):
    """Copy the consumed files out of the pinned revision's Git objects, verified."""
    lock = json.loads(LOCK.read_text())
    rev, ref = lock['revision'], lock['ref']
    resolved = subprocess.run(['git', '-C', str(src), 'rev-parse', '--verify', ref + '^{commit}'],
                              check=True, capture_output=True, text=True).stdout.strip()
    if resolved != rev:
        raise SystemExit(f'{ref} resolves to {resolved} in {src}, not the pinned {rev}.')
    listing = git_bytes(src, rev, DIGEST_LIST)
    digests = json.loads(listing)
    if digests.get('version') != lock['version']:
        raise SystemExit(f"digests.json at {rev[:12]} is for {digests.get('version')}, not {lock['version']}.")
    exports, payload = {DIGEST_LIST: digest(listing)}, {DIGEST_LIST: listing}
    for path in DIGESTED:
        data = git_bytes(src, rev, path)
        want = digests['files'].get(path)
        if want is None or digest(data) != want:
            raise SystemExit(f'{path} at {rev[:12]} does not match its digest; refusing to vendor.')
        exports[path], payload[path] = want, data
    for path, pinned in PINNED_BLOBS.items():
        data = git_bytes(src, rev, path)
        if blob_id(data) != pinned:
            raise SystemExit(f'{path} at {rev[:12]} is blob {blob_id(data)}, not the pinned {pinned}; '
                             'update PINNED_BLOBS deliberately for a new pin.')
        payload[path] = data
    for path, data in payload.items():
        (VENDOR / path).parent.mkdir(parents=True, exist_ok=True)
        (VENDOR / path).write_bytes(data.replace(b'\r\n', b'\n') if path.startswith('exports/') else data)
    keep = {VENDOR / p for p in payload}
    for stale in sorted(p for p in VENDOR.rglob('*') if p.is_file() and p not in keep):
        stale.unlink()   # a file the pinned revision no longer supplies must not linger
    lock['exports'] = dict(sorted(exports.items()))
    lock['components'] = list(COMPONENTS)
    LOCK.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + '\n')
    print(f'Vendored {len(payload)} files from {ref} ({rev[:12]}), every digest and blob id verified.')


def pinned_paths():
    return (DIGEST_LIST,) + DIGESTED + tuple(PINNED_BLOBS)


def verify_vendored(lock):
    """Offline: every vendored file still matches the digests recorded for its revision."""
    problems = []
    listing = VENDOR / DIGEST_LIST
    if not listing.is_file() or digest(listing.read_bytes()) != lock['exports'].get(DIGEST_LIST):
        return [DIGEST_LIST + ' digest mismatch']
    digests = json.loads(listing.read_text())
    if digests.get('version') != lock['version']:
        problems.append('vendored digests.json is for ' + str(digests.get('version')))
    for path in DIGESTED:
        p = VENDOR / path
        if not p.is_file():
            problems.append(path + ' missing')
            continue
        got = digest(p.read_bytes())
        if got != digests['files'].get(path) or got != lock['exports'].get(path):
            problems.append(path + ' digest mismatch')
    for path, pinned in PINNED_BLOBS.items():
        p = VENDOR / path
        if not p.is_file() or blob_id(p.read_bytes()) != pinned:
            problems.append(path + ' blob mismatch')
    extra = sorted(str(p.relative_to(VENDOR)) for p in VENDOR.rglob('*')
                   if p.is_file() and str(p.relative_to(VENDOR)) not in pinned_paths())
    problems += [e + ' is vendored but not pinned' for e in extra]
    if sorted(lock.get('exports') or {}) != sorted((DIGEST_LIST,) + DIGESTED):
        problems.append('theme.lock.json exports differ from the consumed files')
    if sorted(lock.get('components') or []) != sorted(COMPONENTS):
        problems.append('theme.lock.json components differ from the mapped components')
    problems += ['theme.lock.json: ' + e for e in validate(lock, json.loads(LOCK_SCHEMA.read_text()))]
    return problems


def validate(value, schema, where='$'):
    """The JSON Schema subset theme.lock.schema.json uses, so the lock is checked offline
    against the schema of its own pinned revision (no jsonschema dependency)."""
    errors = []
    kind = schema.get('type')
    kinds = kind if isinstance(kind, list) else [kind] if kind else []
    py = {'object': dict, 'array': list, 'string': str, 'number': (int, float), 'null': type(None)}
    if kinds and not any(isinstance(value, py[k]) and not (k == 'number' and isinstance(value, bool))
                         for k in kinds):
        return [f'{where}: expected {kind}']
    if 'const' in schema and value != schema['const']:
        errors.append(f'{where}: must be {schema["const"]!r}')
    if 'enum' in schema and value not in schema['enum']:
        errors.append(f'{where}: {value!r} is not one of {schema["enum"]}')
    if isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            errors.append(f'{where}: too short')
        if 'pattern' in schema and not re.search(schema['pattern'], value):
            errors.append(f'{where}: {value!r} does not match {schema["pattern"]}')
    if isinstance(value, dict):
        props = schema.get('properties', {})
        for name in schema.get('required', []):
            if name not in value:
                errors.append(f'{where}: {name} is required')
        for name, item in value.items():
            if 'propertyNames' in schema:
                errors += validate(name, schema['propertyNames'], f'{where}.{name} (name)')
            if name in props:
                errors += validate(item, props[name], f'{where}.{name}')
            elif schema.get('additionalProperties') is False:
                errors.append(f'{where}: {name} is not allowed')
            elif isinstance(schema.get('additionalProperties'), dict):
                errors += validate(item, schema['additionalProperties'], f'{where}.{name}')
    if isinstance(value, list) and 'items' in schema:
        for i, item in enumerate(value):
            errors += validate(item, schema['items'], f'{where}[{i}]')
    return errors


def main():
    if '--vendor' in sys.argv:
        try:
            src = pathlib.Path(sys.argv[sys.argv.index('--from') + 1]).expanduser()
        except (ValueError, IndexError):
            raise SystemExit('usage: gen-theme.py --vendor --from PATH-TO-A-j3w1/theme-CLONE')
        vendor(src)
    lock = json.loads(LOCK.read_text())
    problems = verify_vendored(lock)
    if problems:
        raise SystemExit('Vendored theme does not match its pin: ' + '; '.join(problems))
    tokens = roles()
    OUT_PY.parent.mkdir(parents=True, exist_ok=True)
    py, sh = render_py(tokens, lock), render_sh(terminal_roles(), lock)
    skin = render_skin(tokens, lock)
    ui_css = render_ui_css(lock)
    if '--deviation-report' in sys.argv:
        sys.stdout.write(deviation_report(lock))
        return
    if '--check' in sys.argv:
        drift = [str(p) for p, text in ((OUT_PY, py), (OUT_SH, sh), (OUT_SKIN, skin),
                                        (OUT_UI_CSS, ui_css))
                 if not p.exists() or p.read_text() != text]
        if drift:
            raise SystemExit('Theme artifacts drifted from vendored tokens: ' + ', '.join(drift))
        print(f'PASS theme: {len(tokens)} roles, {len(pinned_paths())} pinned files, '
              f'artifacts match {lock["ref"]}.')
        return
    OUT_PY.write_text(py)
    OUT_SH.write_text(sh)
    OUT_SKIN.parent.mkdir(parents=True, exist_ok=True)
    OUT_SKIN.write_text(skin)
    OUT_UI_CSS.write_text(ui_css)
    print(f'Wrote {OUT_PY.name}, {OUT_SH.name}, {OUT_SKIN.name} and {OUT_UI_CSS.name}: '
          f'{len(tokens)} semantic roles, the terminal palette, the Hermes skin and the browser UI at {lock["ref"]}.')


if __name__ == '__main__':
    main()
