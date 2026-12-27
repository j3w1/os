"""OM Browser's private UI as the owner's devices load it (PES #149 R17, R18), mocked: the layout stylesheet, the pages'
markup and the page scripts.

What must hold: ui.css only places things (no colour value, no var() of a colour role, no font, no @import or
@font-face, no light palette or device-preference switching): every colour comes from the generated theme.css, which
every page links first. Every page carries the same app shell (navigation with the current page marked, the status
area, one banner) and uses only classes the two stylesheets define, a badge or an alert always with its tone, no inline
style or script and nothing external. The page scripts run in node against a small DOM built from the real page: the
Passwords page searches as the owner types (stale answers dropped), copies a value fetched on the click without keeping
it, shows a proposal's labelled old and new passwords and confirms with exactly what the card showed (never a nonce),
syncs a multi-selection in batches with one result per account, and previews a CSV upload before applying exactly
that file; the shell shows control, waits and the proposal count. Nothing of this machine is read.
"""
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from xml.etree import ElementTree as ET

import support  # noqa: F401  (kit/lib on the path)
from support import ROOT
import om_browser_instances as instances
from om_browser_ui.server import Assets
from test_browser_engine_suite import engine_modules, node_major

UI = ROOT / 'kit' / 'browser' / 'ui'
CHROMIUM = pathlib.Path('/usr/lib/chromium/chromium')
LAYOUT = UI / 'static' / 'ui.css'
THEME = UI / 'static' / 'theme.css'
PAGES = (
    ('renovation/files.html', instances.MAIN, '/files'),
    ('renovation/passwords.html', instances.MAIN, '/passwords'),
    ('renovation/browser.html', instances.MAIN, '/browser'),
)
SCRIPTS = ('common.js', 'shell.js', 'routes.js', 'panel.js', 'viewer.js', 'presence.js')
ADAPTER_SCRIPTS = ('om-ui.js', 'om-site.js', 'om-passwords.js', 'om-files.js')
TONES = ('danger', 'warning', 'success', 'info', 'neutral')
#: The CSS named colours (CSS Color 4) and the colour keywords: none may appear in the layout stylesheet.
NAMED = frozenset('''aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown
burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan darkgoldenrod
darkgray darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange darkorchid darkred darksalmon darkseagreen
darkslateblue darkslategray darkslategrey darkturquoise darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue
firebrick floralwhite forestgreen fuchsia gainsboro ghostwhite gold goldenrod gray green greenyellow grey honeydew
hotpink indianred indigo ivory khaki lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue lightslategray
lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon mediumaquamarine mediumblue mediumorchid
mediumpurple mediumseagreen mediumslateblue mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream
mistyrose moccasin navajowhite navy oldlace olive olivedrab orange orangered orchid palegoldenrod palegreen
paleturquoise palevioletred papayawhip peachpuff peru pink plum powderblue purple rebeccapurple red rosybrown royalblue
saddlebrown salmon sandybrown seagreen seashell sienna silver skyblue slateblue slategray slategrey snow springgreen
steelblue tan teal thistle tomato turquoise violet wheat white whitesmoke yellow yellowgreen transparent currentcolor
canvas canvastext linktext visitedtext activetext buttonface buttontext buttonborder field fieldtext highlight
highlighttext selecteditem selecteditemtext mark marktext graytext accentcolor accentcolortext'''.split())
#: Properties that carry a colour (or paint one): the layout stylesheet sets none of them.
COLOUR_PROPERTIES = re.compile(
    r'^(?:color|background(?:-color|-image)?|border(?:-(?:top|right|bottom|left|block|inline)(?:-(?:start|end))?)?-color'
    r'|outline(?:-color)?|box-shadow|text-shadow|fill|stroke|caret-color|accent-color|scrollbar-color|color-scheme'
    r'|text-decoration-color|column-rule(?:-color)?|filter|backdrop-filter|-webkit-tap-highlight-color'
    r'|forced-color-adjust)$')
#: Shorthands that may carry a colour: allowed only as a width or style reset.
SHORTHANDS = re.compile(r'^border(?:-(?:top|right|bottom|left|block|inline)(?:-(?:start|end))?)?$')


def declarations(css: str):
    """(selector text, property, value) of every declaration, comments removed; at-rule preludes as ('@', name, text)."""
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    out = []
    for at in re.finditer(r'@([a-z-]+)([^{;]*)', css):
        out.append(('@', at.group(1), at.group(2).strip()))
    for block in re.finditer(r'([^{}]+)\{([^{}]*)\}', css):
        selector = block.group(1).strip()
        for part in block.group(2).split(';'):
            if ':' in part:
                prop, _, value = part.partition(':')
                out.append((selector, prop.strip().lower(), value.strip()))
    return out


def colour_problems(css: str) -> list:
    """Every way a stylesheet could hold or paint a colour, a font, an import or a device-preference palette."""
    problems = []
    flat = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    for pattern, why in ((r'#[0-9a-fA-F]{3,8}\b', 'a hex colour'),
                         (r'\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|color-mix|light-dark)\(', 'a colour function'),
                         (r'var\(\s*--color-', 'a colour role'), (r'@font-face', '@font-face'), (r'@import', '@import'),
                         (r'url\(', 'url()'), (r'prefers-color-scheme', 'a device-preference palette'),
                         (r'forced-colors', 'a forced-colours rule (theme.css owns them)')):
        for m in re.finditer(pattern, flat):
            problems.append(why + ': ' + flat[max(0, m.start() - 20):m.end() + 20].strip())
    for selector, prop, value in declarations(css):
        if selector == '@':
            continue
        words = set(re.findall(r'[a-z]+', value.lower()))
        if COLOUR_PROPERTIES.match(prop):
            problems.append('a colour property: ' + prop + ': ' + value)
        elif SHORTHANDS.match(prop) and not re.fullmatch(r'(?:0|none)', value.strip()):
            problems.append('a border shorthand that can carry a colour: ' + prop + ': ' + value)
        elif words & NAMED:
            problems.append('a named colour: ' + prop + ': ' + value)
        if prop == 'font-family' or prop == 'font' or prop.startswith('--'):
            problems.append('a font or a custom property: ' + prop)
        if prop == 'border-radius' and value.strip() not in ('0', 'var(--radius-none)'):
            problems.append('a radius: ' + value)
    return problems


def page(name, csrf='CSRF-TOKEN-1'):
    return ((UI / 'pages' / name).read_text().replace('{{static}}', '/static/0123456789abcdef/')
            .replace('{{csrf}}', csrf).replace('{{login}}', 'owner@example.com')
            .replace('{{title}}', 'OM Browser').replace('{{instance-switcher}}', ''))


def stage_chromium_pages(pages, instance):
    """Serve the actual page assembly for the fixture's instance."""
    from om_browser_ui import server

    assets = Assets()
    pages.mkdir()
    fixtures = {
        'index.html': ('/', server.BROWSER_PAGE),
        'browser.html': ('/browser', server.BROWSER_PAGE),
        'files.html': ('/files', server.FILES_PAGE),
        'phone.html': ('/phone', server.PHONE_PAGE),
        'passwords.html': ('/passwords', server.PASSWORDS_PAGE),
    }
    for filename, (path, source) in fixtures.items():
        text = assets.page(source, 'CSRF-TOKEN-1', 'owner@example.com', instance=instance, path=path)
        (pages / filename).write_bytes(text.replace(assets.prefix.encode(), b'/static/0123456789abcdef/'))


class Tree(HTMLParser):
    """A page as [tag, {attributes}, children] (text as strings), for the node DOM below."""
    VOID = {'meta', 'link', 'input', 'br', 'img', 'hr', 'source', 'path', 'circle'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = ['#document', {}, []]
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = [tag, {k: ('' if v is None else v) for k, v in attrs}, []]
        self.stack[-1][2].append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1][2].append([tag, {k: ('' if v is None else v) for k, v in attrs}, []])

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        while len(self.stack) > 1:
            if self.stack.pop()[0] == tag:
                break

    def handle_data(self, data):
        if data:
            self.stack[-1][2].append(data)


def browser_drawer_html():
    """The real embedded Passwords quick-fill drawer markup from om-browser.js, for Node DOM tests."""
    src = (UI / 'static' / 'om-browser.js').read_text()
    # Extract the exact Passwords drawer inner markup from om-browser.js (no duplicated hand-written DOM).
    m = re.search(r"const passwords = drawer\('passwords', '([^']+)', `([\s\S]*?)`,\s*'([^']*)'\);", src)
    assert m is not None, 'om-browser.js defines the passwords drawer'
    title, body, sub = m.groups()
    body = body.replace("${ic('close', 'ic-sm')}", '').replace("${C.url('/passwords/vault')}", '/passwords/vault')
    body = re.sub(
        r"\$\{need\('(\w+)', '([^']+)', '([^']+)', '([^']+)'\)\}",
        lambda n: (
            f'<a id="pw-needs-{n[1]}" class="lrow pm-count-link" href="{n[2]}">'
            f'<span class="lrow-main"><span class="lrow-t pm-count-title">{n[3]}</span>'
            + ('<span class="lrow-m pm-count-sub" hidden></span>' if n[1] == 'waits' else '')
            + f'</span><span class="lrow-end"><span class="badge pm-count-badge">0</span>'
            f'<span>{n[4]}</span></span></a>'
        ),
        body,
    )
    return (
        '<!doctype html><html><head><meta name="om-csrf" content="CSRF-TOKEN-1"></head><body>'
        f'<section id="passwords-drawer" class="browser-drawer" hidden><h2>{title}</h2>{sub}{body}</section>'
        '</body></html>'
    )


def tree_of(name):
    parser = Tree()
    if name == 'browser-drawer':
        html = browser_drawer_html()
    elif name.startswith('renovation/'):
        html = Assets().page(name, 'CSRF-TOKEN-1', 'fixture@example.com').decode()
    else:
        html = page(name)
    parser.feed(html)
    return parser.root


def defined_classes(*extra_sheets: pathlib.Path) -> set:
    found = set()
    for sheet in (THEME, LAYOUT, *extra_sheets):
        text = re.sub(r'/\*.*?\*/', '', sheet.read_text(), flags=re.S)
        for block in re.finditer(r'([^{}]+)\{', text):
            found |= set(re.findall(r'\.([a-zA-Z][\w-]*)', block.group(1)))
    return found


# ---------- the layout stylesheet ----------

class LayoutSheetTests(unittest.TestCase):
    def test_ui_css_holds_no_colour_font_import_or_palette(self):
        self.assertEqual(colour_problems(LAYOUT.read_text()), [])

    def test_the_judge_catches_each_kind_of_colour(self):
        for bad in ('a { color: #fff; }', 'a { margin: 0; background: rgb(0 0 0); }', 'a { padding: var(--color-text-bright); }',
                    'a { border: 1px solid; }', 'a { border-color: red; }', 'a { outline: 1px dashed; }',
                    'a { box-shadow: 0 0 1px; }', '@font-face { font-family: x; }', '@import "x.css";',
                    'a { background-image: url(x.png); }', '@media (prefers-color-scheme: dark) { a { margin: 0; } }',
                    'a { font-family: serif; }', 'a { border-radius: 8px; }', 'a { gap: 1px; --x: 1px; }',
                    'a { margin: 0 } /* fine */ b { width: calc(1px + 2px); color: white }',
                    'a { fill: none; }', 'a { color-scheme: dark; }'):
            with self.subTest(bad=bad):
                self.assertTrue(colour_problems(bad), bad)
        self.assertEqual(colour_problems('a { border-width: 0; border-inline-end-width: 0; opacity: 0; margin: 0 auto; }'), [])

    def test_the_theme_is_the_only_source_of_colour_and_it_is_generated(self):
        # theme.css is tools/gen-theme.py's (tests/test_browser_ui_theme.py holds it to the vendored JSON): here only
        # that it is dark only and that the layout sheet is not.
        self.assertIn('color-scheme: dark;', THEME.read_text())
        self.assertTrue(THEME.read_text().startswith('/* GENERATED by tools/gen-theme.py'))
        self.assertNotIn('GENERATED', LAYOUT.read_text())


# ---------- the pages' markup ----------

class PageMarkupTests(unittest.TestCase):
    @classmethod
    def _rendered_pages(cls):
        assets = Assets(UI)
        return [
            (name, assets.prefix, assets.page(name, 'CSRF-TOKEN-1', 'owner@example.test',
                                              instance=inst, path=path).decode('utf-8'))
            for name, inst, path in PAGES
        ]

    def test_every_page_links_the_theme_before_the_layout_and_nothing_external(self):
        for name, prefix, text in self._rendered_pages():
            with self.subTest(name):
                sheets = re.findall(r'<link[^>]+rel="stylesheet"[^>]+href="([^"]+)"', text)
                self.assertGreaterEqual(len(sheets), 2, sheets)
                self.assertEqual(sheets[:2], [prefix + 'app/om-font.css', prefix + 'app/om-ui.css'])
                sheet_names = [href.rsplit('/', 1)[-1] for href in sheets]
                for legacy in ('theme.css', 'ui.css'):
                    self.assertNotIn(legacy, sheet_names)
                self.assertNotRegex(text, r'\sstyle=')
                self.assertNotIn('<style', text)
                self.assertNotRegex(text, r'<script(?![^>]*\bsrc=)[^>]*>')
                self.assertNotRegex(text, r'(?:src|href)="(?:https?:)?//')
                self.assertNotRegex(text, r'\son[a-z]+=')
        # Exact approved Agent Map face, served locally.
        import hashlib
        fonts = sorted(p.relative_to(UI).as_posix() for p in UI.rglob('*')
                       if p.suffix.lower() in ('.woff', '.woff2', '.ttf', '.otf', '.eot'))
        expected_fonts = {
            'static/fonts/SourceCodeVF-Upright.ttf.woff2':
                'd95dc751b4d82141259f5c00c9838addaadd3b4eac30dd7db4a0da4921d77792',
        }
        self.assertEqual({p: hashlib.sha256((UI / p).read_bytes()).hexdigest() for p in fonts}, expected_fonts)

    def test_viewer_and_template_adapters_keep_their_control_boundaries(self):
        self.assertFalse((UI / 'pages' / 'index.html').exists(), 'legacy index.html is retired')
        self.assertFalse((UI / 'static' / 'boot.js').exists(), 'legacy boot.js is retired')
        for adapter_name, bar_marker in (('om-browser.js', 'id="viewer-bar"'),):
            src = (UI / 'static' / adapter_name).read_text()
            self.assertIn(bar_marker, src, adapter_name)
            self.assertIn('id="screen-wrap"', src, adapter_name)
            for removed in ('clip-toggle', 'clip-panel', 'clip-send', 'clip-text', 'summary'):
                self.assertNotIn('id="' + removed + '"', src, adapter_name)
            self.assertNotIn('class="toolbar tools"', src, adapter_name)
        self.assertIn('startShell(', (UI / 'static' / 'viewer.js').read_text())
        for name, script in (('browser', 'om-browser.js'),
                             ('files', 'om-files.js'), ('passwords', 'om-passwords.js'), ('phone', 'om-phone.js')):
            with self.subTest(name=name):
                fragment = (UI / 'pages' / 'renovation' / f'{name}.html').read_text()
                entry = (UI / 'static' / script).read_text()
                self.assertIn(f'data-om-mount="{name}"', fragment)
                self.assertRegex(entry, r"\.mount\('" + name + "',")
                self.assertNotIn('startShell(', entry)

    def test_every_class_the_pages_and_scripts_use_is_defined_by_the_stylesheets(self):
        defined = defined_classes()
        browser_defined = defined_classes(UI / 'static' / 'om-ui.css', UI / 'static' / 'om-browser.css')
        #: Hooks the scripts find or the body names, which no rule needs to style.
        hooks = {'app', 'page-viewer', 'page-files', 'page-passwords', 'pm'}
        for name, _, text in self._rendered_pages():
            sheets = [UI / 'static' / href.rsplit('/', 1)[-1]
                      for href in re.findall(r'<link[^>]+rel="stylesheet"[^>]+href="([^"]+)"', text)]
            page_defined = set()
            for sheet in sheets:
                cleaned = re.sub(r'/\*.*?\*/', '', sheet.read_text(), flags=re.S)
                for block in re.finditer(r'([^{}]+)\{', cleaned):
                    page_defined |= set(re.findall(r'\.([a-zA-Z][\w-]*)', block.group(1)))
            page_used = {}
            for attr in re.findall(r'class="([^"]*)"', text):
                for token in attr.split():
                    page_used.setdefault(token, name)
            page_missing = {token: where for token, where in page_used.items() if token not in page_defined}
            with self.subTest(page=name):
                self.assertEqual(page_missing, {}, 'classes no linked kit stylesheet defines')
                self.assertNotIn('muted', page_used, 'the 4.4 palette classes are gone')
        used = {}
        for name in SCRIPTS:
            text = (UI / 'static' / name).read_text()
            for literal in re.findall(r"(?:class: |className = )'([^']*)'", text):
                for token in literal.split():
                    used.setdefault(token, name)
            for literal in re.findall(r"(?:class: |className = )[^'\n]*\? '([^']*)' : '([^']*)'", text):
                for token in ' '.join(literal).split():
                    used.setdefault(token, name)
        missing = {
            token: where for token, where in used.items()
            if token not in defined | hooks | set(TONES)
            and not (where == 'viewer.js' and token in browser_defined | {'p-', 't-'})
        }
        self.assertEqual(missing, {}, 'classes no stylesheet defines (a typo, or a colour class the theme lacks)')
        self.assertNotIn('muted', used, 'the 4.4 palette classes are gone')

    def test_every_badge_and_alert_names_its_tone(self):
        for name, _, text in self._rendered_pages():
            for attr in re.findall(r'class="([^"]*)"', text):
                tokens = attr.split()
                if tokens and tokens[0] in ('badge', 'alert'):
                    with self.subTest(name=name, attr=attr):
                        self.assertTrue(set(tokens) & set(TONES), attr)
        for name in SCRIPTS:
            text = (UI / 'static' / name).read_text()
            for call in re.findall(r"\b(?:badge|alert)\('([^']*)'", text):
                with self.subTest(name=name, tone=call):
                    self.assertIn(call, TONES)
            for literal in re.findall(r"(?:class: |className = )'((?:badge|alert)(?: [^']*)?)'", text):
                with self.subTest(name=name, literal=literal):
                    self.assertTrue(set(literal.split()) & set(TONES) or literal.endswith(' '), literal)

    def test_the_scripts_hold_no_colour_and_no_inline_style(self):
        layout_properties = {
            'viewer.js': [".setProperty('--viewer-bar-bottom', bottom + 'px')",
                          ".setProperty('--viewer-top-bottom', top + 'px')",
                          ".setProperty('--viewer-dock-height', (typeof dockTop === 'number' ? Math.max(0, height - dockTop) : 0) + 'px')",
                          ".setProperty('--viewer-bottom-inset', Math.max(0, height - edge) + 'px')",
                          ".setProperty('--viewer-tip-x', Math.max(0, x) + 'px')",
                          ".setProperty('--viewer-tip-y', Math.max(0, y) + 'px')"],
            'presence.js': [".setProperty('--hint-x', x + 'px')",
                            ".setProperty('--hint-y', y + 'px')"],
        }
        for name in SCRIPTS:
            text = (UI / 'static' / name).read_text()
            with self.subTest(name):
                self.assertNotRegex(text, r"['\"]#[0-9a-fA-F]{3,8}['\"]")
                self.assertNotRegex(text, r'\b(?:rgba?|hsla?)\(')
                self.assertNotRegex(text, r"\.style\.|setAttribute\('style'|cssText")
                # Two measured numeric layout properties position the overlay surfaces (the bar's bottom, and the
                # lower of it and the request cards for the drawers). No colour or other styling is injected by
                # scripts; theme.css remains authoritative.
                self.assertEqual(re.findall(r'\.setProperty\([^;\n]*', text), layout_properties.get(name, []))
                self.assertNotIn('innerHTML', text)
                self.assertNotRegex(text, r"(?:fetch|import)\(\s*['\"](?:https?:)?//", 'nothing is loaded from elsewhere')
                for target in re.findall(r"^import .* from '([^']+)';", text, re.M):
                    self.assertRegex(target, r'^\./[a-z]+\.js$|^\.\./novnc/', target)

    def test_every_form_control_on_the_pages_has_a_name_a_screen_reader_reads(self):
        sources = [(name, text) for name, _, text in self._rendered_pages()]
        sources.append(('browser-drawer', browser_drawer_html()))
        for name, text in sources:
            labels = set(re.findall(r'<label[^>]*\bfor="([^"]+)"', text))
            for tag, attrs in re.findall(r'<(input|select|textarea)\b([^>]*)>', text):
                with self.subTest(name=name, control=attrs.strip()[:60]):
                    if 'aria-hidden="true"' in attrs:
                        continue
                    ident = re.search(r'\bid="([^"]+)"', attrs)
                    self.assertTrue('aria-label=' in attrs or (ident and ident.group(1) in labels), attrs)
            for attrs, inner in re.findall(r'<button\b([^>]*)>(.*?)</button>', text, re.S):
                with self.subTest(name=name, button=attrs[:60]):
                    self.assertTrue(re.sub(r'<[^>]+>', '', inner).strip() or 'aria-label=' in attrs, attrs)

    def test_wireframes_are_plain_vectors_and_docs_explain_capture_and_keyboard_limits(self):
        docs = (ROOT / 'docs/browser/BROWSER-UI.md').read_text()
        stems = ('desktop', 'more', 'takeover', 'request', 'passwords', 'phone', 'phone-landscape')
        for stem in stems:
            name = 'browser-viewer-' + stem + '.svg'
            with self.subTest(image=name):
                self.assertIn('images/' + name, docs)
                image = ROOT / 'docs/images' / name
                root = ET.fromstring(image.read_text())
                self.assertEqual(root.tag, '{http://www.w3.org/2000/svg}svg')
                self.assertIn('Wireframe', root.attrib['aria-label'])
                for node in root.iter():
                    self.assertIn(node.tag.rsplit('}', 1)[-1], ('svg', 'rect', 'line', 'text', 'path'))
                    self.assertFalse(any('href' in key or key.startswith('on') for key in node.attrib))
                self.assertNotRegex(image.read_text(), r'(?i)base64|data:|foreignObject|<script|<image|<use')
        self.assertEqual(list((ROOT / 'docs/images').glob('browser-viewer-*.png')), [])
        self.assertIn('OM_BROWSER_UI_SCREENSHOTS=', docs)
        self.assertIn('tools/run-tests.py --only test_browser_ui_layout --jobs 1', docs)
        self.assertIn('as evidence outside the repository', docs)
        limits = docs.split('## Limits', 1)[1]
        for words in ('Watch only', 'remember checkbox', 'pointer or touch', 'Enter and Esc', 'screen-reader', 'Telegram'):
            self.assertIn(words, limits)
        for alt, suffix in re.findall(r'!\[([^]]*)\]\(images/(browser-viewer-[^)]+)\)', docs):
            self.assertIn('Wireframe', alt)
            self.assertTrue(suffix.endswith('.svg'))

    def test_browser_quick_fill_search_hides_native_search_cancel_button(self):
        drawer = browser_drawer_html()
        self.assertRegex(
            drawer,
            r'<div[^>]*class="[^"]*\bbrowser-find\b[^"]*"[^>]*>\s*<input[^>]*\bid="pw-q"[^>]*\btype="search"[^>]*>',
        )
        self.assertIn('id="pw-q-clear"', drawer)
        pw_q_tag = re.search(r'<input[^>]*\bid="pw-q"[^>]*>', drawer).group(0)
        self.assertNotIn('rel-q', pw_q_tag)

        css = re.sub(r'/\*.*?\*/', '', (UI / 'static' / 'om-browser.css').read_text(), flags=re.S)
        rules = []
        for match in re.finditer(r'([^{}]+)\{([^{}]+)\}', css):
            selectors = [' '.join(part.split()) for part in match.group(1).split(',') if part.strip()]
            decls = {}
            for item in match.group(2).split(';'):
                if ':' in item:
                    prop, val = item.split(':', 1)
                    decls[prop.strip().lower()] = val.strip().lower()
            rules.append((selectors, decls))

        def decls_for(target_selector):
            merged = {}
            for selectors, decls in rules:
                if target_selector in selectors:
                    merged.update(decls)
            return merged

        for base in ('.browser-find input[type="search"]', '#pw-q'):
            with self.subTest(selector=base):
                base_decls = decls_for(base)
                self.assertEqual(base_decls.get('appearance'), 'none')
                self.assertEqual(base_decls.get('-webkit-appearance'), 'none')
            for pseudo in ('::-webkit-search-cancel-button', '::-webkit-search-decoration'):
                sel = base + pseudo
                with self.subTest(selector=sel):
                    decls = decls_for(sel)
                    self.assertEqual(decls.get('appearance'), 'none')
                    self.assertEqual(decls.get('-webkit-appearance'), 'none')
                    self.assertEqual(decls.get('display'), 'none')


# ---------- the page scripts, in node, against a small DOM built from the real page ----------

DOM = r"""
// Just enough of the DOM for the pages' scripts: elements, text, attributes, the few selectors they use, events.
export const calls = [];
export const log = [];
class FakeNode {
  constructor() { this.parentNode = null; this.childNodes = []; }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
  get children() { return this.childNodes.filter((n) => n instanceof FakeElement); }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() { if (!this.parentNode) return null; const els = this.parentNode.children; const i = els.indexOf(this); return i >= 0 ? els[i + 1] || null : null; }
  get isConnected() { return globalThis.document?.documentElement.contains(this) ?? false; }
  append(...nodes) { for (const n of nodes.flat()) { this.appendChild(n instanceof FakeNode ? n : new FakeText(String(n))); } }
  appendChild(n) {
    if (n instanceof FakeFragment) { this.append(...n.childNodes.slice()); return n; }
    if (n.parentNode) { n.parentNode.removeChild(n); } n.parentNode = this; this.childNodes.push(n); return n; }
  insertBefore(n, ref) { if (!ref) return this.appendChild(n); if (n.parentNode) n.parentNode.removeChild(n); n.parentNode = this; const i = this.childNodes.indexOf(ref); if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n); return n; }
  removeChild(n) { const i = this.childNodes.indexOf(n); if (i >= 0) { this.childNodes.splice(i, 1); n.parentNode = null; } return n; }
  remove() { if (this.parentNode) { this.parentNode.removeChild(this); } }
  replaceChildren(...nodes) { this.textContent = ''; this.append(...nodes); }
  replaceWith(...nodes) {
    const parent = this.parentNode;
    if (!parent) return;
    for (const node of nodes) {
      if (node instanceof FakeFragment) { for (const child of node.childNodes.slice()) parent.insertBefore(child, this); }
      else parent.insertBefore(node, this);
    }
    this.remove();
  }
  contains(n) { for (let x = n; x; x = x.parentNode) { if (x === this) return true; } return false; }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(''); }
  set textContent(v) { for (const n of this.childNodes) { n.parentNode = null; } this.childNodes = []; if (v !== '' && v !== null && v !== undefined) { this.appendChild(new FakeText(String(v))); } }
}
class FakeFragment extends FakeNode {
  querySelectorAll(selector) { return FakeElement.prototype.querySelectorAll.call(this, selector); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}
class FakeText extends FakeNode {
  constructor(text) { super(); this.data = text; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}
function parse(selector) {
  return selector.split(',').map((s) => s.trim().split(/\s+/).map((part) => {
    const m = { tag: null, id: null, classes: [], attrs: [] };
    for (const t of part.match(/(^[a-z0-9]+)|(#[\w-]+)|(\.[\w-]+)|(\[[^\]]+\])/gi) || []) {
      if (t[0] === '#') m.id = t.slice(1);
      else if (t[0] === '.') m.classes.push(t.slice(1));
      else if (t[0] === '[') { const [k, v] = t.slice(1, -1).split('='); m.attrs.push([k, v === undefined ? null : v.replace(/^"|"$/g, '')]); }
      else m.tag = t.toLowerCase();
    }
    return m;
  }));
}
function one(el, m) {
  if (!(el instanceof FakeElement)) return false;
  if (m.tag && el.tagName !== m.tag) return false;
  if (m.id && el.getAttribute('id') !== m.id) return false;
  const cls = el.className.split(/\s+/);
  if (!m.classes.every((c) => cls.includes(c))) return false;
  return m.attrs.every(([k, v]) => el.hasAttribute(k) && (v === null || el.getAttribute(k) === v));
}
function matches(el, chains) {
  return chains.some((chain) => {
    if (!one(el, chain[chain.length - 1])) return false;
    let i = chain.length - 2;
    for (let x = el.parentNode; x && i >= 0; x = x.parentNode) { if (one(x, chain[i])) i--; }
    return i < 0;
  });
}
const PROPS = ['value', 'checked', 'disabled', 'name', 'type', 'files', 'content'];
class FakeElement extends FakeNode {
  constructor(tag) { super(); this.tagName = tag.toLowerCase(); this.attributes = new Map(); this.listeners = {}; this.props = {}; }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.has(k) ? this.attributes.get(k) : null; }
  hasAttribute(k) { return this.attributes.has(k); }
  removeAttribute(k) { this.attributes.delete(k); }
  toggleAttribute(k, force = !this.hasAttribute(k)) { if (force) this.setAttribute(k, ''); else this.removeAttribute(k); return force; }
  get dataset() {
    const name = key => 'data-' + key.replace(/[A-Z]/g, letter => '-' + letter.toLowerCase());
    return new Proxy({}, {
      get: (_, key) => this.getAttribute(name(key)) ?? undefined,
      set: (_, key, value) => { this.setAttribute(name(key), value); return true; },
    });
  }
  get classList() {
    const names = () => new Set(this.className.split(/\s+/).filter(Boolean));
    const change = (list, add, remove) => {
      add.forEach(name => list.add(name)); remove.forEach(name => list.delete(name));
      this.className = [...list].join(' ');
    };
    return {
      contains: name => names().has(name),
      add: (...args) => change(names(), args, []),
      remove: (...args) => change(names(), [], args),
      toggle: (name, force = !names().has(name)) => {
        change(names(), force ? [name] : [], force ? [] : [name]); return force;
      },
    };
  }
  get id() { return this.getAttribute('id') || ''; }
  get className() { return this.getAttribute('class') || ''; }
  set className(v) { this.setAttribute('class', v); }
  get hidden() { return this.hasAttribute('hidden'); }
  set hidden(v) { if (v) this.setAttribute('hidden', ''); else this.removeAttribute('hidden'); }
  get value() {
    if ('value' in this.props) return this.props.value;
    if (this.tagName === 'select') { const o = this.querySelectorAll('option'); const s = o.find((x) => x.hasAttribute('selected')) || o[0]; return s ? s.value : ''; }
    if (this.tagName === 'textarea') return this.textContent;
    return this.getAttribute('value') || '';
  }
  set value(v) { this.props.value = String(v); }
  get checked() { return 'checked' in this.props ? this.props.checked : this.hasAttribute('checked'); }
  set checked(v) { this.props.checked = Boolean(v); }
  get disabled() { return 'disabled' in this.props ? this.props.disabled : this.hasAttribute('disabled'); }
  set disabled(v) { this.props.disabled = Boolean(v); }
  get name() { return this.getAttribute('name') || ''; }
  set name(v) { this.setAttribute('name', v); }
  get content() { return this.getAttribute('content'); }
  get files() { return this.props.files || []; }
  set files(v) { this.props.files = v; }
  get elements() {
    const out = {};
    for (const c of this.querySelectorAll('input, select, textarea, button')) { if (c.name && !(c.name in out)) out[c.name] = c; }
    return out;
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener() {}
  async fire(type, extra) {
    const event = Object.assign({ type, target: this, currentTarget: this, preventDefault() {}, stopPropagation() {} }, extra || {});
    for (const fn of this.listeners[type] || []) { await fn(event); }
  }
  querySelectorAll(selector) {
    const chains = parse(selector); const out = [];
    const walk = (n) => { for (const c of n.childNodes) { if (matches(c, chains)) out.push(c); walk(c); } };
    walk(this); return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  matches(selector) { return matches(this, parse(selector)); }
  closest(selector) { const chains = parse(selector); for (let x = this; x; x = x.parentNode) { if (matches(x, chains)) return x; } return null; }
  focus() { globalThis.document.activeElement = this; }
  blur() {}
  scrollIntoView() {}
  setSelectionRange() {}
}
const entities = { amp: '&', lt: '<', gt: '>', quot: '"', '#39': "'" };
function decode(text) { return text.replace(/&(amp|lt|gt|quot|#39);/g, (_, entity) => entities[entity]); }
class FakeTemplate extends FakeElement {
  constructor() { super('template'); this.fragment = new FakeFragment(); }
  get content() { return this.fragment; }
  set innerHTML(markup) {
    this.content.replaceChildren();
    const stack = [this.content];
    for (const token of markup.match(/<\/?[\w-]+(?:\s[^>]*|)>|[^<]+|</g) || []) {
      if (token.startsWith('</')) { stack.pop(); continue; }
      const tag = /^<([\w-]+)/.exec(token);
      if (!tag) { stack.at(-1).append(decode(token)); continue; }
      const element = new FakeElement(tag[1]);
      const attrs = token.slice(tag[0].length, -1).trim();
      for (const [_, name, value] of attrs.matchAll(/([^\s=]+)(?:="([^"]*)")?/g)) {
        element.setAttribute(name, decode(value ?? ''));
      }
      stack.at(-1).append(element);
      if (!['input', 'br', 'img', 'hr'].includes(element.tagName)) stack.push(element);
    }
  }
}
globalThis.Node = FakeNode;
globalThis.Element = FakeElement;
function build(spec) {
  if (typeof spec === 'string') return new FakeText(spec);
  const [tag, attrs, children] = spec;
  const el = new FakeElement(tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  for (const c of children) el.appendChild(build(c));
  return el;
}
const root = build(JSON.parse(process.env.OM_PAGE)[2].find((n) => Array.isArray(n) && n[0] === 'html'));
const body = root.querySelector('body');
globalThis.document = {
  documentElement: root, body, activeElement: null, visibilityState: 'visible',
  createElement: (tag) => tag === 'template' ? new FakeTemplate() : new FakeElement(tag),
  createElementNS: (_namespace, tag) => new FakeElement(tag), createTextNode: (t) => new FakeText(t),
  getElementById: (id) => root.querySelector('#' + id), querySelector: (s) => root.querySelector(s),
  querySelectorAll: (s) => root.querySelectorAll(s), addEventListener() {}, hasFocus: () => true,
  createRange: () => ({ selectNodeContents() {} }),
};
globalThis.window = { listeners: {}, addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter(listener => listener !== fn); },
  matchMedia: () => ({ matches: false }), getSelection: () => ({ removeAllRanges() {}, addRange() {} }), confirm: () => true };
globalThis.location = { protocol: 'https:', host: 'dev.example.ts.net', origin: 'https://dev.example.ts.net', pathname: '/passwords', search: '', hash: '' };
globalThis.history = { pushState(_, __, url) { const q = String(url).indexOf('?'); globalThis.location.search = q >= 0 ? String(url).slice(q) : ''; } };
// The server, as the pages meet it: every fetch is recorded, answered by the scenario's __answer.
globalThis.fetch = async (path, init) => {
  const headers = Object.assign({}, (init && init.headers) || {});
  let body = init && init.body;
  if (typeof body === 'string') { try { body = JSON.parse(body); } catch (e) { /* not JSON */ } }
  const call = { method: (init && init.method) || 'GET', path, headers, body: body && body.__file ? { file: body.name } : body === undefined ? null : body };
  calls.push(call);
  const answer = await globalThis.__answer(call);
  const status = answer && answer.__status ? answer.__status : 200;
  return { status, json: async () => answer };
};
globalThis.WebSocket = class { constructor(url) { this.url = url; globalThis.__socket = this; this.listeners = {}; }
  addEventListener(type, fn) { this.listeners[type] = fn; }
  push(doc) { this.listeners.message({ data: JSON.stringify(doc) }); } };
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: {
  writeText: async (t) => { log.push(['clipboard', t]); },
} } });
if (root.querySelector('[data-om-mount]')) {
  await import('./static/om-ui.js');
  await import('./static/om-site.js');
  globalThis.CEUI = window.CEUI;
  const site = window.CESite;
  globalThis.CESite = window.CESite = {
    ...site,
    mount(name, render) {
      site.mount(name, render);
      site.mount(body);
    },
  };
}
export const $ = (id) => globalThis.document.getElementById(id);
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// What a node shows, read as a person would: the text of separate elements apart.
const words = (n) => (n instanceof FakeText ? n.data : n.childNodes.map(words).join(' '));
export const text = (node) => (node ? words(node).replace(/\s+/g, ' ').trim() : '');
export function find(label, scope) {
  const all = (scope || root).querySelectorAll('button, a');
  const hit = all.find((b) => text(b) === label || b.getAttribute('aria-label') === label);
  if (!hit) throw new Error('no control ' + label + ' among ' + all.map((b) => text(b)).join(' | '));
  return hit;
}
export async function click(node) { await node.fire('click'); await sleep(10); }
export async function type(node, value) { node.value = value; await node.fire('input'); }
export const page = () => text(root.querySelector('body'));
export function done(extra) {
  console.log(JSON.stringify(Object.assign({ calls, log, page: page() }, extra || {})));
  process.exit(0);
}
"""

ACCOUNT = {'id': '6c1e1c1e-0000-4000-8000-0000000000{0:02d}', 'path': '/web/example-test/user{0}/', 'label': 'Example {0}',
           'service': 'example-test', 'username': 'user{0}', 'site': '', 'origins': ['https://example.test'],
           'login_url': None, 'auth': 'password', 'idp_account': None, 'totp': {'has_seed': False, 'auto': False},
           'has_note': False, 'history': [{'id': 'e00000000000000{0:01x}a', 'source': 'import',
                                          'added_at': '2026-10-16T05:00:00Z', 'added_by': {'source': 'import'},
                                          'last_login': None, 'default': True}],
           'default': 'e00000000000000{0:01x}a', 'default_confirmed': True,
           'sync': {'marked': False, 'state': 'unmarked', 'last': None}, 'cert_exceptions': [], 'last_use': None,
           'revision': 3, 'names': ['X', 'Y'], 'status': 'ok'}


def account(n, **changes):
    doc = json.loads(json.dumps(ACCOUNT).replace('{0:02d}', '%02d' % n).replace('{0:01x}', '%x' % n)
                     .replace('{0}', str(n)))
    doc.update(changes)
    return doc


VALUE = 'P@ss-1 #+>":) Exämple ✓'
OLD = 'old-P@ss-0 ${x}'
PROPOSAL = {'id': 'p00000000000000a1', 'state': 'pending', 'kind': 'switch',
            'account': {'id': account(1)['id'], 'path': account(1)['path'], 'label': 'Example 1', 'site': '',
                        'username': 'user1'},
            'old_entry': 'e000000000000001a', 'new_entry': 'e000000000000002b', 'proposer': {'principal': 'hermes'},
            'created_at': '2026-10-16T05:00:00Z', 'expires_at': '2026-10-16T05:15:00Z', 'channels': ['telegram', 'ui'],
            'decided': None, 'applied': None, 'sync': None}

SCENARIOS = {
    'refresh-search-detail': """
import { $, click, done, find, sleep, text, type } from './dom.mjs';
const { tree, search } = JSON.parse(process.argv[3]);
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree };
  if (call.path === '/api/pm/search') return { ok: true, ...search };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  return { ok: true, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
await type($('q'), 'Example 1'); await sleep(250);
await click(find('Example 1', $('accounts')));
const reveal = find('Reveal the Default password of Example 1', $('detail'));
reveal.focus();
await intervals.find((i) => i.ms === 30000).fn(); await sleep(20);
const focusKept = $('detail').contains(reveal) && document.activeElement === reveal;

await click(find('Example 1', $('accounts')));
await click(find('Edit details'));
const form = $('account-form').querySelector('form');
form.elements.label.value = 'Unsaved label';
const editingReveal = find('Reveal the Default password of Example 1', $('detail'));
await click($('refresh'));
done({
  focusKept,
  draftKept: $('detail').contains(form) && form.elements.label.value === 'Unsaved label',
  draftStale: text($('detail')).includes('The details are stale'),
  revealDisabled: editingReveal.disabled,
});
""",
    'meta-from-trimmed-tree': """
import { $, click, done, find, sleep } from './dom.mjs';
const tree = JSON.parse(process.argv[3]);
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree };
  if (call.path === '/api/pm/write') return { ok: true, result: { changed: true } };
  return { ok: true, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Example 1')); await click(find('Edit details'));
const form = $('account-form').querySelector('form');
form.elements.label.value = 'Updated label';
await form.fire('submit'); await sleep(20);
done();
""",
    'conflict-recovery': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const mode = process.argv[3];
let current = { ...TREE.accounts[0], has_note: true, totp: { has_seed: true, auto: false }, versions: { TOTP_SEED: 3 } };
let first = true, applied = false;
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: [current] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/value') return { ok: true, value: VALUE };
  if (call.path === '/api/pm/write') {
    if (first) { first = false; current = { ...current, revision: 9, username: 'current-user' }; }
    if (call.body.expected_version !== current.revision) return { ok: false, code: 'conflict', message: 'must never be rendered' };
    current = { ...current, ...(call.body.changes || {}), revision: 10 }; applied = true;
    return { ok: true, result: { changed: true } };
  }
  return { ok: true, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30); await click(find('Example 1'));
let form, otherNote;
if (mode === 'meta') {
  await click(find('Show and edit the note')); otherNote = $('detail').querySelector('textarea'); otherNote.value = 'Synthetic other draft';
  await click(find('Edit details')); form = $('account-form').querySelector('form'); form.elements.label.value = 'Retained label draft';
} else if (mode === 'note') {
  await click(find('Show and edit the note')); form = $('detail').querySelector('textarea').closest('form');
} else {
  await click(find(mode === 'password' ? 'Add a password' : 'Change'));
  form = $(mode === 'password' ? 'history-form' : 'totp-form').querySelector('form');
}
const enterValue = () => { for (const node of form.querySelectorAll('input[type="password"], textarea')) node.value = VALUE; };
if (mode !== 'meta') enterValue();
await form.fire('submit'); await sleep(20);
const conflictShown = text($('outcome')).includes('changed');
await click($('refresh')); await sleep(20);
if (mode === 'meta') { await form.fire('submit'); await sleep(20); }
const writesBefore = calls.filter((c) => c.path === '/api/pm/write').length;
let recover;
try { recover = find('Reload and reapply', $('outcome')); } catch (e) { /* absent before B12 */ }
let reviewedRevision = false, noAutoWrite = false, retained = false, clearedValues = false, emptyNoteRefused = true;
if (recover) {
  await click(recover); await sleep(20);
  reviewedRevision = text($('outcome')).includes('revision 9');
  noAutoWrite = writesBefore === calls.filter((c) => c.path === '/api/pm/write').length;
  retained = $('detail').contains(form) && (mode !== 'meta' || form.elements.label.value === 'Retained label draft');
  clearedValues = mode === 'meta' || form.querySelectorAll('input[type="password"], textarea').every((n) => n.value === '');
  if (mode === 'note') {
    const before = calls.filter((c) => c.path === '/api/pm/write').length;
    await form.fire('submit'); await sleep(15);
    emptyNoteRefused = before === calls.filter((c) => c.path === '/api/pm/write').length
      && text($('outcome')).includes('Enter the note again');
  }
  if (mode !== 'meta') enterValue();
  await form.fire('submit'); await sleep(30);
}
done({ conflictShown, recoveryAvailable: !!recover, reviewedRevision, noAutoWrite, retained, clearedValues, applied,
  formClosed: !$('detail').contains(form), concurrentFieldKept: current.username === 'current-user', emptyNoteRefused,
  otherDraftKept: !otherNote || ($('detail').contains(otherNote) && otherNote.value === 'Synthetic other draft'),
  revisions: calls.filter((c) => c.path === '/api/pm/write').map((c) => c.body.expected_version),
  brokerTextShown: text($('outcome')).includes('must never be rendered') });
""",
    'detail-draft-stale': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
let changed = false;
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: [changed
    ? { ...TREE.accounts[0], label: 'Current account', revision: 9, default: PROPOSAL.new_entry }
    : TREE.accounts[0]] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/value') return { ok: true, value: VALUE };
  if (call.path === '/api/pm/write') return { ok: false, code: 'conflict' };
  return { ok: true, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Example 1')); await click(find('Edit details'));
const form = $('account-form').querySelector('form'); form.elements.label.value = 'Retained draft';
const copy = find('Copy the Default password of Example 1', $('detail'));
const reveal = find('Reveal the Default password of Example 1', $('detail'));
changed = true; await intervals.find((i) => i.ms === 30000).fn(); await sleep(20);
const stale = text($('detail')).includes('stale');
const disabled = copy.disabled && reveal.disabled;
const retained = $('detail').contains(form) && form.elements.label.value === 'Retained draft';
const before = calls.filter((c) => c.path === '/api/pm/value').length;
await click(copy); await click(reveal);
const noValueRead = before === calls.filter((c) => c.path === '/api/pm/value').length;
await form.fire('submit'); await sleep(15);
const revision = calls.find((c) => c.path === '/api/pm/write').body.expected_version;
await click(find('Cancel', form));
const refreshed = text($('detail-title')) === 'Current account';
if (refreshed) await click(find('Reveal the Default password of Current account', $('detail')));
const valueReads = calls.filter((c) => c.path === '/api/pm/value');
done({ stale, disabled, retained, noValueRead, revision, refreshed,
  currentEntry: valueReads.length > 0 && valueReads.at(-1).body.entry === PROPOSAL.new_entry });
""",
    'unchanged-poll-keeps-detail': """
import { $, click, done, find, sleep } from './dom.mjs';
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
let changed = false;
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: [changed
    ? { ...TREE.accounts[0], revision: 9, default: PROPOSAL.new_entry }
    : TREE.accounts[0]] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  return { ok: true, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Example 1'));
const reveal = find('Reveal the Default password of Example 1', $('detail'));
await intervals.find((i) => i.ms === 30000).fn(); await sleep(20);
const kept = $('detail').contains(reveal);
changed = true; await intervals.find((i) => i.ms === 30000).fn(); await sleep(20);
done({ kept, rebuilt: !$('detail').contains(reveal) });
""",
    'fill-certificate-refusals': """
import { $, click, done, find, sleep, text } from './dom.mjs';
let code = 'certificate_pending';
globalThis.__answer = async (call) => {
  if (call.path === '/api/fill/tabs') return { ok: true, tabs: [{ tab: 'T1', origin: 'https://nas.lan', active: true }] };
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: [{ ...TREE.accounts[0], label: 'NAS', origins: ['https://nas.lan'] }] } };
  if (call.path === '/api/fill/accounts') return { ok: true, tab: 'T1', epoch: 1, document: 'L1', login_origins: ['https://nas.lan'],
    accounts: [{ account_id: TREE.accounts[0].id, label: 'NAS', origins: ['https://nas.lan'] }] };
  if (call.path === '/api/fill') return { ok: false, code, message: 'must never be rendered' };
  return { ok: true };
};
const { startPasswords } = await import('./static/om-passwords.js');
const mgr = await startPasswords($('passwords-drawer'), { embedded: true });
await mgr.resume(); await sleep(30);
const results = {};
for (const next of ['certificate_pending', 'certificate_unaccepted', 'certificate_unknown']) {
  code = next; await click(find('Fill NAS into the tab', $('pw-quick'))); results[next] = text($('pw-status'));
}
done({ results });
""",
    'certificate-list-order': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const late = process.argv[3], revoke = process.argv[4] === 'revoke';
let reads = 0, release, removed = false;
const record = { ...TREE.accounts[0], label: 'Old certificate row', partition: 'dev',
  cert_exceptions: [{ host: 'nas.lan', sha256: 'a'.repeat(64), accepted_by: { principal: 'owner_ui' } }] };
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/cert/list') {
    if (++reads === 1) return new Promise((resolve) => { release = () => resolve(late === 'failure'
      ? { ok: false, code: 'unavailable' } : { ok: true, accounts: [record] }); });
    return { ok: true, accounts: revoke && !removed ? [record] : [] };
  }
  if (call.path === '/api/pm/cert/revoke') { removed = true; return { ok: true, result: { removed: 1 } }; }
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
await click($('certificates-open'));
if (revoke) await click(find('Revoke the certificate exceptions for nas.lan', $('certificates-list')));
await sleep(15);
const before = text($('certificates-list'));
release(); await sleep(20);
done({ freshEmpty: before.includes('No certificate exceptions'), unchanged: text($('certificates-list')) === before,
  revokeButtons: $('certificates-list').querySelectorAll('button').length, reads });
""",
    'certificate-resolution': """
import { $, click, done, find, sleep, text } from './dom.mjs';
const code = process.argv[3], phase = process.argv[4];
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/offers') return { ok: true, offers: [] };
  if (call.path === '/api/pm/cert/tabs') return { ok: true, tabs: [{ tab: 'T1', host: 'nas.lan', private: true, sha256: 'a'.repeat(64),
    accounts: [{ id: TREE.accounts[0].id, label: 'NAS', path: TREE.accounts[0].path }] }] };
  if (call.path === '/api/pm/cert/accept') return phase === 'accept' ? { ok: false, code, message: 'must never be rendered' }
    : { ok: true, result: { accepted: 'added', host: 'nas.lan', proceeded: false, why: 'window_' + code, account: { label: 'NAS' } } };
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Accept this certificate of nas.lan', $('cert-tabs')));
done({ error: text($('cert-outcome')) });
""",
    'capacity-messages': """
import { $, click, done, find, sleep, text } from './dom.mjs';
const mode = process.argv[3];
const account = { ...TREE.accounts[0], history: mode === 'history'
  ? Array.from({ length: 100 }, (_, i) => ({ id: 'e' + i.toString(16).padStart(16, '0'), source: 'import' })) : TREE.accounts[0].history };
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: [account] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (['/api/pm/write', '/api/pm/import'].includes(call.path)) return { ok: false, code: 'too_large', message: 'must never be rendered' };
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
if (mode === 'import') {
  $('csv').files = [{ __file: true, name: 'synthetic.csv', size: 10 }];
  await $('csv').fire('change'); await click($('csv-preview'));
  done({ error: text($('import-result')) });
} else {
  await click(find('Example 1')); await click(find('Add a password'));
  const fields = $('history-form').querySelectorAll('input[type="password"]');
  fields[0].value = fields[1].value = VALUE;
  await $('history-form').querySelector('form').fire('submit'); await sleep(10);
  done({ error: text($('outcome')) });
}
""",
    'panel-read-errors': """
import { $, click, done, find, sleep, text } from './dom.mjs';
let fail = true;
globalThis.__answer = async (call) => fail ? { ok: false, code: 'unavailable', message: 'must never be rendered' }
  : { ok: true, tabs: [], offers: [] };
await import('./static/om-passwords.js'); await sleep(30);
const states = ['offers-status', 'cert-tabs-status'];
const errors = states.map((id) => text($(id)));
const falseEmpty = ['offers-list', 'cert-tabs'].some((id) => text($(id)).includes('None.'));
const retries = states.map((id) => $(id) && $(id).querySelectorAll('button').length);
fail = false;
for (const id of states) { const b = $(id) && $(id).querySelector('button'); if (b) await click(b); }
done({ errors, retries, falseEmpty, cleared: states.every((id) => text($(id)) === ''),
  empty: text($('offers-list')).includes('No logins to save') && text($('cert-tabs')) === '' });
""",
    'panel-stale': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
let fail = false;
globalThis.__answer = async (call) => {
  if (fail) return { ok: false, code: 'unavailable' };
  if (call.path === '/api/pm/offers') return { ok: true, offers: [{ offer_id: 'O1', frame_origin: 'https://example.test',
    username: 'user1', state: 'open', update: [{ account_id: TREE.accounts[0].id, label: 'Example account', password_version: 3 }], create: {} }] };
  if (call.path === '/api/pm/cert/tabs') return { ok: true, tabs: [{ tab: 'T1', host: 'nas.lan', private: true, sha256: 'a'.repeat(64),
    accounts: [{ id: TREE.accounts[0].id, label: 'Example account', username: 'user1', path: TREE.accounts[0].path }] }] };
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const update = find('Update Example account', $('offers-list')),
  accept = find('Accept this certificate of nas.lan', $('cert-tabs'));
const offers = $('offers-list').querySelector('tbody tr');
fail = true; globalThis.__socket.push({ type: 'status' }); await sleep(30);
const stale = ['offers-status', 'cert-tabs-status'].map((id) => text($(id)));
const disabled = [update, accept].every((n) => n.disabled);
const retained = $('offers-list').contains(offers) && text($('cert-tabs')).includes('nas.lan');
const before = calls.length;
await click(update); await click(accept);
const staleActions = calls.length - before;
fail = false;
for (const id of ['offers-status', 'cert-tabs-status']) await click(find('Retry', $(id)));
done({ stale, disabled, retained, staleActions,
  recovered: !find('Update Example account', $('offers-list')).disabled && !find('Accept this certificate of nas.lan', $('cert-tabs')).disabled });
""",
    'dev-certificates': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
let revoked = false;
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/cert/list') return { ok: true, accounts: revoked ? [] : [
    { ...TREE.accounts[0], label: 'Dev NAS', alias: 'password-manager-dev', partition: 'dev',
      cert_exceptions: [{ host: 'nas.lan', sha256: 'a'.repeat(64), error: null, accepted_at: 'now', accepted_by: { principal: 'owner_ui' } }] }
  ] };
  if (call.path === '/api/pm/cert/revoke') { revoked = true; return { ok: true, result: { removed: 1 } }; }
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const listed = text($('certificates-list'));
await click(find('Revoke the certificate exceptions for nas.lan', $('certificates-list'))); await sleep(20);
done({ devShown: listed.includes('dev'), accountShown: listed.includes('Dev NAS'), hostShown: listed.includes('nas.lan'),
  emptyAfter: text($('certificates-list')).includes('No certificate exceptions') });
""",
    'poll-drafts': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
let changed = false;
const original = { ...TREE.accounts[0], has_note: true };
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE,
    accounts: [{ ...original, revision: changed ? 9 : original.revision, label: changed ? 'Refreshed label' : original.label }, ...TREE.accounts.slice(1)],
    proposals: changed ? [PROPOSAL] : [] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: changed ? 1 : 0 };
  if (call.path === '/api/pm/proposal') return { ok: true, proposal: PROPOSAL, old: null, new: null };
  if (call.path === '/api/pm/value') return { ok: true, value: 'synthetic note' };
  if (call.path === '/api/pm/write') return { ok: false, code: 'conflict', message: 'must never be rendered' };
  return { ok: true, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Example 1')); await click(find('Show and edit the note')); await click(find('Edit details'));
const note = $('detail').querySelector('textarea');
const noteForm = note.closest('form');
const accountForm = $('account-form').querySelector('form');
note.value = 'synthetic unsaved note'; accountForm.elements.label.value = 'Synthetic unsaved label';
changed = true;
await intervals.find((i) => i.ms === 30000).fn(); await sleep(30);
const preserved = { noteDom: $('detail').contains(noteForm), accountDom: $('detail').contains(accountForm),
  noteInput: note.value === 'synthetic unsaved note', accountInput: accountForm.elements.label.value === 'Synthetic unsaved label',
  listUpdated: text($('accounts')).includes('Refreshed label') };
await accountForm.fire('submit'); await sleep(15);
const accountConflict = text($('outcome')).includes('changed');
await noteForm.fire('submit'); await sleep(15);
done({ ...preserved, accountConflict, noteConflict: text($('outcome')).includes('changed'),
  brokerTextShown: text($('outcome')).includes('must never be rendered'),
  revisions: calls.filter((c) => c.path === '/api/pm/write').map((c) => c.body.expected_version) });
""",
    'poll-proposals': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
let stage = 0, failed = false;
const replacement = { ...PROPOSAL, id: 'p00000000000000a2', account: { ...PROPOSAL.account, label: 'Replacement proposal' } };
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, proposals: stage === 0 ? [PROPOSAL] : stage === 1 ? [replacement] : [] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: stage < 2 ? 1 : 0 };
  if (call.path === '/api/pm/proposal') {
    const proposal = call.body.proposal === replacement.id ? replacement : PROPOSAL;
    if (proposal === replacement && !failed) { failed = true; return { ok: false, code: 'unavailable' }; }
    return { ok: true, proposal, old: { entry: proposal.old_entry, value: OLD }, new: { entry: proposal.new_entry, value: VALUE } };
  }
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const oldCard = $('proposal-cards').querySelector('article');
const oldValues = oldCard.querySelectorAll('code');
stage = 1;
await intervals.find((i) => i.ms === 30000).fn(); await sleep(30);
const removedOld = !$('proposal-cards').contains(oldCard);
const clearedOld = oldValues.every((n) => !n.textContent);
const failedRead = text($('proposal-cards')).includes('could not be read');
await intervals.find((i) => i.ms === 30000).fn(); await sleep(30);
const replacementShown = text($('proposal-cards')).includes('Replacement proposal');
stage = 2;
await intervals.find((i) => i.ms === 30000).fn(); await sleep(30);
done({ removedOld, clearedOld, failedRead, replacementShown, empty: $('proposal-cards').querySelectorAll('article').length === 0,
  replacementReads: calls.filter((c) => c.path === '/api/pm/proposal' && c.body.proposal === replacement.id).length });
""",
    'proposal-decided-read': """
import { $, done, sleep } from './dom.mjs';
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, proposals: [PROPOSAL] } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 1 };
  if (call.path === '/api/pm/proposal') return { ok: true, proposal: { ...PROPOSAL, state: 'applied' }, old: null, new: null };
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
done({ actions: $('proposal-cards').querySelectorAll('button').length });
""",
    'stable-remove': """
import { $, click, done, find, sleep } from './dom.mjs';
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  return { ok: true, result: {}, entries: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Example 1'));
await click(find('Remove account…'));
const form = $('account-form').querySelector('form');
form.elements.confirm.value = TREE.accounts[0].path;
await form.fire('submit'); await sleep(30);
done();
""",
    # Search as the owner types: one request per pause, the newest answer wins, an empty field lists everything.
    'search': """
import { $, calls, click, done, sleep, text, type } from './dom.mjs';
let slow = true;
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/search') {
    if (call.body.query === 'exa') { await new Promise((r) => setTimeout(r, slow ? 400 : 0)); return { ok: true, accounts: [TREE.accounts[0]], matched: {} }; }
    return { ok: true, accounts: [TREE.accounts[2]], matched: { [TREE.accounts[2].id]: ['note'] } };
  }
  return { ok: true };
};
await import('./static/om-passwords.js');
await sleep(30);
const listed = $('accounts').querySelectorAll('tbody tr').length;
const q = $('q');
await type(q, 'e'); await type(q, 'ex'); await type(q, 'exa');
await sleep(260);                       // the first search goes out after the pause, and answers slowly
await type(q, 'exam');
await sleep(260);
const shown = text($('accounts'));
await sleep(500);                       // the slow, older answer arrives last and is dropped
const after = text($('accounts'));
const status = text($('search-status'));
await type(q, '');
await sleep(260);
done({ listed, shown, after, status, cleared: $('accounts').querySelectorAll('tbody tr').length });
""",
    # Copy password: fetched on the click, written to the clipboard, announced, nothing kept on the page.
    'copy': """
import { $, calls, click, done, find, log, page, sleep, text } from './dom.mjs';
if (process.argv[3] === 'item') {
  globalThis.ClipboardItem = class { constructor(items) { this.items = items; } };
  navigator.clipboard.write = async (items) => { const blob = await items[0].items['text/plain']; log.push(['clipboard-item', await blob.text()]); };
}
if (process.argv[3] === 'denied') {
  navigator.clipboard.writeText = async () => { throw new Error('Clipboard denied'); };
}
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/value') return { ok: true, field: 'PASSWORD', value: VALUE, entry: 'e000000000000001a', default: true };
  return { ok: true };
};
await import('./static/om-passwords.js');
await sleep(30);
const row = $('accounts').querySelectorAll('tbody tr')[0];
const before = calls.length;
const button = find('Copy the Default password of Example 1', row);
await click(button);
await sleep(20);
const label = text(button);
const announced = text($('copy-status'));
const copied = button.hasAttribute('data-copied');
const refusal = process.argv[3] === 'denied' ? {
  live: document.querySelectorAll('[role="status"], [role="alert"], [aria-live="polite"], [aria-live="assertive"]')
    .filter(node => node.getAttribute('aria-live') !== 'off')
    .map(text).filter(s => /Copy failed|refused the clipboard/.test(s)),
  guidance: text(row).includes('The browser refused the clipboard: use Reveal instead.'),
  failureCue: button.hasAttribute('data-copy-failed'),
} : null;
await click(find('Copy the username of Example 1', row));
done({ asked: calls.slice(before), label, announced, copied, refusal, kept: page().includes(VALUE) });
""",
    # A pending proposal: its card shows the labelled old and new passwords and confirms what it showed.
    'proposal': """
import { $, calls, click, done, find, page, sleep, text } from './dom.mjs';
const tree = Object.assign({}, TREE, { proposals: [PROPOSAL] });
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 1 };
  if (call.path === '/api/pm/proposal') return { ok: true, proposal: PROPOSAL, old: { entry: PROPOSAL.old_entry, value: OLD },
    new: { entry: PROPOSAL.new_entry, value: VALUE } };
  if (call.path === '/api/pm/confirm') return { ok: true, result: { state: 'applied', account: PROPOSAL.account.id, revision: 4, sync: 'pending' } };
  return { ok: true };
};
await import('./static/om-passwords.js');
await sleep(40);
const card = text($('proposal-cards'));
const pending = text(document.querySelector('[data-pw-tab="proposals"] .cnt'));
await click(find('Confirm the Default change for Example 1'));
await sleep(20);
done({ card, decided: text($('proposal-cards')), values: page().includes(VALUE) || page().includes(OLD),
       pending });
""",
    # Bulk sync of a multi-selection: batches of five, one result per account, a failure stops nothing.
    'bulk': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/sync/bulk') return { ok: true, action: call.body.action, results: call.body.accounts.map((account, i) =>
    i === 1 ? { account, ok: false, code: 'rate_limited' } : { account, ok: true, result: { account, outcome: 'added',
      changed: { password: true, fields: [] }, versions: { before: { PASSWORD: null }, after: { PASSWORD: 1 } } } }) };
  return { ok: true };
};
await import('./static/om-passwords.js');
await sleep(30);
const boxes = $('accounts').querySelectorAll('input[type="checkbox"]');
for (const box of boxes) { box.checked = true; await box.fire('change'); }
const count = text($('bulk-count'));
await click($('bulk-now'));
await sleep(30);
done({ count, results: $('bulk-results').querySelectorAll('.data-row').map(text), progress: text($('bulk-results')) });
""",
    # CSV import: the chosen file is the body of a preview request; apply sends exactly that file with its digest.
    'import': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/import' && call.headers['X-OM-Import'] === 'preview') return { ok: true, result: { mode: 'preview',
    csv_sha256: 'a'.repeat(64), reading: 'header', refused: [{ row: 4, reason: 'bad_quoting' }],
    counts: { records: 4, rows_valid: 3, rows_refused: 1, accounts_new: 2, entries_new: 3, duplicates_skipped: 0,
      sites: { https: 2, private_http: 1 } } } };
  if (call.path === '/api/pm/import') return { ok: true, result: { mode: 'apply', changed: true, applied: true,
    counts: { accounts_new: 2, entries_new: 3 } } };
  return { ok: true };
};
await import('./static/om-passwords.js');
await sleep(30);
await click($('import-open'));
const file = { __file: true, name: 'passwords.csv', size: 120 };
$('csv').files = [file];
await $('csv').fire('change');
await click($('csv-preview'));
await sleep(20);
const preview = text($('import-result'));
await click(find('Import these'));
await sleep(30);
done({ preview, applied: text($('import-result')), status: text($('csv-status')) });
""",
    # Sync column switches (Synced, Sync pending, Sync failed, Local only, protected disabled) and 4 filter chips.
    'sync-switches-and-filters': """
import { $, calls, click, done, sleep, text } from './dom.mjs';
const rows = [
  { ...TREE.accounts[0], label: 'Synced One', sync: { marked: true, state: 'synced', last: { outcome: 'updated', at: '2026-10-16T05:10:00Z' } } },
  { ...TREE.accounts[1], label: 'Pending One', sync: { marked: true, state: 'pending', last: null } },
  { ...TREE.accounts[2], label: 'Failed One', sync: { marked: true, state: 'failed', last: { outcome: 'refused' } } },
  { ...TREE.accounts[3], label: 'Local One', sync: { marked: false, state: 'unmarked', last: null } },
  { ...TREE.accounts[4], label: 'Protected Key', protected: true, sync: { marked: false, state: 'unmarked', last: null } },
];
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: rows } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/sync') return { ok: true, result: { outcome: 'added' } };
  return { ok: true, waits: [], offers: [], tabs: [], accounts: [] };
};
await import('./static/om-passwords.js'); await sleep(30);
const switches = $('accounts').querySelectorAll('button.sw[role="switch"]').map((b) => ({
  label: b.getAttribute('aria-label'), checked: b.getAttribute('aria-checked'),
  disabled: b.disabled, cls: b.className,
  state: b.getAttribute('data-sync'),
  word: text(b.querySelector('.t-sw-st')),
}));
const chips = $('sync-filters').querySelectorAll('button[data-sync-filter]').map((b) => [
  b.getAttribute('data-sync-filter'), text(b.querySelector('b')), b.getAttribute('aria-pressed'),
]);
await click($('sync-filters').querySelector('button[data-sync-filter="failed"]'));
const failedOnly = $('accounts').querySelectorAll('tbody tr').map((r) => text(r.querySelector('a.t-h')));
const failedPressed = $('sync-filters').querySelector('button[data-sync-filter="failed"]').getAttribute('aria-pressed');
await click($('sync-filters').querySelector('button[data-sync-filter="failed"]'));
const allAgain = $('accounts').querySelectorAll('tbody tr').length;
await click($('accounts').querySelectorAll('button.sw[role="switch"]')[3]);
await sleep(20);
done({ switches, chips, failedOnly, failedPressed, allAgain, syncCalls: calls.filter((c) => c.path === '/api/pm/sync').map((c) => c.body) });
""",
    # The seed's own switch in the detail of a synced account, and the words for a seed left in Infisical (#1252).
    'seed-switch': """
import { $, calls, click, done, find, sleep, text } from './dom.mjs';
const rows = [
  { ...TREE.accounts[0], totp: { has_seed: true, auto: false }, sync: { marked: true, state: 'synced', last: null } },
  { ...TREE.accounts[1], totp: { has_seed: true, auto: false }, sync: { marked: false, state: 'unmarked', last: null } },
];
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, accounts: rows } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: 0 };
  if (call.path === '/api/pm/sync') {
    rows[0] = { ...rows[0], revision: 4, sync: { marked: true, state: 'synced', last: null, ...(call.body.action === 'seed-on' ? { seed: true } : {}) } };
    return { ok: true, result: { outcome: 'updated' } };
  }
  return { ok: true, waits: [], offers: [], tabs: [], accounts: [] };
};
const { syncText } = await import('./static/om-passwords.js'); await sleep(30);
const seen = [];
const toggle = () => $('detail').querySelectorAll('button[role="switch"]').find((b) => b.getAttribute('aria-label').startsWith('Sync the TOTP seed of'));
await click($('accounts').querySelectorAll('tbody tr a.t-h')[0]); await sleep(20);
for (let i = 0; i < 2; i += 1) { seen.push([toggle().getAttribute('aria-checked'), text(toggle())]); await click(toggle()); await sleep(30); }
seen.push([toggle().getAttribute('aria-checked'), text(toggle())]);
await click($('accounts').querySelectorAll('tbody tr a.t-h')[1]); await sleep(20);
done({ seen, unsynced: Boolean(toggle()), actions: calls.filter((c) => c.path === '/api/pm/sync').map((c) => c.body.action),
  left: syncText({ outcome: 'conflict', path: '/web/a/b/', seed_left: true }) });
""",
    # The viewer's shell counts the current sign-in waits and pending Default changes.
    'shell': """
import { calls, done, sleep } from './dom.mjs';
globalThis.__answer = async () => ({ ok: true, proposals: 2 });
const seen = [];
const { startShell } = await import('./static/shell.js');
const shell = startShell({ scope: document, onPending() {}, onBadge: counts => seen.push(counts) });
await sleep(20);
const first = seen.at(-1);
shell.update({ waits: [{ request_id: 'r1', state: 'pending' }] });
const agent = seen.at(-1);
shell.update({ owner_has_control: true, waits: [], status: { control: { mode: 'stopped' } } });
done({ first, agent, stopped: seen.at(-1), calls });
""",
}


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class PageScriptTests(unittest.TestCase):
    """The page scripts as the owner's browser runs them, in node against a DOM built from the real page."""

    def run_page(self, scenario, name='renovation/passwords.html', *args):
        tree = [account(1), account(2, label='Router', origins=['http://192.168.99.1'], username='admin'),
                account(3, label='NAS', default_confirmed=False)]
        tree += [account(n) for n in range(4, 8)]
        prelude = ('const TREE = ' + json.dumps({'source': {'store': 'local', 'generation': 9}, 'complete': True,
                                                   'fetched_at': '2026-10-16T05:00:00Z', 'partial_reasons': [],
                                                   'unresolved_writes': [], 'accounts': tree, 'proposals': [],
                                                   'backup': {'pending_changes': 2}})
                   + ';\nconst VALUE = ' + json.dumps(VALUE) + ';\nconst OLD = ' + json.dumps(OLD)
                   + ';\nconst PROPOSAL = ' + json.dumps(PROPOSAL) + ';\n')
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / 'static').mkdir()
            for script in (*SCRIPTS, *ADAPTER_SCRIPTS):
                (root / 'static' / script).write_text((UI / 'static' / script).read_text())
            (root / 'dom.mjs').write_text(DOM)
            lines = SCENARIOS[scenario].strip('\n').split('\n')
            (root / 'run.mjs').write_text(lines[0] + '\n' + prelude + '\n'.join(lines[1:]) + '\n')
            p = subprocess.run(['node', str(root / 'run.mjs'), scenario, *args], capture_output=True, text=True,
                               timeout=60, cwd=d, env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d,
                                                       'OM_PAGE': json.dumps(tree_of(name))})
        self.assertEqual(p.returncode, 0, p.stderr[-3000:])
        return json.loads(p.stdout.strip().splitlines()[-1])

    def posted(self, out, path):
        return [c for c in out['calls'] if c['path'] == path]

    def test_refresh_of_unchanged_search_result_keeps_focus_and_draft(self):
        from om_browser_ui.server import pm_search_view, pm_tree_view

        rows = {'accounts': [account(1)]}
        snapshots = {'tree': pm_tree_view(rows), 'search': pm_search_view(rows)}
        out = self.run_page('refresh-search-detail', 'renovation/passwords.html', json.dumps(snapshots))
        expected = {'focusKept': True, 'draftKept': True, 'draftStale': False, 'revealDisabled': False}
        self.assertEqual({key: out[key] for key in expected}, expected)

    def test_meta_write_uses_account_revision_from_trimmed_tree(self):
        from om_browser_ui.server import pm_tree_view

        record = account(1, revision=37, versions={'ACCOUNT': 37, 'PASSWORD': 37, 'TOTP_SEED': 2})
        tree = pm_tree_view({'accounts': [record]})
        out = self.run_page('meta-from-trimmed-tree', 'renovation/passwords.html', json.dumps(tree))
        self.assertEqual([c['body'] for c in self.posted(out, '/api/pm/write')],
                         [{'action': 'meta', 'account': record['id'], 'expected_version': 37,
                           'changes': {'label': 'Updated label'}}])

    def test_conflict_recovery_reads_a_new_revision_and_reapplies_only_on_the_next_explicit_save(self):
        for mode in ('meta', 'note', 'password', 'seed'):
            with self.subTest(form=mode):
                out = self.run_page('conflict-recovery', 'renovation/passwords.html', mode)
                for key in ('conflictShown', 'recoveryAvailable', 'reviewedRevision', 'noAutoWrite', 'retained',
                            'clearedValues', 'applied', 'formClosed', 'concurrentFieldKept', 'otherDraftKept', 'emptyNoteRefused'):
                    self.assertTrue(out[key], key)
                self.assertFalse(out['brokerTextShown'])
                self.assertEqual(out['revisions'], [3, 3, 9] if mode == 'meta' else [3, 9])

    def test_the_seed_switch_is_shown_for_a_synced_account_only_and_starts_off(self):
        out = self.run_page('seed-switch')
        self.assertEqual(out['seen'], [['false', 'Seed on dev only'], ['true', 'Seed in Infisical'],
                                       ['false', 'Seed on dev only']])
        self.assertEqual((out['actions'], out['unsynced']), (['seed-on', 'seed-off'], False))
        self.assertIn('the TOTP seed Infisical holds for /web/a/b/ is not the one here, so both stay', out['left'])

    def test_a_changed_account_keeps_its_draft_but_disables_stale_value_actions_until_cancel(self):
        out = self.run_page('detail-draft-stale')
        for key in ('stale', 'disabled', 'retained', 'noValueRead', 'refreshed', 'currentEntry'):
            self.assertTrue(out[key], key)
        self.assertEqual(out['revision'], 3, 'a poll never upgrades the draft revision')

    def test_an_unchanged_poll_keeps_the_read_only_detail_and_its_focused_control(self):
        """PR B delta B15: an identical snapshot leaves the detail DOM, and so keyboard focus, where it is; a changed
        Default still rebuilds it (B9)."""
        out = self.run_page('unchanged-poll-keeps-detail')
        self.assertTrue(out['kept'], 'an unchanged poll keeps the control')
        self.assertTrue(out['rebuilt'], 'a changed Default rebuilds the view')

    def test_fill_certificate_refusals_explain_the_recovery_without_broker_text(self):
        out = self.run_page('fill-certificate-refusals', 'browser-drawer')
        for code, words in {
                'certificate_pending': ('Wait a moment', 'Fill again'),
                'certificate_unaccepted': ('Accept this certificate', 'account', 'Passwords page',
                                           'Nothing more was filled'),
                'certificate_unknown': ('Load the login page again', 'Fill')}.items():
            with self.subTest(code=code):
                for word in words:
                    self.assertIn(word, out['results'][code])
                self.assertNotIn('must never be rendered', out['results'][code])
                self.assertNotIn('Nothing was filled', out['results'][code], 'a first field may be filled (B16)')

    def test_certificate_list_discards_superseded_successes_and_failures_after_a_new_list_or_revoke(self):
        for late in ('success', 'failure'):
            for operation in ('list', 'revoke'):
                with self.subTest(late=late, operation=operation):
                    out = self.run_page('certificate-list-order', 'renovation/passwords.html', late, operation)
                    self.assertTrue(out['freshEmpty'])
                    self.assertTrue(out['unchanged'])
                    self.assertEqual(out['revokeButtons'], 0)
                    self.assertEqual(out['reads'], 3 if operation == 'revoke' else 2)

    def test_certificate_resolution_refusals_explain_the_name_and_the_operation(self):
        for code in ('address_public', 'address_unknown'):
            for phase in ('accept', 'window'):
                with self.subTest(code=code, phase=phase):
                    error = self.run_page('certificate-resolution', 'renovation/passwords.html', code, phase)['error']
                    self.assertIn('outside the private ranges' if code == 'address_public' else 'does not resolve', error)
                    self.assertIn('Nothing was accepted' if phase == 'accept' else 'no policy window', error)
                    self.assertNotIn('must never be rendered', error)

    def test_capacity_errors_name_the_operation_and_never_broker_text(self):
        for mode in ('history', 'store', 'import'):
            with self.subTest(operation=mode):
                error = self.run_page('capacity-messages', 'renovation/passwords.html', mode)['error']
                self.assertNotIn('must never be rendered', error)
                if mode == 'history':
                    self.assertIn('100 passwords', error)
                    self.assertIn('remove one first', error)
                elif mode == 'store':
                    self.assertIn('store is full', error)
                    self.assertIn('purge removed items', error)
                    self.assertIn('secrets purge', error)
                else:
                    self.assertIn('1 MiB', error)
                    self.assertIn('10,000 records', error)
                if mode != 'import':
                    self.assertNotIn('import', error)
                    self.assertNotIn('file', error)

    def test_failed_panel_reads_are_errors_with_retry_and_successful_empty_reads_are_distinct(self):
        out = self.run_page('panel-read-errors', 'renovation/passwords.html')
        self.assertEqual(out['retries'], [1, 1])
        for error in out['errors']:
            self.assertIn('could not be read', error)
            self.assertNotIn('must never be rendered', error)
        self.assertFalse(out['falseEmpty'])
        for key in ('cleared', 'empty'):
            self.assertTrue(out[key], key)

    def test_failed_panel_refresh_retains_stale_data_disables_actions_and_recovers_only_on_a_fresh_read(self):
        out = self.run_page('panel-stale', 'renovation/passwords.html')
        for error in out['stale']:
            self.assertIn('stale', error)
        for key in ('disabled', 'retained', 'recovered'):
            self.assertTrue(out[key], key)
        self.assertEqual(out['staleActions'], 0, 'even a delayed stale handler cannot act')

    def test_certificate_management_shows_and_revokes_a_dev_partition_record(self):
        out = self.run_page('dev-certificates')
        for key in ('devShown', 'accountShown', 'hostShown', 'emptyAfter'):
            self.assertTrue(out[key], key)
        self.assertEqual(self.posted(out, '/api/pm/cert/revoke')[0]['body'],
                         {'account': account(1)['id'], 'host': 'nas.lan'})

    def test_poll_preserves_both_draft_doms_and_inputs_and_submits_their_opening_revisions(self):
        out = self.run_page('poll-drafts')
        for key in ('noteDom', 'accountDom', 'noteInput', 'accountInput', 'listUpdated', 'accountConflict', 'noteConflict'):
            self.assertTrue(out[key], key)
        self.assertEqual(out['revisions'], [3, 3], 'both drafts keep their opening revision after the list reads revision 9')
        self.assertFalse(out['brokerTextShown'])

    def test_poll_reconciles_same_count_proposal_ids_clears_removed_values_and_retries_failed_cards(self):
        out = self.run_page('poll-proposals')
        for key in ('removedOld', 'clearedOld', 'failedRead', 'replacementShown', 'empty'):
            self.assertTrue(out[key], key)
        self.assertEqual(out['replacementReads'], 2)

    def test_a_proposal_decided_between_listing_and_card_read_has_no_actions(self):
        self.assertEqual(self.run_page('proposal-decided-read')['actions'], 0)

    def test_removal_sends_the_selected_id_and_confirms_the_displayed_folder_separately(self):
        out = self.run_page('stable-remove')
        body = self.posted(out, '/api/pm/write')[0]['body']
        self.assertEqual(body, {'action': 'remove_account', 'account': account(1)['id'],
                                'displayed_path': account(1)['path'], 'confirm': account(1)['path']})

    def assert_no_secret_sent(self, out):
        for c in out['calls']:
            body = json.dumps(c['body'])
            self.assertNotIn('nonce', body)
            self.assertNotIn('binding', body)
            self.assertNotIn('?', c['path'], 'nothing travels in a URL')
            self.assertEqual(c['headers'].get('X-OM-CSRF'), 'CSRF-TOKEN-1', c['path'])

    def test_search_as_the_owner_types_keeps_the_newest_answer(self):
        out = self.run_page('search')
        self.assertEqual(out['listed'], 7)
        searches = [c['body'] for c in self.posted(out, '/api/pm/search')]
        self.assertEqual(searches, [{'query': 'exa'}, {'query': 'exam'}], 'one search per pause, as POST bodies')
        self.assertIn('NAS', out['shown'])
        self.assertIn('matched: note', out['shown'])
        self.assertEqual(out['after'], out['shown'], 'the older, slower answer was dropped')
        self.assertEqual(out['status'], '1 account matches.')
        self.assertEqual(out['cleared'], 7, 'an empty search lists every account again')
        self.assert_no_secret_sent(out)

    def test_copy_fetches_the_value_on_the_click_and_keeps_nothing(self):
        for mode in ('text', 'item'):
            with self.subTest(mode=mode):
                out = self.run_page('copy', 'renovation/passwords.html', mode)
                self.assertEqual([(c['method'], c['body']) for c in out['asked']],
                                 [('POST', {'account': account(1)['id'], 'field': 'PASSWORD'})])
                written = 'clipboard-item' if mode == 'item' else 'clipboard'
                self.assertIn([written, VALUE], out['log'])
                self.assertIn([written, 'user1'], out['log'], 'Copy username needs no request')
                self.assertEqual((out['label'], out['announced']), ('', 'Copied'))
                self.assertTrue(out['copied'])
                self.assertFalse(out['kept'], 'the value is never on the page')
                self.assertEqual(len(self.posted(out, '/api/pm/value')), 1)
                self.assert_no_secret_sent(out)

    def test_failed_password_copy_has_one_polite_message_and_visible_guidance(self):
        out = self.run_page('copy', 'renovation/passwords.html', 'denied')
        self.assertEqual(out['refusal'], {
            'live': ['Copy failed'], 'guidance': True, 'failureCue': True,
        })
        self.assertFalse(out['copied'])
        self.assertFalse(out['kept'])

    def test_a_proposal_card_shows_old_and_new_and_confirms_exactly_what_it_showed(self):
        out = self.run_page('proposal')
        card = out['card']
        self.assertIn('Hermes asks to change the Default password', card)
        self.assertIn('Old (current Default) ' + OLD, card)
        self.assertIn('New (proposed Default) ' + VALUE, card)
        self.assertIn('Expires', card)
        self.assertIn('Account Example 1 — example.test, user user1', card)
        [confirm] = self.posted(out, '/api/pm/confirm')
        self.assertEqual(confirm['body'], {'proposal': PROPOSAL['id'], 'decision': 'confirm', 'account': PROPOSAL['account']['id'],
                                           'old_entry': PROPOSAL['old_entry'], 'new_entry': PROPOSAL['new_entry']})
        self.assertIn('Confirmed', out['decided'])
        self.assertIn('Sync to Infisical follows', out['decided'])
        self.assertFalse(out['values'], 'a decided card no longer shows either password')
        self.assertEqual(out['pending'], '1')
        self.assert_no_secret_sent(out)

    def test_bulk_sync_sends_batches_and_lists_one_result_per_account(self):
        out = self.run_page('bulk')
        self.assertEqual(out['count'], '7 accounts selected')
        batches = [c['body'] for c in self.posted(out, '/api/pm/sync/bulk')]
        self.assertEqual([len(b['accounts']) for b in batches], [5, 2])
        self.assertEqual({b['action'] for b in batches}, {'now'})
        self.assertEqual(sum((b['accounts'] for b in batches), []), [account(n)['id'] for n in range(1, 8)])
        self.assertEqual(len(out['results']), 7)
        self.assertEqual(sum('rate-limiting' in r for r in out['results']), 2, 'one failure per batch, each on its own')
        self.assertEqual(sum('added to Infisical' in r for r in out['results']), 5)
        self.assertIn('7 of 7 done', out['progress'])
        self.assert_no_secret_sent(out)

    def test_an_import_is_previewed_then_exactly_that_file_applied(self):
        out = self.run_page('import')
        preview, apply = self.posted(out, '/api/pm/import')
        self.assertEqual((preview['method'], preview['body'], preview['headers']['X-OM-Import']),
                         ('POST', {'file': 'passwords.csv'}, 'preview'))
        self.assertNotIn('X-OM-Preview-SHA256', preview['headers'])
        self.assertEqual((apply['body'], apply['headers']['X-OM-Import'], apply['headers']['X-OM-Preview-SHA256']),
                         ({'file': 'passwords.csv'}, 'apply', 'a' * 64))
        self.assertEqual(preview['headers']['Content-Type'], 'text/csv')
        for text in ('Preview: nothing has changed yet', 'Read with its header row', 'New accounts 2', 'Refused rows 1',
                     'bad quoting', '2 https sites, 1 plain http on the LAN', 'Delete the exported file from this device'):
            self.assertIn(text, out['preview'])
        self.assertIn('Imported: 2 new accounts, 3 new passwords.', out['applied'])
        self.assertIn('Delete the exported file from this device', out['applied'])
        self.assertEqual(out['status'], 'No file chosen', 'the page lets go of the file')
        self.assert_no_secret_sent(out)

    def test_sync_column_switches_and_four_filter_chips_reflect_and_filter_sync_states(self):
        out = self.run_page('sync-switches-and-filters')
        self.assertEqual([(s['state'], s['word'], s['checked'], s['disabled']) for s in out['switches']], [
            ('synced', 'Synced', 'true', False),
            ('pending', 'Sync pending', 'true', False),
            ('failed', 'Sync failed', 'true', False),
            ('local', 'Local only', 'false', False),
            ('local', 'Local only', 'false', True),
        ])
        self.assertIn('t-ok', out['switches'][0]['cls'])
        self.assertIn('t-info', out['switches'][1]['cls'])
        self.assertIn('t-danger', out['switches'][2]['cls'])
        self.assertEqual(out['chips'], [
            ['synced', '1', 'false'],
            ['pending', '1', 'false'],
            ['failed', '1', 'false'],
            ['local', '2', 'false'],
        ])
        self.assertEqual(out['failedOnly'], ['Failed One'])
        self.assertEqual(out['failedPressed'], 'true')
        self.assertEqual(out['allAgain'], 5)
        self.assertEqual(out['syncCalls'], [{'account': account(4)['id'], 'action': 'on'}])

    def test_the_viewer_shell_updates_wait_and_proposal_counts_from_the_live_model(self):
        out = self.run_page('shell', 'renovation/browser.html')
        self.assertEqual(out['first'], {'waits': 0, 'proposals': 2})
        self.assertEqual(out['agent'], {'waits': 1, 'proposals': 2})
        self.assertEqual(out['stopped'], {'waits': 0, 'proposals': 2})
        self.assertEqual([c['path'] for c in out['calls']], ['/api/pm/pending'])


# ---------- the pages in Chromium: fit at a phone's width and at a desktop's, no script error ----------

LAYOUT_FIXTURES = r"""// Headless Chromium smoke check of the private UI pages: every request is fulfilled here (no network).
const path = require('path'), fs = require('fs');
const { chromium } = require(path.join(process.env.MODULES, 'playwright-core'));
const UI = process.env.UI;
const FRAME_WIDTH = Number(process.env.FRAME_WIDTH || 1920), FRAME_HEIGHT = Number(process.env.FRAME_HEIGHT || 1080);
const ORIGIN = process.env.UI_ORIGIN || 'https://ui.test';
const STATIC = '/static/0123456789abcdef/';
const acct = (n, extra) => Object.assign({
  id: '6c1e1c1e-0000-4000-8000-0000000000' + String(n).padStart(2, '0'), path: '/web/example-test-with-a-long-name/user' + n + '/',
  label: n === 1 ? 'Example with a rather long label that should wrap on a phone' : 'Example ' + n, service: 'example-test',
  username: n === 2 ? 'a.very.long.username.for.testing.wrapping@example.test' : 'user' + n, site: '',
  origins: ['https://example.test'], login_url: null, auth: 'password', idp_account: null, totp: { has_seed: n === 1, auto: false },
  has_note: n === 1, history: [
    { id: 'e00000000000000' + n.toString(16) + 'a', source: 'import', added_at: '2026-10-16T05:00:00Z', added_by: { source: 'import' }, last_login: { at: '2026-10-16T06:00:00Z', outcome: 'success', principal: 'orca_agent' }, default: true },
    { id: 'e00000000000000' + n.toString(16) + 'b', source: 'hermes', added_at: '2026-10-16T05:30:00Z', added_by: { source: 'hermes' }, last_login: null, default: false }],
  default: 'e00000000000000' + n.toString(16) + 'a', default_confirmed: n !== 3,
  sync: n === 1 ? { marked: true, state: 'synced', last: { outcome: 'updated', at: '2026-10-16T05:10:00Z', pending: false } } : { marked: false, state: 'unmarked', last: null },
  cert_exceptions: [], last_use: n < 3 ? { at: '2026-10-16T06:00:00Z', principal: 'hermes', op: 'login' } : null,
  revision: 3, names: ['X', 'Y'], status: 'ok' }, extra || {});
const accounts = [1, 2, 3, 4, 5, 6].map((n) => acct(n));
const proposal = { id: 'p00000000000000a1', state: 'pending', kind: 'switch', account: { id: accounts[0].id, path: accounts[0].path, label: accounts[0].label, site: '', username: 'user1' },
  old_entry: 'e000000000000001a', new_entry: 'e000000000000001b', proposer: { principal: 'orca_agent' }, created_at: '2026-10-16T05:00:00Z', expires_at: '2026-10-16T05:15:00Z', channels: ['telegram', 'ui'] };
const tree = { source: { store: 'local', generation: 12 }, fetched_at: '2026-10-16T06:00:00Z', complete: false, partial_reasons: [{ reason: 'adoption_incomplete' }],
  unresolved_writes: [{ status: 'unknown', action: 'set', field: 'PASSWORD', accounts: [accounts[1].path], time: '2026-10-15T05:00:00Z' }],
  accounts, proposals: [proposal], backup: { pending_changes: 3 } };
const status = { control: { mode: 'agents', epoch: 7, activity: { who: 'Coordinator · Browser viewer (os #192)', what: 'opening the order list', since: '2026-10-19T17:00:00Z' }, waiting: [{ who: 'Analyst · Login review (os #192)', purpose: 'checking sign-in', since: '2026-10-19T17:01:00Z', place: 1 }], requests: [], lease: { principal: 'orca_agent', label: 'codex term_0123456789', who: 'Coordinator · Browser viewer (os #192)', session: 'session_raw_fixture', purpose: 'checkout flow on example.test', since: '2026-10-16T06:00:00Z' } },
  engine: { state: 'connected' }, browser: { version: '154', pages: 2, open_dialogs: [] }, auth_waits: [{ request_id: 'r1', state: 'pending' }], downloads: { tracked: 1, in_progress: 0 } };
function answer(p, body) {
  if (p === '/api/pm/tree') return { ok: true, tree };
  if (p === '/api/pm/pending') return { ok: true, proposals: 1 };
  if (p === '/api/pm/proposal') return { ok: true, proposal, old: { entry: proposal.old_entry, value: 'fixture-old-value-0123456789-abcdefghijklmnop' }, new: { entry: proposal.new_entry, value: 'fixture-new-value' } };
  if (p === '/api/pm/audit') return { ok: true, entries: [{ at: '2026-10-16T05:00:00Z', principal: 'relay', op: 'pm.confirm', action: 'confirm', channel: 'telegram', outcome: 'ok' }, { at: '2026-10-16T04:00:00Z', principal: 'controller', on_behalf: 'orca_agent', op: 'pm.fill', action: 'PASSWORD', outcome: 'ok' }] };
  if (p === '/api/pm/removed') return { ok: true, items: [{ item: 'r00000000000000b2', kind: 'entry', account: { id: accounts[0].id, path: accounts[0].path, label: accounts[0].label }, entry: { id: 'e0000000000000ff', source: 'import', added_at: '2026-10-01T00:00:00Z', was_default: false }, removed_at: '2026-10-15T00:00:00Z', removed_by: { principal: 'hermes' }, purge_after: '2026-11-14T00:00:00Z' }] };
  if (p === '/api/pm/cert/list') return { ok: true, accounts: [{ id: accounts[0].id, label: 'N'.repeat(200),
    path: '/' + ['a'.repeat(63), 'b'.repeat(63), 'c'.repeat(63)].join('/') + '/', partition: 'dev',
    cert_exceptions: [{ host: 'nas.lan', sha256: 'a'.repeat(64), error: 'net::ERR_CERT_AUTHORITY_INVALID',
      accepted_by: { principal: 'owner_ui' }, accepted_at: '2026-10-16T05:00:00Z' }] }] };
  if (p === '/api/status') return { ok: true, status, owner_has_control: false };
  if (p === '/api/auth/waits') return { ok: true, waits: [{ request_id: 'r1', kind: 'code', state: 'pending', service_label: 'Example', account_label: 'user1', task_label: 'checkout', expires_at: '2026-10-16T06:10:00Z' }] };
  if (p === '/api/pm/offers') return { ok: true, offers: [{ offer_id: 'O1', frame_origin: 'https://example.test', username: 'user1', state: 'open', since: '2026-10-16T06:00:00Z', action: 'update', update: [{ account_id: 'A1', label: accounts[0].label, password_version: 3 }], create: { path: '/web/example-test/user1-2/', label: 'example.test (user1)' } }] };
  if (p === '/api/fill/tabs') return { ok: true, tabs: [{ tab: 'T1', origin: 'https://example.test', title: 'Sign in to Example' }] };
  if (p === '/api/files') return { ok: true, downloads: [{ name: 'a-report-with-a-long-file-name-2026-10-16.pdf', size: 123456, state: 'complete', completed_at: '2026-10-16T05:00:00Z' }, { name: 'b.zip', size: 5, state: 'in_progress' }], free_bytes: 1e10, folder: '/home/j3w1/Downloads/om-browser' };
  return { ok: true };
}
const TYPES = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.png': 'image/png' };
let overrideAnswer = null;
let optionalModules = {};
// Allow exactly the digests of the page's own inline style.
function styleHashes(text) {
  return [...text.matchAll(/<style>([\s\S]*?)<\/style>/g)]
    .map(m => " 'sha256-" + require('node:crypto').createHash('sha256').update(m[1]).digest('base64') + "'").join('');
}
async function serve(route) {
  const url = new URL(route.request().url());
  const p = url.pathname;
  if (['/', '/browser', '/phone', '/phone/dev-phone', '/phone/device', '/files', '/passwords'].includes(p)
      || /^\/passwords\/(?:sign-ins|to-save|vault|certificates|default)$/.test(p)) {
    const name = p === '/browser' ? 'browser.html' : p.startsWith('/phone') ? 'phone.html' : p === '/files' ? 'files.html' :
      p.startsWith('/passwords') ? 'passwords.html' : 'index.html';
    const text = fs.readFileSync(path.join(process.env.PAGES_DIR || path.join(UI, 'pages'), name), 'utf8').replaceAll('{{static}}', STATIC).replaceAll('{{csrf}}', 'X').replaceAll('{{login}}', 'owner@example.com');
    return route.fulfill({ status: 200, contentType: 'text/html', headers: { 'content-security-policy': "default-src 'self'; script-src 'self'; style-src 'self'" + styleHashes(text) + "; img-src 'self' data: blob:; connect-src 'self' " + ORIGIN.replace('https:', 'wss:') + "; object-src 'none'; base-uri 'none'" }, body: text });
  }
  if (p.startsWith(STATIC)) {
    const rel = p.slice(STATIC.length);
    const file = rel.startsWith('app/') ? path.join(UI, 'static', rel.slice(4)) : path.join(UI, 'vendor', rel);
    // Supply a module body, a delayed body, or null for a 404 in just this fixture.
    if (Object.hasOwn(optionalModules, rel)) {
      const module = optionalModules[rel];
      if (module === null) return route.fulfill({ status: 404, body: '' });
      if (typeof module === 'object') await new Promise(resolve => setTimeout(resolve, module.delay));
      return route.fulfill({ status: 200, contentType: 'text/javascript', body: typeof module === 'object' ? module.body : module });
    }
    if (!fs.existsSync(file)) return route.fulfill({ status: 404, body: '' });
    return route.fulfill({ status: 200, contentType: TYPES[path.extname(file)] || 'text/plain', body: fs.readFileSync(file) });
  }
  if (p.startsWith('/api/')) {
    let body;
    try { body = route.request().postDataJSON(); } catch (e) { /* GET */ }
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify(overrideAnswer ? await overrideAnswer(p, body) : answer(p, body)) });
  }
  return route.fulfill({ status: 404, body: '' });
}
// The desktop's first picture: a background with a line every 160 columns and 120 rows. As RRE (one colour and the
// lines) it is a few hundred bytes; the same picture as raw pixels was 12.8 MB for every large frame (#1340).
function gridPicture() {
  const u16 = (...values) => { const b = Buffer.alloc(values.length * 2); values.forEach((v, i) => b.writeUInt16BE(v, i * 2)); return b; };
  const u32 = value => { const b = Buffer.alloc(4); b.writeUInt32BE(value); return b; };
  const line = (x, y, width, height) => Buffer.concat([Buffer.from([62, 54, 100, 0]), u16(x, y, width, height)]);
  const lines = [];
  for (let x = 0; x < FRAME_WIDTH; x += 160) lines.push(line(x, 0, Math.min(2, FRAME_WIDTH - x), FRAME_HEIGHT));
  for (let y = 0; y < FRAME_HEIGHT; y += 120) lines.push(line(0, y, FRAME_WIDTH, Math.min(2, FRAME_HEIGHT - y)));
  return Buffer.concat([Buffer.from([0, 0]), u16(1, 0, 0, FRAME_WIDTH, FRAME_HEIGHT), u32(2), u32(lines.length),
    Buffer.from([22, 18, 35, 0]), ...lines]);
}
// A fixture RFB server behind production noVNC.
// Playwright's WebSocket shim inherits methods from a second prototype. noVNC's channel
// validation inspects one prototype only: expose the shim's existing descriptors there.
async function sockets(context, doc = () => ({ type: 'status', status, owner_has_control: false, waits: [] }), desktop = [],
  presence = () => ({}), observe = () => {}) {
  // These fixtures start at actual size as the device's remembered choice; the Fit default has its own check (#526).
  await context.addCookies([{ name: '__Host-om-viewer-view', value: 'actual', url: ORIGIN + '/', secure: true, sameSite: 'Strict' }]);
  await context.routeWebSocket(/.*/, ws => {
    observe(ws);
    if (ws.url().endsWith('/ws/events')) { ws.send(JSON.stringify(doc())); return; }
    if (ws.url().endsWith('/ws/presence')) {
      ws.onMessage(raw => { const report = JSON.parse(String(raw));
        const reply = presence(report, ws);
        if (reply) ws.send(JSON.stringify({ seq: report.seq, ok: true, ...reply })); }); return;
    }
    if (!ws.url().endsWith('/ws/vnc')) return;
    let phase = 0, pending = Buffer.alloc(0), painted = false;
    ws.send(Buffer.from('RFB 003.008\n'));
    ws.onMessage(raw => {
      const bytes = Buffer.from(raw);
      if (phase === 0) { phase++; ws.send(Buffer.from([1, 1])); return; }
      if (phase === 1) { phase++; ws.send(Buffer.alloc(4)); return; }
      if (phase === 2) {
        phase++;
        const name = Buffer.from((process.env.INSTANCE_TITLE || 'OM Browser') + ' fixture');
        const init = Buffer.alloc(24); init.writeUInt16BE(FRAME_WIDTH, 0); init.writeUInt16BE(FRAME_HEIGHT, 2);
        init.set([32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 16, 8, 0], 4); init.writeUInt32BE(name.length, 20);
        ws.send(Buffer.concat([init, name])); return;
      }
      pending = Buffer.concat([pending, bytes]);
      while (pending.length) {
        const type = pending[0];
        let size = { 0: 20, 3: 10, 4: 8, 5: 6, 150: 10 }[type];
        if (type === 2) { if (pending.length < 4) return; size = 4 + pending.readUInt16BE(2) * 4; }
        if (type === 6) { if (pending.length < 8) return; size = 8 + Math.abs(pending.readInt32BE(4)); }
        if (!size || pending.length < size) return;
        if (type === 4 || type === 5 || type === 6) desktop.push({ type, bytes: [...pending.subarray(0, size)] });
        if (type === 3 && !painted) {
          painted = true;
          ws.send(gridPicture());
        }
        pending = pending.subarray(size);
      }
    });
  });
  await context.addInitScript(() => {
    for (const name of ['send', 'close', 'binaryType', 'onerror', 'onmessage', 'onopen', 'protocol', 'readyState']) {
      let prototype = WebSocket.prototype;
      while (prototype && !Object.getOwnPropertyDescriptor(prototype, name)) prototype = Object.getPrototypeOf(prototype);
      if (prototype && prototype !== WebSocket.prototype) Object.defineProperty(WebSocket.prototype, name,
        Object.getOwnPropertyDescriptor(prototype, name));
    }
  });
}
// Waits until the screen and the canvas keep the same box for five animation frames (at most 2 s): an opened panel
// shrinks the screen, and noVNC rescales the canvas a few frames later. It waits for stillness, never for a value.
async function settled(page) {
  await page.evaluate(() => new Promise((resolve) => {
    const box = () => ['#screen-wrap', '#screen canvas'].map((s) => { const r = document.querySelector(s).getBoundingClientRect();
      return [r.x, r.y, r.width, r.height].join(); }).join('|');
    let last = box(), still = 0;
    const until = performance.now() + 2000;
    const step = () => {
      const now = box();
      still = now === last ? still + 1 : 0;
      last = now;
      if (still >= 5 || performance.now() > until) resolve(); else requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }));
}
async function geometry(page) {
  await settled(page);
  return page.evaluate(() => {
    const box = document.querySelector('#screen-wrap').getBoundingClientRect();
    const canvas = document.querySelector('#screen canvas').getBoundingClientRect();
    const bar = document.querySelector('#viewer-bar'), dock = document.querySelector('.bar-dock');
    const dockTop = dock && getComputedStyle(dock).position === 'fixed' ? dock.getBoundingClientRect().top : innerHeight;
    return { screen: { x: box.x, y: box.y, width: box.width, height: box.height },
      barBottom: bar.hidden ? 0 : bar.getBoundingClientRect().bottom,
      dockTop,
      panel: (() => { const d = document.querySelector('.viewer-drawer:not([hidden]), .browser-drawer:not([hidden])'); if (!d) return null;
        const r = d.getBoundingClientRect(); return { x: r.x, y: r.y, width: r.width, height: r.height }; })(),
      screenShare: box.width * box.height / (innerWidth * innerHeight),
      canvasShare: canvas.width * canvas.height / (innerWidth * innerHeight),
      canvasAspect: canvas.width / canvas.height, viewport: [innerWidth, innerHeight] };
  });
}
async function fixtureScreenshot(page, name) {
  if (process.env.OM_BROWSER_UI_SCREENSHOTS) {
    fs.mkdirSync(process.env.OM_BROWSER_UI_SCREENSHOTS, { recursive: true });
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.screenshot({ path: path.join(process.env.OM_BROWSER_UI_SCREENSHOTS, name + '.png') });
  }
}
// #526 review: the pinned phone bar survives Esc, a double tap never hands control straight back, and the Phone view
// keeps keys from the hidden desktop. A phone-sized touch phone with a saved unpinned preference.
// Two taps the page sees 100 ms apart, however busy the host is (#1319): the browser stamps each touch with the time given
// here, and all four are sent at once, so the page's own timer for a second tap cannot run out between them.
async function sendDoubleTap(cdp, x, y) {
  const start = Date.now() / 1000;
  const send = (type, after, touchPoints) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints, timestamp: start + after });
  await Promise.all([send('touchStart', 0, [{ x, y, id: 1 }]), send('touchEnd', 0.02, []),
    send('touchStart', 0.1, [{ x, y, id: 1 }]), send('touchEnd', 0.12, [])]);
}
async function phoneFixes526(browser) {
  const context = await browser.newContext({ viewport: { width: 412, height: 915 }, hasTouch: true, isMobile: true, deviceScaleFactor: 2 });
  const calls = [], input = [], errors = [];
  const agents = (epoch) => ({ ok: true, owner_has_control: false, waits: [], status: { control: {
    mode: 'agents', epoch, presence: {}, activity: null, waiting: [], requests: [] } } });
  let currentDoc = agents(20);
  overrideAnswer = (p, body) => {
    if (p === '/api/status') return currentDoc;
    if (p.startsWith('/api/control/')) {
      calls.push(p);
      const epoch = currentDoc.status.control.epoch + 1;
      if (p === '/api/control/takeover') currentDoc = { ok: true, owner_has_control: true, waits: [], status: { control: {
        mode: 'owner', epoch, presence: {}, activity: null, waiting: [], requests: [] } } };
      if (p === '/api/control/resume') currentDoc = agents(epoch);
      return currentDoc;
    }
    return answer(p, body);
  };
  await context.route('**/*', serve);
  await sockets(context, () => currentDoc, input);
  await context.addCookies([{ name: '__Host-om-viewer-bar-pin', value: 'off', url: ORIGIN + '/', secure: true, sameSite: 'Strict' }]);
  try {
    const page = await context.newPage();
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(ORIGIN);
    await page.waitForFunction(() => {
      const txt = document.querySelector('#control-state')?.textContent?.trim() || '';
      return document.querySelector('#screen canvas')?.width > 50 && txt.length > 0 && !txt.startsWith('Connecting');
    });
    await page.keyboard.press('Escape');
    const escape = { bar: await page.locator('#viewer-bar').isVisible(), stop: await page.locator('#stop').isVisible() };
    const box = await page.locator('#takeover').boundingBox();
    const at = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
    // The second tap lands on the button that has just appeared, 150 ms after the first by the page's clock, however long
    // the first took on a busy host (#1319).
    await page.evaluate(() => document.querySelector('#takeover').addEventListener('click',
      () => { window.firstTapAt = performance.now(); }, { capture: true, once: true }));
    await page.touchscreen.tap(at.x, at.y);
    await page.waitForFunction(() => document.querySelector('#viewer-bar').getAttribute('data-control') === 'owner');
    await page.evaluate(([x, y]) => {
      const under = document.elementFromPoint(x, y)?.closest('button')?.id;
      if (under !== 'resume') throw new Error('the second tap would land on ' + under + ', not on Resume agents');
      window.realNow = performance.now;
      performance.now = () => window.firstTapAt + 150;
    }, [at.x, at.y]);
    await page.touchscreen.tap(at.x, at.y);
    await page.evaluate(() => { performance.now = window.realNow; });
    await page.waitForTimeout(700);
    const doubleTap = { calls: calls.slice(), control: await page.locator('#viewer-bar').getAttribute('data-control') };
    if (await page.locator('#kbd-button').isVisible()) {
      await page.locator('#kbd-button').tap();
    } else {
      await page.locator('#more-toggle').tap();
      await page.locator('#kbd-toggle').tap();
    }
    await page.waitForFunction(() => !document.querySelector('#kbd-bar').hidden);
    let phone = null;
    {
      const navLink = page.locator('.utb-nav a', { hasText: 'Phone' });
      if (!(await navLink.isVisible())) {
        await page.locator('.utb-place').tap();
      }
      await navLink.tap();
      await page.locator('[data-om-mount="phone"]').waitFor();
      const before = input.length;
      await page.keyboard.type('ab');
      await page.keyboard.press('Enter');
      phone = { desktop: await page.locator('#screen-wrap, #kbd-bar, #kbd-input').count(), inputs: input.length - before };
    }
    return { errors, escape, doubleTap, phone };
  } finally { await context.close(); overrideAnswer = null; }
}
// The Director's rule (#526, #530): no text overflows or overlaps. In every visible bar, More and key-row control, the
// content fits inside its box, or ends in an ellipsis with a tooltip; and siblings in a row never overlap (the
// switch's segments share their 1px border). At 360, 412, 768, 1366 and 2560 px, watching and with More open.
// #526 slice 2 (review a6): Hold control by keyboard through the toggle's ▾, and a pointer Hold keeps the screen focused.
async function holdFocus526(browser) {
  const context = await browser.newContext({ viewport: { width: 1366, height: 768 } });
  const owner = { ok: true, owner_has_control: true, waits: [], status: { control: { mode: 'owner', epoch: 8, activity: null,
    presence: {}, waiting: [], requests: [] } } };
  overrideAnswer = (p, body) => p === '/api/status' || p.startsWith('/api/control/') ? owner : answer(p, body);
  await context.route('**/*', serve);
  await sockets(context, () => ({ type: 'status', ...owner }));
  const out = { errors: [] };
  try {
    const page = await context.newPage();
    page.on('pageerror', (e) => out.errors.push(e.message));
    await page.goto(ORIGIN);
    await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50 && !document.querySelector('#hold-menu').disabled);
    const where = () => page.evaluate(() => ({ id: document.activeElement?.id || '',
      inScreen: Boolean(document.activeElement?.closest?.('#screen')), popOpen: !document.querySelector('#control-pop').hidden }));
    await page.focus('#control-more');
    await page.keyboard.press('Enter');
    out.keyOpen = await where();
    await page.keyboard.press('Enter');
    out.keyHold = await where();
    await page.click('#control-more', { timeout: 5000 });
    out.pointerOpen = await where();
    await page.click('#hold-menu', { timeout: 5000 });
    out.pointerHold = await where();
  } catch (e) {
    out.errors.push(String(e.message).split('\n')[0]);             // this check fails alone, not the whole run
  } finally {
    overrideAnswer = null;
    await context.close();
  }
  return out;
}
// #526 slice 4: a pinch, the zoom chip and a watching
// double-tap change this device's view only; nothing reaches the desktop and no control is asked for. While you
// control, one finger scrolls (wheel clicks, never a held button) and taps still click the right desktop pixel.
const S4_OWNER = { ok: true, owner_has_control: true, waits: [], status: { control: { mode: 'owner', epoch: 8, activity: null,
  presence: {}, waiting: [], requests: [] } } };
async function s4Page(browser, { width = 412, height = 915, owner = false, modules = {}, mobile = true, observe } = {}) {
  const context = await browser.newContext({ viewport: { width, height }, hasTouch: true, isMobile: mobile });
  const desktop = [], requests = [], errors = [];
  const doc = owner ? S4_OWNER : { ok: true, status, owner_has_control: false, waits: [] };
  overrideAnswer = (p, body) => {
    if (p.startsWith('/api/control/')) { requests.push(p); return doc; }
    return p === '/api/status' ? doc : answer(p, body);
  };
  optionalModules = modules;
  await context.route('**/*', serve);
  await sockets(context, () => ({ type: 'status', ...doc }), desktop, ({ event }) => {
    if (event === 'input' || event === 'input_confirmed') { requests.push(event); }
    return {};
  }, observe);
  await context.clearCookies();                                   // Fit, the default view
  const page = await context.newPage();
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  await page.goto(ORIGIN);
  await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50 &&
    !/^(?:Connecting|Agents · connecting)/.test(document.querySelector('#control-state')?.textContent || ''));
  if (owner) {
    await page.locator('#screen canvas').focus();
    await page.waitForFunction(() => /^You (?:have|hold) control/.test(document.querySelector('#control-state')?.textContent || ''));
  }
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const cdp = await context.newCDPSession(page);
  const point = (x, y, id = 1) => ({ x, y, id });
  const touch = (type, ...touchPoints) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints });
  const frame = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const view = () => page.evaluate(() => {
    const c = document.querySelector('#screen canvas'), r = c.getBoundingClientRect(), s = document.querySelector('#screen').getBoundingClientRect();
    const chip = document.querySelector('#zoom-chip');
    return { scale: r.width / c.width, canvas: [c.width, c.height], box: [r.left, r.top, r.width, r.height],
      screen: [s.left, s.top, s.width, s.height], chip: chip && !chip.hidden ? chip.textContent : null,
      browserBar: Boolean(chip?.closest('#viewer-bar')),
      overlay: !document.querySelector('#takeover-overlay').hidden,
      pixels: c.getContext('2d').getImageData(0, 10, Math.min(c.width, 400), 1).data.join() };
  });
  const pinch = async (x, y, factor, shift = 0) => {
    const d0 = 40;
    await touch('touchStart', point(x - d0, y, 1), point(x + d0, y, 2));
    for (let i = 1; i <= 8; i++) {
      const d = d0 * (1 + (factor - 1) * i / 8), dx = shift * i / 8;
      await touch('touchMove', point(x - d + dx, y, 1), point(x + d + dx, y, 2));
    }
    await touch('touchEnd');
    await frame();
  };
  const tap = async (x, y) => { await touch('touchStart', point(x, y)); await touch('touchEnd'); };
  const doubleTap = async (x, y) => { await sendDoubleTap(cdp, x, y); await frame(); };
  const inputs = (mark) => desktop.slice(mark);
  return { context, page, desktop, requests, errors, touch, point, frame, view, pinch, tap, doubleTap, inputs };
}

async function touchZoom526(browser) {
  const out = { errors: [] };
  // Watching with an agent working.
  let s = { context: null };
  try {
    s = await s4Page(browser);
    const { page, view, pinch, doubleTap, tap, frame } = s;
    const base = await view();
    const cx = base.box[0] + base.box[2] / 2, cy = base.box[1] + base.box[3] / 2;
    const mark = s.desktop.length, asked = s.requests.length;
    await pinch(cx, cy, 2);
    const zoomed = await view();
    await doubleTap(cx, cy);
    const back = await view();
    await pinch(cx, cy, 2);
    await page.locator('#zoom-chip').click();
    await frame();
    const chipBack = await view();
    out.watch = { base, zoomed, back, chipBack, inputs: s.inputs(mark).filter(e => e.type !== 6), requests: s.requests.slice(asked) };
    // One tap offers control at Fit.
    await tap(cx, cy);
    const atOnce = await page.locator('#takeover-overlay').isVisible();
    await page.locator('#takeover-overlay').waitFor({ state: 'visible', timeout: 2000 }).catch(() => {});
    out.tap = { atOnce, later: await page.locator('#takeover-overlay').isVisible() };
    out.errors.push(...s.errors);
  } catch (e) { out.errors.push(String(e.message).split('\n')[0]); }
  finally { await s.context?.close(); overrideAnswer = null; optionalModules = {}; }
  // You control: one finger scrolls, a pinch and a two-finger move are local, taps click the pixel under them.
  s = { context: null };
  try {
    s = await s4Page(browser, { owner: true });
    const { page, view, pinch, touch, point, frame, doubleTap } = s;
    const base = await view();
    const cx = base.box[0] + base.box[2] / 2, cy = base.box[1] + base.box[3] / 2;
    let mark = s.desktop.length;
    await touch('touchStart', point(cx, cy + 40));
    for (let i = 1; i <= 8; i++) await touch('touchMove', point(cx, cy + 40 - i * 10));
    await touch('touchEnd');
    await frame();
    const scrolled = s.inputs(mark).filter(e => e.type === 5).map(e => e.bytes[1]);
    mark = s.desktop.length;
    await pinch(cx, cy, 2);
    const zoomed = await view();
    const pinchInputs = s.inputs(mark).filter(e => e.type === 4 || (e.type === 5 && e.bytes[1] !== 0));
    mark = s.desktop.length;
    await pinch(cx, cy, 1, -120);                               // two fingers move the zoomed view
    const moved = await view();
    const panInputs = s.inputs(mark).filter(e => e.type === 4 || (e.type === 5 && e.bytes[1] !== 0));
    out.owner = { base, scrolled, zoomed, pinchInputs, moved: moved.pixels !== zoomed.pixels, panInputs };
    mark = s.desktop.length;
    await page.locator('#zoom-chip').click();
    await frame();
    const fitted = await view();
    await doubleTap(fitted.box[0] + fitted.box[2] / 2, fitted.box[1] + fitted.box[3] / 2);
    out.owner.doubleTap = { buttons: s.inputs(mark).filter(e => e.type === 5).map(e => e.bytes[1]), same: (await view()).scale === fitted.scale };
    out.errors.push(...s.errors);
  } catch (e) { out.errors.push(String(e.message).split('\n')[0]); }
  finally { await s.context?.close(); overrideAnswer = null; optionalModules = {}; }
  return out;
}
async function phoneNavigation526(browser) {
  const out = { errors: [] };
    let s = { context: null };
    try {
      s = await s4Page(browser, { width: 1366, height: 768, mobile: false });
      const { page } = s;
      const r = {};
      const expected = ORIGIN + '/phone';
      const localBefore = await page.locator('#phone-view').count();
      await page.locator('.utb-nav a', { hasText: 'Phone' }).click();
      await page.waitForURL(expected);
      r.phone = { url: page.url(), localBefore };
        await page.locator('[data-om-mount="phone"]').waitFor();
        await page.locator('.utb-nav').getByText('Browser', { exact: true }).click();
        await page.locator('[data-om-mount="browser"]').waitFor();
        r.browser = new URL(page.url()).pathname;
      r.errors = s.errors;
      out.view = r;
    } catch (e) { out.errors.push(String(e.message).split('\n')[0]); }
    finally { await s.context?.close(); overrideAnswer = null; optionalModules = {}; }
  return out;
}
// Audit the viewer and zoom chip at five widths and on a landscape phone.
async function overflowAudit526s4(browser) {
  const out = { errors: [] };
  const audit = (page) => page.evaluate(() => {
    const shown = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
    const name = (el) => (el.id ? '#' + el.id : el.tagName.toLowerCase() + '.' + [...el.classList].join('.')) + ' "' + el.textContent.trim().slice(0, 24) + '"';
    const overflow = [], overlap = [], outside = [];
    const itemSel = '#viewer-bar :is(button, a, .badge)';
    for (const el of document.querySelectorAll(itemSel)) {
      if (!shown(el) || getComputedStyle(el).display === 'inline') { continue; }
      const cs = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      if (el.closest('[data-page-root][data-touch]')) {
        // Kit touch controls (.vp[data-touch]) extend ::after to 44px hit cells, which grows scrollWidth;
        // check actual visible children and bar bounds instead.
        const ellipsis = cs.textOverflow === 'ellipsis' || Boolean(el.querySelector('.l-long, .utb-ctl-txt, .tw'));
        if (!ellipsis) {
          for (const child of el.children) {
            if (!shown(child)) continue;
            const cr = child.getBoundingClientRect();
            if (cr.right > r.right + 1.5 || cr.left < r.left - 1.5) {
              overflow.push(name(el) + ' child ' + Math.round(cr.width) + '>' + Math.round(r.width));
            }
          }
        }
      } else {
        const clipped = el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
        const ellipsis = cs.textOverflow === 'ellipsis' && Boolean(el.closest('[title]'));
        if (clipped && !ellipsis) { overflow.push(name(el) + ' ' + el.scrollWidth + '>' + el.clientWidth); }
      }
      if (r.right > innerWidth + 1 || r.left < -1) { outside.push(name(el)); }
    }
    const rowSel = '#viewer-bar :is(.controls, .control-actions, .bar-tools, .view-actions, #instance-switcher, .bar-dock, #phone-controls)';
    for (const row of document.querySelectorAll(rowSel)) {
      if (!shown(row)) { continue; }
      const kids = [...row.children].filter(shown).map(el => [el, el.getBoundingClientRect()]);
      for (let i = 0; i < kids.length; i++) {
        for (let j = i + 1; j < kids.length; j++) {
          const [a, ra] = kids[i], [b, rb] = kids[j];
          const x = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left), y = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
          if (x > 1 && y > 1) { overlap.push(name(a) + ' x ' + name(b)); }
        }
      }
    }
    return { overflow, overlap, outside };
  });
  for (const [width, height] of [[360, 740], [412, 915], [768, 1024], [1366, 900], [2560, 1440], [740, 360]]) {
    const mobile = width < 1000;
      let s = { context: null };
      try {
        s = await s4Page(browser, { width, height, mobile });
        const { page } = s;
        await page.waitForTimeout(300);
        const r = { both: await audit(page) };
          await s.pinch(width / 2, height / 2, 2);
          r.zoomChip = { shown: await page.locator('#zoom-chip').isVisible(), ...(await audit(page)) };

        r.errors = s.errors;
        out[width + 'x' + height] = r;
      } catch (e) { out.errors.push(width + ': ' + String(e.message).split('\n')[0]); }
      finally { await s.context?.close(); overrideAnswer = null; optionalModules = {}; }
  }
  return out;
}

// Review a10 R1 and the lead's A7 rule: a watching tap's held offer survives a status render in its 300 ms wait (often
// the focus refresh the tap itself starts) and still takes control or opens the prompt; a later tap still works; a
// second tap inside the wait cancels the offer; on Browser at Fit the offer comes at once.
async function heldOffer526(browser) {
  const out = { errors: [] };
  const context = await browser.newContext({ viewport: { width: 412, height: 915 }, hasTouch: true, isMobile: true });
  const requests = [], desktop = [];
  let eventsSocket;
  const state = (owner, epoch, activity = null) => ({ ok: true, owner_has_control: owner, waits: [], status: { control: {
    mode: owner ? 'owner' : 'agents', epoch, activity, presence: {}, waiting: [], requests: [] } } });
  let current = state(false, 7);
  overrideAnswer = (p, body) => {
    if (p === '/api/status') return current;
    if (p === '/api/control/takeover') { current = state(true, current.status.control.epoch + 1); return current; }
    if (p === '/api/control/resume') { current = state(false, current.status.control.epoch + 1); return current; }
    return answer(p, body);
  };
  await context.route('**/*', serve);
  await sockets(context, () => current, desktop, ({ event }) => {
    if (event !== 'input' && event !== 'input_confirmed') return {};
    requests.push(event);
    current = state(true, current.status.control.epoch + 1);
    return { owner_has_control: true, epoch: current.status.control.epoch };
  }, ws => { if (ws.url().endsWith('/ws/events')) eventsSocket = ws; });
  await context.clearCookies();                                   // Fit
  try {
    const page = await context.newPage();
    page.on('pageerror', e => out.errors.push('pageerror: ' + e.message));
    await page.goto(ORIGIN);
    await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50 &&
      /^(?:Agents have control|Agents · )/.test(document.querySelector('#control-state')?.textContent || ''));
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const cdp = await context.newCDPSession(page);
    const box = await page.locator('#screen canvas').boundingBox();
    const x = box.x + box.width / 4, y = box.y + box.height / 2;
    const touch = (type, ...touchPoints) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints });
    const tap = async () => { await touch('touchStart', { x, y, id: 1 }); await touch('touchEnd'); };
    const owner = () => page.waitForFunction(() => /^You (?:have|hold) control/.test(document.querySelector('#control-state')?.textContent || ''),
      null, { timeout: 3000 }).then(() => true, () => false);
    const push = () => eventsSocket.send(JSON.stringify(current));
    // The controller announces every control change on the events socket: the toggle follows that status.
    const resume = async () => {
      push();
      await page.waitForFunction(() => document.querySelector('#viewer-bar').dataset.primary === 'resume', null, { timeout: 3000 });
      await page.locator('#resume').click();
      await page.waitForFunction(() => /^(?:Agents have control|Agents · )/.test(document.querySelector('#control-state')?.textContent || ''));
    };
    // 1. The browser free, the screen not yet focused (the tap's focus refreshes status), and a status pushed in the wait.
    await tap();
    push();
    const first = { taken: await owner(), requests: requests.slice() };
    if (!first.taken) throw new Error('the first watching tap did not take control: ' + JSON.stringify(first));
    await resume();
    await page.waitForTimeout(400);
    const mark = requests.length;
    await tap();
    push();
    const later = { taken: await owner(), requests: requests.slice(mark) };
    await resume();
    // 2. An agent working: the prompt still opens after a status in the wait, at once on Browser at Fit.
    current = state(false, current.status.control.epoch + 1, status.control.activity);
    push();
    await page.waitForFunction(epoch => JSON.parse(document.querySelector('#status-raw').textContent).control.epoch === epoch,
      current.status.control.epoch);
    await page.waitForTimeout(400);
    const overlay = page.locator('#takeover-overlay');
    await tap();
    const atOnce = await overlay.isVisible();
    push();
    await overlay.waitFor({ state: 'visible', timeout: 2000 }).catch(() => {});
    const prompt = { atOnce, later: await overlay.isVisible() };
    if (prompt.later) await page.locator('#takeover-cancel').click();
    await page.waitForTimeout(400);
    // 3. A second tap inside the wait cancels the offer (where the wait applies): no prompt, no request.
    const before = requests.length;
    await tap(); await page.waitForTimeout(60); await tap();
    await page.waitForTimeout(700);
    const cancelled = { prompt: await overlay.isVisible(), requests: requests.slice(before) };
    if (cancelled.prompt) await page.locator('#takeover-cancel').click();
    out.result = { first, later, prompt, cancelled };
  } catch (e) { out.errors.push(String(e.message).split('\n')[0]); }
  finally { await context.close(); overrideAnswer = null; }
  return out;
}
// Review a10 A2 and A3: a quick tap then a pan on a zoomed view stays a pan (no snap back to 100%); a pinch stops at 400%
// of the Fit view (the chip's 400%).
async function zoomEdges526(browser) {
  const out = { errors: [] };
  let s = { context: null };
  try {
    s = await s4Page(browser);
    const { page, view, pinch, touch, point, frame } = s;
    const base = await view();
    const cx = base.box[0] + base.box[2] / 2, cy = base.box[1] + base.box[3] / 2;
    await pinch(cx, cy, 2);
    const zoomed = await view();
    await touch('touchStart', point(cx, cy)); await touch('touchEnd');
    await page.waitForTimeout(60);
    await touch('touchStart', point(cx, cy));
    for (let i = 1; i <= 6; i++) await touch('touchMove', point(cx - i * 20, cy));
    await touch('touchEnd');
    await frame();
    const panned = await view();
    await page.locator('#zoom-chip').click();
    await frame();
    await pinch(cx, cy, 12);
    await pinch(cx, cy, 12);
    const capped = await view();
    out.result = { base, zoomed, panned, moved: panned.pixels !== zoomed.pixels, capped, overlay: (await view()).overlay };
    out.errors.push(...s.errors);
  } catch (e) { out.errors.push(String(e.message).split('\n')[0]); }
  finally { await s.context?.close(); overrideAnswer = null; optionalModules = {}; }
  return out;
}
// A delayed Phone document module cannot mount in a viewer the user has returned to.
async function phoneLate526(browser) {
  const out = { errors: [] };
  let s = { context: null };
  let release;
  try {
    s = await s4Page(browser, { width: 1366, height: 768, mobile: false });
    const { page } = s;
    let requested, settled;
    const held = new Promise(resolve => { release = resolve; });
    const started = new Promise(resolve => { requested = resolve; });
    const finished = new Promise(resolve => { settled = resolve; });
    await page.route('**/app/om-phone.js', async route => {
      requested();
      await held;
      try {
        await route.fulfill({ contentType: 'text/javascript', body: fs.readFileSync(path.join(UI, 'static', 'om-phone.js')) });
      } catch (error) {
        if (!/Route is already handled|Target page, context or browser has been closed/.test(error.message)) throw error;
      } finally {
        settled();
      }
    }, { times: 1 });
    await page.locator('.utb-nav a', { hasText: 'Phone' }).click({ noWaitAfter: true });
    await started;
    await page.goBack();
    release();
    await finished;
    await page.locator('#stop').waitFor();
    out.closed = await page.locator('#phone-view').count() === 0;
    await page.locator('.utb-nav a', { hasText: 'Phone' }).click();
    await page.locator('#phone-view[data-phone-mounted="true"]').waitFor();
    out.reopened = await page.locator('#phone-view').count() === 1;
    out.errors.push(...s.errors);
  } catch (e) { out.errors.push(String(e.message).split('\n')[0]); }
  finally { release?.(); await s.context?.close(); overrideAnswer = null; optionalModules = {}; }
  return out;
}
async function overflowAudit(browser) {
  const out = { errors: [] };
  for (const width of [360, 412, 768, 1366, 2560]) {
    const height = width < 600 ? 900 : width < 1000 ? 1024 : width < 2000 ? 900 : 1440;
    const touch = width < 1000;
    const context = await browser.newContext({ viewport: { width, height }, hasTouch: touch, isMobile: touch });
    overrideAnswer = null;
    await context.route('**/*', serve);
    await sockets(context);
    try {
      const page = await context.newPage();
      page.on('pageerror', e => out.errors.push(width + ': ' + e.message));
      await page.goto(ORIGIN);
      await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50 &&
        !/connecting/i.test(document.querySelector('#control-state').textContent));
      const audit = () => page.evaluate(() => {
        const shown = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
        const name = (el) => (el.id ? '#' + el.id : el.tagName.toLowerCase() + '.' + [...el.classList].join('.')) + ' "' + el.textContent.trim().slice(0, 24) + '"';
        const overflow = [], overlap = [];
        const boxes = document.querySelectorAll('#viewer-bar :is(button, a, .badge, #control-state, #control-state-short, .activity-line > *, .waiting-list li), #more-menu :is(button, a, h2), #kbd-bar button');
        for (const el of boxes) {
          if (!shown(el) || getComputedStyle(el).display === 'inline') { continue; }
          const cs = getComputedStyle(el);
          // On touch kit roots ([data-page-root][data-touch]), CEUI.hitCells expands ::after hit targets outside
          // overflow:visible buttons, which inflates scrollWidth/scrollHeight without clipping any content.
          const hasTouchHitCell = Boolean(el.closest('[data-page-root][data-touch]'))
            && cs.overflowX === 'visible' && cs.overflowY === 'visible'
            && getComputedStyle(el, '::after').position === 'absolute';
          const clipped = hasTouchHitCell
            ? (() => {
                const box = el.getBoundingClientRect();
                for (const child of el.children) {
                  const cr = child.getBoundingClientRect();
                  if (cr.width > 0 && cr.height > 0 && (cr.right > box.right + 1 || cr.left < box.left - 1)) return true;
                }
                return false;
              })()
            : el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1;
          const ellipsis = cs.textOverflow === 'ellipsis' && Boolean(el.closest('[title], [data-tip]'));
          if (clipped && !ellipsis) { overflow.push(name(el) + ' ' + el.scrollWidth + '>' + el.clientWidth); }
        }
        for (const row of document.querySelectorAll('#viewer-bar :is(.controls, .control-actions, .bar-tools, .view-actions, #instance-switcher, .bar-dock, .utb-nav, .utb-safe), #kbd-bar')) {
          if (!shown(row)) { continue; }
          const kids = [...row.children].filter(shown).map(el => [el, el.getBoundingClientRect()]);
          for (let i = 0; i < kids.length; i++) {
            for (let j = i + 1; j < kids.length; j++) {
              const [a, ra] = kids[i], [b, rb] = kids[j];
              const x = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left), y = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
              if (x > 1 && y > 1) { overlap.push(name(a) + ' x ' + name(b)); }
            }
          }
        }
        return { overflow, overlap };
      });
      const watching = await audit();
      await page.locator('#more-toggle').click();
      const more = await audit();
      out[width] = { watching, more };
    } finally { await context.close(); }
  }
  return out;
}
// #526: the frozen design's viewer behaviour, on a widescreen window with no remembered view choice.
async function viewerDesign526(browser) {
  const context = await browser.newContext({ viewport: { width: 2560, height: 1440 } });
  overrideAnswer = null;
  await context.route('**/*', serve);
  let phoneAttached = true;
  const phonePNG = 'iVBORw0KGgoAAAANSUhEUgAAAAgAAAAMCAIAAADQ/GvKAAAAEklEQVR4nGPQdonEihhGJdARAORxSwEr9tuxAAAAAElFTkSuQmCC';
  await context.route('**/api/phone', route => {
    const request = route.request().postDataJSON();
    let reply;
    if (request.action === 'list') {
      reply = { ok: true, phones: phoneAttached ? [{ name: 'dev phone', platform: 'Android 15' }] : [] };
    } else if (request.action === 'frame' && request.phone === 'dev phone') {
      reply = { ok: true, mode: 'agents', control_version: 1, status: phoneAttached ? 'ready' : 'offline',
        frame: phoneAttached ? { data: phonePNG, width: 8, height: 12, epoch: 2 } : null };
    } else if (request.action === 'close' && Object.keys(request).sort().join(',') === 'action,lifetime,view'
        && typeof request.view === 'string' && /^[0-9a-f]{32}$/.test(request.view)
        && Number.isSafeInteger(request.lifetime) && request.lifetime > 0) {
      reply = { ok: true, done: true };
    } else {
      throw new Error('Unexpected Phone request in the layout fixture');
    }
    return route.fulfill({ contentType: 'application/json', body: JSON.stringify(reply) });
  });
  await sockets(context);
  await context.clearCookies();                                     // no remembered choice: the default applies
  await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: ORIGIN });
  try {
    const page = await context.newPage(), errors = [];
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(ORIGIN);
    await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50 &&
      !/connecting/i.test(document.querySelector('#control-state').textContent));
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const view = () => page.evaluate(() => {
      const c = document.querySelector('#screen canvas'), r = c.getBoundingClientRect(), s = document.querySelector('#screen').getBoundingClientRect();
      return { label: document.querySelector('#scale-toggle').textContent.trim(), width: c.width, height: c.height, cssWidth: Math.round(r.width),
        screen: [Math.round(s.width), Math.round(s.height)],
        horizontallyCentred: Math.abs((r.left - s.left) - (s.right - r.right)) <= 1,
        verticallyCentred: Math.abs((r.top - s.top) - (s.bottom - r.bottom)) <= 1,
        topAligned: Math.abs(r.top - s.top) <= 1 };
    });
    const fit = await view();
    const shown = (id) => page.evaluate(id => getComputedStyle(document.getElementById(id)).display !== 'none', id);
    const primary = { takeover: await shown('takeover'), resume: await shown('resume') };
      const frame = await page.locator('#viewer-frame').getAttribute('data-tone');
    const enter = await page.locator('#kbd-bar [data-key="Return"]').evaluate(b => [b.textContent, b.getAttribute('aria-label')]);
    // The icon button's name follows the pointer and never sits under it.
    let tip, tipHidden;
    {
      const box = await page.locator('#control-more').boundingBox();
      const at = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
      await page.mouse.move(at.x - 3, at.y);
      await page.mouse.move(at.x, at.y, { steps: 3 });
      await page.locator('#tip').waitFor({ state: 'visible' });
      tip = await page.locator('#tip').evaluate((t, at) => {
        const r = t.getBoundingClientRect();
        return { hidden: t.hidden, text: t.textContent, name: document.querySelector('#control-more').getAttribute('aria-label'),
          underPointer: at.x >= r.left && at.x <= r.right && at.y >= r.top && at.y <= r.bottom,
          offset: 12, onScreen: r.left >= 0 && r.right <= innerWidth };
      }, at);
      await page.mouse.move(5, 700);
      tipHidden = await page.locator('#tip').evaluate(t => t.hidden);
    }
    // Actual size, chosen once, is remembered across a reload; Fit returns as the default when chosen again.
    await page.locator('#more-toggle').click();
    await page.locator('#scale-toggle').click();
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50);
    const remembered = await view();
    await page.locator('#more-toggle').click();
    await page.locator('#scale-toggle').click();
    // Phone: its view takes the screen section until the current instance's segment returns.
    const beforePhoneUrl = page.url();
    let phoneOpen = null, phoneEmpty = null;
    {
      await page.locator('.utb-nav a', { hasText: 'Phone' }).click();
      await page.locator('#phone-view[data-phone-mounted="true"] .phone-frame').waitFor({ state: 'visible' });
      phoneOpen = await page.evaluate(async () => {
        const view = document.querySelector('#phone-view'), frame = view.querySelector('.phone-frame');
        await frame.decode();
        return { visible: !view.hidden, current: document.querySelector('.utb-nav [aria-current="page"]').textContent.trim(),
          desktop: Boolean(document.querySelector('#screen-wrap')),
          selected: view.querySelector('[data-phone-option][aria-pressed="true"]')?.dataset.phoneOption,
          frameLoaded: frame.naturalWidth === 8 && frame.naturalHeight === 12 };
      });
    }
    {
      await page.goBack();
      await page.locator('#screen-wrap').waitFor();
    }
    const phoneClosed = await page.evaluate(() => !document.querySelector('[data-om-mount="phone"]') && !document.querySelector('#screen-wrap').inert);
    const stayed = page.url() === beforePhoneUrl;
    {
      // A first open with an empty list, on a fresh mount of the module.
      phoneAttached = false;
      await page.reload();
      await page.locator('.utb-nav a', { hasText: 'Phone' }).click();
      const emptyTitle = page.locator('#phone-view[data-phone-empty="true"] #phone-title');
      await emptyTitle.waitFor({ state: 'visible' });
      phoneEmpty = await emptyTitle.innerText();
      // D83: clicking Browser from the legacy Phone viewer navigates full-document to /browser.
      await Promise.all([
        page.waitForURL(url => url.pathname === '/browser', { timeout: 5000 }),
        page.locator('.utb-nav').getByText('Browser', { exact: true }).click(),
      ]);
      await page.locator('[data-om-mount="browser"]').waitFor();
      await page.goto(ORIGIN);
      await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50);
    }
    // An ID shown is inline code: one click copies the exact text, says so, and leaves the drawer open.
    await page.locator('#more-toggle').click();
    await page.locator('#details-open').click();
    const chip = page.locator('#status-list code.copy-id').first();
    await chip.waitFor();
    const chipText = await chip.textContent();
    await chip.click();
    await page.waitForFunction(() => document.querySelector('#status-list code.copy-id').hasAttribute('data-copied'));
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    const drawerOpen = await page.locator('#details-drawer').isVisible();
    const copyStatus = page.locator('#copy-status[aria-live="polite"]');
    const drawerAnnouncement = await page.locator('#details-drawer').locator(copyStatus).allTextContents();
    await chip.focus();
    const focusable = await chip.evaluate(n => document.activeElement === n && n.getAttribute('role') === 'button');
    // A narrow desktop keeps every bar control on screen (#526 review: 961 to 1199px).
    await page.keyboard.press('Escape');
    const statusAfterClose = await page.locator('body > #copy-status').count();
    const narrow = {};
    for (const width of [1024, 1199]) {
      await page.setViewportSize({ width, height: 768 });
      await page.waitForFunction(w => innerWidth === w, width);
      narrow[width] = await page.evaluate(() => [...document.querySelectorAll('#viewer-bar button, #viewer-bar a')]
        .filter(b => b.getBoundingClientRect().width > 0 && !b.closest('#more-menu'))
        .filter(b => b.getBoundingClientRect().right > innerWidth + 0.5).map(b => b.id || b.textContent.trim()));
    }
    return { errors, fit, primary, frame, enter, tip, tipHidden, remembered, phoneOpen, phoneClosed, phoneEmpty, stayed, chipText, copied,
      drawerOpen, drawerAnnouncement, statusAfterClose, focusable, narrow, framebuffer: FRAME_WIDTH };
  } finally { await context.close(); }
}
async function firstLandscapeMore(browser, touch) {
  const context = await browser.newContext({ viewport: { width: 740, height: 360 }, isMobile: true, hasTouch: true,
    deviceScaleFactor: 2 });
  const control = { ...status.control, activity: null, waiting: [], requests: [],
    lease: { ...status.control.lease, who: 'Coordinator in the very long fixture task '.repeat(5) } };
  const doc = { ...answer('/api/status'), status: { ...status, control } };
  let holding = false, releaseRefresh;
  const heldRefresh = new Promise(resolve => { releaseRefresh = resolve; });
  overrideAnswer = (p, body) => p === '/api/status' ? (holding ? heldRefresh : doc) : answer(p, body);
  await context.route('**/*', serve);
  await sockets(context, () => doc);
  try {
    const page = await context.newPage(), errors = [];
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.clock.install();
    await page.goto(ORIGIN);
    await actualSizeStart(page);
    await page.waitForFunction(() => document.querySelector('#control-state-label').textContent.includes('very long fixture task'));
    const more = page.locator('#more-toggle');
    await more.focus();
    const startedOnBar = await more.evaluate(node => document.activeElement === node);
    const box = await more.boundingBox();
    const x = box.x + box.width / 2, y = box.y + box.height / 2;
    await page.evaluate(() => {
      document.addEventListener('pointerup', e => {
        window.moreUnderRelease = Boolean(document.elementFromPoint(e.clientX, e.clientY)?.closest('#more-toggle'));
      }, { capture: true, once: true });
    });
    holding = true;
    // Pause page timers so the same trusted tap stays short even if the driver is descheduled.
    await page.clock.pauseAt(await page.evaluate(() => Date.now() + 5000));
    if (touch) {
      const cdp = await context.newCDPSession(page);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y, id: 1 }] });
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    } else {
      await page.mouse.click(x, y);
    }
    const result = await page.evaluate(() => ({ stillUnderPress: window.moreUnderRelease,
      focused: document.activeElement === document.querySelector('#screen canvas'),
      checking: document.querySelector('#control-state-label').textContent === 'Checking control…' }));
    return { ...result, startedOnBar, opened: await page.locator('#more-menu').isVisible(), errors };
  } finally {
    releaseRefresh(doc);
    overrideAnswer = null;
    await context.close();
  }
}
// #305 (lead-approved expectation change): the viewer starts at actual size. Record that start from the page itself:
// the toggle offers Fit to screen, and the painted canvas is unscaled (CSS size = pixel size) and clipped to the
// window. Then switch through the real UI (More, Fit to screen) so the fit measurements below are unchanged.
async function actualSizeStart(page) {
  await page.waitForFunction(() => { const c = document.querySelector('#screen canvas'), g = c?.getContext('2d');
    return c && c.width > 50 && g.getImageData(0, 60, 1, 1).data.join() !== g.getImageData(50, 60, 1, 1).data.join(); });
  return page.evaluate(() => { const c = document.querySelector('#screen canvas'), r = c.getBoundingClientRect();
    return { label: document.querySelector('#scale-toggle').textContent, width: c.width, height: c.height,
      cssWidth: r.width, cssHeight: r.height, viewport: [innerWidth, innerHeight] }; });
}
async function heldNativeTouchBoundaries(browser) {
  const context = await browser.newContext({ viewport: { width: 740, height: 600 }, hasTouch: true });
  const desktop = [], requests = [], errors = [];
  let vncSocket, connections = 0;
  const current = { ok: true, owner_has_control: true, waits: [], status: { control: {
    mode: 'owner', epoch: 7, activity: null, presence: {}, waiting: [], requests: [] } } };
  overrideAnswer = (p, body) => p === '/api/status' ? current : answer(p, body);
  await context.route('**/*', serve);
  await sockets(context, () => current, desktop, ({ event }) => {
    if (event !== 'input' && event !== 'input_confirmed') return {};
    requests.push(event);
    return { owner_has_control: true, epoch: ++current.status.control.epoch };
  }, ws => {
    if (ws.url().endsWith('/ws/vnc')) { vncSocket = ws; connections++; }
  });
  try {
    const page = await context.newPage();
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(ORIGIN);
    await actualSizeStart(page);
    const cdp = await context.newCDPSession(page);
    function touch(type, x) {
      return cdp.send('Input.dispatchTouchEvent', { type, touchPoints: x === undefined ? [] : [{ x, y: 280, id: 1 }] });
    }
    const frame = () => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const masks = mark => desktop.slice(mark).filter(event => event.type === 5).map(event => event.bytes[1]);
    async function holdDrag() {
      await page.locator('#screen canvas').focus();
      await page.waitForFunction(() => /^You (?:have|hold) control/.test(document.querySelector('#control-state').textContent));
      const mark = desktop.length;
      await touch('touchStart', 250);
      // A long press holds the right button (#526 slice 4: a drag scrolls). Move only once it has reached the desktop.
      for (const until = Date.now() + 5000; !masks(mark).includes(4) && Date.now() < until;) await page.waitForTimeout(20);
      await touch('touchMove', 120);
      await frame();
      return masks(mark);
    }
    async function interrupt(action) {
      const held = await holdDrag();
      const mark = desktop.length;
      await action();
      await frame();
      const beforeLift = masks(mark);
      await touch('touchMove', 60);
      await touch('touchEnd');
      await frame();
      return { held, beforeLift, finished: masks(mark) };
    }
    const drawer = await interrupt(async () => {
      await page.locator('#more-toggle').click();
      await page.locator('#help-open').click();
      await page.locator('#help-drawer').waitFor();
    });
    await page.locator('#help-drawer [data-drawer-close]').click();
    const focus = await interrupt(() => page.locator('#more-toggle').focus());
    const heldOnDisconnect = await holdDrag();
    await page.evaluate(() => { window.heldCanvas = document.querySelector('#screen canvas'); });
    const beforeDisconnect = desktop.length;
    await vncSocket.close();
    let reconnected = false;
    try {
      await page.waitForFunction(() => {
        const canvas = document.querySelector('#screen canvas');
        return canvas?.width > 0 && canvas !== window.heldCanvas &&
          document.querySelector('#conn-state').textContent === 'connected';
      }, null, { timeout: 5000 });
      reconnected = true;
    } catch (error) {
      if (error.name !== 'TimeoutError') throw error;
    }
    await touch('touchEnd');
    await frame();
    const disconnectedInput = masks(beforeDisconnect);
    const beforeTap = desktop.length;
    if (reconnected) {
      // A loaded host is slow to be ready again after the detach: wait until the new connection has painted and the
      // viewer says you have control again (as holdDrag does) before the tap, and give the tap's bytes up to 3 s to
      // reach the mocked desktop. It waits for readiness and delivery, never for the expected masks.
      await page.waitForFunction(() => {
        const c = document.querySelector('#screen canvas'), g = c?.getContext('2d');
        return c && c.width > 50 && /^You (?:have|hold) control/.test(document.querySelector('#control-state').textContent) &&
          g.getImageData(0, 60, 1, 1).data.join() !== g.getImageData(50, 60, 1, 1).data.join();
      }, null, { timeout: 5000 }).catch(() => {});
      await touch('touchStart', 220);
      await touch('touchEnd');
      await frame();
      for (const until = Date.now() + 3000; desktop.length === beforeTap && Date.now() < until;) await page.waitForTimeout(20);
      await frame();
    }
    return { drawer, focus, heldOnDisconnect, reconnected, connections, disconnectedInput,
      nextTap: masks(beforeTap), requests, errors };
  } finally { await context.close(); overrideAnswer = null; }
}
async function watchWithTouch(browser) {
  const context = await browser.newContext({ viewport: { width: 740, height: 600 }, hasTouch: true });
  const desktop = [], requests = [], errors = [];
  let eventsSocket, presenceSocket, connections = 0;
  const state = (owner, epoch, activity = null) => ({ ok: true, owner_has_control: owner, waits: [], status: { control: {
    mode: owner ? 'owner' : 'agents', epoch, activity, presence: {}, waiting: [], requests: [] } } });
  let current = state(false, 7, status.control.activity);
  function next(owner) { return state(owner, current.status.control.epoch + 1); }
  overrideAnswer = (p, body) => {
    if (p === '/api/status') return current;
    if (p === '/api/control/takeover') { current = next(true); return current; }
    if (p === '/api/control/resume') { current = next(false); return current; }
    return answer(p, body);
  };
  await context.route('**/*', serve);
  await sockets(context, () => current, desktop, ({ event }) => {
    if (event !== 'input' && event !== 'input_confirmed') return {};
    requests.push(event);
    current = next(true);
    return { owner_has_control: true, epoch: current.status.control.epoch };
  }, ws => {
    if (ws.url().endsWith('/ws/events')) eventsSocket = ws;
    if (ws.url().endsWith('/ws/presence')) presenceSocket = ws;
    if (ws.url().endsWith('/ws/vnc')) connections++;
  });
  try {
    const page = await context.newPage(), overlay = page.locator('#takeover-overlay');
    page.on('pageerror', e => errors.push('pageerror: ' + e.message));
    await page.goto(ORIGIN);
    await actualSizeStart(page);
    const cdp = await context.newCDPSession(page);
    const point = (x, id = 1) => ({ x, y: 280, id });
    const touch = (type, ...touchPoints) => cdp.send('Input.dispatchTouchEvent', { type, touchPoints });
    const pixels = () => page.evaluate(async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return document.querySelector('#screen canvas').getContext('2d').getImageData(0, 10, 160, 1).data.join();
    });
    async function sample(action) {
      const before = await pixels(), input = desktop.length, request = requests.length;
      await action();
      return { moved: (await pixels()) !== before, inputs: desktop.slice(input),
        requests: requests.slice(request), prompt: await overlay.isVisible() };
    }
    async function drag(start, end) {
      await touch('touchStart', point(start));
      for (let step = 1; step <= 4; step++) await touch('touchMove', point(start + step * (end - start) / 4));
      await touch('touchEnd');
    }
    async function push(owner, activity = null) {
      current = state(owner, current.status.control.epoch + 1, activity);
      eventsSocket.send(JSON.stringify(current));
      await page.waitForFunction(epoch => JSON.parse(document.querySelector('#status-raw').textContent).control.epoch === epoch,
        current.status.control.epoch);
    }
    const watching = await sample(() => drag(250, 120));
    if (watching.prompt) await page.locator('#takeover-cancel').click();
    const cancelled = await sample(async () => {
      await touch('touchStart', point(220));
      await touch('touchCancel');
    });
    if (cancelled.prompt) await page.locator('#takeover-cancel').click();
    const mixed = await sample(async () => {
      // A point on the bar outside the desktop: the gap after the switch, which is not a control (#526 v13).
      const bar = await page.locator('.utb-spacer').boundingBox();
      const outside = { x: bar.x + bar.width / 2, y: bar.y + bar.height / 2, id: 2 };
      await touch('touchStart', outside);
      await touch('touchStart', outside, point(220));
      await touch('touchEnd');
    });
    if (mixed.prompt) await page.locator('#takeover-cancel').click();
    const compatibility = await sample(async () => {
      await touch('touchStart', point(220));
      await touch('touchCancel');
      await page.evaluate(() => {
        // Model a browser that emits trusted compatibility mouse input but omits its provenance.
        for (const type of ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'click']) {
          window.addEventListener(type, event => Object.defineProperty(event, 'sourceCapabilities', { value: null }),
            { capture: true, once: true });
        }
      });
      await page.mouse.click(220, 280);
    });
    if (compatibility.prompt) await page.locator('#takeover-cancel').click();
    await touch('touchStart', point(220));
    const earlyPrompt = await overlay.isVisible();
    await touch('touchEnd');
    await overlay.waitFor({ state: 'visible', timeout: 2000 }).catch(() => {});
    const tapPrompt = await overlay.isVisible();
    if (tapPrompt) await page.locator('#takeover-watch').click();
    const watchOnly = await sample(() => drag(120, 250));
    const multi = await sample(async () => {
      await touch('touchStart', point(220));
      await touch('touchStart', point(220), point(280, 2));
      await touch('touchMove', point(120), point(180, 2));
      await touch('touchEnd');
    });
    await page.locator('#takeover').click();
    if (await overlay.isVisible()) await page.locator('#takeover-confirm').click();
    await page.waitForFunction(() => /^You (?:have|hold) control/.test(document.querySelector('#control-state').textContent));
    const owned = await sample(() => drag(250, 120));
    await page.locator('#resume').click();
    await page.waitForFunction(() => /^Agents (?:have control|· \d)/.test(document.querySelector('#control-state').textContent));
    const released = await sample(() => drag(250, 120));
    const interrupted = await sample(async () => {
      await touch('touchStart', point(220));
      await push(true);
      await touch('touchEnd');
    });
    const tap = async () => { await touch('touchStart', point(220)); await touch('touchEnd'); };
    const nextOwned = await sample(tap);
    const handedBack = await sample(async () => {
      await touch('touchStart', point(220));
      await push(false);
      await touch('touchEnd');
    });
    await drag(120, 250);    // restore the horizontal origin before checking the tap coordinates
    const freeTap = await sample(async () => {
      const mark = desktop.length;
      await touch('touchStart', point(220));
      await touch('touchMove', point(180));
      await touch('touchEnd');
      // The presence ACK releases the tap's two pointer packets over the VNC socket. Paint frames can
      // finish first, so wait for both packets before sampling the desktop or starting another tap.
      const deadline = performance.now() + 5000;
      while (desktop.slice(mark).filter(event => event.type === 5).length < 2 && performance.now() < deadline) {
        await page.waitForTimeout(20);
      }
    });
    const nextAfterHandback = await sample(tap);
    const reacquired = await sample(async () => {
      await touch('touchStart', point(220));
      await push(false);
      await push(true);
      await touch('touchEnd');
    });
    const nextAfterReacquire = await sample(tap);
    const nativeMulti = await sample(async () => {
      await touch('touchStart', point(220));
      await push(false, status.control.activity);
      await touch('touchStart', point(220), point(280, 2));
      await touch('touchEnd');
    });
    if (nativeMulti.prompt) await page.locator('#takeover-cancel').click();
    await push(true);
    const nextAfterMulti = await sample(tap);
    const heldNative = await sample(async () => {
      const mark = desktop.length;
      await touch('touchStart', point(250));
      // A long press holds the right button (#526 slice 4: a drag scrolls). Move only once it has reached the desktop.
      for (const until = Date.now() + 5000; !desktop.slice(mark).some(e => e.type === 5 && e.bytes[1] === 4) && Date.now() < until;) await page.waitForTimeout(20);
      await touch('touchMove', point(120));
    });
    let releasedBeforeLift = false;
    const nativeRelease = await sample(async () => {
      const beforeClose = desktop.length;
      const reconnected = page.waitForResponse(r => new URL(r.url()).pathname === '/api/status');
      presenceSocket.close();
      await reconnected;
      await pixels();
      releasedBeforeLift = desktop.slice(beforeClose).some(event => event.type === 5 && event.bytes[1] === 0);
      await touch('touchEnd');
    });
    return { watching, cancelled, earlyPrompt, tapPrompt, watchOnly, multi, owned, released, interrupted,
      nextOwned, handedBack, freeTap, nextAfterHandback, mixed, compatibility, reacquired, nextAfterReacquire,
      nativeMulti, nextAfterMulti, heldNative, nativeRelease, releasedBeforeLift, connections, errors };
  } finally { await context.close(); overrideAnswer = null; }
}
async function watchWithMouse(browser) {
  const context = await browser.newContext({ viewport: { width: 740, height: 600 } });
  await context.addInitScript(() => {
    const NativeResizeObserver = window.ResizeObserver;
    window.ResizeObserver = class extends NativeResizeObserver {
      constructor(callback) {
        super((entries, observer) => {
          if (!window.holdDesktopResize || !entries.some(e => e.target.parentElement?.id === 'screen')) {
            callback(entries, observer);
          }
        });
      }
    };
  });
  const desktop = [], requests = [], errors = [];
  let eventsSocket, presenceSocket, vncSocket, vncConnections = 0, holdAck;
  const state = (owner, epoch, activity = null) => ({ ok: true, owner_has_control: owner, waits: [], status: { control: {
    mode: owner ? 'owner' : 'agents', epoch, activity, presence: {}, requests: [], waiting: [] } } });
  let current = state(false, 7, status.control.activity);
  overrideAnswer = (p, body) => {
    if (p === '/api/status') return current;
    if (p === '/api/control/takeover') { current = state(true, 8); return current; }
    if (p === '/api/control/resume') { current = state(false, 9); return current; }
    return answer(p, body);
  };
  await context.route('**/*', serve);
  await sockets(context, () => current, desktop, ({ event, seq }, ws) => {
    if (event !== 'input' && event !== 'input_confirmed') return {};
    requests.push(event);
    current = state(true, current.status.control.epoch + 1);
    const reply = { owner_has_control: true, epoch: current.status.control.epoch };
    if (!holdAck) return reply;
    holdAck(() => ws.send(JSON.stringify({ seq, ok: true, ...reply })));
    holdAck = null;
    return null;
  }, ws => {
    if (ws.url().endsWith('/ws/events')) eventsSocket = ws;
    if (ws.url().endsWith('/ws/presence')) presenceSocket = ws;
    if (ws.url().endsWith('/ws/vnc')) { vncSocket = ws; vncConnections++; }
  });
  try {
    const page = await context.newPage(), overlay = page.locator('#takeover-overlay');
    page.on('pageerror', e => errors.push(e.message));
    await page.goto(ORIGIN);
    await actualSizeStart(page);
    const pixels = () => page.evaluate(async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return document.querySelector('#screen canvas').getContext('2d').getImageData(0, 10, 160, 1).data.join();
    });
    async function drag(start, end) {
      const before = await pixels(), input = desktop.length, request = requests.length;
      await page.mouse.move(start, 280);
      await page.mouse.down();
      await page.mouse.move(end, 280, { steps: 5 });
      await page.mouse.up();
      const moved = (await pixels()) !== before;
      return { moved, inputs: desktop.slice(input), requests: requests.slice(request), prompt: await overlay.isVisible() };
    }
    const watching = await drag(250, 120);
    if (watching.prompt) await page.locator('#takeover-cancel').click();
    await page.mouse.move(220, 280);
    await page.mouse.down();
    const earlyPrompt = await overlay.isVisible();
    await page.mouse.up();
    const deliberate = { earlyPrompt, prompt: await overlay.isVisible() };
    if (deliberate.prompt) await page.locator('#takeover-watch').click();
    const watchOnly = await drag(120, 250);
    await page.locator('#takeover').click();
    if (await overlay.isVisible()) await page.locator('#takeover-confirm').click();
    await page.waitForFunction(() => /^You (?:have|hold) control/.test(document.querySelector('#control-state').textContent));
    const owned = await drag(250, 120);
    await page.locator('#resume').click();
    await page.waitForFunction(() => /^Agents (?:have control|· \d)/.test(document.querySelector('#control-state').textContent));
    const released = await drag(250, 120);

    async function watchAgain() {
      current = state(false, current.status.control.epoch + 1);
      eventsSocket.send(JSON.stringify(current));
      await page.waitForFunction(epoch => JSON.parse(document.querySelector('#status-raw').textContent).control.epoch === epoch,
        current.status.control.epoch);
    }
    // Return to the framebuffer origin for the shrink test.
    await watchAgain();
    await drag(120, 250);
    await watchAgain();
    const beforeClick = desktop.length, beforeRequest = requests.length;
    const clickButtons = () => desktop.slice(beforeClick).filter(m => m.type === 5).map(m => m.bytes[1]);
    const clickPending = new Promise(resolve => { holdAck = resolve; });
    await page.mouse.click(220, 280);
    const clickAck = await clickPending;
    // Paint can finish while the click is still waiting for control on the presence socket.
    await pixels();
    const beforeClickAck = desktop.slice(beforeClick);
    clickAck();
    for (const until = performance.now() + 5000; clickButtons().length < 2 && performance.now() < until;) {
      await page.waitForTimeout(20);
    }
    const confirmedClick = { requests: requests.slice(beforeRequest), buttons: clickButtons() };
    await watchAgain();
    const beforeReconnect = requests.length;
    await page.mouse.move(220, 280);
    await page.mouse.down();
    const reconnected = page.waitForResponse(r => new URL(r.url()).pathname === '/api/status');
    presenceSocket.close();
    await reconnected;
    await pixels();
    await page.mouse.up();
    await pixels();
    const stalePress = requests.slice(beforeReconnect);

    // Hold noVNC's asynchronous resize so setControl first notices the wider viewport during grant.
    await watchAgain();
    await drag(250, 120);
    const grantMark = desktop.length;
    const grantPending = new Promise(resolve => { holdAck = resolve; });
    await page.mouse.click(220, 280);
    const grantAck = await grantPending;
    await page.evaluate(() => { window.holdDesktopResize = true; });
    await page.setViewportSize({ width: FRAME_WIDTH + 50, height: 600 });
    await pixels();
    const beforeGrant = await page.locator('#screen canvas').evaluate(c => c.width);
    grantAck();
    await page.waitForFunction(w => document.querySelector('#screen canvas').width === w, FRAME_WIDTH);
    await pixels();
    const afterGrant = desktop.slice(grantMark);
    await page.evaluate(() => { window.holdDesktopResize = false; });
    await page.setViewportSize({ width: 740, height: 600 });
    await watchAgain();
    await page.waitForFunction(() => document.querySelector('#screen canvas').width === document.querySelector('#screen').clientWidth);  // inside the 2px mode frame (#526)

    // While an input ACK is held, remove its target pixel but keep origin and scale.
    const mark = desktop.length;
    const pending = new Promise(resolve => { holdAck = resolve; });
    await page.mouse.click(620, 280);
    const ack = await pending;
    const beforeAck = desktop.slice(mark);
    const resize = Buffer.alloc(16);
    resize.writeUInt16BE(1, 2);
    resize.writeUInt16BE(500, 8);
    resize.writeUInt16BE(FRAME_HEIGHT, 10);
    resize.writeInt32BE(-223, 12);
    vncSocket.send(resize);
    await page.waitForFunction(() => document.querySelector('#screen canvas').width === 500);
    ack();
    await pixels();
    return { watching, deliberate, watchOnly, owned, released, confirmedClick, beforeClickAck, stalePress, beforeGrant, afterGrant,
      beforeAck, afterAck: desktop.slice(mark), vncConnections, errors };
  } finally { await context.close(); overrideAnswer = null; }
}
async function fitToScreen(page) {
  // Settled first: connected and showing its first status, so a request card cannot shift the bar mid-click.
  await page.waitForFunction(() => document.querySelector('#screen canvas')?.width > 0 &&
    !/connecting/i.test(document.querySelector('#control-state').textContent));
  if (await page.locator('#bar-handle').count() && await page.locator('#viewer-bar').isHidden()) { await page.locator('#bar-handle').click(); }
  await page.waitForFunction(() => !document.querySelector('#viewer-bar').hidden);
  if ((await page.locator('#scale-toggle').textContent()).trim() !== 'Actual size') {   // already fitted: Fit is the default (#526)
    if (await page.locator('#scale-button').count() && await page.locator('#scale-button').isVisible()) {
      await page.locator('#scale-button').click();                   // a desktop with a mouse: the bar's own Fit (A2)
    } else {
      if (await page.locator('#more-menu').isHidden()) { await page.locator('#more-toggle').click(); }
      await page.waitForFunction(() => !document.querySelector('#more-menu').hidden, null, { timeout: 1500 });
      await page.locator('#scale-toggle').click();
    }
    await page.waitForFunction(() => document.querySelector('#scale-toggle').textContent.trim() === 'Actual size');
  }
  if (await page.locator('#passwords-open').count()) {
    await page.locator('#passwords-open').hover();                     // off the bar (it can hide) and off the desktop
  } else {
    await page.locator('#more-toggle').hover();
  }
}
async function overflow(page) {
  return page.evaluate(() => {
    const w = document.documentElement.clientWidth;
    const wide = [];
    for (const el of document.querySelectorAll('body *')) {
      const r = el.getBoundingClientRect();
      if (r.width && r.right > w + 1 && getComputedStyle(el).position !== 'fixed' && !el.closest('.table-scroll, #screen')) wide.push((el.id ? '#' + el.id : el.tagName.toLowerCase() + '.' + el.className).slice(0, 60) + ' ' + Math.round(r.right));
    }
    return { scrollWidth: document.documentElement.scrollWidth, clientWidth: w, wide: wide.slice(0, 12) };
  });
}

async function standaloneKeyboard(page, name) {
  const main = page.locator('#main');
  const header = page.locator('.utb, .shell-bar').first();
  // Make the page scrollable even when the fixture data fits on one screen.
  await main.evaluate(node => { node.style.minHeight = '200vh'; });
  // A safe-area inset changes the header's padding without changing its content box.
  await header.evaluate(async node => {
    const padding = parseFloat(getComputedStyle(node).paddingBlockStart);
    node.style.paddingBlockStart = (padding + 64) + 'px';
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  const offsetMatches = await main.evaluate(node => {
    const bar = document.querySelector('.utb, .shell-bar');
    if (getComputedStyle(bar).position === 'relative') return node.getBoundingClientRect().top >= bar.getBoundingClientRect().bottom - 1;
    const height = bar.getBoundingClientRect().height;
    return Math.abs(parseFloat(getComputedStyle(node).scrollMarginBlockStart) - height) < 1;
  });
  await page.keyboard.press('Tab');
  const skipFocused = await page.locator('.secondary-skip, .skip-link').first().evaluate(node => node === document.activeElement);
  await page.keyboard.press('Enter');
  const skip = await main.evaluate(node => {
    const bar = document.querySelector('.utb, .shell-bar').getBoundingClientRect();
    const heading = (node.querySelector('h2, .panel-hd') || node).getBoundingClientRect();
    return {
      focused: node === document.activeElement,
      hash: location.hash,
      headingVisible: heading.top >= bar.bottom - 1 && heading.bottom <= innerHeight,
      mainBelowHeader: node.getBoundingClientRect().top >= bar.bottom - 1,
    };
  });
  await main.evaluate(node => {
    node.style.removeProperty('min-height');
    history.replaceState(null, '', location.pathname);
    window.scrollTo(0, 0);
  });
  await header.evaluate(node => { node.style.removeProperty('padding-block-start'); });
  if (name !== 'files') return { offsetMatches, skipFocused, skip };

  // #530: the downloads list fits the width (long names are cut in the middle), so nothing scrolls sideways; every
  // row's Download and Copy path are keyboard controls, and the table keeps its name.
  const scroll = await page.evaluate(() => {
    const list = document.querySelector('[role="table"][aria-label="Downloads, newest first"], .panel-list');
    const rows = [...document.querySelectorAll('#downloads [role="row"]')];
    const controls = rows.flatMap(row => [...row.querySelectorAll('a, button')]);
    return { fits: list.scrollWidth <= list.clientWidth + 1,
      named: Boolean(document.querySelector('[role="table"][aria-label="Downloads, newest first"]')),
      focusable: controls.some(c => !c.disabled) && controls.filter(c => !c.disabled).every(c => c.tabIndex >= 0) };
  });
  return { offsetMatches, skipFocused, skip, scroll };
}

"""

LAYOUT_DRIVER = LAYOUT_FIXTURES + r"""
// Each part sets up its own pages and answers, so any of them can run in a process of its own (LAYOUT_PARTS).
const started = Date.now();
const step = name => process.stderr.write('step ' + ((Date.now() - started) / 1000).toFixed(1) + ' s: ' + name + '\n');
let currentDoc;
const requests = [
  { id: 'request_raw_coordinator', who: 'Coordinator · Browser viewer (os #192)', purpose: 'open the order list', state: 'pending', telegram: 'none' },
  { id: 'request_raw_analyst', who: 'Analyst · Login review (os #192)', purpose: 'check sign-in', state: 'pending', telegram: 'sent' },
];
const devicePages = only => async (browser, report) => {
    for (const [device, opts] of [['phone', { viewport: { width: 360, height: 740 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true, colorScheme: 'light' }], ['phone-landscape', { viewport: { width: 740, height: 360 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true, colorScheme: 'dark' }], ['desktop', { viewport: { width: 1366, height: 900 }, colorScheme: 'dark' }], ['desktop-wide', { viewport: { width: 1920, height: 1080 }, colorScheme: 'light' }]]) {
      if (device !== only) continue;
      const context = await browser.newContext(opts);
      await context.route('**/*', serve);
      await sockets(context);
      for (const [name, url] of [['browser', '/'], ['passwords', '/passwords'], ['files', '/files']]) {
        step(device + '/' + name);
        const page = await context.newPage();
        const errors = [];
        page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
        page.on('console', (m) => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
        await page.goto(ORIGIN + url);
        await page.waitForTimeout(700);
        const key = device + '/' + name;
        report[key] = { errors, layout: await overflow(page), bg: await page.evaluate(() => {
          const frame = document.querySelector('[data-page-root]');
          const painted = frame || document.body;
          const probe = document.createElement('div');
          probe.style.backgroundColor = frame ? 'var(--canvas)' : 'var(--bg, var(--color-surface-canvas))';
          painted.append(probe);
          const canvas = getComputedStyle(probe).backgroundColor;
          probe.remove();
          return [getComputedStyle(painted).backgroundColor, canvas];
        }) };
        // Apply D42 and the v3.2.14 ban on visible native inputs to the served routes.
        const nativeControls = page.locator('select, datalist, input:is([type="date"], [type="time"], '
          + '[type="datetime-local"], [type="month"], [type="week"], [type="color"], [type="number"], [type="file"])');
        const countNativeControls = () => nativeControls.evaluateAll(nodes => nodes.filter(node =>
          node.matches('select, datalist') || (node.checkVisibility({ visibilityProperty: true, opacityProperty: true })
            && getComputedStyle(node).clipPath !== 'inset(50%)')).length);
        report[key].nativeControls = await countNativeControls();
        if (name !== 'browser' && (device === 'phone' || device === 'desktop')) {
          report[key].keyboard = await standaloneKeyboard(page, name);
        }
        if (name === 'browser') {
          const start = await actualSizeStart(page);
          const pinnedLayout = await page.evaluate(() => ({
            barBottom: document.querySelector('#viewer-bar').getBoundingClientRect().bottom,
            screenTop: document.querySelector('#screen').getBoundingClientRect().top,
            handleHidden: document.querySelector('#bar-handle') ? document.querySelector('#bar-handle').hidden : true,
          }));
          if (device === 'phone') {
            const touch = await context.newCDPSession(page);
            {
              const target = page.locator('#control-more');
              const box = await target.boundingBox();
              const at = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
              await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [at] });
              await page.waitForFunction(() => {
                const tip = document.getElementById('tip');
                return tip && !tip.hidden && tip.textContent.trim() === 'More control actions';
              });
              const tipText = (await page.locator('#tip').textContent()).trim();
              await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
              report[key].holdLabel = [await target.getAttribute('aria-expanded'), tipText];
              await page.waitForFunction(() => document.getElementById('tip')?.hidden !== false);
              await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [at] });
              await touch.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: at.x - 12, y: at.y }] });
              await page.waitForTimeout(600);
              const tipHiddenAfterMove = await page.evaluate(() => document.getElementById('tip')?.hidden !== false);
              await touch.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x: Math.max(1, box.x - 20), y: at.y }] });
              await touch.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
              report[key].movedHold = [tipHiddenAfterMove, await target.getAttribute('aria-expanded')];
            }
            await touch.detach();
            report[key].viewerBar = [];
            for (const viewport of [opts.viewport, { width: 412, height: 800 }, { width: 720, height: 360 }]) {
              await page.setViewportSize(viewport);
              await page.waitForFunction(width => innerWidth === width, viewport.width);
              const bar = page.locator('#viewer-bar');
              await page.locator('#more-toggle').tap();
              {
                await page.waitForFunction(() => document.querySelector('#control-state').classList.contains('p-info'));
                const measured = await page.evaluate(() => ({
                  width: innerWidth, pinned: document.querySelector('#bar-pin').getAttribute('aria-pressed'),
                  tone: document.querySelector('#control-state').className,
                  groups: [...document.querySelectorAll('#more-menu .eyebrow')].map(heading => heading.textContent.trim()),
                  expanded: document.querySelector('#more-toggle').getAttribute('aria-expanded'),
                  switch: [...document.querySelectorAll('.utb-nav .utb-link')].map(part => part.textContent.trim()),
                }));
                report[key].viewerBar.push({ ...measured, layout: await overflow(page) });
              }
              await fixtureScreenshot(page, 'viewer-bar-' + viewport.width);
              await page.keyboard.press('Escape');
              await page.waitForFunction(() => document.querySelector('#more-menu')?.hidden === true);
            }
            await page.setViewportSize(opts.viewport);
          }
          await fitToScreen(page);
          await page.waitForFunction(width => document.querySelector('#screen canvas')?.width === width, FRAME_WIDTH);
          if (!opts.isMobile) {
            await page.locator('#more-toggle').click();
            await page.locator('#bar-pin').click();                   // explicitly unpin for the hidden-bar measurements
            if (opts.hasTouch) { await page.locator('#passwords-open').hover(); }
            else { await page.locator('#bar-handle').click(); }
            await page.waitForFunction(() => document.querySelector('#viewer-bar').hidden);
          }
          if (device === 'desktop') {
            const handle = page.locator('#bar-handle'), bar = page.locator('#viewer-bar');
            await page.mouse.move(1, 2);
            await page.mouse.move(opts.viewport.width - 2, 2, { steps: 12 });
            await handle.hover();
            const staysClosed = await bar.isHidden();
            await handle.click();
            const clickOpens = await bar.isVisible();
            await page.keyboard.press('Escape');
            const escapeCloses = await bar.isHidden();
            await handle.focus();
            await page.keyboard.press('Enter');
            const handleFocus = await page.evaluate(() => document.activeElement.id);
            await handle.click();
            const handleCloses = await bar.isHidden();
            report[key].desktopBar = { staysClosed, clickOpens, escapeCloses, handleFocus, handleCloses };
          }
          await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
          const before = await geometry(page);
          await fixtureScreenshot(page, device + '-viewer');
          const label = await page.locator('#agent-activity').textContent();
          const waiting = await page.locator('#agent-waiting').textContent();
          const agentNameCount = await page.locator('#control-state').evaluate(node =>
            node.textContent.split('Coordinator · Browser viewer (os #192)').length - 1);
          let after, files, menu, pwSearchChrome = null;
          {
            if (await page.locator('#viewer-bar').isHidden()) { await page.locator('#bar-handle').click(); }   // Passwords is in the bar
            await page.locator('#passwords-open').click();
            await page.locator('#pw-quick .panel-row').first().waitFor();
            pwSearchChrome = await page.evaluate(() => {
              const input = document.querySelector('#pw-q');
              const rulesFor = (pseudo) => {
                const matched = {};
                for (const sheet of document.styleSheets) {
                  let rules;
                  try { rules = sheet.cssRules; } catch { continue; }
                  for (const rule of rules) {
                    if (!rule.selectorText) continue;
                    for (const part of rule.selectorText.split(',')) {
                      const sel = part.trim();
                      if (!sel.endsWith(pseudo)) continue;
                      const host = sel.slice(0, -pseudo.length).trim();
                      if (host && input.matches(host)) {
                        matched.appearance = rule.style.getPropertyValue('appearance') || matched.appearance || '';
                        matched.webkitAppearance = rule.style.getPropertyValue('-webkit-appearance') || matched.webkitAppearance || '';
                        matched.display = rule.style.getPropertyValue('display') || matched.display || '';
                      }
                    }
                  }
                }
                return matched;
              };
              return {
                matchesFind: Boolean(input?.matches('.browser-find input[type="search"]')),
                hasRelQ: Boolean(input?.classList.contains('rel-q')),
                appearance: input ? getComputedStyle(input).appearance : '',
                cancel: input ? rulesFor('::-webkit-search-cancel-button') : null,
                decoration: input ? rulesFor('::-webkit-search-decoration') : null,
              };
            });
            after = await geometry(page);
            await fixtureScreenshot(page, device + '-passwords');
            await page.keyboard.press('Escape');
            await page.waitForFunction(() => document.querySelector('#drawer-layer').hidden);
            if (await page.locator('#viewer-bar').isHidden()) { await page.locator('#bar-handle').click(); }
            await page.waitForFunction(() => !document.querySelector('#viewer-bar').hidden);
            await page.locator('#more-toggle').click();
            menu = await page.locator('#more-menu').textContent();
            await page.locator('#files-open').click();
            await page.locator('#files-root #downloads [role="row"]').first().waitFor();
            files = await geometry(page);
            await page.keyboard.press('Escape');
            await page.waitForFunction(() => document.querySelector('#drawer-layer').hidden);
          }
          report[key].viewer = { start, before, after, files, label, waiting, menu, agentNameCount, pinnedLayout,
            pwSearchChrome, keyboard: await page.locator('#kbd-toggle').getAttribute('hidden') === null };
        }
        if (name === 'passwords') {
          await page.getByRole('tab', { name: /^Vault/ }).click();
          await page.locator('#accounts tbody tr a.t-h').first().click();
          await page.waitForTimeout(500);
          report[key + '/detail'] = { errors: errors.slice(), layout: await overflow(page) };
          await page.getByRole('button', { name: 'Edit details', exact: true }).click();
          const form = page.locator('#account-form');
          const signIn = form.getByRole('combobox', { name: 'Sign-in', exact: true });
          await signIn.press('ArrowDown');
          const list = form.getByRole('listbox', { name: 'Sign-in', exact: true });
          await list.getByRole('option', { selected: true }).waitFor();
          await page.keyboard.press('ArrowDown');
          await page.keyboard.press('Enter');
          await signIn.click();
          await page.keyboard.press('Escape');
          report[key + '/selects'] = { errors: errors.slice(), nativeControls: await countNativeControls(),
            value: await form.locator('input[name="auth"]').inputValue(),
            label: await signIn.locator('[data-t-sel-val]').textContent(),
            closed: await list.isHidden(), focused: await signIn.evaluate(node => node === document.activeElement) };
          await form.getByRole('button', { name: 'Cancel', exact: true }).click();
          await page.click('#import-open');
          await page.click('#removed-open');
          await page.locator('#accounts tbody tr label.cbx').first().click();
          await page.waitForTimeout(400);
          report[key + '/sections'] = { errors: errors.slice(), layout: await overflow(page),
            nativeControls: await countNativeControls() };
          await page.getByRole('tab', { name: /^Certificates/ }).click();
          await page.locator('#certificates-list section.panel').first().waitFor();
          await page.locator('#certificates-list').getByRole('button', { name: 'Show the full SHA-256', exact: true }).evaluate((node) => node.click());
          const textWide = await page.locator('#certificates-list .hd-l, #certificates-list .hd-r span, #certificates-list .panel-body span, #certificates-list code').evaluateAll((nodes) => {
            const width = document.documentElement.clientWidth;
            return nodes.filter((node) => { const range = document.createRange(); range.selectNodeContents(node);
              return range.getBoundingClientRect().right > width + 1; }).length;
          });
          report[key + '/certificates'] = { errors: errors.slice(), layout: await overflow(page), textWide };
        }
        await page.close();
      }
      await context.close();
    }
};
const parts = {
  async opening(browser, report) {
    report['first-landscape-more-mouse'] = await firstLandscapeMore(browser, false);
    report['first-landscape-more-touch'] = await firstLandscapeMore(browser, true);
    report['design-526'] = await viewerDesign526(browser);
    report['phone-fixes-526'] = await phoneFixes526(browser);
    report['overflow-audit'] = await overflowAudit(browser);
    report['hold-focus-526'] = await holdFocus526(browser);
  },
  phone: devicePages('phone'),
  'phone-landscape': devicePages('phone-landscape'),
  desktop: devicePages('desktop'),
  'desktop-wide': devicePages('desktop-wide'),
  async controls(browser, report) {
    // PoD#1/#3/#5: production DOM wiring with stubbed controller status/API answers.
    // The coordinator must wire these new status/refusal/request shapes to the real controller at integration.
    currentDoc = { ok: true, status, owner_has_control: false, waits: [] };
    const actions = [], desktopInput = [];
    overrideAnswer = (p, body) => {
      if (p === '/api/status') return currentDoc;
      if (p.startsWith('/api/control/')) {
        actions.push({ path: p, body });
        if (p === '/api/control/stop') currentDoc = { ok: true, owner_has_control: true,
          status: { control: { mode: 'stopped', epoch: 8, requests: [], presence: {} } } };
        return currentDoc;
      }
      return answer(p, body);
    };
    const controlsContext = await browser.newContext({ viewport: { width: 1366, height: 900 }, hasTouch: true });
    await controlsContext.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: ORIGIN });
    await controlsContext.route('**/*', serve);
    await sockets(controlsContext, () => currentDoc, desktopInput);
    const controls = await controlsContext.newPage(), controlsErrors = [];
    controls.on('pageerror', e => controlsErrors.push('pageerror: ' + e.message));
    await controls.goto(ORIGIN);
    await controls.waitForFunction(() => document.querySelector('#control-state').classList.contains('p-info'));
    await controls.locator('#more-toggle').focus();
    await controls.keyboard.press('Enter');
    const menuOpenFocus = await controls.evaluate(() => document.activeElement.id || document.activeElement.getAttribute('href') || '');
    await controls.keyboard.press('Tab');
    const menuTab = await controls.evaluate(() => document.activeElement.id || document.activeElement.getAttribute('href') || '');
    await controls.keyboard.press('Escape');
    const menuEscapeFocus = await controls.evaluate(() => document.activeElement.id);
    const noKeyboardTakeover = await controls.locator('#takeover-overlay').isHidden();
    await fitToScreen(controls);
    await controls.waitForFunction(width => document.querySelector('#screen canvas')?.width === width, FRAME_WIDTH);
    await controls.waitForTimeout(4200);
    const pinned = await controls.locator('#viewer-bar').isVisible();
    await controls.locator('#more-toggle').click();
    await controls.locator('#scale-toggle').click();
    const actual = (await controls.locator('#scale-toggle').textContent()).trim() === 'Fit to screen';
    const menuAfterFit = await controls.locator('#more-menu').isHidden();
    await controls.locator('#more-toggle').click();
    await controls.locator('#scale-toggle').click();
    const fitAgain = (await controls.locator('#scale-toggle').textContent()).trim() === 'Actual size';
    await controls.locator('#more-toggle').click();
    await controls.locator('#reconnect').click();
    await controls.waitForFunction(() => document.querySelector('#conn-state').textContent === 'connected');
    const menuAfterReconnect = await controls.locator('#more-menu').isHidden();
    const focusKept = await controls.evaluate(() => document.activeElement === document.querySelector('#screen canvas'));
    const onlyReadable = await controls.evaluate(() => {
      const body = document.body.cloneNode(true); body.querySelector('#details-drawer').remove();
      return !/term_0123456789|session_raw_fixture|orca_agent/.test(body.textContent);
    });
    let drawerBadge = null, copiedUsername = null, addForm = false;
    {
      await controls.locator('#passwords-open').click();
      await controls.locator('#pw-quick .panel-row').first().waitFor();
      drawerBadge = await controls.locator('#passwords-badge').textContent();
      await controls.locator('#pw-quick').getByRole('button', { name: 'Copy the username of ' + accounts[0].label, exact: true }).click();
      await controls.locator('#pw-quick button[data-copied][aria-label^="Copy the username of "]').waitFor();
      await controls.locator('#copy-status').filter({hasText: /^Copied$/}).waitFor();
      copiedUsername = await controls.evaluate(async () => await navigator.clipboard.readText());
      addForm = await controls.locator('#pw-needs a[href="/passwords/sign-ins"]').count() === 1
        && await controls.locator('#passwords-drawer a[href="/passwords/vault"]').count() === 1;
    }
    await controls.keyboard.press('Escape');
    const closeEsc = await controls.locator('#drawer-layer').isHidden();
    await controls.locator('#screen canvas').click();
    const overlayOpened = await controls.locator('#takeover-overlay').isVisible();
    await fixtureScreenshot(controls, 'desktop-takeover');
    await controls.evaluate(() => { window.confirm = () => { throw new Error('Stop must never confirm'); }; });
    const stopResponse = controls.waitForResponse(response =>
      new URL(response.url()).pathname === '/api/control/stop' && response.request().method() === 'POST');
    await controls.locator('#stop').click();
    await (await stopResponse).finished();
    await controls.waitForFunction(() => /Agents (?:stopped|· stopped)/.test(document.querySelector('#control-state').textContent) &&
      document.querySelector('#stop').disabled);
    const stopOnce = actions.filter(a => a.path === '/api/control/stop').length === 1;
    const overlayInput = desktopInput.length;
    const noAccidentalTakeover = !actions.some(a => a.path === '/api/control/takeover');
    await controls.locator('#screen canvas').click();
    const nextOwnedClick = desktopInput.some(e => e.type === 5 && e.bytes[1] === 1);
    await controls.locator('#more-toggle').click();
    await controls.keyboard.press('Escape');
    const menuAfterEsc = await controls.locator('#more-menu').isHidden();
    await controls.evaluate(() => { document.documentElement.requestFullscreen = async () => { window.fixtureFullscreen = true; }; });
    await controls.locator('#more-toggle').click();
    await controls.locator('#full-toggle').click();
    const menuAfterFullscreen = await controls.locator('#more-menu').isHidden() && await controls.evaluate(() => window.fixtureFullscreen);
    await controls.locator('#more-toggle').click();
    await controls.locator('#kbd-toggle').click();
    const menuAfterKeyboard = await controls.locator('#more-menu').isHidden() && await controls.locator('#kbd-bar').isVisible();
    let focusKeepsBar = false, unpinKept = false, alwaysVisibleBar = null, barFit = false, barFullScreen = false, stopFinalCount, stopFromPrompt;
    {
      await controls.locator('#more-toggle').click();
      await controls.locator('#bar-pin').click();  // unpin before checking keyboard focus, so pin cannot mask F3
      await controls.locator('#resume').focus();
      await controls.waitForTimeout(4200);
      focusKeepsBar = await controls.locator('#viewer-bar').isVisible() && await controls.locator('#resume').evaluate(node => document.activeElement === node);
      await controls.reload();
      await controls.waitForFunction(() => document.querySelector('#screen canvas')?.width > 50);
      unpinKept = await controls.locator('#bar-pin').getAttribute('aria-pressed') === 'false';
      if (await controls.locator('#viewer-bar').isHidden()) { await controls.locator('#bar-handle').click(); }
      await controls.locator('#more-toggle').click();
      await controls.locator('#scale-toggle').click();
      // The view choice is remembered (#526): the reload keeps Fit, chosen before it, and the menu toggle switches to Actual size.
      barFit = (await controls.locator('#scale-toggle').textContent()).trim() === 'Fit to screen';
      await controls.evaluate(() => { document.documentElement.requestFullscreen = async () => { window.fixtureFullscreen = true; }; });
      await controls.locator('#more-toggle').click();
      await controls.locator('#full-toggle').click();
      barFullScreen = await controls.evaluate(() => window.fixtureFullscreen === true);
      stopFinalCount = actions.filter(a => a.path === '/api/control/stop').length;
      currentDoc = { ok: true, status, owner_has_control: false, waits: [] };
      await controls.reload();
      await controls.waitForFunction(() => document.querySelector('#control-state').classList.contains('p-info'));
      // Look and click in one step: the bar also hides by itself after four seconds, and a late click would open it again.
      await controls.evaluate(() => { if (!document.querySelector('#viewer-bar').hidden) document.querySelector('#bar-handle').click(); });
      await controls.locator('#screen canvas').click();
      const collapsedInPrompt = await controls.locator('#viewer-bar').isHidden();
      const collapsedStop = controls.waitForResponse(response =>
        new URL(response.url()).pathname === '/api/control/stop' && response.request().method() === 'POST');
      await controls.locator('#takeover-stop').click();
      await (await collapsedStop).finished();
      stopFromPrompt = collapsedInPrompt && await controls.locator('#takeover-overlay').isHidden()
        && actions.filter(a => a.path === '/api/control/stop').length === stopFinalCount + 1;
    }
    report['viewer-controls'] = { errors: controlsErrors, pinned, actual, fitAgain, focusKept, onlyReadable, drawerBadge,
      copiedUsername, addForm, closeEsc, overlayOpened, stopOnce, stopFinalCount, noAccidentalTakeover, nextOwnedClick, desktopInput: overlayInput,
      menuAfterFit, menuAfterReconnect, menuAfterEsc, menuAfterFullscreen, menuAfterKeyboard, focusKeepsBar,
      unpinKept, alwaysVisibleBar, barFit, barFullScreen, menuOpenFocus, menuTab, menuEscapeFocus, noKeyboardTakeover, stopFromPrompt };
    await controlsContext.close();
  },
  async watch(browser, report) {
    report['watch-mouse'] = await watchWithMouse(browser);
    report['watch-touch'] = await watchWithTouch(browser);
    report['held-native-touch'] = await heldNativeTouchBoundaries(browser);
  },
  async requests(browser, report) {
    let refusal = null;
    const requestCalls = [], requestInput = [];
    const ownerDoc = () => ({ ok: true, owner_has_control: true, status: { control: {
      mode: 'owner', epoch: 9, presence: {}, activity: null, requests: requests.map(r => ({ ...r })) } }, waits: [] });
    currentDoc = ownerDoc();
    overrideAnswer = (p, body) => {
      if (p === '/api/status') return currentDoc;
      if (p === '/api/control/request') {
        requestCalls.push(body);
        if (refusal) return { ok: false, code: refusal };
        currentDoc = ownerDoc();
        currentDoc.status.control.requests = body.answer === 'later' ? [{ ...requests[0], state: 'deferred', resume_in_s: 60 }] : [];
        return currentDoc;
      }
      return answer(p, body);
    };
    const requestContext = await browser.newContext({ viewport: { width: 740, height: 360 }, hasTouch: true });
    await requestContext.route('**/*', serve);
    await sockets(requestContext, () => currentDoc, requestInput);
    const requestPage = await requestContext.newPage(), requestErrors = [], answers = [];
    requestPage.on('pageerror', e => requestErrors.push('pageerror: ' + e.message));
    for (const [answerWord, label] of [['let', 'Let it'], ['not_now', 'Not now'], ['later', 'In 1 minute']]) {
      currentDoc = ownerDoc();
      await requestPage.goto(ORIGIN);
      await requestPage.locator('#control-requests article').first().waitFor();   // the card is in place first
      await fitToScreen(requestPage);
      await requestPage.waitForFunction(width => document.querySelector('#screen canvas')?.width === width, FRAME_WIDTH);
      await requestPage.locator('#screen canvas').focus();
      await requestPage.waitForFunction(() => document.activeElement === document.querySelector('#screen canvas'));
      const before = await requestPage.evaluate(() => document.activeElement === document.querySelector('#screen canvas'));
      const card = requestPage.locator('#control-requests article').first();
      const text = await card.textContent();
      const n = requestCalls.length;
      await card.getByRole('button', { name: label, exact: true }).focus();
      await requestPage.keyboard.press('Enter');
      const noKeyboardAnswer = requestCalls.length === n;
      await card.getByRole('button', { name: label, exact: true }).click();
      await requestPage.waitForFunction(() =>
        document.querySelectorAll('#control-requests article').length === 0
        && document.activeElement === document.querySelector('#screen canvas'));
      const focus = await requestPage.evaluate(() => document.activeElement === document.querySelector('#screen canvas'));
      answers.push({ answer: answerWord, text, before, focus, noKeyboardAnswer, cards: await requestPage.locator('#control-requests article').count() });
      if (answerWord === 'later') {
        const initial = await requestPage.locator('#control-state').textContent();
        const spoken = await requestPage.locator('#control-announcement').textContent();
        await requestPage.evaluate(() => {
          window.spokenTicks = 0;
          window.spokenObserver = new MutationObserver(records => { window.spokenTicks += records.length; });
          window.spokenObserver.observe(document.querySelector('#control-announcement'), { childList: true, subtree: true, characterData: true });
        });
        await requestPage.waitForTimeout(2100);
        const later = await requestPage.locator('#control-state').textContent();
        answers.at(-1).countedLocally = initial.includes('Agents resume in 60 s for Coordinator') && /Agents resume in 5[7-9] s for Coordinator/.test(later);
        answers.at(-1).quietCountdown = spoken === await requestPage.locator('#control-announcement').textContent() &&
          await requestPage.evaluate(() => { window.spokenObserver.disconnect(); return window.spokenTicks === 0; });
        answers.at(-1).stateAnnouncement = spoken;
      }
    }
    const refusalTexts = {};
    for (const code of ['unknown_request', 'not_pending', 'invalid']) {
      refusal = code; currentDoc = ownerDoc(); await requestPage.goto(ORIGIN);
      await requestPage.locator('#control-requests article').first().getByRole('button', { name: 'Let it', exact: true }).click();
      await requestPage.waitForFunction(() => (document.querySelector('#banner')?.textContent || '').trim().length > 0);
      refusalTexts[code] = await requestPage.locator('#banner').textContent();
    }
    report['viewer-requests'] = { errors: requestErrors, answers, requestCalls, refusalTexts, desktopInput: requestInput.length };
    await requestContext.close();
  },
  async layering(browser, report) {
    // UI review F1/F2: realistic owner mode, one pending request, the variable-height bar
    // pinned, then More and a drawer. Hit testing must reach every menu item and emergency action.
    for (const [device, viewport, touch] of [['phone', { width: 360, height: 740 }, true],
      ['phone-landscape', { width: 740, height: 360 }, true], ['desktop', { width: 1366, height: 900 }, false]]) {
      const context = await browser.newContext({ viewport, hasTouch: touch });
      const calls = [], input = [], errors = [];
      const owner = () => ({ ok: true, owner_has_control: true, waits: [], status: { control: {
        mode: 'owner', epoch: 11, presence: { held: true }, activity: null, waiting: [], requests: [{ ...requests[0] }] } } });
      currentDoc = owner();
      overrideAnswer = (p, body) => {
        if (p === '/api/status') return currentDoc;
        if (p.startsWith('/api/control/')) {
          calls.push({ path: p, body });
          if (p === '/api/control/request') currentDoc.status.control.requests = [];
          if (p === '/api/control/stop') currentDoc.status.control.mode = 'stopped';
          if (p === '/api/control/takeover') currentDoc = { ok: true, owner_has_control: true, waits: [], status: { control: {
            mode: 'owner', epoch: currentDoc.status.control.epoch + 1, presence: {}, requests: [], waiting: [] } } };
          return currentDoc;
        }
        return answer(p, body);
      };
      await context.route('**/*', serve); await sockets(context, () => currentDoc, input);
      const page = await context.newPage(); page.on('pageerror', e => errors.push(e.message));
      await page.goto(ORIGIN);
      const drawerSel = '#passwords-drawer';
      const openLayerDrawer = async () => {
          await page.locator('#passwords-open').click();
          await page.locator('#pw-quick .panel-row').first().waitFor();
      };
      await page.locator('#control-requests article').first().waitFor();   // the card is in place first
      await fitToScreen(page);
      await page.waitForFunction(width => document.querySelector('#screen canvas')?.width === width, FRAME_WIDTH);
      await page.locator('#more-toggle').click();
      const menuHits = await page.locator('#more-menu button:visible').evaluateAll(nodes => nodes.map(node => {
        const r = node.getBoundingClientRect(), hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return { item: node.id || node.getAttribute('href'), hit: hit?.id || hit?.tagName, reached: node === hit || node.contains(hit) };
      }));
      const requestBelowBar = await page.evaluate(() => document.querySelector('#control-requests').getBoundingClientRect().top >
        document.querySelector('#viewer-bar').getBoundingClientRect().bottom);
      await fixtureScreenshot(page, device + '-menu-request');
      await page.keyboard.press('Escape');
      await openLayerDrawer();
      const dialog = await page.locator(drawerSel).evaluate(node => ({ role: node.getAttribute('role'),
        modal: node.getAttribute('aria-modal'), owns: node.getAttribute('aria-owns'),
        backgroundInert: ['screen-wrap', 'kbd-input', 'kbd-bar'].every(id => document.getElementById(id).inert || document.getElementById(id).closest('[inert]') !== null),
        actionsActive: !document.querySelector('#viewer-bar').inert && !document.querySelector('#control-requests').inert }));
      await page.locator('#screen canvas').evaluate(node => node.focus());
      const backgroundCannotFocus = await page.locator(drawerSel).evaluate(node => node.contains(document.activeElement));
      const hits = await page.evaluate(sel => {
        const nodes = [document.querySelector('#stop'), ...document.querySelectorAll('#control-requests button'),
          document.querySelector(sel + ' [data-drawer-close]')];
        return nodes.map(node => { const r = node.getBoundingClientRect(), hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
          return { item: node.id || node.textContent, hit: hit?.id || hit?.textContent, reached: hit === node || node.contains(hit) }; });
      }, drawerSel);
      await fixtureScreenshot(page, device + '-request-drawer');
      await page.locator('#control-requests').getByRole('button', { name: 'Not now', exact: true }).click();
      await page.waitForFunction(() => document.querySelector('#control-requests').hidden);
      const answeredOnce = calls.filter(c => c.path === '/api/control/request').length === 1;
      await page.locator('#stop').click();
      await page.waitForFunction(() => /Agents (?:stopped|· stopped)/.test(document.querySelector('#control-state').textContent));
      const stoppedOnce = calls.filter(c => c.path === '/api/control/stop').length === 1;
      const drawerStayed = await page.locator(drawerSel).isVisible();
      await page.locator(drawerSel + ' [data-drawer-close]').click();
      const restored = await page.evaluate(() => !document.querySelector('#screen-wrap').inert && !document.querySelector('#screen-wrap').closest('[inert]') &&
        document.activeElement === document.querySelector('#screen canvas'));
      report[device + '/layering'] = { errors, menuHits, hits, requestBelowBar, dialog, backgroundCannotFocus,
        answeredOnce, stoppedOnce, drawerStayed, restored, desktopInput: input.length };

      currentDoc = { ok: true, owner_has_control: false, waits: [], status: { ...status, control: { ...status.control,
        waiting: [...status.control.waiting, { who: 'Fixer · Fixture task (os #192)', purpose: 'checking another fixture', place: 2 }] } } };
      await page.goto(ORIGIN);
      await fitToScreen(page);
      await page.waitForFunction(width => document.querySelector('#screen canvas')?.width === width, FRAME_WIDTH);
      if (touch) {
        await page.locator('#screen canvas').click();
        await page.locator('#takeover-overlay').waitFor();
        const heading = await page.locator('#takeover-title').evaluate(node => {
          const r = node.getBoundingClientRect(), bar = document.querySelector('#viewer-bar').getBoundingClientRect();
          const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
          return { top: r.top, barBottom: bar.bottom, hit: hit?.id, visible: r.top > bar.bottom && hit === node };
        });
        await fixtureScreenshot(page, device + '-takeover-two-waiters');
        report[device + '/layering'].heading = heading;
        await page.locator('#takeover-cancel').click();
      }
      await openLayerDrawer();
      await page.locator('#takeover').click();
      const takeClosesDrawer = await page.evaluate(() => document.querySelector('#drawer-layer').hidden &&
        !document.querySelector('#screen-wrap').inert && !document.querySelector('#screen-wrap').closest('[inert]') && !document.querySelector('#takeover-overlay').hidden &&
        document.activeElement === document.querySelector('#screen canvas'));
      await page.locator('#takeover-confirm').click();
      await page.waitForFunction(() => /^You (?:have|hold) control/.test(document.querySelector('#control-state').textContent));
      report[device + '/layering'].takeClosesDrawer = takeClosesDrawer;
      report[device + '/layering'].tookControl = calls.filter(c => c.path === '/api/control/takeover' && c.body.confirm === true).length === 1;
      if (touch) {
        await openLayerDrawer();
        await page.locator('#more-toggle').click();
        await page.locator('#kbd-toggle').click();
        report[device + '/layering'].keyboardClosesDrawer = await page.evaluate(() => document.querySelector('#drawer-layer').hidden &&
          !document.querySelector('#kbd-input').inert && !document.querySelector('#kbd-bar').hidden &&
          document.activeElement === document.querySelector('#kbd-input'));
      }
      await context.close();
    }
  },
  async vault(browser, report) {
    // B9: the reviewer's Confirm -> automatic refresh -> Reveal/Copy comparison, through the real page.
    let confirmed = false;
    const valueRequests = [];
    const fixture = answer('/api/pm/proposal');
    overrideAnswer = (p, body) => {
      if (p === '/api/pm/tree') return { ok: true, tree: { ...tree, proposals: confirmed ? [] : [proposal],
        accounts: accounts.map((a) => confirmed && a.id === accounts[0].id ? { ...a, revision: 4, default: proposal.new_entry,
          history: a.history.map((e) => ({ ...e, default: e.id === proposal.new_entry })),
          sync: { ...a.sync, last: { outcome: 'updated', changed: { password: true } } } } : a) } };
      if (p === '/api/pm/pending') return { ok: true, proposals: confirmed ? 0 : 1 };
      if (p === '/api/pm/confirm') { confirmed = true; return { ok: true, result: { state: 'applied', revision: 4 } }; }
      if (p === '/api/pm/value') {
        const effective = body.entry || (confirmed ? proposal.new_entry : proposal.old_entry);
        valueRequests.push(effective);
        return { ok: true, value: effective === proposal.old_entry ? fixture.old.value : fixture.new.value };
      }
      return answer(p, body);
    };
    const context = await browser.newContext({ viewport: { width: 360, height: 740 } });
    await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: ORIGIN });
    await context.route('**/*', serve);
    await sockets(context);
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
    await page.goto(ORIGIN + '/passwords/vault');
    await page.locator('#accounts tbody tr a.t-h').first().click();
    await page.getByRole('tab', { name: /^Default/ }).click();
    const refreshed = page.waitForResponse((r) => r.url().endsWith('/api/pm/tree'));
    await page.locator('#proposal-cards').getByRole('button', { name: /^Confirm the Default change/ }).click();
    await refreshed; await page.waitForTimeout(50);
    await page.getByRole('tab', { name: /^Vault/ }).click();
    await page.locator('#detail').getByRole('button', { name: 'Reveal the Default password of ' + accounts[0].label, exact: true }).click();
    await page.locator('#reveal-default code').waitFor({ state: 'visible' });
    const revealCopy = page.locator('#reveal-default').getByRole('button', {name: /^Copy .*password/i});
    const revealName = await revealCopy.getAttribute('aria-label');
    const revealNamesAccount = revealName.includes(accounts[0].label)
      && !revealName.includes(await page.locator('#reveal-default code').textContent());
    await page.locator('#detail').getByRole('button', { name: 'Copy the Default password of ' + accounts[0].label, exact: true }).click();
    await page.locator('#detail button[data-copied][aria-label^="Copy the Default password of "]').waitFor();
    await page.locator('#copy-status').filter({hasText: /^Copied$/}).waitFor();
    const historyLabels = await page.locator('#detail section.drw-sec').filter({ has: page.locator('h3', { hasText: /^Passwords$/ }) }).locator('.data-row .badge').allTextContents();
    report['after-confirm'] = { errors, entriesCurrent: valueRequests.length === 2 && valueRequests.every((e) => e === proposal.new_entry),
      revealNamesAccount,
      equalValues: await page.evaluate(async () => await navigator.clipboard.readText() === document.querySelector('#reveal-default code').textContent),
      historyLabels, historyCurrent: historyLabels[0] === 'History' && historyLabels[1] === 'Default',
      syncCurrent: (await page.locator('#detail section.drw-sec').filter({ has: page.locator('h3', { hasText: /^Sync to Infisical$/ }) }).textContent()).includes('changed: password') };
    await context.close();
    // B12: the reviewer's metadata conflict/Refresh case, followed by the explicit recovery and a successful save.
    let current = { ...accounts[0] }, firstWrite = true, applied = false;
    const revisions = [];
    overrideAnswer = (p, body) => {
      if (p === '/api/pm/tree') return { ok: true, tree: { ...tree, accounts: [current], proposals: [] } };
      if (p === '/api/pm/pending') return { ok: true, proposals: 0 };
      if (p === '/api/pm/write') {
        if (firstWrite) { firstWrite = false; current = { ...current, revision: 9, username: 'current-user' }; }
        revisions.push(body.expected_version);
        if (body.expected_version !== current.revision) return { ok: false, code: 'conflict' };
        current = { ...current, ...body.changes, revision: 10 }; applied = true;
        return { ok: true, result: { changed: true } };
      }
      return answer(p, body);
    };
    const recoveryContext = await browser.newContext({ viewport: { width: 360, height: 740 } });
    await recoveryContext.route('**/*', serve);
    await sockets(recoveryContext);
    const recoveryPage = await recoveryContext.newPage();
    const recoveryErrors = [];
    recoveryPage.on('pageerror', (e) => recoveryErrors.push('pageerror: ' + e.message));
    await recoveryPage.goto(ORIGIN + '/passwords/vault');
    await recoveryPage.locator('#accounts tbody tr a.t-h').first().click();
    await recoveryPage.getByRole('button', { name: 'Edit details', exact: true }).click();
    await recoveryPage.getByRole('textbox', { name: 'Label', exact: true }).fill('Retained label draft');
    await recoveryPage.locator('#account-form').getByRole('button', { name: 'Save', exact: true }).click();
    await recoveryPage.waitForFunction(() => document.querySelector('#outcome').textContent.includes('changed'));
    await recoveryPage.locator('#refresh').click();
    await recoveryPage.waitForFunction(() => document.querySelector('#detail-stale')?.textContent.includes('stale'));
    const reload = recoveryPage.locator('#outcome').getByRole('button', { name: 'Reload and reapply', exact: true });
    const recovery = { errors: recoveryErrors, available: await reload.count() === 1, noAutoWrite: false, draftKept: false,
      reviewedRevision: false, applied: false, concurrentFieldKept: false, revisions };
    if (recovery.available) {
      await reload.click();
      await recoveryPage.waitForFunction(() => document.querySelector('#outcome').textContent.includes('revision 9'));
      recovery.noAutoWrite = revisions.length === 1;
      recovery.reviewedRevision = true;
      recovery.draftKept = await recoveryPage.getByRole('textbox', { name: 'Label', exact: true }).inputValue() === 'Retained label draft';
      await recoveryPage.locator('#account-form').getByRole('button', { name: 'Save', exact: true }).click();
      await recoveryPage.waitForFunction(() => document.querySelector('#outcome').textContent.includes('Saved'));
      recovery.applied = applied;
      recovery.concurrentFieldKept = current.username === 'current-user';
    }
    report['after-conflict'] = recovery;
    await recoveryContext.close();
    // The pending sign-in card on renovation Passwords (om-passwords.js: #waits-list article.wait-card) uses the
    // carried kit tokens (--surface, --heading, --muted) at 1440 and 412, with no legacy .pm-wait-card markup.
    overrideAnswer = null;
    for (const width of [1440, 412]) {
      const pendingContext = await browser.newContext({ viewport: { width, height: 900 }, hasTouch: width === 412 });
      await pendingContext.route('**/*', serve);
      // The socket's status document carries the same wait the REST answer does, so a push never empties the list mid-test.
      await sockets(pendingContext, () => ({ type: 'status', status, owner_has_control: false, waits: (answer('/api/auth/waits') || {}).waits }));
      const pendingPage = await pendingContext.newPage();
      const pendingErrors = [];
      pendingPage.on('pageerror', (e) => pendingErrors.push('pageerror: ' + e.message));
      await pendingPage.goto(ORIGIN + '/passwords');
      await pendingPage.locator('#waits-list article.wait-card').first().waitFor();
      report['pending-sign-in-card-' + width] = { errors: pendingErrors, ...(await pendingPage.evaluate(() => {
        const probe = (prop, value) => {
          const el = document.createElement('div');
          el.style[prop] = value;
          document.body.append(el);
          const got = getComputedStyle(el)[prop];
          el.remove();
          return got;
        };
        const card = document.querySelector('#waits-list article.wait-card');
        const top = card.querySelector('.wait-card-top');
        const title = card.querySelector('.wait-card-title');
        const meta = card.querySelector('.wait-card-meta');
        return {
          legacyCount: document.querySelectorAll('.pm-wait-card').length,
          topText: top.textContent.trim(),
          titleText: title.textContent.trim(),
          cardBg: getComputedStyle(card).backgroundColor,
          expectedSurface: probe('backgroundColor', 'var(--surface)'),
          titleColor: getComputedStyle(title).color,
          expectedHeading: probe('color', 'var(--heading)'),
          metaColor: getComputedStyle(meta).color,
          expectedMuted: probe('color', 'var(--muted)'),
        };
      })) };
      await pendingContext.close();
    }
  },
};
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, headless: true });
  const report = new Proxy({}, { set(target, key, value) { target[key] = value; step(key + ' done'); return true; } });
  try {
    for (const name of process.argv.slice(2)) {
      step('part ' + name);
      await parts[name](browser, report);
    }
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(report, null, 1));
})().catch((e) => { console.error(e); process.exit(1); });
"""
#: noVNC refuses the WebSocket Playwright's routeWebSocket hands it (the harness has no desktop server); the viewer
#: before PES #149 raises the same in this harness.
HARNESS_ERRORS = ()


def chromium_reason():
    if not (CHROMIUM.exists() and shutil.which('node') and node_major() >= 24):
        return None, 'needs Chromium (%s) and node 24 or newer' % CHROMIUM
    return engine_modules()


PHONE_BACK_DRIVER = LAYOUT_FIXTURES + r"""
const assert = require('node:assert/strict');
const http = require('node:http');
const phonePNG = 'iVBORw0KGgoAAAANSUhEUgAAAAgAAAAMCAIAAADQ/GvKAAAAEklEQVR4nGPQdonEihhGJdARAORxSwEr9tuxAAAAAElFTkSuQmCC';
let origin, still, closeReceived;
const closeReceipt = new Promise(resolve => { closeReceived = resolve; });

// Use a loopback HTTP fixture so Chromium can deliver the keepalive after the document has gone away.
// A Playwright route tied to the departing document can miss that request.
const server = http.createServer(async (request, response) => {
  const fulfill = ({ status = 200, contentType = 'text/plain', headers = {}, body = '' }) => {
    response.writeHead(status, { 'Content-Type': contentType, ...headers });
    response.end(body);
  };
  if (request.url === '/before') {
    return fulfill({ contentType: 'text/html', headers: { 'Set-Cookie': 'fixture-phone=owner; Path=/; HttpOnly; SameSite=Strict' },
      body: '<!doctype html><a href="/phone/dev-phone">Phone</a>' });
  }
  let doc;
  if (request.url === '/api/phone' && request.method === 'POST') {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = Buffer.concat(chunks);
    doc = JSON.parse(body);
    const authorized = request.headers['x-om-csrf'] === 'CSRF-TOKEN-1'
      && request.headers.origin === origin && request.headers.cookie === 'fixture-phone=owner';
    const answer = (value, status = 200) => fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) });
    if (!authorized) return answer({ ok: false }, 403);
    if (doc.action === 'list') return answer({ ok: true, phones: [{ name: 'dev phone', platform: 'Android 15' }] });
    if (doc.action === 'frame') {
      if (doc.refresh) still = { view: doc.view, lifetime: doc.lifetime };
      return answer({ ok: true, mode: 'agents', control_version: 1, status: 'ready',
        frame: { data: phonePNG, width: 8, height: 12, epoch: 2 } });
    }
    if (doc.action === 'close' && still?.view === doc.view && doc.lifetime > still.lifetime) {
      closeReceived({ doc, from: still.lifetime, bytes: body.length });
      still = null;
      return answer({ ok: true, done: true });
    }
    return answer({ ok: false }, 409);
  }
  return serve({ request: () => ({ url: () => origin + request.url, postDataJSON: () => doc }), fulfill });
});

(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  origin = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM });
  try {
    const context = await browser.newContext();
    await context.addInitScript(() => {
      const fetch = window.fetch;
      window.fetch = function (url, init) {
        const path = url instanceof Request ? new URL(url.url).pathname : url;
        if (path === '/api/phone' && JSON.parse(init?.body ?? '{}').action === 'close') {
          sessionStorage.setItem('phone-close-keepalive', String(new Request(url, init).keepalive));
        }
        return fetch.call(window, url, init);
      };
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    await page.goto(origin + '/before');
    await page.getByRole('link', { name: 'Phone' }).click();
    await page.waitForFunction(() => document.querySelector('.phone-frame')?.naturalWidth === 8);
    assert.match(still?.view, /^[0-9a-f]{32}$/);
    await page.goBack();
    const closed = await Promise.race([closeReceipt, new Promise((_, reject) => {
      AbortSignal.timeout(5000).addEventListener('abort', () => reject(new Error('Back sent no authenticated close')));
    })]);
    assert.equal(page.url(), origin + '/before');
    assert.equal(await page.evaluate(() => sessionStorage.getItem('phone-close-keepalive')), 'true');
    assert.equal(still, null);
    assert.deepEqual(Object.keys(closed.doc).sort(), ['action', 'lifetime', 'view']);
    assert.equal(closed.doc.lifetime, closed.from + 1);
    assert.ok(closed.bytes < 128);
  } finally {
    await browser.close();
    server.close();
  }
})().catch(error => { console.error(error); process.exit(1); });
"""


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class PhoneBackChromiumTests(unittest.TestCase):
    def test_back_delivers_the_authenticated_close_for_the_selected_still(self):
        with tempfile.TemporaryDirectory(prefix='om-phone-back-') as directory:
            pages = pathlib.Path(directory) / 'pages'
            stage_chromium_pages(pages, instances.MAIN)
            driver = pathlib.Path(directory) / 'driver.js'
            driver.write_text(PHONE_BACK_DRIVER)
            result = subprocess.run(['node', str(driver)], capture_output=True, text=True, timeout=30, cwd=directory,
                                    env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': directory,
                                         'MODULES': str(chromium_reason()[0]), 'CHROMIUM': str(CHROMIUM),
                                         'UI': str(UI), 'PAGES_DIR': str(pages)})
        self.assertEqual(result.returncode, 0, result.stderr)


# These functions are injected into the page along with each layout audit, so
# Playwright can serialize the audit as a self-contained browser callback.
LAYOUT_GEOMETRY = r"""
    const say = el => el.tagName.toLowerCase() + (typeof el.className === 'string' && el.className.trim()
        ? '.' + el.className.trim().split(/\s+/).join('.') : '') + ' "' + (el.innerText || el.textContent || '')
        .replace(/\s+/g, ' ').trim().slice(0, 70) + '"';
    const shown = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    const inFlow = el => shown(el) && !['absolute', 'fixed'].includes(getComputedStyle(el).position);
    const children = el => [...el.children].filter(inFlow)
        .map(child => [child, child.getBoundingClientRect()]).filter(([, r]) => r.width > 0 && r.height > 0);
    const overlap = (a, b) => [Math.min(a.right, b.right) - Math.max(a.left, b.left),
        Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top)];
"""


#: Browsers one class runs at the same time: six together passed the 8 GiB a test worker may use.
LAYOUT_BROWSERS = 4
#: The parts of LAYOUT_DRIVER, grouped so the rows take about equally long.
LAYOUT_PARTS = (('opening',), ('phone', 'phone-landscape'), ('desktop', 'desktop-wide', 'vault'),
                ('controls', 'requests'), ('watch', 'layering'))


def run_layout_parts(driver, names, env, timeout=240):
    """One driver process for these parts: its report. A failure or timeout says which steps the driver had reached."""
    try:
        p = subprocess.run(['node', str(driver), *names], capture_output=True, text=True, timeout=timeout,
                           cwd=driver.parent, env=env)
    except subprocess.TimeoutExpired as error:
        steps = (error.stderr or b'').decode(errors='replace').splitlines()[-5:]
        raise AssertionError(f'layout parts {", ".join(names)} did not finish in {timeout} s; last steps:\n'
                             + ('\n'.join(steps) or '(none: the browser did not start)')) from None
    if p.returncode != 0:
        raise AssertionError(f'layout parts {", ".join(names)} failed:\n' + p.stderr[-3000:])
    return json.loads(p.stdout)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class LayoutPartsTests(unittest.TestCase):
    """How the layout driver is split and what a failed part says (#1319); no browser starts."""

    def test_every_driver_part_runs_exactly_once(self):
        with tempfile.TemporaryDirectory() as d:
            script = pathlib.Path(d) / 'parts.js'
            source = LAYOUT_DRIVER.replace("require(path.join(process.env.MODULES, 'playwright-core'))", '{}')
            script.write_text(source[:source.rindex('(async () => {')] + 'console.log(JSON.stringify(Object.keys(parts)));')
            p = subprocess.run(['node', str(script)], capture_output=True, text=True, timeout=60,
                               env={'PATH': os.environ.get('PATH', '/usr/bin'), 'UI': str(UI)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertCountEqual([name for row in ChromiumLayoutTests.parts for name in row],
                              json.loads(p.stdout))

    def test_a_timeout_and_a_failure_name_the_step_they_reached(self):
        with tempfile.TemporaryDirectory() as d:
            driver = pathlib.Path(d) / 'driver.js'
            for end, words in (('setInterval(() => {}, 1000)', 'did not finish in 2 s'), ('process.exit(1)', 'failed')):
                with self.subTest(words):
                    driver.write_text(f"require('fs').writeSync(2, 'step 0.1 s: phone/passwords\\n'); {end};")
                    with self.assertRaisesRegex(AssertionError, rf'(?s)layout parts phone {words}.*step 0\.1 s: phone/passwords'):
                        run_layout_parts(driver, ('phone',), {'PATH': os.environ.get('PATH', '/usr/bin')}, timeout=2)


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChromiumLayoutTests(unittest.TestCase):
    """The three pages in the system Chromium, every request answered in the test (no network): at 360 by 740 (a phone,
    touch, light preference) and 1366 by 900 (a desktop, dark preference), with long labels, a pending proposal, the
    account view, the import and removed sections and a selection open: no element runs past the screen's width, no
    script fails, and the page is the theme's canvas whatever the device prefers. Real devices still decide fit, touch,
    the on-screen keyboard and the clipboard (docs/browser/BROWSER-UI.md)."""
    #: One browser process per row, LAYOUT_BROWSERS at a time.
    parts = LAYOUT_PARTS

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix='om-ui-layout-') as d:
            instance = instances.get(getattr(cls, 'instance', 'main'))
            cls.framebuffer = (1920, 1080)
            pages = pathlib.Path(d) / 'pages'
            stage_chromium_pages(pages, instance)
            driver = pathlib.Path(d) / 'driver.js'
            driver.write_text(LAYOUT_DRIVER)
            env = {'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                   'UI': str(UI), 'CHROMIUM': str(CHROMIUM),
                   'PAGES_DIR': str(pages), 'INSTANCE_TITLE': instance.title,
                   'UI_ORIGIN': 'https://' + instance.private_name,
                   'FRAME_WIDTH': str(cls.framebuffer[0]), 'FRAME_HEIGHT': str(cls.framebuffer[1]),
                   **({'OM_BROWSER_UI_SCREENSHOTS': os.environ['OM_BROWSER_UI_SCREENSHOTS']}
                      if os.environ.get('OM_BROWSER_UI_SCREENSHOTS') else {})}
            with ThreadPoolExecutor(LAYOUT_BROWSERS) as pool:
                reports = list(pool.map(lambda names: run_layout_parts(driver, names, env), cls.parts))
        cls.report = {}
        for report in reports:
            if repeated := cls.report.keys() & report.keys():
                raise AssertionError(f'two layout parts reported the same check: {sorted(repeated)}')
            cls.report.update(report)
        if os.environ.get('OM_BROWSER_UI_SCREENSHOTS'):
            (pathlib.Path(os.environ['OM_BROWSER_UI_SCREENSHOTS']) / 'layout-report.json').write_text(
                json.dumps(cls.report, indent=2) + '\n')

    def test_pending_sign_in_wait_card_uses_kit_surface_and_heading_tokens(self):
        """The pending sign-in card on renovation Passwords uses the kit .wait-card surface, heading and muted tokens
        at 1440 and 412, with no legacy .pm-wait-card markup."""
        for width in ('1440', '412'):
            with self.subTest(width=width):
                found = self.report['pending-sign-in-card-' + width]
                self.assertEqual(found['errors'], [])
                self.assertEqual(found['legacyCount'], 0)
                self.assertIn('Example · Code', found['topText'])
                self.assertIn('Example', found['titleText'])
                self.assertEqual(found['cardBg'], found['expectedSurface'])
                self.assertEqual(found['titleColor'], found['expectedHeading'])
                self.assertEqual(found['metaColor'], found['expectedMuted'])

    def test_first_more_click_and_tap_in_landscape_open_while_control_refresh_is_held(self):
        for kind in ('mouse', 'touch'):
            result = self.report['first-landscape-more-' + kind]
            with self.subTest(kind=kind):
                self.assertTrue(result['startedOnBar'], result)
                self.assertTrue(result['opened'], result)
                self.assertTrue(result['stillUnderPress'], result)
                self.assertTrue(result['focused'], result)
                self.assertTrue(result['checking'], result)

    def test_frozen_design_fit_primary_frame_keys_tooltip_phone_and_copyable_ids(self):
        """#526, the design of record (artifact version 9): Fit by default and never larger than actual, a remembered
        Actual size, one primary action, the mode frame, the return key, the pointer tooltip, the Phone view and IDs as
        copyable inline code. Mocked: real Chromium and production noVNC against a fixture desktop."""
        view = self.report['design-526']
        self.assertEqual(view['errors'], [])
        fit = view['fit']
        self.assertEqual(fit['label'], 'Actual size', 'Fit is the default, so the toggle offers Actual size')
        # One sizing rule: min(100%, the width that fits, the height that fits); a widescreen never enlarges it.
        scale = min(1, fit['screen'][0] / fit['width'], fit['screen'][1] / fit['height'])
        self.assertAlmostEqual(fit['cssWidth'], fit['width'] * scale, delta=2)
        self.assertEqual(fit['width'], view['framebuffer'])
        if view['framebuffer'] <= fit['screen'][0]:
            self.assertEqual(fit['cssWidth'], fit['width'], 'a desktop that fits is shown at 100%')
        self.assertTrue(fit['horizontallyCentred'])
        self.assertTrue(fit['verticallyCentred'])
        self.assertEqual(view['remembered']['label'], 'Fit to screen', 'Actual size is remembered across a reload')
        self.assertEqual(view['primary'], {'takeover': True, 'resume': False})
        self.assertEqual(view['frame'], 'watch', 'watching: the neutral mode frame')
        self.assertEqual(view['enter'], ['Enter', None])
        tip = view['tip']
        self.assertFalse(tip['hidden'])
        self.assertEqual(tip['text'], tip['name'])
        self.assertFalse(tip['underPointer'])
        self.assertEqual(tip['offset'], 12)
        self.assertTrue(tip['onScreen'])
        self.assertTrue(view['tipHidden'])
        if getattr(self, 'instance', 'main') == 'main':
            self.assertEqual(view['phoneOpen']['visible'], True)
            self.assertEqual(view['phoneOpen']['current'], 'Phone')
            self.assertFalse(view['phoneOpen']['desktop'])
            self.assertEqual(view['phoneOpen']['selected'], 'dev phone')
            self.assertTrue(view['phoneOpen']['frameLoaded'])
            self.assertEqual(view['phoneEmpty'], 'No phone connected')
        self.assertTrue(view['phoneClosed'])
        self.assertTrue(view['stayed'], 'Back returns to the Browser document')
        self.assertEqual(view['copied'], view['chipText'])
        self.assertTrue(view['drawerOpen'], 'copying an ID never triggers its row or closes the drawer')
        self.assertEqual(view['drawerAnnouncement'], ['Copied'])
        self.assertEqual(view['statusAfterClose'], 1)
        self.assertTrue(view['focusable'])
        self.assertEqual(view['narrow'], {'1024': [], '1199': []}, 'no bar control past the right edge of a narrow desktop')

    def test_hold_control_by_keyboard_through_the_toggle_and_a_pointer_hold_keeps_the_screen(self):
        # Review a6 F1/F2: Enter on the ▾ opens the popover with Hold focused, Enter holds and returns to the ▾; a
        # pointer Hold leaves focus on the remote screen, so the next Space reaches the page, not the popover.
        view = self.report['hold-focus-526']
        self.assertEqual(view['errors'], [])
        self.assertEqual((view['keyOpen']['popOpen'], view['keyOpen']['id']), (True, 'hold-menu'))
        self.assertEqual((view['keyHold']['popOpen'], view['keyHold']['id']), (False, 'control-more'))
        self.assertTrue(view['pointerOpen']['popOpen'])
        self.assertFalse(view['pointerHold']['popOpen'])
        self.assertTrue(view['pointerHold']['inScreen'], view['pointerHold'])

    def test_phone_bar_survives_esc_double_tap_stays_in_control_and_phone_view_blocks_keys(self):
        """#526 review findings: Esc never hides the always-pinned phone bar, the second tap of a double tap on Take
        control never lands on Resume agents, and the Phone view closes the key row and keeps keys from the desktop."""
        view = self.report['phone-fixes-526']
        self.assertEqual(view['errors'], [])
        self.assertEqual(view['escape'], {'bar': True, 'stop': True})
        self.assertEqual(view['doubleTap']['calls'], ['/api/control/takeover'], 'no resume from the second tap')
        self.assertEqual(view['doubleTap']['control'], 'owner')
        if getattr(self, 'instance', 'main') == 'main':
            self.assertEqual(view['phone'], {'desktop': 0, 'inputs': 0})

    def test_no_text_overflows_or_overlaps_at_five_widths(self):
        """The Director's rule for #526 and #530: at 360, 412, 768, 1366 and 2560 px, watching and with More open, no
        bar, More or key-row control lets its text overflow (unless it ends in an ellipsis with a tooltip), and no two
        siblings in a row overlap. Mocked: real Chromium with the production CSP."""
        audit = dict(self.report['overflow-audit'])
        self.assertEqual(audit.pop('errors'), [])
        self.assertEqual(sorted(audit, key=int), ['360', '412', '768', '1366', '2560'])
        for width, views in audit.items():
            for state, found in views.items():
                with self.subTest(width=width, state=state):
                    self.assertEqual(found, {'overflow': [], 'overlap': []})

    def test_the_viewer_starts_at_actual_size(self):
        """#305: in real Chromium each viewport starts unscaled and clipped to the window, and the toggle offers Fit
        to screen. The fit measurements in the other tests are taken after More, then Fit to screen."""
        for key in ('phone/browser', 'phone-landscape/browser', 'desktop/browser', 'desktop-wide/browser'):
            with self.subTest(key):
                start = self.report[key]['viewer']['start']
                self.assertEqual(start['label'], 'Fit to screen')
                self.assertAlmostEqual(start['cssWidth'], start['width'], delta=1, msg='scaleViewport false: unscaled')
                self.assertAlmostEqual(start['cssHeight'], start['height'], delta=1, msg='scaleViewport false: unscaled')
                self.assertLessEqual(start['width'], start['viewport'][0], 'clipViewport true: clipped to the window')
                self.assertLessEqual(start['height'], start['viewport'][1], 'clipViewport true: clipped to the window')
                self.assertLessEqual(start['width'], self.framebuffer[0])

    def test_touch_drag_pans_only_while_watching_and_tap_still_offers_control(self):
        result = self.report['watch-touch']
        for phase in ('watching', 'watchOnly', 'released'):
            with self.subTest(phase=phase):
                self.assertEqual(result[phase], {'moved': True, 'inputs': [], 'requests': [], 'prompt': False})
        for phase in ('cancelled', 'multi', 'interrupted', 'handedBack'):
            with self.subTest(phase=phase):
                self.assertEqual(result[phase], {'moved': False, 'inputs': [], 'requests': [], 'prompt': False})
        with self.subTest(phase='active agent tap'):
            self.assertFalse(result['earlyPrompt'])
            self.assertTrue(result['tapPrompt'])
        with self.subTest(phase='owned'):
            self.assertFalse(result['owned']['moved'])
            buttons = [m['bytes'][1] for m in result['owned']['inputs'] if m['type'] == 5]
            self.assertTrue(set(buttons) <= {0, 64} and 64 in buttons)
            self.assertEqual(buttons[-1], 0)
            next_buttons = [m['bytes'][1] for m in result['nextOwned']['inputs'] if m['type'] == 5]
            self.assertEqual(next_buttons[-2:], [1, 0])
            after_handback = [m['bytes'][1] for m in result['nextAfterHandback']['inputs'] if m['type'] == 5]
            self.assertEqual(after_handback[-2:], [1, 0])
        with self.subTest(phase='free tap'):
            self.assertEqual(result['freeTap']['requests'], ['input'])
            buttons = [m['bytes'][1] for m in result['freeTap']['inputs'] if m['type'] == 5]
            self.assertEqual(buttons[-2:], [1, 0])
        self.assertEqual(result['connections'], 1)
        self.assertEqual(result['errors'], [])

    def test_touch_panning_keeps_native_gestures_modal_input_and_tap_targets_separate(self):
        result = self.report['watch-touch']
        for phase in ('mixed', 'compatibility', 'reacquired', 'nativeMulti'):
            with self.subTest(phase=phase):
                self.assertEqual(result[phase], {'moved': False, 'inputs': [], 'requests': [], 'prompt': False})
        for phase in ('nextAfterReacquire', 'nextAfterMulti'):
            with self.subTest(phase=phase):
                buttons = [event['bytes'][1] for event in result[phase]['inputs'] if event['type'] == 5]
                self.assertEqual(buttons[-2:], [1, 0])
        buttons = [event['bytes'] for event in result['freeTap']['inputs'] if event['type'] == 5]
        expected_x = 219
        self.assertEqual([256 * packet[2] + packet[3] for packet in buttons[-2:]], [expected_x, expected_x])
        held = [event['bytes'][1] for event in result['heldNative']['inputs'] if event['type'] == 5]
        released = [event['bytes'][1] for event in result['nativeRelease']['inputs'] if event['type'] == 5]
        self.assertEqual(held[-1], 4)
        self.assertEqual(released, [0])
        self.assertTrue(result['releasedBeforeLift'])

    def test_held_native_touch_releases_at_drawer_and_focus_boundaries_and_recovers_from_vnc_detach(self):
        result = self.report['held-native-touch']
        for phase in ('drawer', 'focus'):
            with self.subTest(phase=phase):
                self.assertEqual(result[phase]['held'][-1:], [4])
                self.assertEqual(result[phase]['beforeLift'], [0], result[phase])
                self.assertEqual(result[phase]['finished'], [0])
        with self.subTest(phase='VNC disconnect'):
            self.assertEqual(result['heldOnDisconnect'][-1:], [4])
            self.assertTrue(result['reconnected'], result)
            self.assertEqual(result['connections'], 2)
            self.assertEqual(result['disconnectedInput'], [])
            self.assertEqual(result['nextTap'], [1, 0])
            self.assertEqual(result['requests'], ['input'])
            self.assertEqual(result['errors'], [])

    def test_mouse_drag_pans_only_while_watching_and_click_still_offers_control(self):
        result = self.report['watch-mouse']
        for phase in ('watching', 'released'):
            with self.subTest(phase=phase):
                self.assertEqual(result[phase], {'moved': True, 'inputs': [], 'requests': [], 'prompt': False})
        with self.subTest(phase='owned'):
            self.assertFalse(result['owned']['moved'], result['owned'])
            buttons = [m['bytes'][1] for m in result['owned']['inputs'] if m['type'] == 5]
            self.assertIn(1, buttons)
            self.assertEqual(buttons[-1], 0)
        self.assertEqual(result['deliberate'], {'earlyPrompt': False, 'prompt': True})
        self.assertEqual(result['vncConnections'], 1)
        self.assertEqual(result['errors'], [])

    def test_watch_mouse_press_and_replay_are_bounded_by_presence_and_desktop(self):
        result = self.report['watch-mouse']
        self.assertEqual(result['watchOnly'], {'moved': True, 'inputs': [], 'requests': [], 'prompt': False})
        self.assertEqual(result['beforeClickAck'], [])
        self.assertEqual(result['confirmedClick'], {'requests': ['input'], 'buttons': [1, 0]})
        with self.subTest(boundary='presence reconnect'):
            self.assertEqual(result['stalePress'], [])
        with self.subTest(boundary='viewport changes during control grant'):
            expected_before_grant = 738
            self.assertEqual(result['beforeGrant'], expected_before_grant)
            self.assertEqual(result['afterGrant'], [])
        with self.subTest(boundary='framebuffer shrink'):
            self.assertEqual(result['beforeAck'], [])
            self.assertEqual(result['afterAck'], [])

    def test_standalone_skip_and_files_scroll_are_keyboard_accessible(self):
        for viewport in ('phone', 'desktop'):
            for name in ('files', 'passwords'):
                with self.subTest(viewport=viewport, page=name):
                    keyboard = self.report[f'{viewport}/{name}']['keyboard']
                    self.assertTrue(keyboard['offsetMatches'], keyboard)
                    self.assertTrue(keyboard['skipFocused'], keyboard)
                    self.assertEqual(keyboard['skip'], {
                        'focused': True, 'hash': '#main', 'headingVisible': True, 'mainBelowHeader': True,
                    })
                    if name == 'files':
                        # #530: the list fits instead of scrolling sideways; its row controls are keyboard reachable.
                        self.assertEqual(keyboard['scroll'], {'fits': True, 'named': True, 'focusable': True})

    def test_every_view_fits_the_screen_width(self):
        views = [k for k, v in self.report.items() if isinstance(v, dict) and 'layout' in v]
        self.assertEqual(len(views), 24)
        for key in views:
            with self.subTest(key):
                layout = self.report[key]['layout']
                self.assertEqual(layout['scrollWidth'], layout['clientWidth'], layout)
                self.assertEqual(layout['wide'], [])

    def test_compact_viewer_bar_keeps_named_groups_icons_and_pin_at_phone_widths(self):
        views = self.report['phone/browser']['viewerBar']
        self.assertEqual([view['width'] for view in views], [360, 412, 720])
        for view in views:
            with self.subTest(width=view['width']):
                self.assertEqual(view['expanded'], 'true')
                self.assertEqual(view['switch'], ['Work', 'Browser', 'Phone'])
                self.assertEqual(view['layout']['wide'], [])
                self.assertEqual(view['pinned'], 'true')
                self.assertEqual(view['tone'], 'st p-info')
                self.assertEqual(view['groups'], ['View', 'Tools', 'Site'])

    def test_bar_view_shortcuts_and_unpin_preference(self):
        view = self.report['viewer-controls']
        for key in ('unpinKept', 'barFit', 'barFullScreen'):
            self.assertTrue(view[key], key)

    def test_pinned_desktop_starts_below_the_bar_and_hover_stays_closed(self):
        view = self.report['desktop/browser']
        pinned = view['viewer']['pinnedLayout']
        self.assertGreater(pinned['barBottom'], 0)
        self.assertTrue(pinned['handleHidden'])
        self.assertGreaterEqual(pinned['screenTop'], pinned['barBottom'], 'the screen starts below the bar')
        for key in ('staysClosed', 'clickOpens', 'escapeCloses', 'handleCloses'):
            self.assertTrue(view['desktopBar'][key], key)
        self.assertEqual(view['desktopBar']['handleFocus'], 'more-toggle')

    def test_touch_hold_shows_a_label_without_activating_and_the_screen_starts_below_the_bar(self):
        view = self.report['phone/browser']
        pinned = view['viewer']['pinnedLayout']
        self.assertEqual(view['holdLabel'], ['false', 'More control actions'])
        self.assertGreaterEqual(pinned['screenTop'], pinned['barBottom'], 'phones: the bar never covers the desktop (#526)')

    def test_moved_touch_keeps_the_label_and_phones_have_no_bar_handle(self):
        view = self.report['phone/browser']
        self.assertEqual(view['movedHold'], [True, 'false'])
        self.assertTrue(view['viewer']['pinnedLayout']['handleHidden'], 'phones keep the bar pinned (#526)')

    def test_stop_is_one_action_from_a_takeover_with_the_bar_collapsed(self):
        self.assertTrue(self.report['viewer-controls']['stopFromPrompt'])

    def test_more_opens_and_dismisses_with_keyboard_focus_outside_the_desktop(self):
        view = self.report['viewer-controls']
        self.assertEqual(view['menuOpenFocus'], 'reconnect')
        self.assertEqual(view['menuTab'], 'scale-toggle')
        self.assertEqual(view['menuEscapeFocus'], 'more-toggle')
        self.assertTrue(view['noKeyboardTakeover'])

    def test_hidden_bar_screen_covers_95_percent_and_panels_shrink_it(self):
        """PoD#2/#3: real Chromium and production noVNC, with the desktop and controller wire mocked."""
        for key in ('phone/browser', 'phone-landscape/browser', 'desktop/browser', 'desktop-wide/browser'):
            view = self.report[key]['viewer']
            with self.subTest(viewport=key):
                if key.startswith('phone'):
                    # Phones keep the bar (#526): the screen sits below the bar and fills to the viewport bottom.
                    before = view['before']
                    self.assertGreaterEqual(before['screen']['y'], before['barBottom'])
                    self.assertLessEqual(before['screen']['y'], before['barBottom'] + 2)
                    self.assertLessEqual(before['screen']['y'] + before['screen']['height'], before['dockTop'] + 1)
                    self.assertGreaterEqual(before['screen']['y'] + before['screen']['height'], before['dockTop'] - 2)
                    self.assertGreaterEqual(before['screen']['width'], before['viewport'][0] - 2)
                else:
                    self.assertGreaterEqual(view['before']['screenShare'], 0.95)
                self.assertGreater(view['before']['canvasShare'], 0)
                self.assertAlmostEqual(view['before']['canvasAspect'], self.framebuffer[0] / self.framebuffer[1], delta=0.01)
                # #530 (design of record, "Passwords and Files · #530"): an open panel shrinks the screen instead of
                # covering it. A side panel on desktop and landscape, a sheet above the dock in portrait.
                for opened in ('after', 'files'):
                    screen, panel = view[opened]['screen'], view[opened]['panel']
                    self.assertIsNotNone(panel, opened)
                    sheet = key in ('phone/browser', 'phone-landscape/browser')
                    if sheet:
                        self.assertLessEqual(screen['y'] + screen['height'], panel['y'] + 1, opened)
                    else:
                        self.assertLessEqual(screen['x'] + screen['width'], panel['x'] + 1, opened)
                    self.assertAlmostEqual(view[opened]['canvasAspect'], self.framebuffer[0] / self.framebuffer[1], delta=0.01)
                print('MOCKED layout', key, json.dumps(view['before'], sort_keys=True))

    def test_viewer_menu_and_readable_activity_waiting_names(self):
        """PoD#3/#5: the moved controls and final controller who labels appear on each viewport."""
        for key in ('phone/browser', 'phone-landscape/browser', 'desktop/browser', 'desktop-wide/browser'):
            view = self.report[key]['viewer']
            self.assertIn('Coordinator · Browser viewer (os #192)', view['label'])
            self.assertIn('1. Analyst · Login review (os #192)', view['waiting'])
            self.assertEqual(view['agentNameCount'], 1, 'the activity names the agent once in the bar')
            expected_menu = ('Reconnect', 'Actual size', 'Full screen', 'Keyboard', 'Files', 'Connection details', 'Control help')
            for name in expected_menu:
                self.assertIn(name, view['menu'])
            self.assertEqual(view['keyboard'], key.startswith('phone'))

    def test_control_layer_pin_fit_reconnect_and_passwords_mount_keep_the_desktop(self):
        """PoD#1/#3/#5: real DOM actions, with controller answers and a desktop framebuffer mocked."""
        view = self.report['viewer-controls']
        for key in ('pinned', 'actual', 'fitAgain', 'focusKept', 'onlyReadable', 'addForm', 'closeEsc', 'overlayOpened', 'stopOnce', 'noAccidentalTakeover', 'nextOwnedClick'):
            self.assertTrue(view[key], key)
        self.assertEqual(view['stopFinalCount'], 1, 'Stop is sent exactly once through the final fixture boundary')
        self.assertEqual(view['drawerBadge'], '2 waiting', 'one sign-in wait plus one Default proposal')
        self.assertEqual(view['copiedUsername'], 'user1')
        self.assertEqual(view['desktopInput'], 0, 'control and drawer actions send zero desktop input')

    def test_request_cards_answer_exact_ids_never_keys_and_count_down_locally(self):
        """PoD#3/#5: controller request/status/refusal responses are stubbed for coordinator integration."""
        view = self.report['viewer-requests']
        for answer in view['answers']:
            self.assertTrue(answer['before'])
            self.assertTrue(answer['focus'])
            self.assertTrue(answer['noKeyboardAnswer'])
            self.assertIn('Coordinator · Browser viewer (os #192) wants the browser to open the order list', answer['text'])
            self.assertEqual(answer['cards'], 0)
            if answer['answer'] == 'later':
                self.assertTrue(answer['countedLocally'])
        self.assertEqual(view['requestCalls'][:3], [{'request_id': 'request_raw_coordinator', 'answer': answer}
                                                   for answer in ('let', 'not_now', 'later')])
        self.assertEqual(view['desktopInput'], 0, 'request actions and Enter never type into the desktop')
        for code, phrase in [('unknown_request', 'no longer exists'), ('not_pending', 'already answered'), ('invalid', 'not valid')]:
            self.assertIn(phrase, view['refusalTexts'][code])

    def test_bar_keeps_keyboard_focus_and_more_closes_on_escape_and_view_actions(self):
        view = self.report['viewer-controls']
        for key in ('focusKeepsBar', 'menuAfterFit', 'menuAfterReconnect', 'menuAfterEsc', 'menuAfterFullscreen', 'menuAfterKeyboard'):
            self.assertTrue(view[key], key)

    def test_bar_measurements_keep_menu_and_takeover_heading_above_requests_and_drawers(self):
        for device in ('phone', 'phone-landscape', 'desktop'):
            with self.subTest(device=device):
                view = self.report[device + '/layering']
                self.assertTrue(view['requestBelowBar'])
                self.assertGreaterEqual(len(view['menuHits']), 4 if device == 'desktop' else 6)
                for hit in view['menuHits']:
                    self.assertTrue(hit['reached'], hit)
                if device.startswith('phone'):
                    self.assertTrue(view['heading']['visible'], view['heading'])
                print('MOCKED layering', device, json.dumps({k: view[k] for k in ('menuHits', 'hits', 'heading') if k in view}, sort_keys=True))

    def test_modal_drawers_leave_stop_and_request_answers_available_in_one_tap(self):
        for device in ('phone', 'phone-landscape', 'desktop'):
            with self.subTest(device=device):
                view = self.report[device + '/layering']
                self.assertEqual(view['dialog']['role'], 'dialog')
                self.assertEqual(view['dialog']['modal'], 'true')
                self.assertIn('viewer-bar', view['dialog']['owns'])
                for key in ('backgroundInert', 'actionsActive'):
                    self.assertTrue(view['dialog'][key], key)
                for key in ('backgroundCannotFocus', 'answeredOnce', 'stoppedOnce', 'drawerStayed', 'restored', 'takeClosesDrawer', 'tookControl'):
                    self.assertTrue(view[key], key)
                if device.startswith('phone'):
                    self.assertTrue(view['keyboardClosesDrawer'])
                self.assertEqual(view['desktopInput'], 0)
                for hit in view['hits']:
                    self.assertTrue(hit['reached'], hit)

    def test_local_countdown_ticks_are_not_live_announcements(self):
        deferred = next(a for a in self.report['viewer-requests']['answers'] if a['answer'] == 'later')
        self.assertTrue(deferred['countedLocally'])
        self.assertTrue(deferred['quietCountdown'])
        self.assertIn('Agents resume shortly for Coordinator', deferred['stateAnnouncement'])
        browser_js = (UI / 'static/om-browser.js').read_text()
        self.assertIn('<span id="control-announcement" class="vh" role="status"></span>', browser_js)
        self.assertIn('<div id="idle-notice" class="toast" hidden>', browser_js)
        self.assertIn('<div id="release-notice" class="toast" hidden>', browser_js)
        self.assertIn('<span id="control-state"', browser_js)
        self.assertIn('id="takeover-remember"', browser_js)

    def test_confirm_refreshes_the_open_accounts_default_controls_history_and_sync(self):
        for key in ('entriesCurrent', 'equalValues', 'historyCurrent', 'syncCurrent'):
            self.assertTrue(self.report['after-confirm'][key], key)
        self.assertTrue(self.report['after-confirm']['revealNamesAccount'])

    def test_conflict_then_refresh_then_explicit_recovery_and_save_work_in_the_real_page(self):
        view = self.report['after-conflict']
        for key in ('available', 'noAutoWrite', 'draftKept', 'reviewedRevision', 'applied', 'concurrentFieldKept'):
            self.assertTrue(view[key], key)
        self.assertEqual(view['revisions'], [3, 9])

    def test_unbroken_certificate_labels_and_paths_wrap_including_their_text_ranges(self):
        # Function delta B10, the reviewer's valid maximum-length label/path case at phone and desktop widths.
        for key in ('phone/passwords/certificates', 'desktop/passwords/certificates'):
            with self.subTest(view=key):
                view = self.report[key]
                self.assertEqual(view['layout']['scrollWidth'], view['layout']['clientWidth'])
                self.assertEqual(view['layout']['wide'], [])
                self.assertEqual(view['textWide'], 0, 'text must wrap even when its element already fits')

    def test_no_script_fails(self):
        for key, view in self.report.items():
            with self.subTest(key):
                self.assertEqual([e for e in view['errors'] if e not in HARNESS_ERRORS], [])

    def test_served_pages_and_password_edit_have_no_native_controls(self):
        for device in ('phone', 'phone-landscape', 'desktop', 'desktop-wide'):
            for page in ('browser', 'passwords', 'files', 'passwords/selects', 'passwords/sections'):
                with self.subTest(device=device, page=page):
                    self.assertEqual(self.report[f'{device}/{page}']['nativeControls'], 0)
            view = self.report[f'{device}/passwords/selects']
            self.assertEqual((view['value'], view['label']), ('sso', 'sso'))
            self.assertTrue(view['closed'] and view['focused'])

    def test_the_page_is_the_themes_canvas_whatever_the_device_prefers(self):
        for key in ('phone/browser', 'phone/passwords', 'phone/files', 'desktop/browser', 'desktop/passwords', 'desktop/files'):
            with self.subTest(key):
                body, canvas = self.report[key]['bg']
                self.assertEqual(body, canvas)

    def test_browser_quick_fill_search_hides_native_cancel_in_chromium(self):
        for key in ('phone/browser', 'desktop/browser'):
            with self.subTest(key):
                chrome = self.report[key]['viewer']['pwSearchChrome']
                self.assertTrue(chrome['matchesFind'])
                self.assertFalse(chrome['hasRelQ'])
                self.assertEqual(chrome['appearance'], 'none')
                for pseudo in ('cancel', 'decoration'):
                    self.assertEqual(chrome[pseudo]['appearance'], 'none', pseudo)
                    self.assertEqual(chrome[pseudo]['display'], 'none', pseudo)




#: #526 slice 4's Chromium checks run in a driver of their own, so the shared layout run keeps its time budget.
ZOOM_DRIVER = LAYOUT_FIXTURES + r"""
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, headless: true });
  const report = {};
  try {
    report['touch-zoom-526'] = await touchZoom526(browser);
    report['phone-navigation-526'] = await phoneNavigation526(browser);
    report['overflow-audit-526-s4'] = await overflowAudit526s4(browser);
    report['held-offer-526'] = await heldOffer526(browser);
    report['zoom-edges-526'] = await zoomEdges526(browser);
    report['phone-late-526'] = await phoneLate526(browser);
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(report, null, 1));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class TouchZoomChromiumTests(unittest.TestCase):
    """#526 slice 4 in the system Chromium against production noVNC and a fixture desktop, every request answered in the
        test: pinch zoom, the zoom chip, touch gestures while watching and while you
        control, and the Phone view hook."""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix='om-ui-zoom-') as d:
            instance = instances.get(getattr(cls, 'instance', 'main'))
            cls.framebuffer = (1920, 1080)
            pages = pathlib.Path(d) / 'pages'
            stage_chromium_pages(pages, instance)
            (pathlib.Path(d) / 'driver.js').write_text(ZOOM_DRIVER)
            p = subprocess.run(['node', str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=240, cwd=d,
                               env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                                    'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'PAGES_DIR': str(pages),
                                    'INSTANCE_TITLE': instance.title, 'UI_ORIGIN': 'https://' + instance.private_name,
                                    'FRAME_WIDTH': str(cls.framebuffer[0]), 'FRAME_HEIGHT': str(cls.framebuffer[1])})
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.report = json.loads(p.stdout)

    def test_the_main_screen_keeps_its_own_bar(self):
        self.assertTrue(self.report['touch-zoom-526']['watch']['base']['browserBar'])

    def test_watching_pinch_double_tap_chip_and_show_row_change_only_this_view(self):
        """Pinch and reset change only the local view. One tap still offers control."""
        result = self.report['touch-zoom-526']
        self.assertEqual(result['errors'], [])
        watch = result['watch']
        base, zoomed = watch['base'], watch['zoomed']
        self.assertEqual(base['chip'], '100%')
        self.assertAlmostEqual(zoomed['scale'] / base['scale'], 2, delta=0.05)
        self.assertEqual(zoomed['chip'], '200%')
        for state in ('back', 'chipBack'):
            with self.subTest(state=state):
                self.assertAlmostEqual(watch[state]['scale'], base['scale'], delta=0.002)
                self.assertEqual(watch[state]['chip'], '100%')
        for state in ('zoomed', 'back', 'chipBack'):
            self.assertFalse(watch[state]['overlay'], state)
        self.assertEqual(watch['inputs'], [])
        self.assertEqual(watch['requests'], [])
        self.assertEqual(result['tap'], {'atOnce': True, 'later': True})

    def test_in_control_one_finger_scrolls_pinch_and_two_fingers_stay_local_and_taps_hit_the_pixel(self):
        """#526 slice 4, while you control: one finger scrolls with wheel clicks (finger up, page down) and never holds
        a button; a pinch and a two-finger move change only this view; a tap on a zoomed or focused view clicks the
        desktop pixel under it; a double-tap stays the desktop's double-click."""
        result = self.report['touch-zoom-526']
        self.assertEqual(result['errors'], [])
        owner = result['owner']
        self.assertTrue(set(owner['scrolled']) <= {0, 16} and 16 in owner['scrolled'], owner['scrolled'])
        self.assertAlmostEqual(owner['zoomed']['scale'] / owner['base']['scale'], 2, delta=0.05)
        self.assertEqual(owner['pinchInputs'], [])
        self.assertTrue(owner['moved'])
        self.assertEqual(owner['panInputs'], [])
        self.assertEqual(owner['doubleTap']['buttons'].count(1), 2, owner['doubleTap'])
        self.assertTrue(owner['doubleTap']['same'])

    def test_phone_navigation_opens_its_own_document(self):
        result = self.report['phone-navigation-526']
        self.assertEqual(result['errors'], [])
        view = result['view']
        self.assertEqual(view['errors'], [])
        self.assertTrue(view['phone']['url'].endswith('/phone'))
        self.assertEqual(view['phone']['localBefore'], 0)
        self.assertEqual(view['browser'], '/browser')

    def test_show_row_zoom_chip_and_slots_never_overflow_or_overlap(self):
        """Check the viewer and zoom chip on all six viewports."""
        audit = dict(self.report['overflow-audit-526-s4'])
        self.assertEqual(audit.pop('errors'), [])
        self.assertEqual(len(audit), 6)
        for key, view in audit.items():
            with self.subTest(key=key):
                self.assertEqual(view['errors'], [])
                states = ('both', 'zoomChip')
                for state in states:
                    found = {name: view[state][name] for name in ('overflow', 'overlap', 'outside')}
                    self.assertEqual(found, {'overflow': [], 'overlap': [], 'outside': []}, state)
                self.assertTrue(view['zoomChip']['shown'])


    def test_a_held_watching_offer_survives_a_status_in_its_wait_and_a_second_tap_cancels_it(self):
        """Review a10 R1 and the lead's A7 rule. A watching tap with the browser free and the screen not yet focused
        takes control even when a status arrives during its wait, and a later tap still does; with an agent working the
        prompt still opens. At Fit it comes at once."""
        report = self.report['held-offer-526']
        self.assertEqual(report['errors'], [])
        result = report['result']
        for step in ('first', 'later'):
            with self.subTest(step=step):
                self.assertTrue(result[step]['taken'], result[step])
                self.assertIn('input', result[step]['requests'])
        self.assertEqual(result['prompt'], {'atOnce': True, 'later': True})
        self.assertTrue(result['cancelled']['prompt'], 'Browser at Fit offers at once: no wait to cancel')

    def test_a_tap_then_a_pan_stays_a_pan_and_a_pinch_stops_at_400_percent_of_fit(self):
        """Review a10 A2 and A3: on a zoomed view, a quick tap then a one-finger pan pans and stays zoomed (only a second
        touch that ends as a tap is a double-tap). A pinch stops at 400% of Fit."""
        report = self.report['zoom-edges-526']
        self.assertEqual(report['errors'], [])
        result = report['result']
        self.assertAlmostEqual(result['zoomed']['scale'] / result['base']['scale'], 2, delta=0.05)
        self.assertAlmostEqual(result['panned']['scale'], result['zoomed']['scale'], delta=0.002)
        self.assertTrue(result['moved'])
        self.assertEqual(result['panned']['chip'], result['zoomed']['chip'])
        self.assertAlmostEqual(result['capped']['scale'] / result['base']['scale'], 4, delta=0.05)
        self.assertEqual(result['capped']['chip'], '400%')
        self.assertFalse(result['overlay'])

    def test_a_phone_module_delayed_across_back_cannot_mount_in_the_viewer(self):
        late = self.report['phone-late-526']
        self.assertEqual(late['errors'], [])
        self.assertTrue(late['closed'])
        self.assertTrue(late['reopened'])

# Each screenshot uses the report's viewport. The short illustrations are top crops of the full phone.
LEAN_FRAMES = r"""
async function leanFrame(page, frame) {
    const desktop = frame >= 19, width = desktop ? 1366 : 412, height = desktop ? 768 : 792;
    const size = await page.evaluate(() => [innerWidth, innerHeight, document.documentElement.scrollWidth]);
    assert.deepEqual(size, [width, height, width], 'viewport and horizontal fit of 18.' + frame);
    const directory = process.env.OM_LEAN_FRAMES;
    if (!directory) return;
    if ([4, 5, 6, 13].includes(frame)) {
        const geometry = await page.evaluate(frame => {
            const box = selector => document.querySelector(selector).getBoundingClientRect().toJSON();
            if (frame === 4) return {bar:box('.wb-bar'), versions:box('.wb-vers'), content:innerHeight - box('.wb-vers').bottom};
            if (frame === 13) {
                const row = document.querySelector('.phone-key-row');
                return {clientWidth:row.clientWidth, scrollWidth:row.scrollWidth, holder:document.querySelector('.phone-toggle').ariaLabel,
                    keys:[...row.children].map(k => ({name:k.ariaLabel, ...k.getBoundingClientRect().toJSON()}))};
            }
            return {bar:box('#viewer-bar'), dock:box('.bar-dock'), content:box(frame === 5 ? '#screen-wrap' : '.phone-stage').height};
        }, frame);
        fs.writeFileSync(path.join(directory, 'geometry-18.' + frame + '.json'), JSON.stringify(geometry, null, 2));
    }
    const crop = frame === 14 ? 360 : frame >= 15 && frame <= 18 ? 200 : height;
    await page.screenshot({path: path.join(directory, 'built-18.' + frame + '.png'), clip: {x:0, y:0, width, height:crop}});
}
async function target(page, selector, name, width = 44, { title = true, drawnHeight = null } = {}) {
    const button = page.locator(selector);
    assert.match(await button.getAttribute('aria-label') || await button.innerText(), name);
    if (title) assert.match(await button.getAttribute('title') || '', name);
    else assert.equal(await button.getAttribute('title'), null, selector + ' should use #bar-tip without duplicate native title');
    const box = await button.boundingBox();
    if (drawnHeight !== null) {
        assert.ok(box && box.height === drawnHeight && box.width >= width, selector + ' drawn target ' + JSON.stringify(box));
        const hit = await button.evaluate(el => {
            if (!el.closest('.vp[data-touch]')) return { touch: false };
            const r = el.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const pad = (44 - r.height) / 2;
            const topHit = document.elementFromPoint(cx, r.top - pad + 0.5);
            const bottomHit = document.elementFromPoint(cx, r.bottom + pad - 0.5);
            return {
                touch: true,
                topOk: Boolean(topHit && el.contains(topHit)),
                bottomOk: Boolean(bottomHit && el.contains(bottomHit)),
            };
        });
        assert.deepEqual(hit, { touch: true, topOk: true, bottomOk: true }, selector + ' 44px touch hit ' + JSON.stringify(hit));
        return box;
    }
    assert.ok(box && (width === null || (box.height >= 44 && box.width >= width)), selector + ' target ' + JSON.stringify(box));
    return box;
}
"""


class LeanPagesFrameTests(unittest.TestCase):
    @unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
    def test_browser_split_phone_dock_and_connection_states(self):
        import base64
        from test_browser_phone_ui import png
        with tempfile.TemporaryDirectory() as directory:
            pages = pathlib.Path(directory) / 'pages'
            stage_chromium_pages(pages, instances.MAIN)
            driver = pathlib.Path(directory) / 'lean.js'
            driver.write_text(LAYOUT_FIXTURES + LEAN_FRAMES + LEAN_VIEWER)
            result = subprocess.run(['node', str(driver)], capture_output=True, text=True, timeout=100,
                                    env={**os.environ, 'MODULES': str(chromium_reason()[0]), 'CHROMIUM': str(CHROMIUM),
                                         'UI': str(UI), 'PAGES_DIR': str(pages), 'UI_ORIGIN': 'https://localhost',
                                         'PHONE_FRAME': base64.b64encode(png(270, 630, 0)).decode()})
        self.assertEqual(result.returncode, 0, result.stderr)


LEAN_VIEWER = r"""
const assert = require('node:assert/strict');
(async () => {
    const browser = await chromium.launch({executablePath:process.env.CHROMIUM});
    try {
        for (const frame of [5, 9, 10, 11, 12, 20, 6, 13, 14, 21]) {
            const desktop = frame >= 19, phone = [6, 13, 14, 21].includes(frame);
            let events, phonePresence;
            const modules = {};
            if ([9, 10].includes(frame)) {
                const rfb = 'novnc/core/rfb.js';
                modules[rfb] = fs.readFileSync(path.join(UI, 'vendor', rfb), 'utf8') + `
const listen = RFB.prototype.addEventListener;
RFB.prototype.addEventListener = function(...args) {
    if (args[0] === 'disconnect') {
        const statusEl = document.querySelector('#desktop-startup-status');
        window.initialStartup = {visible:statusEl.checkVisibility(), text:statusEl.textContent};
        window.fixtureDisconnect = clean => this.dispatchEvent(new CustomEvent('disconnect', {detail:{clean}}));
    }
    return listen.apply(this,args);
};`;
            }
            const test = await s4Page(browser, {width:desktop ? 1366 : 412, height:desktop ? 768 : 792,
                mobile:!desktop, owner:frame === 12, modules, observe:ws => {
                    if (ws.url().endsWith('/ws/events')) events = ws;
                    if (new URL(ws.url()).searchParams.get('phone') === 'phone') phonePresence = ws;
                }});
            const {page} = test;
            page.setDefaultTimeout(5000);
            if (frame === 9) {
                assert.deepEqual(await page.evaluate(() => window.initialStartup), {visible:true, text:'Connecting…'});
                assert.ok(await page.locator('#desktop-startup-status').isHidden());
            }
            if (phone) {
                const mode = frame === 13 ? 'owner' : 'agents';
                await page.route('**/api/phone', route => {
                    const {action} = route.request().postDataJSON();
                    const replies = {list:{phones:[{name:'phone',platform:'Android 16 · One UI 8'}, {name:'dev phone',platform:'Android 15'}]},
                        frame:{status:'ready', mode, route:frame === 13 ? 'adb' : 'vnc', vnc_effective_quality:'mq',
                            control_version:1, frame:{data:process.env.PHONE_FRAME,width:270,height:630,epoch:1}},
                        quality:{phone:'phone', quality:'mq',version:1}};
                    return route.fulfill({json:{ok:true,...replies[action]}});
                });
                await page.goto(ORIGIN + '/phone');
                await page.locator('.phone-chip').click();
                await page.locator('.phone-picker [data-phone-option="phone"]').click();
                await page.locator('.phone-frame:not([hidden])').waitFor();
                await page.locator('.phone-topbar .phone-toggle').waitFor();
                assert.equal(await page.locator('#screen-wrap, #control-more').count(), 0);
                const toggle = await page.locator('.phone-toggle').boundingBox(), stop = await page.locator('.phone-stop').boundingBox();
                assert.equal(toggle.y, stop.y);
                const nav = await page.locator('.utb-place:visible, .utb-nav:visible').boundingBox();
                assert.ok(Math.abs(toggle.y + toggle.height / 2 - nav.y - nav.height / 2) <= 0.5,
                    'Phone controls share the switcher’s centre line');
                if (!desktop) {
                    if (frame !== 13) await target(page, '.phone-toggle', /^Agents: /, null);
                    await target(page, '.phone-stop', /^Stop agents/, null);
                    await target(page, '.phone-chip', /^Phone: phone, Android 16.*Change phone or open an app$/, null);
                    const row = await page.locator('.phone-chip').boundingBox();
                    for (const [id, name] of [['lq','Low'],['mq','Medium'],['hq','High']]) {
                        assert.equal((await target(page, '[data-quality="' + id + '"]', new RegExp(name + ' quality'), null)).y, row.y);
                    }
                    if (frame !== 13) await target(page, '.phone-sharpen', /^Sharpen: one sharp still picture$/, null);
                    assert.equal(await page.locator('.phone-pick .phone-reconnect').count(), 0);
                    await page.locator('.phone-control-more').click();
                    await target(page, '#phone-control-menu .phone-reconnect', /^Reconnect screen$/, null, { title: false });
                    await page.keyboard.press('Escape');
                    for (const word of ['Back','Home','Recents','Rotate','Keys']) {
                        const sel = '[data-phone-tool="' + word.toLowerCase() + '"]';
                        const key = await target(page, sel, new RegExp('^' + word + '$'), 44, { drawnHeight: 36 });
                        assert.ok(key.y >= (await page.locator('.phone-dock').boundingBox()).y);
                    }
                    const noOverlap = await page.locator('.phone-dock').evaluate(dock => {
                        const buttons = [...dock.querySelectorAll('[data-phone-tool]')];
                        for (let i = 0; i < buttons.length - 1; i++) {
                            const a = buttons[i], b = buttons[i + 1];
                            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                            if (ra.right > rb.left) return { ok: false, pair: [a.dataset.phoneTool, b.dataset.phoneTool], overlapX: [ra.right, rb.left] };
                            for (const y of [ra.top - 3.5, ra.top + ra.height / 2, ra.bottom + 3.5]) {
                                const aHit = document.elementFromPoint(ra.right - 0.5, y);
                                const bHit = document.elementFromPoint(rb.left + 0.5, y);
                                if (!a.contains(aHit) || !b.contains(bHit)) {
                                    return { ok: false, pair: [a.dataset.phoneTool, b.dataset.phoneTool], y,
                                        aHit: aHit?.dataset?.phoneTool || aHit?.className || null,
                                        bHit: bHit?.dataset?.phoneTool || bHit?.className || null };
                                }
                            }
                        }
                        return { ok: true };
                    });
                    assert.deepEqual(noOverlap, { ok: true }, 'neighbouring dock tool hit areas must not overlap');
                    assert.ok((await page.locator('.phone-stage').boundingBox()).height >= 550);
                }
                if (frame === 13) {
                    await page.locator('[data-phone-tool="keys"]').click();
                    const field = page.getByRole('textbox', {name:'Text to type on the phone'});
                    await field.waitFor();
                    assert.ok(await field.evaluate(el => el === document.activeElement));
                    const row = page.locator('.phone-key-row');
                    assert.ok(await row.evaluate(el => el.scrollWidth <= el.clientWidth));
                    const names = ['Line start','Line end','Left','Right','Backspace','Enter'];
                    assert.deepEqual(await row.locator('button').evaluateAll(keys => keys.map(k => k.ariaLabel)), names);
                    const boxes = await row.locator('button').evaluateAll(keys => keys.map(k => k.getBoundingClientRect().toJSON()));
                    const bounds = await row.boundingBox();
                    assert.ok(boxes.every((b, i) => b.width === 44 && b.height === 44 && b.y === bounds.y &&
                        b.x >= (i ? boxes[i-1].right : bounds.x) && b.right <= bounds.x + bounds.width));
                    const extras = page.getByRole('group', {name:'More phone keys'});
                    await page.getByRole('button', {name:'More keys'}).click();
                    assert.deepEqual(await extras.getByRole('button').evaluateAll(keys => keys.map(k => k.ariaLabel)),
                        ['Escape','Tab','Up','Down','Page up','Page down','Delete forward']);
                    await page.keyboard.press('Escape');
                    assert.ok(await extras.isHidden());
                    await field.fill('kept draft');
                    await page.getByRole('button', {name:'More keys'}).click();
                    const sent = page.waitForRequest(r => r.url().endsWith('/api/phone') && r.postDataJSON().action === 'key');
                    await extras.getByRole('button', {name:'Page up'}).click();
                    const action = (await sent).postDataJSON();
                    assert.deepEqual([action.phone, action.key, action.epoch], ['phone', 'page_up', 1]);
                    assert.ok(await extras.isHidden() && await field.evaluate(el => el === document.activeElement));
                    assert.equal(await field.inputValue(), 'kept draft');
                    await field.fill('');
                    phonePresence.send(JSON.stringify({mode:'owner', epoch:1,
                        presence:{release_reason:'idle', release_in_s:25, idle_countdown:25}}));
                    await page.getByRole('button', {name:'You 25 s: Give back to the agents', exact:true}).waitFor();
                    await target(page, '.phone-toggle', /^You 25 s: Give back to the agents$/, null);
                    assert.match(await page.locator('.phone-toggle').innerText(), /25 s/);
                    assert.equal(await page.locator('[data-phone-tool="keys"]').getAttribute('aria-pressed'), 'true');
                }
                if (frame === 14) {
                    const chip = page.locator('.phone-chip');
                    assert.equal(await chip.getAttribute('aria-pressed'), null);
                    await chip.focus();
                    await chip.press('Enter');
                    await page.locator('.phone-chip[aria-expanded="true"]').waitFor();
                    assert.equal(await page.locator('.phone-picker [data-phone-option="phone"]').getAttribute('aria-pressed'), 'true');
                    assert.equal(await page.locator('.phone-picker [data-phone-option="dev phone"]').getAttribute('aria-pressed'), 'false');
                    await page.keyboard.press('Escape');
                    await page.locator('.phone-chip[aria-expanded="false"]').waitFor();
                    assert.ok(await page.locator('.phone-picker-menu').isHidden());
                    assert.ok(await chip.evaluate(el => el === document.activeElement));
                    await page.keyboard.press('Space');
                    await page.locator('.phone-chip[aria-expanded="true"]').waitFor();
                    const field = page.getByRole('textbox', {name:'Android app package'});
                    await field.waitFor();
                    assert.ok(await field.evaluate(el => {
                        const style = getComputedStyle(el), text = getComputedStyle(el, '::placeholder');
                        const ctx = document.createElement('canvas').getContext('2d');
                        ctx.font = [text.fontStyle, text.fontWeight, text.fontSize, text.fontFamily].join(' ');
                        return !el.value && el.placeholder === 'com.tencent.mm' && ctx.measureText(el.placeholder).width <=
                            el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                    }));
                    assert.ok(await page.getByRole('button', {name:'Open', exact:true}).isVisible());
                }
            } else {
                const ctl = frame === 12 ? {...S4_OWNER.status.control, presence:{release_in_s:25, idle_countdown:25}} :
                    {...status.control, mode:frame === 11 ? 'stopped' : 'agents', activity:frame === 10 ? null : status.control.activity,
                    waiting:frame === 10 ? [] : [status.control.waiting[0], {...status.control.waiting[0],place:2}]};
                const doc = {type:'status',ok:true,status:{...status,control:ctl},owner_has_control:frame === 12,waits:[]};
                overrideAnswer = (p, body) => p === '/api/status' ? doc : answer(p, body);
                events.send(JSON.stringify(doc));
                const primary = page.locator(frame === 11 || frame === 12 ? '#resume' : '#takeover');
                const dropdown = page.locator('#control-more');
                if (frame === 11) await page.waitForFunction(() => document.querySelector('#stop').disabled);
                if (frame === 12) {
                    await page.waitForFunction(() => document.querySelector('#control-state-count').textContent === '25 s');
                    await test.pinch(200, 360, 1.8);
                    await target(page, '#zoom-chip', /^Zoom .+%, back to 100%$/, null, { title: false });
                    assert.equal(await page.locator('#kbd-toggle').getAttribute('hidden'), null);
                }
                if (frame === 9 || frame === 10) {
                    // Deliver the two noVNC disconnect events directly to the production listener.
                    await page.evaluate(clean => window.fixtureDisconnect(clean), frame === 9);
                    await page.locator('#screen-msg').waitFor({ state: 'visible' });
                    const detail = frame === 9 ? /Nothing to do; it opens by itself/ : /It retries by itself/;
                    assert.match(await page.locator('#screen-msg [data-msg-detail]').innerText(), detail);
                }
                const main = await primary.boundingBox(), arrow = await dropdown.boundingBox();
                assert.ok(main.height >= 24 && arrow.height === main.height && arrow.width < main.width &&
                    Math.abs(arrow.x - (main.x + main.width)) <= 1 && Math.abs(arrow.y - main.y) <= 0.5,
                    'split control alignment: ' + JSON.stringify({ main, arrow }));
                if (!desktop) {
                    const nav = await page.locator('.utb-place:visible, .utb-nav:visible').boundingBox();
                    assert.ok(Math.abs(arrow.y + arrow.height / 2 - nav.y - nav.height / 2) <= 0.5,
                        'Browser controls share the switcher centre line');
                    await target(page, '#stop', /^Stop agents$/, null, { title: false });
                    await target(page, '#more-toggle', /^More$/, null, { title: false });
                    await target(page, '#passwords-open', /^Passwords/, null, { title: false });
                    assert.ok((await page.locator('#screen-wrap').boundingBox()).height >= 690);
                }
                if (frame === 5) {
                    await page.waitForFunction(() => document.querySelectorAll('#agent-waiting li').length === 2);
                    await dropdown.click();
                    await page.locator('#control-pop').waitFor();
                    assert.ok(await page.locator('#hold-menu').isDisabled());
                    assert.match(await page.locator('#control-pop .activity-line').innerText(), /opening the order list/);
                    await dropdown.click();
                }
                assert.equal(await page.locator('#control-state-label').isVisible(), desktop);
            }
            await leanFrame(page, frame);
            if (frame === 6) {
                assert.equal(await page.locator('#connection-chip, #screen-msg').count(), 0);
                assert.ok(await page.locator('.phone-toggle').isVisible());
            }
            if (frame === 5) {
                events.send(JSON.stringify({type:'status', status:{...status, control:{...status.control,
                    waiting:Array(10).fill(status.control.waiting[0])}}, owner_has_control:false, waits:[]}));
                await page.waitForFunction(() => document.querySelectorAll('#agent-waiting li').length === 10);
            }
            assert.deepEqual(test.errors, []);
            await test.context.close();
        }
    } finally { await browser.close(); }
})().catch(e => {console.error(e);process.exitCode=1;});
"""


# ---------- #765 (D15): every time the pages show is China time, whatever the device's zone ----------

CHINA_ZONE = 'Asia/Shanghai'
#: Date methods that read the device's zone (the UTC ones are zone-free and not listed).
LOCAL_DATE_METHODS = ('getHours', 'getMinutes', 'getSeconds', 'getDate', 'getDay', 'getMonth', 'getFullYear',
                      'toTimeString', 'toDateString', 'getTimezoneOffset')


def strip_js_comments(source):
    """The source with its comments blanked, strings kept: a `//` inside a string is not a comment."""
    out, i, quote = [], 0, None
    while i < len(source):
        c = source[i]
        if quote:
            out.append(c)
            if c == '\\':
                out.append(source[i + 1:i + 2])
                i += 1
            elif c == quote:
                quote = None
        elif c in '\'"`':
            quote = c
            out.append(c)
        elif source.startswith('//', i):
            while i < len(source) and source[i] != '\n':
                i += 1
            continue
        elif source.startswith('/*', i):
            end = source.find('*/', i + 2)
            i = len(source) if end < 0 else end + 2
            out.append(' ')
            continue
        else:
            out.append(c)
        i += 1
    return ''.join(out)


def split_top_level(text):
    """Split on commas outside any bracket or string."""
    parts, depth, quote, start, i = [], 0, None, 0, 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == '\\':
                i += 1
            elif c == quote:
                quote = None
        elif c in '\'"`':
            quote = c
        elif c in '([{':
            depth += 1
        elif c in ')]}':
            depth -= 1
        elif c == ',' and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
        i += 1
    if text[start:].strip():
        parts.append(text[start:].strip())
    return parts


def call_arguments(source, open_paren):
    """The top-level arguments of the call whose '(' is at open_paren."""
    depth, quote, i = 0, None, open_paren
    while i < len(source):
        c = source[i]
        if quote:
            if c == '\\':
                i += 1
            elif c == quote:
                quote = None
        elif c in '\'"`':
            quote = c
        elif c in '([{':
            depth += 1
        elif c in ')]}':
            depth -= 1
            if depth == 0:
                return split_top_level(source[open_paren + 1:i])
        i += 1
    return split_top_level(source[open_paren + 1:])


def sets_china_zone(options):
    """True when an options argument is an object literal that names China's zone as a string literal and nothing after
    that can change it: no later spread, computed key, shorthand, method or second timeZone. Everything before it may be
    anything (a spread of the caller's options); anything else (a name, a call, another zone) is not proven."""
    options = options.strip()
    if not (options.startswith('{') and options.endswith('}')):
        return False
    props = split_top_level(options[1:-1])
    china = [i for i, prop in enumerate(props)
             if re.fullmatch(r"""['"]?timeZone['"]?\s*:\s*(['"])%s\1""" % re.escape(CHINA_ZONE), prop)]
    if not china:
        return False
    for prop in props[china[-1] + 1:]:
        key = re.match(r"""\s*(?:([A-Za-z_$][\w$]*)|'([^'\\]*)'|"([^"\\]*)")\s*:""", prop)
        if not key or 'timeZone' in key.groups():
            return False
    return True


def find_zone_leaks(name, source):
    """The date and time formatting calls of one rendered script that do not name China's zone. No types, scopes or
    other files are consulted: a call is China's only by its own literal, so a number is formatted with Intl.NumberFormat."""
    code = strip_js_comments(source)
    leaks = []
    line = lambda at: code.count('\n', 0, at) + 1  # noqa: E731
    for m in re.finditer(r"\bDateTimeFormat\b", code):
        before, after = code[:m.start()], code[m.end():]
        call = re.search(r"\bIntl\s*\.\s*$", before) and re.match(r"\s*\(", after)
        args = call_arguments(code, m.end() + re.match(r"\s*", after).end()) if call else []
        if not (call and len(args) > 1 and sets_china_zone(args[1])):
            leaks.append((name, line(m.start()), 'DateTimeFormat without a final literal timeZone ' + CHINA_ZONE))
    for m in re.finditer(r"\btoLocale(?:Date|Time)?String\b", code):
        before, after = code[:m.start()], code[m.end():]
        call = re.search(r"\.\s*$", before) and re.match(r"\s*\(", after)
        args = call_arguments(code, m.end() + re.match(r"\s*", after).end()) if call else []
        if not (call and len(args) > 1 and sets_china_zone(args[1])):
            leaks.append((name, line(m.start()), m.group(0) + ' without a final literal timeZone ' + CHINA_ZONE))
    for m in re.finditer(r"\.\s*(%s)\s*\(" % '|'.join(LOCAL_DATE_METHODS), code):
        leaks.append((name, line(m.start()), m.group(1) + ' reads the device zone'))
    return leaks


class ChinaTimeStaticTests(unittest.TestCase):
    """#765 (D15, display all times in China time): the check over
    every page script, and the check itself against the leaks it exists to catch."""

    @classmethod
    def setUpClass(cls):
        cls.files = {f.name: f.read_text() for f in sorted((UI / 'static').glob('*.js'))}

    def leaks(self, source):
        return [what for _, _, what in find_zone_leaks('t.js', source)]

    def test_every_date_or_time_the_page_scripts_format_names_chinas_zone(self):
        found = [leak for name, text in self.files.items() for leak in find_zone_leaks(name, text)]
        self.assertEqual(found, [], 'every date or time shown is formatted in ' + CHINA_ZONE)

    def test_the_check_reads_the_whole_static_folder(self):
        for name in ('common.js', 'om-files.js', 'om-passwords.js', 'om-page-agents.js'):
            self.assertIn(name, self.files)

    def test_no_script_formats_a_number_with_the_date_locale_methods(self):
        """Numeric calls that used `n.toLocaleString('en-US')` use Intl.NumberFormat, which prints the same."""
        for name, text in self.files.items():
            self.assertNotRegex(strip_js_comments(text), r"\btoLocale(?:Date|Time)?String\b", name)

    def test_it_fails_on_a_missing_or_another_zone(self):
        for source in (
                "new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' })",  # omitted timeZone
                "new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric' })",
                "Intl.DateTimeFormat('en-US')",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'America/Bogota' })",
                "new Intl.DateTimeFormat('en-US', { timeZone: undefined })",
                "d.toLocaleString()",  # common.js when() before
                "new Date(value).toLocaleString('en-US')",
                "d.toLocaleString('en-US', { hour: 'numeric' })",
                "date.toLocaleDateString('en-US')",
                "d.toLocaleTimeString()",
                "d.toLocaleDateString('en-US', { timeZone: 'America/Bogota' })",
                "d.getHours()", "d.getDate()", "d.getMonth()", "d.getFullYear()", "d.toDateString()",
                # A named zone or options object is never trusted, whatever the file declares: only the literal counts.
                "const TZ = 'UTC'; new Intl.DateTimeFormat('en-US', { timeZone: TZ })",
                "const TZ = 'Asia/Shanghai'; new Intl.DateTimeFormat('en-US', { timeZone: TZ })",
                "const CHINA = { timeZone: 'America/Bogota' }; new Intl.DateTimeFormat('en-US', { ...CHINA })",
                "const CHINA = { timeZone: 'Asia/Shanghai' }; new Intl.DateTimeFormat('en-US', { ...CHINA })",
                "const CHINA = { timeZone: 'Asia/Shanghai' }; new Intl.DateTimeFormat('en-US', { ...CHINA, ...options })",
                "function f(CHINA) { return new Intl.DateTimeFormat('en-US', { ...CHINA, hour: 'numeric' }); }",
                "const tz = 'Asia/Shanghai'; function f(tz) { return new Intl.DateTimeFormat('en-GB', { timeZone: tz }); }",
                "new Intl.DateTimeFormat('en-US', options)", "new Intl.DateTimeFormat('en-US', ({ timeZone: 'Asia/Shanghai' }))",
                "new Intl.DateTimeFormat('en-US', { timeZone })",
                # A later override, an unknown or literal spread, a computed key, a shorthand or a method can win.
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', timeZone: 'America/Bogota' })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', ...x, timeZone: 'America/Bogota' })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', ...{timeZone: 'America/Bogota'} })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', ...options })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', ...opts.zone })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', ...(a ? {} : { timeZone: 'America/Bogota' }) })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', [key]: 'America/Bogota' })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', timeZone })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', get timeZone() { return 'America/Bogota'; } })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', 'timeZone': tz })",
                "const z = (o) => new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', ...o }); z({ timeZone: 'America/Bogota' })",
                "d.toLocaleString('en-US', { timeZone: 'Asia/Shanghai', ...options })",
                # Every toLocale*String call needs China's literal, whatever its receiver: none is proven a number.
                'function render(d) { return d.toLocaleString("en-US"); }',
                "const render = (d) => d.toLocaleString('en-US', { maximumFractionDigits: 1 })",
                "x.y.toLocaleString('en-US')", "f(x).toLocaleString('en-US')", "items[0].toLocaleString('en-US')",
                "n.toLocaleString('en-US')", "doc.bytes.toLocaleString('en-US')", "n(c.count).toLocaleString('en-US')",
                "(1234).toLocaleString('en-US')", "Number(x).toLocaleString('en-US')", "rows.length.toLocaleString('en-US')",
                "(5).toLocaleString('en-US', { hour: 'numeric' })",
                # The a2 and a4 bypasses: a typeof guard elsewhere, a shadowed declaration, a second call on the receiver
                # of a formerly exempt statement, and a number-looking locale-only Date.
                "typeof other === 'number'; d.toLocaleString('en-US')",
                "if (typeof d === 'number') {}\nfunction g(d) { return d.toLocaleString('en-US'); }",
                "const n = Number(x); function g() { const n = new Date(y); return n.toLocaleString('en-US'); }",
                "const n = new Date(x); n.toLocaleString('en-US')",
                "const n = (v) => (Number.isInteger(v) && v >= 0 ? v : null);\nn(c.count).toLocaleString('en-US'); n(d.at).toLocaleString('en-US')",
                "const count = (n) => n.toLocaleString('en-US'); count(new Date())",
                "const d = new Date(x); d.toLocaleString('en-US')",
                # Aliases and indirect forms of the same calls are not proven either.
                "const { DateTimeFormat } = Intl; new DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai' })",
                "const F = Intl.DateTimeFormat; F('en-US')", "new globalThis.DateTimeFormat('en-US')",
                "Intl.DateTimeFormat.call(null, 'en-US')",
                "const f = d.toLocaleString; f.call(d, 'en-US')", "d?.toLocaleString?.('en-US')", "d['toLocaleString']('en-US')"):
            with self.subTest(source=source):
                self.assertGreaterEqual(len(self.leaks(source)), 1, source)

    def test_it_recognizes_the_final_literal_and_ignores_comments(self):
        for source in (
                "new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai' })",
                'new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Shanghai", hour: "numeric" })',
                "new Intl.DateTimeFormat('en-US', { hour: 'numeric', timeZone: 'Asia/Shanghai' })",
                "new Intl.DateTimeFormat('en-US', { hour: 'numeric', 'timeZone': 'Asia/Shanghai', })",
                "Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai' })",
                "new Intl\n  .DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai' })",
                # Whatever came before the final literal is overridden by it.
                "new Intl.DateTimeFormat('en-US', { ...options, timeZone: 'Asia/Shanghai' })",
                "new Intl.DateTimeFormat('en-US', { timeZone: 'America/Bogota', ...{ a: 1 }, timeZone: 'Asia/Shanghai' })",
                "new Intl.DateTimeFormat('en-US', { ...x, [key]: 1, month: 'short', ...(a ? {} : { year: 'numeric' }), timeZone: 'Asia/Shanghai' })",
                "const z = (o) => new Intl.DateTimeFormat('en-US', { ...o, timeZone: 'Asia/Shanghai' }); z({ hour: 'numeric' })",
                "d.toLocaleString('en-US', { ...options, timeZone: 'Asia/Shanghai' })",
                "d.toLocaleDateString('en-US', { month: 'short', timeZone: 'Asia/Shanghai' })",
                "d.toLocaleTimeString('en-US', { timeZone: 'Asia/Shanghai', hour: '2-digit' })",
                "d\n  .toLocaleString('en-US', { timeZone: 'Asia/Shanghai' })",
                # A number is formatted with Intl.NumberFormat, which is not a date formatter.
                "new Intl.NumberFormat('en-US').format(1234)", "const COUNT = new Intl.NumberFormat('en-US'); COUNT.format(n)",
                "// new Intl.DateTimeFormat('en-US'); d.toLocaleString(); d.getHours()",
                "/* d.getDate() */ const url = 'https://example.test'; d.getUTCHours()"):
            with self.subTest(source=source):
                self.assertEqual(self.leaks(source), [], source)

    def test_each_file_the_guard_once_exempted_fails_with_one_more_call(self):
        """No file or receiver is exempt: the former numeric call sites, written the old way, are leaks again."""
        for source in ("const count = (n) => n.toLocaleString('en-US');",
                       "const n = (v) => (Number.isInteger(v) && v >= 0 ? v : null);\nn(c.count).toLocaleString('en-US');",
                       "sized.textContent = doc.bytes.toLocaleString('en-US') + doc.budget.toLocaleString('en-US');"):
            for name in ('om-files.js', 'om-passwords.js', 't.js'):
                with self.subTest(file=name, source=source):
                    self.assertGreaterEqual(len(find_zone_leaks(name, source)), 1)


CHINA_TIME_DRIVER = LAYOUT_FIXTURES + r"""
// The device uses UTC-5 and the clock reads 17 Oct 04:30 in China, 16 Oct 15:30 on the device: every time the
// pages show must be China's, and a time 23:30 and one 00:30 China time (the same local evening) must fall on
// either side of China's midnight.
const NOW = Date.parse('2026-10-16T20:30:00Z');
const BEFORE_MIDNIGHT = '2026-10-16T15:30:00Z', AFTER_MIDNIGHT = '2026-10-16T16:30:00Z';
async function utc5Page(browser, route) {
  const context = await browser.newContext({ viewport: { width: 1366, height: 900 }, timezoneId: 'America/Bogota', locale: 'en-US' });
  await context.route('**/*', serve);
  await sockets(context);
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
  await page.clock.setFixedTime(NOW);
  await page.goto(ORIGIN + route);
  return { context, page, errors };
}
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM, headless: true });
  const report = {};
  try {
    overrideAnswer = (p, body) => {
      if (p === '/api/pm/tree') return { ok: true, tree: { ...tree, fetched_at: BEFORE_MIDNIGHT,
        unresolved_writes: [{ ...tree.unresolved_writes[0], time: AFTER_MIDNIGHT }],
        dev_login_failures: [{ ...accounts[0], history: [{ id: 'e000000000000001a', last_login: { at: '2026-10-16T06:00:00Z', outcome: 'failed' } }] }] } };
      return answer(p, body);
    };
    let s = await utc5Page(browser, '/passwords');
    const { page } = s;
    await page.getByRole('tab', { name: /^Vault,/ }).click();
    await page.waitForFunction(() => document.querySelector('#notices')?.innerText.includes('read '));
    report.zone = await page.evaluate(() => [Intl.DateTimeFormat().resolvedOptions().timeZone,
      new Date().toLocaleString('en-US', { hour: 'numeric', hour12: false })]);
    const notices = await page.locator('#notices').innerText();
    await page.getByRole('tab', { name: /^Default/ }).click();
    await page.locator('#proposal-cards article.panel dl').first().waitFor();
    report.passwords = { notices, card: await page.locator('#proposal-cards').innerText() };
    await page.getByRole('tab', { name: /^Certificates/ }).click();
    await page.locator('#certificates-list section.panel').first().waitFor();
    report.certificates = await page.locator('#certificates-list').innerText();
    report.passwords.errors = s.errors;
    await s.context.close();
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(report, null, 1));
})().catch((e) => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(chromium_reason()[0] is not None, chromium_reason()[1] or '')
class ChinaTimeChromiumTests(unittest.TestCase):
    """#765 (D15) in the system Chromium with a UTC-5 device zone, every request answered in the test (no network, no
    live browser): Passwords and Certificates show China's time, and China's midnight, not
    the device's, decides between "00:30" and "Fri 23:30"."""

    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory(prefix='om-ui-time-') as d:
            instance = instances.MAIN
            pages = pathlib.Path(d) / 'pages'
            stage_chromium_pages(pages, instance)
            (pathlib.Path(d) / 'driver.js').write_text(CHINA_TIME_DRIVER)
            p = subprocess.run(['node', str(pathlib.Path(d) / 'driver.js')], capture_output=True, text=True, timeout=120, cwd=d,
                               env={'PATH': os.environ.get('PATH', '/usr/bin'), 'HOME': d, 'MODULES': str(chromium_reason()[0]),
                                    'UI': str(UI), 'CHROMIUM': str(CHROMIUM), 'PAGES_DIR': str(pages),
                                    'INSTANCE_TITLE': instance.title, 'UI_ORIGIN': 'https://' + instance.private_name,
                                    'FRAME_WIDTH': '1920', 'FRAME_HEIGHT': '1080'})
        if p.returncode != 0:
            raise AssertionError(p.stderr[-3000:])
        cls.report = json.loads(p.stdout)

    def test_the_device_is_in_utc5_and_the_clock_is_fixed(self):
        self.assertEqual(self.report['zone'], ['America/Bogota', '15'])

    def test_passwords_show_china_time_with_chinas_day_boundary(self):
        notices = self.report['passwords']['notices']
        self.assertIn('read Fri 23:30', notices, 'a time before China midnight is yesterday there')
        self.assertIn(' at 00:30', notices, 'a time after China midnight is today there, the same local evening')
        self.assertIn('failed Fri 14:00', notices)
        self.assertEqual(self.report['passwords']['errors'], [])

    def test_the_certificate_expiry_and_acceptance_times_are_china_time(self):
        self.assertIn('Expires\nFri 13:15', self.report['passwords']['card'].replace('\n\n', '\n'))
        self.assertIn('Fri 13:00', self.report['certificates'])
        for text in (self.report['passwords']['notices'], self.report['passwords']['card'], self.report['certificates']):
            self.assertNotRegex(text, r'\d{1,2}/\d{1,2}/\d{4}|[AP]M\b|2026', 'no long or device-zone date')


class DocsSiteChromiumTests(unittest.TestCase):
    def run_site_driver(self, driver):
        import runpy
        site = ROOT / 'site'
        if not site.exists() and not (ROOT / '.git').exists():
            self.skipTest('release archive without website sources')
        build = runpy.run_path(str(site / 'build.py'))
        html = build['render']('ab' * 20)
        css = '\n'.join([*build['font_faces'](), (site / 'draw.css').read_text(), (site / 'phone.css').read_text()])
        with tempfile.TemporaryDirectory() as directory:
            index = pathlib.Path(directory) / 'index.html'
            index.write_text(html.replace('__css__', css))
            support.run_node_driver(driver, self.id(), index.as_uri())

    def test_site_font_coverage(self):
        """Chromium must draw every page character and printable ASCII with each embedded face."""
        self.run_site_driver(r"""
            import assert from 'node:assert/strict';
            import { chromiumExecutable, loadPlaywright } from './tests/ui/harness.mjs';
            const browser = await loadPlaywright().chromium.launch({executablePath: chromiumExecutable()});
            try {
                const page = await browser.newPage({offline: true});
                await page.goto(process.argv[2]);
                // The kit adds a forced-colors arrow only to links opening a new tab.
                assert.equal(await page.locator('a[target="_blank"]').count(), 0);
                await page.evaluate(async () => {
                    const content = document.body.cloneNode(true);
                    content.querySelectorAll('script, style, svg').forEach(el => el.remove());
                    const ascii = Array.from({length: 95}, (_, i) => String.fromCharCode(i + 32)).join('');
                    const chars = [...new Set(ascii + content.textContent.replace(/\s/g, ''))].join('');
                    for (const weight of [400, 700]) {
                        const probe = document.createElement('pre');
                        probe.id = 'weight-' + weight;
                        probe.textContent = chars;
                        probe.style.font = weight + ' 16px "Hack Nerd Font"';
                        document.body.append(probe);
                        await document.fonts.load(probe.style.font, chars);
                    }
                    await document.fonts.ready;
                });
                const client = await page.context().newCDPSession(page);
                await client.send('DOM.enable');
                await client.send('CSS.enable');
                const {root} = await client.send('DOM.getDocument');
                const faces = new Set();
                for (const weight of [400, 700]) {
                    const {nodeId} = await client.send('DOM.querySelector', {
                        nodeId: root.nodeId, selector: '#weight-' + weight
                    });
                    const {fonts} = await client.send('CSS.getPlatformFontsForNode', {nodeId});
                    assert.equal(fonts.length, 1, JSON.stringify({weight, fonts}));
                    assert.ok(fonts[0].isCustomFont, JSON.stringify({weight, fonts}));
                    faces.add(fonts[0].postScriptName);
                }
                assert.equal(faces.size, 2);
            } finally {
                await browser.close();
            }
        """)

    def test_site_search_keeps_block_boundaries_and_inline_digits(self):
        self.run_site_driver(r"""
            import assert from 'node:assert/strict';
            import { chromiumExecutable, loadPlaywright } from './tests/ui/harness.mjs';
            const browser = await loadPlaywright().chromium.launch({executablePath: chromiumExecutable()});
            try {
                const page = await browser.newPage({offline: true});
                await page.goto(process.argv[2]);
                await page.keyboard.press('Control+k');
                const field = page.locator('dialog input');
                const misses = [];
                for (const [query, route, phrase] of [
                    ['omctl preview plan', 'reach', 'omctl preview plan FILE checks the file'],
                    ['GitHub release 0.6.641', 'server', 'GitHub release 0.6.641 Installed 0.6.640'],
                    ['Ask you write', 'start', 'Ask you write what you want'],
                    ['Working leave it', 'turn', 'Working leave it'],
                ]) {
                    await field.fill(query);
                    const excerpts = await page.locator('.results a[href="#' + route + '"] > span').allTextContents();
                    if (!excerpts.some(text => text.includes(phrase))) misses.push({query, route, excerpts});
                }
                assert.deepEqual(misses, []);
            } finally {
                await browser.close();
            }
        """)

    def test_site_search_without_a_lead_and_keyboard_navigation(self):
        """Exercise the rendered search and navigation with the hosted Chromium fixture."""
        self.run_site_driver(r"""
                import assert from 'node:assert/strict';
                import { chromiumExecutable, loadPlaywright } from './tests/ui/harness.mjs';
                const browser = await loadPlaywright().chromium.launch({executablePath: chromiumExecutable()});
                try {
                    const page = await browser.newPage({offline: true});
                    const errors = [];
                    page.on('pageerror', error => errors.push(error.message));
                    await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', {
                        value: {writeText(text) { window.copied = text; }}
                    }));
                    await page.goto(process.argv[2]);
                    // Round 7 §§1–2: only the five drawings may show earlier styles.
                    const checkNames = async (selector, expected = true) => {
                        const root = page.locator(selector);
                        const text = await root.evaluate(el => {
                            const copy = el.cloneNode(true);
                            copy.querySelectorAll('.sample-name').forEach(mark => mark.remove());
                            return copy.textContent;
                        });
                        const names = text.match(/\bos\b/g) ?? [];
                        assert.equal(names.length > 0, expected, selector);
                        const suffixes = root.locator('.os-name:not(.sample-name *)');
                        assert.deepEqual(await suffixes.allTextContents(), names);
                        assert.ok(await suffixes.evaluateAll(marks => marks.every(mark =>
                            getComputedStyle(mark).fontWeight === '700' &&
                            getComputedStyle(mark).textDecorationLine === 'none')));
                        const slashes = root.locator('.os-slash:not(.sample-name *)');
                        assert.equal(await slashes.count(), (text.match(/j3w1\/os\b/g) ?? []).length);
                        assert.ok(await slashes.evaluateAll(marks => marks.every(mark =>
                            mark.textContent === '/' && getComputedStyle(mark).fontWeight === '400' &&
                            mark.nextElementSibling?.matches('.os-name'))));
                        assert.equal(await root.evaluate(el => {
                            const copy = el.cloneNode(true);
                            copy.querySelectorAll('.sample-name,.os-name').forEach(mark => mark.remove());
                            return /\bos\b/.test(copy.textContent);
                        }), false);
                    };
                    const color = selector => page.evaluate(selector =>
                        Array.from(document.styleSheets[0].cssRules)
                            .find(rule => rule.selectorText === selector).style.color, selector);
                    assert.equal(await color('.os-name'), 'var(--color-v5-accent)');
                    assert.equal(await color('.os-slash'), 'var(--color-v5-heading)');
                    await checkNames('.docs-brand');
                    for (const key of ['start', 'fix', 'turn', 'reach', 'server', 'parts']) {
                        await checkNames('[data-page="' + key + '"]', !['server', 'parts'].includes(key));
                    }
                    assert.ok((await page.title()).endsWith('j3w1/os'));
                    await page.locator('[data-page="start"] .copy').press('Enter');
                    assert.equal(await page.evaluate(() => window.copied), await page.locator('.paste').textContent());
                    await page.keyboard.press('Control+k');
                    const field = page.locator('dialog input');
                    await field.fill('j3w1/os');
                    await checkNames('.results');
                    assert.ok((await page.locator('.results').textContent()).includes('j3w1/os'));
                    // Both ends of each excerpt must fall on word boundaries in the original.
                    for (const result of await page.locator('.results a').all()) {
                        const key = (await result.getAttribute('href')).slice(1);
                        const source = await page.locator('[data-page="' + key + '"] article').evaluate(el =>
                            el.textContent.replace(/\s+/g, ' ').trim());
                        const excerpt = (await result.locator(':scope > span').textContent()).trim();
                        assert.ok(excerpt.includes('j3w1/os'));
                        assert.ok((' ' + source + ' ').includes(' ' + excerpt + ' '), excerpt);
                    }
                    // Round 7 §7 and round 6c §9: scan all pages, including the one without a lead.
                    for (const term of ['Fix titles', 'Example', 'absent-search-phrase']) {
                        await field.fill(term);
                        assert.equal(await page.locator('.results').textContent(), 'No results');
                    }
                    await field.fill('The parts');
                    assert.deepEqual(await page.locator('.results a').evaluateAll(links => links.map(a => a.hash)), ['#parts']);
                    await page.keyboard.press('Enter');
                    await page.locator('[data-page="parts"] h1:focus').waitFor();
                    await page.locator('[data-page="parts"] .j3-pager-prev').press('Enter');
                    await page.locator('[data-page="server"] h1:focus').waitFor();
                    await page.locator('[data-page="server"] .j3-pager-next').press('Enter');
                    await page.locator('[data-page="parts"] h1:focus').waitFor();
                    await page.locator('.docs-nav-toggle').press('Enter');
                    await page.keyboard.press('Enter');
                    await page.locator('[data-page="start"] h1:focus').waitFor();
                    assert.deepEqual(errors, []);
                } finally {
                    await browser.close();
                }
            """)


if __name__ == '__main__':
    unittest.main()
