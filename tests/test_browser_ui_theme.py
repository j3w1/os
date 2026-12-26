"""OM Browser's private UI on j3w1/theme: kit/browser/ui/static/theme.css held to the vendored component JSON.

Mocked (always). The generated stylesheet is parsed, var() is resolved through its :root, and a small cascade
(the selector forms the stylesheet uses, specificity, source order, the hover-capable media and the few user-agent
defaults that would show through) computes the colours of one specimen element per declared state of every
component the UI draws, plus the variants. Each is held to the component JSON: the state's stateRules tokens (fg,
bg, border and outline, the outline's style, width and offset read from the state's own visual text), or for a
state the JSON describes without tokens, the part tokens whose roles that text names. Static rules: roles only, no
primitive and no literal colour outside :root, radius 0, 1px or 2px borders, the mono family, no @font-face, @import
or url(), hover only for hover-capable pointers, motion within 150ms and only when the device allows it, disabled
never by opacity, the forced-colors ring, every status with its glyph, the lock's record and the deviation report.

In Chromium (when the engine's modules are installed, found as tests/test_browser_engine_suite.py finds them): the same
specimens on one static page in the system Chromium, driven through the engine's playwright-core, with each state
forced over CDP; getComputedStyle is held to the same JSON (the theme's consumption judge, ported). Nothing of this
machine is read except to find those modules and Chromium.
"""
import collections
import functools
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser

import support  # noqa: F401  (kit/lib on the path; owner guard)
from support import ROOT
from test_browser_engine_suite import engine_modules, node_major

GEN = support.tool('gen-theme')
SHEET = ROOT / 'kit/browser/ui/static/theme.css'
VENDOR = ROOT / 'vendor/j3w1-theme'
CHROMIUM = pathlib.Path('/usr/lib/chromium/chromium')
INPUT_HOVER_TARGET = 'input hover background'
#: The one reviewed ring-geometry deviation: a selected card's focus ring keeps the container ring (2px solid at -3px);
#: card.json's selected+focus-visible says 1px dashed at -2px. Only the colour follows the pin (selected.ring).
SELECTED_CARD_RING = ('card', 'selected+focus-visible')
SELECTED_CARD_RING_TARGET = 'card: selected focus-visible ring geometry'
SELECTED_CARD_UPSTREAM = ('1px', 'dashed', '-2px')
SELECTED_CARD_SHIPPED = ('2px', 'solid', '-3px')
INPUT_HOVER_ROLE = 'ce-input-hover-bg'
#: The exact 5.0.148 chrome of the Passwords pending sign-in card (lead decision): one lock colour, referenced only by the card's
#: border and by its nested warning badge's border and fill. Not a new warning palette.
PENDING_EDGE_ROLE = 'ce-pending-edge'
PENDING_EDGE_TARGET = 'pending sign-in card and badge chrome'
INPUT_COMPONENTS = {'text-field', 'textarea', 'search-field', 'select'}
#: The @supports branches the sheet draws besides media: SPEC-5.0 scrollbars (WebKit/Chromium pill, Firefox thin).
SUPPORTS_BRANCH = '@supports selector(::-webkit-scrollbar)'
SUPPORTS_FALLBACK = '@supports not selector(::-webkit-scrollbar)'


@functools.lru_cache(maxsize=None)
def component(cid):
    return json.loads((VENDOR / 'exports/components' / (cid + '.json')).read_text())


def state_rule(cid, state):
    return next(r for r in component(cid)['stateRules'] if r['state'] == state)


@functools.lru_cache(maxsize=None)
def browser_deviation(target):
    lock = json.loads((ROOT / 'theme.lock.json').read_text())
    return next(row for row in lock['deviations'] if row['component'] == 'browser-ui' and row['target'] == target)


# ---------------------------------------------------------------- colours

def colour(value):
    """A colour as (r, g, b, alpha) for comparison, or the lower-case keyword it is."""
    v = value.strip().lower()
    m = re.fullmatch(r'#([0-9a-f]{6})', v)
    if m:
        return tuple(int(m[1][i:i + 2], 16) for i in (0, 2, 4)) + (1.0,)
    m = re.fullmatch(r'rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)\s*(?:[,/]\s*([\d.]+)(%?))?\s*\)', v)
    if m:
        alpha = 1.0 if m[4] is None else float(m[4]) / (100 if m[5] else 1)
        return (int(m[1]), int(m[2]), int(m[3]), round(alpha, 2))
    if v == 'transparent':
        return (0, 0, 0, 0.0)
    return v


def transparent(value):
    c = colour(value)
    return isinstance(c, tuple) and c[3] == 0


# ---------------------------------------------------------------- the stylesheet, parsed

Rule = collections.namedtuple('Rule', 'selectors declarations media order')


def split_top(text, sep):
    """Split at sep outside parentheses, brackets and quotes."""
    out, depth, quote, cur = [], 0, None, ''
    for ch in text:
        if quote:
            quote = None if ch == quote else quote
        elif ch in '"\'':
            quote = ch
        elif ch in '([':
            depth += 1
        elif ch in ')]':
            depth -= 1
        elif depth == 0 and ch == sep:
            out.append(cur)
            cur = ''
            continue
        cur += ch
    out.append(cur)
    return [x.strip() for x in out if x.strip()]


def parse_css(text):
    """(rules, keyframes, comments): every style rule with its media query (None at top level)."""
    comments = re.findall(r'/\*(.*?)\*/', text, flags=re.S)
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    rules, keyframes = [], {}

    def walk(s, media):
        i = 0
        while True:
            j = s.find('{', i)
            if j < 0:
                if s[i:].strip():
                    raise ValueError('text outside a rule: ' + s[i:].strip()[:80])
                return
            prelude, depth, k = s[i:j].strip(), 1, j + 1
            while depth:
                depth += {'{': 1, '}': -1}.get(s[k], 0)
                k += 1
            body = s[j + 1:k - 1]
            if prelude.startswith('@media'):
                walk(body, prelude[len('@media'):].strip())
            elif prelude.startswith('@supports'):
                walk(body, prelude)      # a condition the mocked cascade (a current engine) does not satisfy: see SUPPORTS_BRANCH
            elif prelude.startswith('@keyframes'):
                keyframes[prelude.split()[1]] = body
            elif prelude.startswith('@'):
                raise ValueError('unexpected at-rule: ' + prelude)
            else:
                declarations = []
                for item in split_top(body, ';'):
                    prop, _, value = item.partition(':')
                    declarations.append((prop.strip().lower(), value.strip()))
                rules.append(Rule(tuple(split_top(prelude, ',')), declarations, media, len(rules)))
            i = k
    walk(text, None)
    return rules, keyframes, comments


@functools.lru_cache(maxsize=None)
def sheet():
    text = SHEET.read_text()
    rules, keyframes, comments = parse_css(text)
    roots = [r for r in rules if r.selectors == (':root',) and r.media is None]
    if len(roots) != 1:
        raise AssertionError('theme.css needs exactly one top-level :root rule')
    custom = {p: v for p, v in roots[0].declarations if p.startswith('--')}
    return text, rules, keyframes, comments, roots[0], custom


def resolve(value, depth=0):
    """value with every var() replaced through :root; an unknown custom property raises."""
    custom = sheet()[5]
    if depth > 12:
        raise ValueError('var() nests too deep: ' + value)

    def sub(m):
        if m[1] in custom:
            return resolve(custom[m[1]], depth + 1)
        if m[2] is not None:
            return resolve(m[2].strip(), depth + 1)
        raise KeyError('theme.css uses an undefined custom property ' + m[1])
    out = re.sub(r'var\(\s*(--[a-z0-9-]+)\s*(?:,([^()]*))?\)', sub, value)
    return out if out == value else resolve(out, depth + 1)


# ---------------------------------------------------------------- selectors and a small cascade

IDENT = re.compile(r'-?[a-zA-Z_][a-zA-Z0-9_-]*')
STATE_PSEUDOS = {'hover', 'active', 'focus', 'focus-visible', 'focus-within', 'visited'}
FORM = {'button', 'input', 'select', 'textarea', 'option', 'optgroup', 'fieldset'}


@functools.lru_cache(maxsize=None)
def parse_selector(text):
    """[(combinator before, compound)] left to right; a compound is (tag, classes, attrs, pseudos, pseudo-element)."""
    parts, comb, i, n = [], None, 0, len(text)
    tag, classes, attrs, pseudos, element, started = None, [], [], [], None, False

    def close():
        parts.append((comb, (tag, tuple(classes), tuple(attrs), tuple(pseudos), element)))
    while i < n:
        ch = text[i]
        if ch in ' >+~':
            j = i
            while j < n and text[j] == ' ':
                j += 1
            c = ' '
            if j < n and text[j] in '>+~':
                c, j = text[j], j + 1
                while j < n and text[j] == ' ':
                    j += 1
            if started:
                close()
                comb, tag, classes, attrs, pseudos, element, started = c, None, [], [], [], None, False
            i = j
            continue
        started = True
        if ch == '*':
            i += 1
        elif ch == '.':
            m = IDENT.match(text, i + 1)
            classes.append(m[0])
            i = m.end()
        elif ch == '[':
            j = text.index(']', i)
            m = re.fullmatch(r'([a-z-]+)(?:="([^"]*)")?', text[i + 1:j])
            if not m:
                raise ValueError('unsupported attribute selector in ' + text)
            attrs.append((m[1], m[2]))
            i = j + 1
        elif text.startswith('::', i):
            m = IDENT.match(text, i + 2)
            element = m[0]
            i = m.end()
        elif ch == ':':
            m = IDENT.match(text, i + 1)
            name, i, arg = m[0], m.end(), None
            if i < n and text[i] == '(':
                depth, k = 1, i + 1
                while depth:
                    depth += {'(': 1, ')': -1}.get(text[k], 0)
                    k += 1
                arg, i = text[i + 1:k - 1], k
            pseudos.append((name, arg))
        else:
            m = IDENT.match(text, i)
            if not m:
                raise ValueError('cannot parse selector ' + text)
            tag, i = m[0].lower(), m.end()
    close()
    return tuple(parts)


@functools.lru_cache(maxsize=None)
def specificity(text):
    a = b = c = 0
    for _, (tag, classes, attrs, pseudos, element) in parse_selector(text):
        b += len(classes) + len(attrs)
        c += bool(tag) + bool(element)
        for name, arg in pseudos:
            if name in ('not', 'has', 'is'):
                inner = max(specificity(x) for x in split_top(arg, ','))
                a, b, c = a + inner[0], b + inner[1], c + inner[2]
            elif name != 'where':
                b += 1
    return (a, b, c)


class Node:
    def __init__(self, tag, attrs, parent):
        self.tag, self.attrs, self.parent, self.children, self.text, self.forced = tag, dict(attrs), parent, [], '', set()
        if parent is not None:
            parent.children.append(self)

    @property
    def classes(self):
        return (self.attrs.get('class') or '').split()

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def previous(self):
        if self.parent is None:
            return None
        siblings = self.parent.children
        i = siblings.index(self)
        return siblings[i - 1] if i else None


class Builder(HTMLParser):
    VOID = {'input', 'br', 'img', 'meta', 'link', 'hr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node('html', {}, None)
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, [(k, v if v is not None else '') for k, v in attrs], self.cur)
        if tag not in self.VOID:
            self.cur = node

    def handle_endtag(self, tag):
        node = self.cur
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.cur = node.parent

    def handle_data(self, data):
        self.cur.text += data


def pseudo(node, name, arg):
    a = node.attrs
    if name == 'root':
        return node.parent is None
    if name in STATE_PSEUDOS:
        return name in node.forced
    if name == 'disabled':
        return node.tag in FORM and 'disabled' in a
    if name == 'checked':
        return (node.tag == 'input' and a.get('type') in ('checkbox', 'radio') and 'checked' in a) or \
               (node.tag == 'option' and 'selected' in a)
    if name == 'indeterminate':
        return (node.tag == 'input' and 'data-indeterminate' in a) or (node.tag == 'progress' and 'value' not in a)
    if name == 'placeholder-shown':
        return node.tag in ('input', 'textarea') and 'placeholder' in a and \
            not (a.get('value') if node.tag == 'input' else node.text.strip())
    if name == 'not':
        return not any(matches(node, x) for x in split_top(arg, ','))
    if name == 'has':
        for x in split_top(arg, ','):
            if len(parse_selector(x)) != 1:
                raise ValueError(':has() with a combinator is not modelled: ' + x)
            if any(matches(d, x) for d in node.walk() if d is not node):
                return True
        return False
    raise ValueError('pseudo-class :%s is not modelled; teach the test before using it' % name)


def compound_matches(node, compound):
    tag, classes, attrs, pseudos, _ = compound
    return (not tag or node.tag == tag) and all(c in node.classes for c in classes) and \
        all(k in node.attrs and (v is None or node.attrs[k] == v) for k, v in attrs) and \
        all(pseudo(node, n, arg) for n, arg in pseudos)


def matches(node, text):
    parts = parse_selector(text)

    def at(i, n):
        comb, compound = parts[i]
        if not compound_matches(n, compound):
            return False
        if i == 0:
            return True
        if comb == ' ':
            p = n.parent
            while p is not None:
                if at(i - 1, p):
                    return True
                p = p.parent
            return False
        if comb == '>':
            return n.parent is not None and at(i - 1, n.parent)
        if comb == '+':
            prev = n.previous()
            return prev is not None and at(i - 1, prev)
        raise ValueError('combinator %r is not modelled' % comb)
    return at(len(parts) - 1, node)


SIDES = ('top', 'right', 'bottom', 'left')
LOGICAL = {'inline-start': 'left', 'inline-end': 'right', 'block-start': 'top', 'block-end': 'bottom'}
STYLES = {'none', 'hidden', 'solid', 'dashed', 'dotted', 'double', 'groove', 'ridge', 'inset', 'outset'}


def width_style_colour(value):
    """A border or outline shorthand as (width, style, colour), with the initial value for what it omits."""
    width, style, col = 'medium', 'none', 'currentcolor'
    for token in split_top(value, ' '):
        t = token.lower()
        if t in STYLES:
            style = t
        elif re.fullmatch(r'-?\d+(\.\d+)?(px)?|thin|medium|thick', t):
            width = t if t.endswith('px') or not t[0].isdigit() else t + 'px'
        else:
            col = token
    return width, style, col


def expand(prop, value):
    """Longhands for the shorthands theme.css uses (values already resolved)."""
    if prop == 'border' or prop.startswith('border-') and prop[7:] in SIDES + tuple(LOGICAL):
        sides = SIDES if prop == 'border' else (LOGICAL.get(prop[7:], prop[7:]),)
        w, s, c = width_style_colour(value)
        return [(f'border-{side}-{part}', v) for side in sides for part, v in (('width', w), ('style', s), ('color', c))]
    m = re.fullmatch(r'border-(color|width|style)', prop)
    if m:
        return [(f'border-{side}-{m[1]}', value) for side in SIDES]
    m = re.fullmatch(r'border-(top|right|bottom|left|inline-start|inline-end|block-start|block-end)-(color|width|style)', prop)
    if m:
        return [(f'border-{LOGICAL.get(m[1], m[1])}-{m[2]}', value)]
    if prop == 'outline':
        if value.strip() == 'none':
            return [('outline-style', 'none')]
        w, s, c = width_style_colour(value)
        return [('outline-width', w), ('outline-style', s), ('outline-color', c)]
    if prop == 'font':
        return [('font-family', value), ('font-style', value)] if value == 'inherit' else [('font', value)]
    return [(prop, value)]


#: What a user-agent stylesheet would show through where theme.css says nothing: a control keeps its own text
#: colour, field or button fill and border; a link its link colour; a fieldset or a dialog its border and fill.
UA_COLOUR = {'a', 'button', 'input', 'select', 'textarea'}
UA_FILL = {'button', 'input', 'select', 'textarea', 'dialog'}
UA_BORDER = {'button', 'input', 'select', 'textarea', 'fieldset', 'dialog'}


def declared(node, element):
    """node's (or its pseudo-element's) cascaded author longhands, resolved."""
    hits = []
    for rule in sheet()[1]:
        if rule.media not in (None, '(hover: hover)'):
            continue
        best = None
        for sel in rule.selectors:
            if parse_selector(sel)[-1][1][4] == element and matches(node, sel):
                best = max(best or (0, 0, 0), specificity(sel))
        if best is not None:
            hits.append((best, rule.order, rule))
    out = {}
    for _, _, rule in sorted(hits, key=lambda h: (h[0], h[1])):
        for prop, value in rule.declarations:
            if not prop.startswith('--'):
                out.update(expand(prop, resolve(value)))
    return out


class Mock:
    """The cascade over one specimen: html > body > div.specimen > the specimen's markup."""

    def __init__(self, markup, force):
        b = Builder()
        b.feed('<body><div class="specimen">' + markup + '</div></body>')
        self.body = b.root.children[0]
        self.wrapper = self.body.children[0]
        for selector, classes in force.items():
            self.find(selector).forced.update(classes)

    def find(self, selector):
        if not selector:
            return self.wrapper.children[0]
        for node in self.wrapper.walk():
            if node is not self.wrapper and matches(node, selector):
                return node
        raise AssertionError('specimen has no element for ' + selector)

    @functools.lru_cache(maxsize=None)
    def styles(self, node, element):
        return declared(node, element)

    def prop(self, node, element, name):
        """A computed value for the few properties the checks read, with inheritance where CSS has it."""
        d = self.styles(node, element)
        v = d.get(name)
        v = v.lower() if v is not None and v.lower() in ('currentcolor', 'inherit') else v
        if name in ('color', 'font-family', 'font-style'):
            if v is None and element is None and name == 'color' and node.tag in UA_COLOUR:
                return 'ua:' + node.tag
            if v is None and element is None and name == 'font-family' and node.tag in FORM - {'option', 'optgroup', 'fieldset'}:
                return 'ua:font'
            if v is None or v in ('inherit', 'currentcolor'):
                parent = node if element else node.parent
                return self.prop(parent, None, name) if parent is not None else 'ua:root'
            return v
        if v == 'currentcolor' or (v == 'inherit' and name.endswith('color')):
            return self.prop(node, element, 'color')
        if v is None:
            if element is None and name == 'background-color' and node.tag in UA_FILL:
                return 'ua:fill'
            if element is None and name.startswith('border-') and node.tag in UA_BORDER:
                return 'ua:border'
            if name.startswith('border-') and name.endswith('-color') or name == 'outline-color':
                return self.prop(node, element, 'color')
            return {'background-color': 'transparent', 'outline-style': 'none', 'outline-width': 'medium',
                    'outline-offset': '0px', 'border-top-left-radius': '0px'}.get(name) or \
                ('none' if name.endswith('-style') else 'medium' if name.endswith('-width') else None)
        return v

    def raw(self, target, props):
        selector, _, element = target.partition('::')
        node, element = self.find(selector), element or None
        chain, n = [(node, element)], node
        if element is None:
            n = node.parent
        while len(chain) < 3 and n is not None:
            chain.append((n, None))
            n = n.parent
        bg, n, e = self.prop(node, element, 'background-color'), (node if element else node.parent), None
        while transparent(bg) and n is not None:
            bg, n = self.prop(n, None, 'background-color'), n.parent
        return {
            'color': self.prop(node, element, 'color'),
            'bg': self.prop(node, element, 'background-color'), 'bg_effective': bg,
            'chain': [{side: [self.prop(c, ce, f'border-{side}-{p}') for p in ('style', 'width', 'color')]
                       for side in SIDES} for c, ce in chain],
            'outline': [self.prop(node, element, 'outline-' + p) for p in ('style', 'width', 'color', 'offset')],
            'radius': self.styles(node, element).get('border-radius', '0px'),
            'font': self.prop(node, element, 'font-family'),
            'props': {p: self.styles(node, element).get(p) for p in props},
        }


# ---------------------------------------------------------------- specimens: one element per declared state

Spec = collections.namedtuple('Spec', 'cid state html target force expect extra side props variant')


def S(cid, state, markup, target='', force=None, expect=None, extra=None, side='top', props=None, variant=''):
    return Spec(cid, state, markup, target, force or {}, expect, extra or {}, side, props or {}, variant)


H, FV, A, FW = ['hover'], ['focus-visible'], ['active'], ['focus-within']
DIS = {'fg': 'root.text-disabled', 'bg': 'root.bg-disabled', 'border': 'root.border-disabled'}


def button(cls='button', attrs=''):
    return f'<button class="{cls}" type="button"{attrs}>Save</button>'


def choice(family, kind, attrs='', legend='Options'):
    return (f'<fieldset class="{family}-group"><legend>{legend}</legend>'
            f'<label class="{family}"><input class="{family}-input" type="{kind}" name="n{{id}}"{attrs}> Option</label>'
            '</fieldset>')


def field(attrs='', box=''):
    return (f'<div class="text-field"{box}><input class="text-field-input" type="text" aria-label="Username"{attrs}>'
            '<span class="text-field-glyph" aria-hidden="true">⋯</span></div>')


def search(attrs='', box=''):
    return (f'<div class="search-field" role="search"{box}><span class="search-field-icon" aria-hidden="true">/</span>'
            f'<input class="search-field-input" type="search" aria-label="Search" placeholder="Search accounts"{attrs}>'
            '<span class="search-field-glyph" aria-hidden="true">⋯</span>'
            '<button class="search-field-clear" type="button" aria-label="Clear">x</button></div>')


def select(attrs=''):
    return (f'<div class="select"><select class="select-input" aria-label="Partition"{attrs}>'
            '<option>prod</option><option>dev</option></select></div>')


def switch(attrs=''):
    return (f'<span class="switch-field"><span class="switch-name">Sync</span><button class="switch" type="button" '
            f'role="switch" aria-label="Sync"{attrs}><span class="switch-thumb"></span></button>'
            '<span class="switch-state">Off</span></span>')


def file_input(native='', root=''):
    return (f'<div class="file-input"{root}><input class="file-input-native" id="f{{id}}" type="file"{native}>'
            '<label class="file-input-button" for="f{id}">Choose files</label>'
            '<span class="file-input-status">No file chosen</span><div class="file-input-progress"></div></div>')


def card(attrs='', tag='article', inner=''):
    return (f'<{tag} class="card"{attrs}><h3 class="card-title">Title</h3>'
            f'<p class="card-meta">Meta</p>{inner}</{tag}>')


def listbox(container=''):
    return (f'<ul class="list" role="listbox" aria-label="Accounts"{container}>'
            '<li class="list-option" role="option" aria-selected="false" tabindex="-1" data-a>alpha'
            '<span class="list-meta">2d</span></li>'
            '<li class="list-option" role="option" aria-selected="true" tabindex="0" data-s>beta</li>'
            '<li class="list-option" role="option" aria-selected="false" aria-disabled="true" data-d>gamma</li></ul>')


def nav(extra_class='', selected=False):
    sel = ' aria-selected="true"' if selected else ''
    return (f'<nav class="sidebar-nav{extra_class}" aria-label="Pages"><ul class="sidebar-nav-list">'
            '<li><a class="sidebar-nav-link" href="#b" aria-current="page" data-c>'
            '<span class="sidebar-nav-label">Browser</span></a></li>'
            f'<li><a class="sidebar-nav-link" href="#p" data-a{sel}><span class="sidebar-nav-label">Passwords</span></a></li>'
            '<li><button class="sidebar-nav-link" type="button" aria-expanded="true" data-g>'
            '<span class="sidebar-nav-label">Files</span></button><ul class="sidebar-nav-list">'
            '<li><a class="sidebar-nav-link" href="#f">Uploads</a></li></ul></li></ul></nav>')


def tablist(disabled=False):
    return ('<div class="tabs" role="tablist" aria-label="Account">'
            '<button class="tab" role="tab" type="button" aria-selected="true" data-s>History</button>'
            '<button class="tab" role="tab" type="button" aria-selected="false" data-a>Notes</button>'
            f'<button class="tab" role="tab" type="button" aria-selected="false" data-d{" disabled" if disabled else ""}>'
            'Audit</button></div>')


def table(body=None, attrs=''):
    rows = body or ('<tr data-a tabindex="-1"><td>example.test</td><td>user1</td></tr>'
                    '<tr aria-selected="true" tabindex="0" data-s><td>example.test</td><td>user2</td></tr>')
    return (f'<table class="table"{attrs}><caption>Accounts</caption><thead><tr><th scope="col">Site</th>'
            f'<th scope="col" aria-sort="ascending" data-h>User</th></tr></thead><tbody>{rows}</tbody></table>')


def scrollbar():
    return ('<div class="scrollbar" tabindex="0" role="region" aria-label="Log"><ul><li>Row</li></ul></div>')


def toolbar(attrs=''):
    return ('<div class="toolbar" role="toolbar" aria-label="Viewer">'
            f'<button class="toolbar-button" type="button" data-a{attrs}>Take control</button>'
            '<div class="toolbar-separator" role="separator" aria-orientation="vertical"></div>'
            '<button class="toolbar-button" type="button" aria-pressed="true" data-t>Keyboard</button></div>')


def alert(tone='danger', role='alert'):
    return (f'<div class="alert {tone}" role="{role}"><div class="alert-content"><p class="alert-title">Title</p>'
            '<p class="alert-text">Text</p></div><button class="alert-close" type="button" aria-label="Dismiss">x</button></div>')


def toast(tone='', inner=''):
    return ('<div class="toasts" role="region" aria-label="Notifications">'
            f'<div class="toast{" " + tone if tone else ""}" role="status" data-t><p class="toast-text">Copied</p>'
            '<button class="toast-action" type="button">Undo</button>'
            f'<button class="toast-close" type="button" aria-label="Dismiss">x</button>{inner}</div></div>')


def progress(value=' value="40"', field_class=''):
    return (f'<div class="progress-field{field_class}"><label class="progress-label" for="p{{id}}">Import</label>'
            f'<progress class="progress" id="p{{id}}" max="100"{value}></progress>'
            '<span class="progress-value">40%</span><p class="progress-detail">2 of 5</p></div>')


DIALOG = ('<dialog class="dialog"{open} aria-labelledby="d{{id}}"><div class="dialog-header">'
          '<h2 class="dialog-title" id="d{{id}}">Confirm</h2>'
          '<button class="dialog-close" type="button" aria-label="Close">x</button></div>'
          '<p>Text</p><p class="dialog-note">Note</p></dialog>')
OPEN = DIALOG.format(open=' open')

SPECS = [
    # alert.json
    S('alert', 'default', alert()),
    S('alert', 'default', alert(), target='.alert-text', expect={'fg': 'body.text'}, variant='body'),
    S('alert', 'hover', alert(), target='.alert-close', force={'.alert-close': H}),
    S('alert', 'focus-visible', alert('info', 'status'), target='.alert-close', force={'.alert-close': FV}),
    *[S('alert', 'default', alert(tone, 'status'), expect={'fg': tone + '.text', 'bg': tone + '.bg', 'border': tone + '.border'},
        variant=tone) for tone in ('warning', 'success', 'info', 'neutral')],
    # badge.json
    S('badge', 'default', '<span class="badge danger">3 failed</span>'),
    S('badge', 'empty', '<span class="badge empty danger" role="img" aria-label="Failed"></span>'),
    *[S('badge', 'default', f'<span class="badge {tone}">word</span>',
        expect={'fg': tone + '.text', 'bg': tone + '.bg', 'border': tone + '.border'}, variant=tone)
      for tone in ('warning', 'success', 'info', 'neutral')],
    S('badge', 'default', '<span class="badge outline warning">word</span>',
      expect={'fg': 'warning.outline-text', 'border': 'warning.border'}, variant='outline'),
    S('badge', 'default', '<span class="badge count">4</span>', expect={'fg': 'count.text', 'bg': 'count.bg'}, variant='count'),
    # button.json
    S('button', 'default', button(), extra={'border': 'root.border'}),
    S('button', 'hover', button(), force={'': H}),
    S('button', 'focus-visible', button(), force={'': FV}),
    S('button', 'active', button(), force={'': A}, extra={'border': 'root.border-active'}),
    S('button', 'disabled', button(attrs=' disabled'), expect=DIS),
    S('button', 'disabled', button(attrs=' aria-disabled="true"'), force={'': H}, expect=DIS, variant='aria-disabled hovered'),
    S('button', 'loading', button(attrs=' aria-busy="true"'), force={'': H}),
    S('button', 'loading', button(attrs=' aria-busy="true"'), target='button::before', expect={'fg': 'loading.glyph'},
      props={'content': '"⋯" / ""'}, variant='glyph'),
    S('button', 'default', button('button secondary'), expect={'fg': 'secondary.text', 'bg': 'secondary.bg',
                                                               'border': 'secondary.border'}, variant='secondary'),
    S('button', 'hover', button('button secondary'), force={'': H}, expect={'fg': 'secondary.text', 'bg': 'secondary.bg-hover'},
      variant='secondary'),
    S('button', 'active', button('button secondary'), force={'': A},
      expect={'bg': 'secondary.bg-active', 'border': 'secondary.border-active'}, variant='secondary'),
    S('button', 'focus-visible', button('button secondary'), force={'': FV}, expect={'outline': 'secondary.ring'},
      variant='secondary'),
    S('button', 'disabled', button('button secondary', ' disabled'), expect=DIS, variant='secondary'),
    S('button', 'hover', button('button tertiary'), force={'': H}, expect={'fg': 'tertiary.text', 'bg': 'tertiary.bg-hover'},
      variant='tertiary'),
    S('button', 'active', button('button tertiary'), force={'': A},
      expect={'bg': 'tertiary.bg-active', 'border': 'tertiary.border-active'}, variant='tertiary'),
    S('button', 'focus-visible', button('button tertiary'), force={'': FV},
      expect={'outline': 'role:interaction.focus.ring'}, variant='tertiary'),
    S('button', 'default', button('button destructive'), expect={'fg': 'destructive.text', 'border': 'destructive.border'},
      variant='destructive'),
    S('button', 'hover', button('button destructive'), force={'': H},
      expect={'fg': 'destructive.text-hover', 'bg': 'destructive.bg-hover'}, variant='destructive'),
    S('button', 'focus-visible', button('button destructive'), force={'': H + FV},
      expect={'outline': 'role:action.destructive.hover-text'}, variant='destructive on its hover fill'),
    S('button', 'active', button('button destructive'), force={'': A},
      expect={'bg': 'destructive.bg-active', 'border': 'destructive.border-active'}, variant='destructive'),
    S('button', 'default', button('button destructive-filled'),
      expect={'fg': 'destructive.text-filled', 'bg': 'destructive.bg-filled'}, variant='destructive-filled'),
    S('button', 'focus-visible', button('button destructive-filled'), force={'': FV},
      expect={'outline': 'destructive.text-filled'}, variant='destructive-filled'),
    # card.json
    S('card', 'default', card(), extra={'border': 'root.border'}),
    S('card', 'default', card(), target='.card-title', expect={'fg': 'title.text'}, variant='title'),
    S('card', 'default', card(), target='.card-meta', expect={'fg': 'meta.text'}, variant='meta'),
    S('card', 'hover', card(' href="#c"', 'a'), force={'': H}),
    S('card', 'hover', card(), force={'': H}, expect={'bg': 'root.bg', 'border': 'root.border'}, variant='static: no hover'),
    S('card', 'focus-visible', card(' href="#c"', 'a'), force={'': FV}),
    S('card', 'selected', '<div role="listbox" aria-label="Accounts">' + card(' role="option" aria-selected="true" tabindex="0"', 'div')
      + '</div>', target='.card'),
    S('card', 'selected', '<div role="listbox" aria-label="Accounts">' + card(' role="option" aria-selected="true" tabindex="0"', 'div')
      + '</div>', target='.card-title', expect={'fg': 'rule:selected'}, variant='every line'),
    S('card', 'selected+focus-visible', '<div role="listbox" aria-label="Accounts">'
      + card(' role="option" aria-selected="true" tabindex="0"', 'div') + '</div>', target='.card', force={'.card': FV}),
    # checkbox.json
    S('checkbox', 'default', choice('checkbox', 'checkbox'), target='input'),
    S('checkbox', 'default', choice('checkbox', 'checkbox'), target='label', expect={'fg': 'text.default'}, variant='text'),
    S('checkbox', 'default', choice('checkbox', 'checkbox'), target='legend', expect={'fg': 'legend.text'}, variant='legend'),
    S('checkbox', 'hover', choice('checkbox', 'checkbox'), target='input', force={'label': H}),
    S('checkbox', 'hover', choice('checkbox', 'checkbox', ' checked'), target='input', force={'label': H},
      expect={'bg': 'box.bg-checked-hover'}, variant='checked'),
    S('checkbox', 'focus-visible', choice('checkbox', 'checkbox'), target='input', force={'input': FV}),
    S('checkbox', 'checked', choice('checkbox', 'checkbox', ' checked'), target='input', extra={'border': 'box.border'}),
    S('checkbox', 'checked', choice('checkbox', 'checkbox', ' checked'), target='input::before', expect={'fg': 'box.glyph'},
      props={'content': '"✓" / ""'}, variant='glyph'),
    S('checkbox', 'mixed', choice('checkbox', 'checkbox', ' data-indeterminate'), target='input'),
    S('checkbox', 'mixed', choice('checkbox', 'checkbox', ' data-indeterminate'), target='input::before',
      expect={'fg': 'box.glyph'}, props={'content': '"–" / ""'}, variant='glyph'),
    S('checkbox', 'checked+focus-visible', choice('checkbox', 'checkbox', ' checked'), target='input', force={'input': FV}),
    S('checkbox', 'checked+disabled', choice('checkbox', 'checkbox', ' checked disabled'), target='input',
      force={'label': H}, expect={'fg': 'box.glyph-disabled', 'bg': 'box.bg-disabled', 'border': 'box.border-disabled'}),
    S('checkbox', 'disabled', choice('checkbox', 'checkbox', ' disabled'), target='input', force={'label': H},
      expect={'bg': 'box.bg-disabled', 'border': 'box.border-disabled'}),
    S('checkbox', 'disabled', choice('checkbox', 'checkbox', ' disabled'), target='label', expect={'fg': 'text.disabled'},
      variant='text'),
    S('checkbox', 'invalid', choice('checkbox', 'checkbox', ' aria-invalid="true"'), target='input',
      extra={'border-width': '2px'}),
    S('checkbox', 'required', choice('checkbox', 'checkbox', ' required',
                                     'Options <span class="required-mark" aria-hidden="true">*</span>'), target='input'),
    S('checkbox', 'required', choice('checkbox', 'checkbox', ' required',
                                     'Options <span class="required-mark" aria-hidden="true">*</span>'),
      target='.required-mark', expect={'fg': 'legend.required-mark'}, variant='mark'),
    # dialog.json
    S('dialog', 'default', OPEN),
    S('dialog', 'default', OPEN, target='.dialog-title', expect={'fg': 'title.text'}, variant='title'),
    S('dialog', 'default', OPEN, target='.dialog-note', expect={'fg': 'note.text'}, variant='note'),
    S('dialog', 'open', OPEN),
    S('dialog', 'closed', DIALOG.format(open=''), expect={}, props={'display': 'none'}),
    S('dialog', 'focus-trapped', OPEN, force={'': FV}),
    S('dialog', 'hover', OPEN, target='.dialog-close', force={'.dialog-close': H}),
    S('dialog', 'focus-visible', OPEN, target='.dialog-close', force={'.dialog-close': FV}),
    S('dialog', 'reduced-motion', OPEN, props={'animation-name': 'none'}),
    # empty-state.json
    S('empty-state', 'default', '<div class="empty-state"><span class="empty-state-glyph" aria-hidden="true">.</span>'
      '<h3 class="empty-state-heading">No accounts</h3><p class="empty-state-text">Import a file.</p></div>',
      extra={'border': 'root.border'}),
    S('empty-state', 'default', '<div class="empty-state"><h3 class="empty-state-heading">No accounts</h3></div>',
      target='.empty-state-heading', expect={'fg': 'heading.text'}, variant='heading'),
    # file-input.json
    S('file-input', 'default', file_input(), target='.file-input-button'),
    S('file-input', 'hover', file_input(), target='.file-input-button', force={'.file-input-button': H}),
    S('file-input', 'focus-visible', file_input(), target='.file-input-button', force={'.file-input-native': FV}),
    S('file-input', 'drop-target', file_input(root=' data-drop-target').replace('class="file-input"', 'class="file-input drop-zone"'),
      extra={'border-style': 'dashed'}),
    S('file-input', 'invalid', file_input(' aria-invalid="true"'), target='.file-input-button', extra={'border-width': '2px'}),
    S('file-input', 'disabled', file_input(' disabled'), target='.file-input-button', force={'.file-input-button': H},
      expect={'fg': 'button.text-disabled', 'bg': 'button.bg-disabled', 'border': 'button.border-disabled'}),
    S('file-input', 'loading', file_input(root=' aria-busy="true"'), target='.file-input-progress',
      expect={'bg': 'progress.track'}, props={'display': 'block'}),
    S('file-input', 'default', file_input(), target='.file-input-progress', expect={}, props={'display': 'none'},
      variant='progress hidden at rest'),
    # icon-button.json
    S('icon-button', 'default', button('icon-button')),
    S('icon-button', 'hover', button('icon-button'), force={'': H}),
    S('icon-button', 'focus-visible', button('icon-button'), force={'': FV}),
    S('icon-button', 'active', button('icon-button'), force={'': A}),
    S('icon-button', 'disabled', button('icon-button', ' disabled'), force={'': H}, expect=DIS),
    S('icon-button', 'toggled', button('icon-button', ' aria-pressed="true"'), extra={'border': 'root.border-toggled'}),
    S('icon-button', 'toggled+focus-visible', button('icon-button', ' aria-pressed="true"'), force={'': FV}),
    # link.json
    S('link', 'default', '<a class="link" href="#here">Docs</a>', extra={'text-decoration-color': 'root.underline'}),
    S('link', 'hover', '<a class="link" href="#here">Docs</a>', force={'': H}),
    S('link', 'focus-visible', '<a class="link" href="#here">Docs</a>', force={'': FV}),
    S('link', 'visited', '<a class="link" href="#here">Docs</a>', force={'': ['visited']}),
    S('link', 'current', '<a class="link" href="#here" aria-current="page">Docs</a>', force={'': H}, side='bottom',
      extra={'border-width': '2px'}),
    S('link', 'default', '<a class="link standalone" href="#here">All accounts</a>', target='a::after',
      expect={'fg': 'icon.stroke'}, props={'content': '"→" / ""'}, variant='standalone arrow'),
    # list.json
    S('list', 'default', listbox(), target='[data-a]'),
    S('list', 'default', listbox(), target='[data-a] .list-meta', expect={'fg': 'meta.text'}, variant='meta'),
    S('list', 'hover', listbox(), target='[data-a]', force={'[data-a]': H}),
    S('list', 'focus-visible', listbox(), target='[data-a]', force={'[data-a]': FV}),
    S('list', 'selected', listbox(), target='[data-s]', force={'.list': FW}),
    S('list', 'selected', listbox(), target='[data-s]::before', force={'.list': FW}, expect={'fg': 'check.glyph'},
      props={'content': '"✓" / ""'}, variant='check'),
    S('list', 'selected+focus-visible', listbox(), target='[data-s]', force={'.list': FW, '[data-s]': FV}),
    S('list', 'selected+container-inactive', listbox(), target='[data-s]', force={'[data-s]': H}),
    S('list', 'disabled', listbox(), target='[data-d]', force={'[data-d]': H}, expect={'fg': 'row.text-disabled', 'bg': 'root.bg'}),
    # loading-indicator.json
    S('loading-indicator', 'default', '<span class="loading-indicator" role="status" aria-busy="true">Loading</span>'),
    S('loading-indicator', 'default', '<span class="loading-indicator" role="status" aria-busy="true">Loading</span>',
      target='span::before', expect={'fg': 'glyph.text'}, props={'content': '"⋯" / ""'}, variant='glyph'),
    S('loading-indicator', 'reduced-motion', '<span class="loading-indicator" role="status" aria-busy="true">Loading</span>',
      props={'animation-name': 'none'}),
    # progress.json
    S('progress', 'default', progress(), target='.progress-value', expect={'fg': 'rule', 'bg': 'rule'}),
    S('progress', 'default', progress(), target='progress', expect={'border': 'rule', 'bg': 'track.bg'}, variant='track'),
    S('progress', 'busy', progress(''), target='progress', expect={'bg': 'track.bg'},
      props={'background-image': 'stripes'}),
    S('progress', 'error', progress(field_class=' error'), target='.progress-detail', expect={'fg': 'rule', 'bg': 'rule'}),
    S('progress', 'error', progress(field_class=' error'), target='progress', expect={'border': 'rule'}, variant='track'),
    S('progress', 'error', progress(field_class=' error'), target='.progress-label::before', expect={'fg': 'error.text'},
      props={'content': '"✕" / ""'}, variant='glyph'),
    S('progress', 'reduced-motion', progress(''), target='progress', expect={}, props={'animation-name': 'none'}),
    # radio-group.json
    S('radio-group', 'default', choice('radio', 'radio'), target='input'),
    S('radio-group', 'hover', choice('radio', 'radio'), target='input', force={'label': H}),
    S('radio-group', 'focus-visible', choice('radio', 'radio'), target='input', force={'input': FV}),
    S('radio-group', 'checked', choice('radio', 'radio', ' checked'), target='input', extra={'border': 'box.border'}),
    S('radio-group', 'checked', choice('radio', 'radio', ' checked'), target='input::before', expect={'bg': 'box.dot'},
      variant='inner square'),
    S('radio-group', 'checked+focus-visible', choice('radio', 'radio', ' checked'), target='input', force={'input': FV}),
    S('radio-group', 'disabled', choice('radio', 'radio', ' disabled'), target='input', force={'label': H},
      expect={'bg': 'box.bg-disabled', 'border': 'box.border-disabled'}),
    S('radio-group', 'disabled', choice('radio', 'radio', ' checked disabled'), target='input::before',
      expect={'bg': 'box.dot-disabled'}, variant='inner square'),
    S('radio-group', 'invalid', choice('radio', 'radio', ' aria-invalid="true"'), target='input', extra={'border-width': '2px'}),
    S('radio-group', 'required', choice('radio', 'radio', ' required',
                                        'Partition <span class="required-mark" aria-hidden="true">*</span>'), target='input'),
    S('radio-group', 'required', choice('radio', 'radio', ' required',
                                        'Partition <span class="required-mark" aria-hidden="true">*</span>'),
      target='.required-mark', expect={'fg': 'legend.required-mark'}, variant='mark'),
    # scrollbar.json (D-046): the opt-in bounded region; the page and every container carry the same contract (ScrollbarContractTests)
    S('scrollbar', 'default', scrollbar(), extra={'border': 'root.border'}),
    S('scrollbar', 'hover', scrollbar(), force={'': H}),
    S('scrollbar', 'active', scrollbar(), force={'': A}),
    S('scrollbar', 'focus-visible', scrollbar(), force={'': FV}),
    # search-field.json
    S('search-field', 'default', search()),
    S('search-field', 'default', search(), target='.search-field-icon', expect={'fg': 'icon.stroke'}, variant='magnifier'),
    S('search-field', 'hover', search(), force={'': H}),
    S('search-field', 'focus-visible', search(), force={'input': FV}),
    S('search-field', 'placeholder-shown', search(), target='input::placeholder', props={'font-style': 'italic'}),
    S('search-field', 'placeholder-shown', search(), target='.search-field-clear', expect={}, props={'display': 'none'},
      variant='no clear button'),
    S('search-field', 'filled', search(' value="alpha"'), expect={'fg': 'rule:default', 'bg': 'rule:default',
                                                                 'border': 'rule:default'}),
    S('search-field', 'filled', search(' value="alpha"'), target='.search-field-clear', expect={'fg': 'clear.text'},
      props={'display': 'block'}, variant='clear button'),
    S('search-field', 'loading', search(box=' aria-busy="true"')),
    S('search-field', 'loading', search(box=' aria-busy="true"'), target='.search-field-glyph', expect={'fg': 'loading.glyph'},
      props={'display': 'flex'}, variant='glyph'),
    S('search-field', 'disabled', search(' disabled'), force={'': H}, expect={'bg': 'root.bg-disabled', 'border': 'root.border-disabled'}),
    S('search-field', 'disabled', search(' disabled'), target='input', expect={'fg': 'input.text-disabled'}, variant='text'),
    S('search-field', 'no-results', search(' value="zeta"') + '<p class="search-field-status" role="status">No results</p>'),
    S('search-field', 'no-results', search(' value="zeta"') + '<p class="search-field-status" role="status">No results</p>',
      target='.search-field-status', expect={'fg': 'status.text'}, variant='status line'),
    # select.json
    S('select', 'default', select()),
    S('select', 'hover', select(), force={'': H}),
    S('select', 'focus-visible', select(), force={'select': FV}),
    S('select', 'required', '<label class="field-label">Partition <span class="required-mark" aria-hidden="true">*</span></label>'
      + select(' required'), target='.select'),
    S('select', 'required', '<label class="field-label">Partition <span class="required-mark" aria-hidden="true">*</span></label>'
      + select(' required'), target='.required-mark', expect={'fg': 'label.required-mark'}, variant='mark'),
    S('select', 'invalid', select(' aria-invalid="true"'), extra={'border-width': '2px'}),
    S('select', 'invalid+focus-visible', select(' aria-invalid="true"'), force={'select': FV}),
    S('select', 'disabled', select(' disabled'), force={'': H}, expect={'bg': 'root.bg-disabled', 'border': 'root.border-disabled'}),
    S('select', 'disabled', select(' disabled'), target='select', expect={'fg': 'control.text-disabled'}, variant='text'),
    # sidebar-nav.json
    S('sidebar-nav', 'default', nav(), target='[data-a]'),
    S('sidebar-nav', 'hover', nav(), target='[data-a]', force={'[data-a]': H}),
    S('sidebar-nav', 'focus-visible', nav(), target='[data-a]', force={'[data-a]': FV}),
    S('sidebar-nav', 'current', nav(), target='[data-c]', side='left', extra={'border-width': '2px'}),
    S('sidebar-nav', 'selected', nav(selected=True), target='[data-a]', force={'.sidebar-nav': FW}),
    S('sidebar-nav', 'selected', nav(selected=True), target='[data-a]', force={'.sidebar-nav': FW, '[data-a]': FV},
      expect={'outline': 'selected.ring'}, variant='focused'),
    S('sidebar-nav', 'selected+container-inactive', nav(selected=True), target='[data-a]', force={'[data-a]': H}),
    S('sidebar-nav', 'expanded', nav(), target='[data-g]'),
    S('sidebar-nav', 'expanded', nav(), target='[data-g]::after', expect={'fg': 'group.chevron'},
      props={'content': '"›" / ""'}, variant='chevron'),
    S('sidebar-nav', 'collapsed', nav(' collapsed'), target='[data-a]', props={'justify-content': 'center'}),
    S('sidebar-nav', 'collapsed', nav(' collapsed'), target='[data-a] .sidebar-nav-label', expect={},
      props={'position': 'absolute'}, variant='label'),
    # switch.json
    S('switch', 'default', switch(' aria-checked="false"'), target='.switch', extra={'fg': 'thumb.bg'}),
    S('switch', 'default', switch(' aria-checked="false"'), target='.switch-thumb', expect={'bg': 'thumb.bg'}, variant='thumb'),
    S('switch', 'default', switch(' aria-checked="false"'), target='.switch-name', expect={'fg': 'name.text'}, variant='name'),
    S('switch', 'default', switch(' aria-checked="false"'), target='.switch-state', expect={'fg': 'state.text'}, variant='word'),
    S('switch', 'hover', switch(' aria-checked="false"'), target='.switch', force={'.switch': H}),
    S('switch', 'hover', switch(' aria-checked="true"'), target='.switch', force={'.switch': H},
      expect={'bg': 'track.bg-checked-hover'}, variant='on'),
    S('switch', 'focus-visible', switch(' aria-checked="false"'), target='.switch', force={'.switch': FV}),
    S('switch', 'checked', switch(' aria-checked="true"'), target='.switch', extra={'border': 'track.border'},
      props={'justify-content': 'flex-end'}),
    S('switch', 'checked', switch(' aria-checked="true"'), target='.switch-thumb', expect={'bg': 'thumb.bg-checked'},
      variant='thumb'),
    S('switch', 'checked+focus-visible', switch(' aria-checked="true"'), target='.switch', force={'.switch': FV}),
    S('switch', 'disabled', switch(' aria-checked="false" disabled'), target='.switch', force={'.switch': H},
      expect={'fg': 'thumb.bg-disabled', 'bg': 'track.bg-disabled', 'border': 'track.border-disabled'}),
    S('switch', 'disabled', switch(' aria-checked="false" disabled'), target='.switch-name',
      expect={'fg': 'name.text-disabled'}, variant='name'),
    S('switch', 'checked+disabled', switch(' aria-checked="true" disabled'), target='.switch',
      expect={'fg': 'thumb.bg-disabled', 'bg': 'track.bg-disabled', 'border': 'track.border-disabled'},
      props={'justify-content': 'flex-end'}),
    # table.json
    S('table', 'default', table()),
    S('table', 'default', table(), target='[data-a]', variant='row'),
    S('table', 'default', table(), target='caption', expect={'fg': 'caption.text'}, variant='caption'),
    S('table', 'default', table(), target='th', expect={'fg': 'header.text', 'border': 'header.rule'}, side='bottom',
      variant='header'),
    S('table', 'hover', table(), target='[data-a]', force={'[data-a]': H}),
    S('table', 'selected', table(), target='[data-s]', force={'.table': FW}),
    S('table', 'selected+focus-visible', table(), target='[data-s]', force={'.table': FW, '[data-s]': FV}),
    S('table', 'selected+container-inactive', table(), target='[data-s]', force={'[data-s]': H}),
    S('table', 'sorted', table(), target='[data-h]'),
    S('table', 'sorted', table(), target='[data-h]::after', expect={'fg': 'sort.glyph'}, props={'content': '"▲" / ""'},
      variant='glyph'),
    S('table', 'empty', table('<tr class="table-empty"><td colspan="2" data-e>No rows match.</td></tr>'), target='[data-e]'),
    S('table', 'loading', table('<tr class="table-loading"><td colspan="2" data-l>⋯</td></tr>', ' aria-busy="true"'),
      target='[data-l]'),
    # tabs.json
    S('tabs', 'default', tablist(), target='[data-a]'),
    S('tabs', 'hover', tablist(), target='[data-a]', force={'[data-a]': H}),
    S('tabs', 'focus-visible', tablist(), target='[data-a]', force={'[data-a]': FV}),
    S('tabs', 'selected', tablist(), target='[data-s]', force={'.tabs': FW}, side='bottom', extra={'border-width': '2px'}),
    S('tabs', 'selected+focus-visible', tablist(), target='[data-s]', force={'.tabs': FW, '[data-s]': FV}, side='bottom'),
    S('tabs', 'selected+container-inactive', tablist(), target='[data-s]', side='bottom',
      extra={'border': 'tab.indicator-inactive'}),
    S('tabs', 'disabled', tablist(True), target='[data-d]', force={'[data-d]': H}, expect={'fg': 'tab.text-disabled', 'bg': 'list.bg'}),
    # text-field.json
    S('text-field', 'default', field(' placeholder="user1"')),
    S('text-field', 'hover', field(), force={'': H}),
    S('text-field', 'focus-visible', field(), force={'input': FV}),
    S('text-field', 'placeholder-shown', field(' placeholder="user1"'), target='input::placeholder',
      props={'font-style': 'italic'}),
    S('text-field', 'filled', field(' value="user1"'), expect={'fg': 'rule:default', 'bg': 'rule:default', 'border': 'rule:default'}),
    S('text-field', 'filled', field(' value="user1"'), target='input', expect={'fg': 'input.text'}, variant='value'),
    S('text-field', 'required', '<label class="field-label" for="t{id}">Username <span class="required-mark" aria-hidden="true">*'
      '</span></label>' + field(' id="t{id}" required'), target='.required-mark', expect={'fg': 'label.required-mark'}),
    S('text-field', 'required', '<label class="field-label" for="t{id}">Username</label>' + field(' id="t{id}" required'),
      target='.field-label', expect={'fg': 'label.text'}, variant='label'),
    S('text-field', 'invalid', field(' aria-invalid="true"'), extra={'border-width': '2px'}),
    S('text-field', 'invalid', field(' aria-invalid="true"') + '<p class="field-message">Use 2 to 32 characters.</p>',
      target='.field-message', expect={'fg': 'message.text'}, variant='message'),
    S('text-field', 'invalid', '<p class="field-message">Use 2 to 32 characters.</p>', target='p::before',
      expect={'fg': 'message.text'}, props={'content': '"✕" / ""'}, variant='message glyph'),
    S('text-field', 'invalid', '<p class="field-help">Shown on the card.</p>', target='p', expect={'fg': 'help.text'},
      variant='help'),
    S('text-field', 'invalid+focus-visible', field(' aria-invalid="true"'), force={'input': FV}),
    S('text-field', 'invalid+hover', field(' aria-invalid="true"'), force={'': H},
      expect={'bg': 'rule:hover', 'border': 'rule:invalid'}, extra={'border-width': '2px'}),
    S('text-field', 'disabled', field(' disabled'), force={'': H}, expect={'bg': 'root.bg-disabled', 'border': 'root.border-disabled'}),
    S('text-field', 'disabled', field(' disabled'), target='input', expect={'fg': 'input.text-disabled'}, variant='text'),
    S('text-field', 'disabled+filled', field(' value="user1" disabled'), target='input',
      expect={'fg': 'input.text-disabled', 'bg': 'root.bg-disabled', 'border': 'root.border-disabled'}),
    S('text-field', 'read-only', field(' value="user1" readonly'), force={'': H}, side='bottom',
      extra={'border': 'root.border-readonly', 'border-style': 'dotted'}),
    S('text-field', 'read-only', field(' value="user1" readonly'), expect={'border': 'transparent'}, variant='no box'),
    S('text-field', 'read-only+focus-visible', field(' value="user1" readonly'), force={'input': FV}, side='bottom',
      expect={'border': 'root.border-readonly', 'outline': 'root.ring', 'border-style': 'dotted'}),
    S('text-field', 'loading', field(box=' aria-busy="true"'), target='.text-field-glyph', expect={'fg': 'loading.glyph'},
      props={'display': 'flex'}),
    S('text-field', 'default', field(), target='.text-field-glyph', expect={}, props={'display': 'none'},
      variant='glyph hidden at rest'),
    # textarea.json
    S('textarea', 'default', '<textarea class="textarea" aria-label="Notes"></textarea>'),
    S('textarea', 'hover', '<textarea class="textarea" aria-label="Notes"></textarea>', force={'': H}),
    S('textarea', 'focus-visible', '<textarea class="textarea" aria-label="Notes"></textarea>', force={'': FV}),
    S('textarea', 'placeholder-shown', '<textarea class="textarea" aria-label="Notes" placeholder="Notes"></textarea>',
      target='textarea::placeholder', props={'font-style': 'italic'}),
    S('textarea', 'filled', '<textarea class="textarea" aria-label="Notes">Text</textarea>',
      expect={'fg': 'rule:default', 'bg': 'rule:default', 'border': 'rule:default'}),
    S('textarea', 'required', '<label class="field-label">Notes <span class="required-mark" aria-hidden="true">*</span></label>'
      '<textarea class="textarea" aria-label="Notes" required></textarea>', target='.required-mark',
      expect={'fg': 'label.required-mark'}),
    S('textarea', 'invalid', '<textarea class="textarea" aria-label="Notes" aria-invalid="true"></textarea>',
      extra={'border-width': '2px'}),
    S('textarea', 'invalid', '<span class="textarea-count over">530 / 500</span>', expect={'fg': 'count.text-over'},
      variant='count over'),
    S('textarea', 'invalid+focus-visible', '<textarea class="textarea" aria-label="Notes" aria-invalid="true"></textarea>',
      force={'': FV}),
    S('textarea', 'disabled', '<textarea class="textarea" aria-label="Notes" disabled></textarea>', force={'': H},
      expect={'fg': 'input.text-disabled', 'bg': 'root.bg-disabled', 'border': 'root.border-disabled'}),
    S('textarea', 'read-only', '<textarea class="textarea" aria-label="Notes" readonly>Text</textarea>', force={'': H},
      side='bottom', extra={'border': 'root.border-readonly', 'border-style': 'dotted'}),
    # toast.json
    S('toast', 'default', toast(), target='[data-t]'),
    S('toast', 'default', toast(), target='[data-t]::before', expect={'fg': 'glyph.text'}, props={'content': '"i" / ""'},
      variant='glyph'),
    S('toast', 'hover', toast(), target='.toast-action', force={'.toast-action': H}),
    S('toast', 'hover', toast(), target='.toast-close', force={'.toast-close': H}, expect={'bg': 'close.bg-hover'},
      variant='dismiss'),
    S('toast', 'focus-visible', toast(), target='.toast-close', force={'.toast-close': FV}),
    S('toast', 'focus-visible', toast('danger'), target='.toast-close', force={'.toast-close': FV},
      expect={'outline': 'role:status.danger.on-fill', 'fg': 'danger.text'}, variant='danger'),
    S('toast', 'stacked', toast(inner='<p class="toast-count">+2</p>'), target='.toast-count'),
    S('toast', 'reduced-motion', toast(), target='[data-t]', props={'animation-name': 'none'}),
    *[S('toast', 'default', toast(tone), target='[data-t]', expect={'bg': tone + '.bg', 'border': tone + '.border'},
        variant=tone) for tone in ('warning', 'success', 'info', 'neutral')],
    S('toast', 'default', toast('danger'), target='[data-t]', expect={'bg': 'danger.bg', 'fg': 'danger.text'}, variant='danger'),
    # toolbar.json
    S('toolbar', 'default', toolbar(), target='[data-a]'),
    S('toolbar', 'default', toolbar(), target='.toolbar-separator', expect={'bg': 'separator.color'}, variant='separator'),
    S('toolbar', 'hover', toolbar(), target='[data-a]', force={'[data-a]': H}),
    S('toolbar', 'focus-visible', toolbar(), target='[data-a]', force={'[data-a]': FV}),
    S('toolbar', 'disabled', toolbar(' disabled'), target='[data-a]', force={'[data-a]': H},
      expect={'fg': 'button.text-disabled', 'bg': 'root.bg'}),
    S('toolbar', 'toggled', toolbar(), target='[data-t]'),
]


def ref_value(spec, slot, ref):
    """The colour a reference names in the JSON: 'rule[:state]', 'role:<dotted role>' (named in the state's
    visual text) or a part token; a literal for border width and style."""
    if slot in ('border-width', 'border-style') or ref == 'transparent':
        return ref
    if ref == 'rule' or ref.startswith('rule:'):
        state = ref[5:] or spec.state
        return state_rule(spec.cid, state)['tokens'][slot]['value']
    if ref.startswith('role:'):
        role = ref[5:]
        if '{color.%s}' % role not in state_rule(spec.cid, spec.state)['visual']:
            raise AssertionError(f'{spec.cid} {spec.state}: the visual text does not name color.{role}')
        return GEN.ui_roles()[role.replace('.', '-')]
    token = component(spec.cid)['tokens'][ref]
    return token['value']


def expectations(spec):
    """slot -> the JSON's value, plus the outline geometry its visual text gives."""
    if spec.expect is None:
        refs = {slot: 'rule' for slot in (state_rule(spec.cid, spec.state).get('tokens') or {})}
    else:
        refs = dict(spec.expect)
    refs.update(spec.extra)
    out = {slot: ref_value(spec, slot, ref) for slot, ref in refs.items()}
    if spec.cid in INPUT_COMPONENTS and (refs.get('bg') == 'rule:hover'
                                        or (spec.state == 'hover' and refs.get('bg') == 'rule')):
        out['bg'] = browser_deviation(INPUT_HOVER_TARGET)['applied']
    if 'outline' in out:
        source = refs['outline'][5:] if refs['outline'].startswith('rule:') else spec.state
        out['geometry'] = ring_geometry(spec.cid, source)
        if (spec.cid, source) == SELECTED_CARD_RING:
            out['geometry'] = selected_card_ring_geometry(out['geometry'], out['outline'])
    return out


def selected_card_ring_geometry(upstream, colour_value):
    """The shipped geometry for the one reviewed deviation, only while the lock records exactly it.

    Every other state keeps the JSON's own geometry. The upstream geometry must still be the one the lock names, the
    colour must still be the card's selected.ring token, and the lock row must state both geometries, so any other
    change to the card JSON or the lock fails here instead of being normalised away."""
    if upstream != SELECTED_CARD_UPSTREAM:
        raise AssertionError(f'card selected+focus-visible is now {upstream}; review the lock deviation again')
    if colour_value != component('card')['tokens']['selected.ring']['value']:
        raise AssertionError('the selected card ring colour is not card.json selected.ring')
    row = browser_deviation(SELECTED_CARD_RING_TARGET)
    if row['kind'] != 'substituted' or '1px dashed' not in row['specValue'] or '-2px' not in row['specValue'] \
            or not row['applied'].startswith('2px solid at -3px') or not row['reason']:
        raise AssertionError('the lock does not record the selected card ring geometry deviation')
    return SELECTED_CARD_SHIPPED


def ring_geometry(cid, state):
    """(width, style, offset) from the state's visual text, else the component kind's form (theme.compact.md)."""
    visual = state_rule(cid, state)['visual']
    container = cid in ('card', 'dialog', 'scrollbar') and 'dashed' not in visual
    width, style, offset = ('2px', 'solid', '-3px') if container else ('1px', 'dashed', '-2px')
    m = re.search(r'(\d)px (dashed|solid)', visual)
    if m:
        width, style = m[1] + 'px', m[2]
    elif re.search(r'(\d)px ring', visual):
        width = re.search(r'(\d)px ring', visual)[1] + 'px'
    m = re.search(r'at [−-](\d)px', visual)
    if m:
        offset = '-%spx' % m[1]
    return width, style, offset


def observe(raw, spec):
    """The judged slots from a raw measurement (mocked or live)."""
    side = spec.side
    drawn = next((link[side] for link in raw['chain']
                  if link[side][0] not in ('none', 'hidden') and link[side][1] not in ('0px', '0')), None)
    return {'fg': raw['color'], 'bg': raw['bg'], 'bg_effective': raw['bg_effective'],
            'border': drawn[2] if drawn else None, 'border-width': drawn[1] if drawn else None,
            'border-style': drawn[0] if drawn else None,
            'border_own': raw['chain'][0][side],
            'outline': raw['outline'], 'radius': raw['radius'], 'font': raw['font'], 'props': raw['props']}


def judge(spec, raw, live):
    """The findings for one specimen: each a sentence naming the slot, the JSON's value and what was drawn."""
    want, seen, bad = expectations(spec), observe(raw, spec), []
    name = f'{spec.cid} {spec.state}' + (f' ({spec.variant})' if spec.variant else '')

    def same(a, b):
        return a is not None and colour(a) == colour(b)
    for slot, value in want.items():
        if slot == 'geometry':
            continue
        if slot == 'fg' and not same(seen['fg'], value):
            bad.append(f'{name}: color {seen["fg"]} is not {value}')
        elif slot == 'bg':
            got = seen['bg'] if transparent(value) else seen['bg_effective']
            if not same(got, value):
                bad.append(f'{name}: background {got} is not {value}')
        elif slot == 'border':
            if value == 'transparent':
                if not (seen['border_own'][0] in ('none', 'hidden') or transparent(seen['border_own'][2])):
                    bad.append(f'{name}: the {spec.side} border should draw nothing, found {seen["border_own"]}')
            elif not same(seen['border'], value):
                bad.append(f'{name}: {spec.side} border {seen["border"]} is not {value}')
        elif slot in ('border-width', 'border-style') and seen[slot] != value:
            bad.append(f'{name}: {spec.side} {slot} {seen[slot]} is not {value}')
        elif slot == 'outline':
            style, width, col, offset = seen['outline']
            if (width, style, offset) != want['geometry'] or not same(col, value):
                bad.append(f'{name}: outline {width} {style} {col} at {offset} is not '
                           f'{want["geometry"][0]} {want["geometry"][1]} {value} at {want["geometry"][2]}')
        elif slot not in ('fg', 'bg', 'border', 'border-width', 'border-style', 'outline'):
            got = seen['props'].get(slot) if not live else raw['props'].get(slot)
            if not same(got, value):
                bad.append(f'{name}: {slot} {got} is not {value}')
    if 'outline' not in want and seen['outline'][0] not in ('none',) and seen['outline'][1] not in ('0px',) \
            and not any(c in ('focus-visible',) for cl in spec.force.values() for c in cl):
        bad.append(f'{name}: an outline {seen["outline"]} is drawn without focus')
    if seen['radius'] not in ('0px', '0', None):
        bad.append(f'{name}: border radius {seen["radius"]}')
    if not mono(seen['font']):
        bad.append(f'{name}: font family {seen["font"]} is not the theme\'s monospace stack')
    for prop, value in spec.props.items():
        got = raw['props'].get(prop)
        if live or prop not in LIVE_ONLY:
            if live and is_checked_switch_end(spec, prop, value):
                if got is None or normalise_prop(got) not in ('flex-end', 'flow-end'):
                    bad.append(f'{name}: {prop} {got!r} is not {value!r}')
                geom_err = check_thumb_at_track_end(name, raw.get('thumb'))
                if geom_err:
                    bad.append(geom_err)
                continue
            ok = ('repeating-linear-gradient' in (got or '')) if value == 'stripes' else \
                (got is not None and normalise_prop(got) == normalise_prop(value))
            if not ok:
                bad.append(f'{name}: {prop} {got!r} is not {value!r}')
    return bad


#: Properties the mocked cascade leaves to the browser (layout and animation the stylesheet does not always set; a
#: flex item's display is blockified, so the computed value of a glyph shown as inline-flex inside a box is flex).
LIVE_ONLY = {'display', 'animation-name', 'justify-content', 'position'}

#: Chromium 158.0.8127.88 serialises computed `justify-content: flex-end` as `flow-end` while theme.css
#: still declares `flex-end`. For the two checked switch specimens, accept both equivalent values and
#: verify the thumb's bounding rect sits at the track's inner end (after padding and border).
CHECKED_SWITCH_STATES = {'checked', 'checked+disabled'}
THUMB_END_TOLERANCE_PX = 0.5


def is_checked_switch_end(spec, prop, value):
    return spec.cid == 'switch' and spec.state in CHECKED_SWITCH_STATES and prop == 'justify-content' and value == 'flex-end'


def check_thumb_at_track_end(name, geom):
    if not geom:
        return f'{name}: missing switch thumb geometry'
    inner_left = geom['track_left'] + geom['border_left'] + geom['padding_left']
    inner_right = geom['track_right'] - geom['border_right'] - geom['padding_right']
    thumb_width = geom['thumb_right'] - geom['thumb_left']
    inner_width = inner_right - inner_left
    if thumb_width <= 0 or thumb_width >= inner_width - 1.0:
        return (f'{name}: unexpected switch geometry (thumb width {thumb_width:.2f}px, '
                f'track inner width {inner_width:.2f}px)')
    if abs(geom['thumb_right'] - inner_right) > THUMB_END_TOLERANCE_PX or geom['thumb_left'] <= inner_left + THUMB_END_TOLERANCE_PX:
        return (f'{name}: switch thumb [{geom["thumb_left"]:.2f}, {geom["thumb_right"]:.2f}] '
                f'does not sit at track inner end {inner_right:.2f} (inner start {inner_left:.2f})')
    return None


def normalise_prop(value):
    """A property value for comparison: CSS escapes decoded, quotes and spaces made uniform."""
    v = re.sub(r'\\([0-9a-fA-F]{1,6})\s?', lambda m: chr(int(m[1], 16)), str(value))
    return re.sub(r'\s+', ' ', v.replace("'", '"')).strip().lower()


def mono(font):
    names = [x.strip().strip('"\'').lower() for x in split_top(sheet()[5]['--font-family-mono'], ',')]
    got = [x.strip().strip('"\'').lower() for x in split_top(str(font), ',')]
    return got == names


def specimen_html(spec, i):
    return spec.html.replace('{id}', str(i))


def mock_raw(spec, i):
    m = Mock(specimen_html(spec, i), spec.force)
    props = list(spec.props) + [k for k in spec.extra if k.startswith('text-')] + \
        [k for k in (spec.expect or {}) if k.startswith('text-')]
    return m.raw(spec.target, props)


# ---------------------------------------------------------------- mocked: the cascade, held to the JSON

class StateTests(unittest.TestCase):
    def test_every_declared_state_of_every_component_has_a_specimen(self):
        for cid in GEN.UI_COMPONENTS:
            with self.subTest(cid):
                declared_states = component(cid)['states']
                covered = {s.state for s in SPECS if s.cid == cid and not s.variant}
                self.assertEqual([x for x in declared_states if x not in covered], [], 'declared states without a specimen')
                self.assertFalse(covered - set(declared_states), 'specimens for states the JSON does not declare')
        self.assertEqual(GEN.UI_UNSUPPORTED_STATES, {}, 'a state left unsupported must be a deviation in the lock')

    def test_specimens_carry_no_inline_style_and_name_real_parts(self):
        for spec in SPECS:
            self.assertNotIn('style=', spec.html, 'the UI\'s CSP forbids inline style; specimens follow it')
            for ref in list((spec.expect or {}).values()) + list(spec.extra.values()):
                if not re.match(r'rule|role:|\d|transparent|dashed|dotted|solid', ref):
                    self.assertIn(ref, component(spec.cid)['tokens'], f'{spec.cid} has no token {ref}')

    def test_computed_colours_follow_the_component_json(self):
        findings = []
        for i, spec in enumerate(SPECS):
            findings += judge(spec, mock_raw(spec, i), live=False)
        self.assertEqual(findings, [])

    def test_the_judge_catches_a_wrong_colour(self):
        """The cascade is not a mirror: a rule changed to another role fails the specimen it draws."""
        spec = next(s for s in SPECS if (s.cid, s.state, s.variant) == ('button', 'hover', ''))
        raw = mock_raw(spec, 0)
        raw['bg_effective'] = GEN.ui_roles()['action-primary-pressed-bg']
        self.assertTrue(judge(spec, raw, live=False))
        raw = mock_raw(spec, 0)
        raw['outline'] = ['dashed', '1px', GEN.ui_roles()['interaction-focus-ring'], '-2px']
        self.assertTrue(any('outline' in f for f in judge(spec, raw, live=False)))

    def test_the_selected_card_ring_deviation_is_exact(self):
        """Only 2px solid at -3px in the canonical selected.ring colour passes; the upstream form and any other geometry fail."""
        spec = next(s for s in SPECS if (s.cid, s.state) == SELECTED_CARD_RING)
        ring = GEN.ui_roles()['interaction-focus-ring']
        self.assertEqual(ring, component('card')['tokens']['selected.ring']['value'])
        good = ['solid', '2px', ring, '-3px']
        raw = mock_raw(spec, 0)
        raw['outline'] = good
        self.assertEqual([f for f in judge(spec, raw, live=False) if 'outline' in f], [])
        for bad in (['dashed', '1px', ring, '-2px'], ['solid', '2px', ring, '-2px'], ['solid', '1px', ring, '-3px'],
                    ['dashed', '2px', ring, '-3px'], ['solid', '2px', ring, '-4px'],
                    ['solid', '2px', GEN.ui_roles()['interaction-focus-ring-container'], '-3px']):
            raw = mock_raw(spec, 0)
            raw['outline'] = bad
            self.assertTrue(any('outline' in f for f in judge(spec, raw, live=False)), bad)

    def test_the_judge_checks_checked_switch_end_geometry(self):
        """Checked switch live checks accept flex-end/flow-end only when the thumb sits at the track's inner end."""
        at_end = {'track_left': 10.0, 'track_right': 46.0, 'border_left': 1.0, 'border_right': 1.0,
                  'padding_left': 2.0, 'padding_right': 2.0, 'thumb_left': 31.0, 'thumb_right': 43.0}
        at_start = dict(at_end, thumb_left=13.0, thumb_right=25.0)
        for state in ('checked', 'checked+disabled'):
            spec = next(s for s in SPECS if (s.cid, s.state, s.variant) == ('switch', state, ''))
            for value in ('flex-end', 'flow-end'):
                raw = mock_raw(spec, 0)
                raw['props']['justify-content'] = value
                raw['thumb'] = at_end
                self.assertEqual(judge(spec, raw, live=True), [])
            raw = mock_raw(spec, 0)
            raw['props']['justify-content'] = 'flow-end'
            raw['thumb'] = at_start
            self.assertTrue(any('switch thumb' in f for f in judge(spec, raw, live=True)))
            raw = mock_raw(spec, 0)
            raw['props']['justify-content'] = 'flex-start'
            raw['thumb'] = at_end
            self.assertTrue(any('justify-content' in f for f in judge(spec, raw, live=True)))
            raw = mock_raw(spec, 0)
            raw['props']['justify-content'] = 'flow-end'
            self.assertTrue(any('missing switch thumb geometry' in f for f in judge(spec, raw, live=True)))


# ---------------------------------------------------------------- mocked: the sheet's own rules

NAMED = {'aliceblue', 'antiquewhite', 'aqua', 'aquamarine', 'azure', 'beige', 'bisque', 'black', 'blanchedalmond', 'blue',
         'blueviolet', 'brown', 'burlywood', 'cadetblue', 'chartreuse', 'chocolate', 'coral', 'cornflowerblue', 'cornsilk',
         'crimson', 'cyan', 'darkblue', 'darkcyan', 'darkgoldenrod', 'darkgray', 'darkgreen', 'darkgrey', 'darkkhaki',
         'darkmagenta', 'darkolivegreen', 'darkorange', 'darkorchid', 'darkred', 'darksalmon', 'darkseagreen',
         'darkslateblue', 'darkslategray', 'darkslategrey', 'darkturquoise', 'darkviolet', 'deeppink', 'deepskyblue',
         'dimgray', 'dimgrey', 'dodgerblue', 'firebrick', 'floralwhite', 'forestgreen', 'fuchsia', 'gainsboro',
         'ghostwhite', 'gold', 'goldenrod', 'gray', 'green', 'greenyellow', 'grey', 'honeydew', 'hotpink', 'indianred',
         'indigo', 'ivory', 'khaki', 'lavender', 'lavenderblush', 'lawngreen', 'lemonchiffon', 'lightblue', 'lightcoral',
         'lightcyan', 'lightgoldenrodyellow', 'lightgray', 'lightgreen', 'lightgrey', 'lightpink', 'lightsalmon',
         'lightseagreen', 'lightskyblue', 'lightslategray', 'lightslategrey', 'lightsteelblue', 'lightyellow', 'lime',
         'limegreen', 'linen', 'magenta', 'maroon', 'mediumaquamarine', 'mediumblue', 'mediumorchid', 'mediumpurple',
         'mediumseagreen', 'mediumslateblue', 'mediumspringgreen', 'mediumturquoise', 'mediumvioletred', 'midnightblue',
         'mintcream', 'mistyrose', 'moccasin', 'navajowhite', 'navy', 'oldlace', 'olive', 'olivedrab', 'orange',
         'orangered', 'orchid', 'palegoldenrod', 'palegreen', 'paleturquoise', 'palevioletred', 'papayawhip', 'peachpuff',
         'peru', 'pink', 'plum', 'powderblue', 'purple', 'rebeccapurple', 'red', 'rosybrown', 'royalblue', 'saddlebrown',
         'salmon', 'sandybrown', 'seagreen', 'seashell', 'sienna', 'silver', 'skyblue', 'slateblue', 'slategray',
         'slategrey', 'snow', 'springgreen', 'steelblue', 'tan', 'teal', 'thistle', 'tomato', 'turquoise', 'violet',
         'wheat', 'white', 'whitesmoke', 'yellow', 'yellowgreen'}
LITERAL = re.compile(r'#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(')
COLOUR_PROPS = re.compile(r'color$|^background|^border(-[a-z]+)?$|^border-[a-z-]+-color$|^outline$|^stroke$|^fill$|'
                          r'^text-decoration|^scrollbar-color$|^caret-color$')


class SheetTests(unittest.TestCase):
    def setUp(self):
        self.text, self.rules, self.keyframes, self.comments, self.root, self.custom = sheet()
        self.lock = json.loads((ROOT / 'theme.lock.json').read_text())

    def styles(self, media=False):
        return [r for r in self.rules if r is not self.root and (media or r.media is None)]

    def test_the_stylesheet_is_the_generators_output(self):
        self.assertEqual(self.text, GEN.render_ui_css(self.lock), 'run python3 tools/gen-theme.py')

    def test_the_header_names_the_pin_and_the_pending_decisions(self):
        head = self.comments[0]
        self.assertIn('vendor/j3w1-theme %s (%s)' % (self.lock['ref'], self.lock['revision'][:12]), head)
        self.assertIn('profile default (dark only)', head)
        pending = {}
        for line in (VENDOR / 'exports/theme.compact.md').read_text().split('## Roles pending an owner decision', 1)[1] \
                .split('\n## ', 1)[0].splitlines():
            m = re.match(r'\| `color\.([a-z.-]+)` \|.*\((D-\d+)\) \|$', line)
            if m:
                pending[m[1].replace('.', '-')] = m[2]
        used = {m for r in self.styles(True) for _, v in r.declarations for m in re.findall(r'var\(--color-([a-z0-9-]+)\)', v)}
        want = sorted({pending[r] for r in used if r in pending})
        self.assertEqual(want, ['D-008'])
        self.assertIn('Pending owner decisions these roles use-and-report: %s.' % ', '.join(want), head)

    def test_the_pending_sign_in_chrome_deviation_is_exact_and_referenced_only_by_the_card_and_its_badge(self):
        row = browser_deviation(PENDING_EDGE_TARGET)
        self.assertEqual((row['kind'], row['applied']), ('substituted', '#c9973f'))
        self.assertTrue(row['reason'])
        used = {}
        for rule in self.styles(True):
            for prop, value in rule.declarations:
                if 'var(--color-%s)' % PENDING_EDGE_ROLE in value:
                    used.setdefault(rule.selectors, {})[prop] = value
        edge = 'var(--color-%s)' % PENDING_EDGE_ROLE
        self.assertEqual(used, {('.alert.warning.pm-wait-card',): {'border-color': edge},
                                ('.pm-wait-card .badge.warning',): {'background-color': edge, 'border-color': edge}})

    def test_root_holds_the_default_profile_roles_and_foundations_only(self):
        tokens = dict(GEN.root_properties())
        roles = {p[len('--color-'):]: v for p, v in self.custom.items() if p.startswith('--color-')}
        self.assertEqual(dict(self.root.declarations)['color-scheme'], 'dark')
        self.assertFalse([r for r in roles if r.startswith('primitive')], 'no primitive is delivered')
        for role, value in roles.items():
            if role == INPUT_HOVER_ROLE:
                self.assertEqual(value, browser_deviation(INPUT_HOVER_TARGET)['applied'])
                continue
            if role == PENDING_EDGE_ROLE:
                self.assertEqual(value, browser_deviation(PENDING_EDGE_TARGET)['applied'])
                continue
            self.assertEqual(value, tokens['color-' + role].strip(), role + ' differs from the default profile')
            self.assertTrue(role.split('-', 1)[0] in GEN.UI_GROUPS or role in GEN.UI_EXTRA_ROLES, role)
        self.assertIn(INPUT_HOVER_ROLE, roles)
        self.assertIn(PENDING_EDGE_ROLE, roles)
        used = {m for r in self.styles(True) for _, v in r.declarations for m in re.findall(r'var\(--color-([a-z0-9-]+)\)', v)}
        self.assertFalse(used - set(roles), 'every role used is defined on :root')
        for name, value in (('--border-width-default', '1px'), ('--border-width-emphasis', '2px'), ('--radius-none', '0px'),
                            ('--focus-offset', '-2px'), ('--focus-offset-container', '-3px'), ('--focus-offset-invalid', '-4px')):
            self.assertEqual(self.custom[name], value, name)
        self.assertEqual(self.custom['--font-family-mono'], tokens['font-family-mono'].strip())
        self.assertEqual(resolve('var(--focus-ring)'), '1px dashed ' + roles['interaction-focus-ring'])
        self.assertEqual(resolve('var(--focus-ring-container)'), '2px solid ' + roles['interaction-focus-ring-container'])
        for name, value in self.custom.items():
            if not name.startswith('--color-'):
                self.assertIsNone(LITERAL.search(value), name + ' holds a literal colour; foundations take roles')
        self.assertNotIn('--shadow-floating', self.custom, 'elevation is a border, never a shadow')
        self.assertNotRegex(self.text, r'prefers-color-scheme|data-profile|color-scheme:\s*light')
        for profile in ('heritage', 'extended'):
            self.assertNotIn(profile, self.text.split('*/', 1)[1])

    def test_extra_official_roles_resolve_to_their_pinned_values(self):
        expected = {'--color-chart-grid': '#2b0e0d', '--color-chart-label': '#d4868b',
                    '--color-diagnostic-warning-underline': '#e5c07b'}
        tokens = dict(GEN.root_properties())
        for name, value in expected.items():
            self.assertIn(name[len('--color-'):], GEN.UI_EXTRA_ROLES, name)
            self.assertEqual(tokens[name[2:]].strip(), value, name + ' differs from the vendored export')
            self.assertEqual(self.custom[name], value, name + ' differs in theme.css')
            self.assertEqual(resolve('var(%s)' % name), value, name)

    def test_no_literal_colour_primitive_font_file_import_or_url(self):
        body = re.sub(r'/\*.*?\*/', '', self.text, flags=re.S)
        outside = body.replace(body[body.index(':root {'):body.index('}', body.index(':root {')) + 1], '')
        self.assertIsNone(LITERAL.search(outside), 'a literal colour outside :root')
        self.assertNotIn('primitive', body)
        for word in ('@font-face', '@import', 'url(', 'expression(', '-moz-binding', 'data:', 'http:', 'https:', '!important'):
            self.assertNotIn(word, body.lower(), word)
        for rule in self.styles(True):
            for prop, value in rule.declarations:
                if COLOUR_PROPS.search(prop) and not prop.startswith('--'):
                    for word in re.findall(r'(?<![-\w(])([a-z]+)(?![-\w(])', value.lower()):
                        self.assertNotIn(word, NAMED, f'{rule.selectors[0]} {prop}: the named colour {word}')

    def test_nothing_is_rounded_bordered_wide_or_set_in_another_family(self):
        for rule in self.styles(True):
            for prop, value in rule.declarations:
                if prop.startswith('--'):
                    continue
                v = resolve(value)
                if 'radius' in prop:
                    allowed = ('0', '0px', '999px') if any('::-webkit-scrollbar-thumb' in s for s in rule.selectors) else ('0', '0px')
                    self.assertIn(v, allowed, rule.selectors[0])
                if prop == 'border' or re.fullmatch(r'border-(top|right|bottom|left|inline-start|inline-end|block-start|'
                                                    r'block-end)(-width)?|border-width', prop):
                    allowed_w = ('0', '1px', '1.5px', '2px', '3px') if any('::-webkit-scrollbar-thumb' in s for s in rule.selectors) else ('0', '1px', '2px')
                    for token in split_top(v, ' '):
                        if re.fullmatch(r'\d+(\.\d+)?(px|rem|em)?', token):
                            self.assertIn(token, allowed_w, f'{rule.selectors[0]} {prop}: {v}')
                if prop == 'font-family':
                    self.assertEqual(value, 'var(--font-family-mono)', rule.selectors[0])
                if prop == 'font':
                    self.assertEqual(value, 'inherit', rule.selectors[0])
                self.assertNotIn(prop, ('box-shadow', 'text-shadow', 'filter', 'backdrop-filter'), 'no glow, no blur')
                if 'gradient' in v:
                    self.assertEqual(prop, 'background-image', 'a gradient only as the static busy stripes')
                    self.assertTrue(v.startswith('repeating-linear-gradient(45deg'), rule.selectors[0])

    def test_hover_only_for_hover_capable_pointers(self):
        for rule in self.rules:
            if any(':hover' in s for s in rule.selectors):
                if rule.media == '(forced-colors: active)':
                    self.assertEqual(rule.declarations, [('outline-color', 'Highlight')], 'forced colours only recolour a ring')
                    continue
                self.assertEqual(rule.media, '(hover: hover)', rule.selectors[0])
        self.assertEqual({r.media for r in self.rules}, {None, '(hover: hover)', '(hover: none)',
                                                         '(prefers-contrast: more)',
                                                         '(prefers-reduced-motion: no-preference)',
                                                         '(forced-colors: active)',
                                                         SUPPORTS_BRANCH, SUPPORTS_FALLBACK})

    def test_motion_stays_within_150ms_and_only_when_the_device_allows_it(self):
        for rule in self.rules:
            for prop, value in rule.declarations:
                if prop.startswith(('transition', 'animation')):
                    self.assertEqual(rule.media, '(prefers-reduced-motion: no-preference)', rule.selectors[0])
                    for ms in re.findall(r'(\d+)ms', resolve(value)):
                        self.assertLessEqual(int(ms), 150, rule.selectors[0])
                    if prop.startswith('transition'):
                        self.assertRegex(value, r'^(background-color|opacity|transform) ', 'fills, opacity and transform only')
        for name, body in self.keyframes.items():
            self.assertEqual(set(re.findall(r'([a-z-]+)\s*:', body)), {'opacity'}, name)

    def test_disabled_never_uses_opacity_and_opacity_only_resets(self):
        for rule in self.styles(True):
            for prop, value in rule.declarations:
                if prop == 'opacity':
                    self.assertEqual(value, '1', rule.selectors[0])
                    self.assertTrue(all('::placeholder' in s for s in rule.selectors), rule.selectors[0])

    def test_focus_is_a_ring_that_draws_nothing_without_focus_visible_and_highlight_when_forced(self):
        quiet = [r for r in self.rules if r.selectors == (':focus:not(:focus-visible)',)]
        self.assertEqual(len(quiet), 1)
        self.assertEqual(quiet[0].declarations, [('outline', 'none')])
        forced = [r for r in self.rules if r.media == '(forced-colors: active)']
        highlight = next(r for r in forced if ('outline-color', 'Highlight') in r.declarations)
        for rule in self.rules:
            if rule.media == '(forced-colors: active)':
                continue
            decl = dict(rule.declarations)
            draws = decl.get('outline', 'none') != 'none' or 'outline-color' in decl
            for sel in rule.selectors:
                if draws:
                    self.assertIn(':focus-visible', sel, 'an outline outside focus-visible: ' + sel)
                    self.assertIn(sel, highlight.selectors, sel + ' has no forced-colors Highlight')
                    v = resolve(decl.get('outline', ''))
                    if v:
                        w, s, _ = width_style_colour(v)
                        self.assertIn((w, s), (('1px', 'dashed'), ('2px', 'solid')), sel)
                        self.assertIn(resolve(decl['outline-offset']), ('-2px', '-3px', '-4px'), sel)
                elif decl.get('outline') == 'none' and sel != ':focus:not(:focus-visible)':
                    self.assertRegex(sel, r'-(input|native)?:focus-visible$|input:focus-visible$',
                                     sel + ' removes a ring without drawing one on its box')

    def test_every_status_carries_its_glyph(self):
        glyphs = {tone: '"%s" / ""' % g for tone, g in GEN.STATUS_GLYPHS.items()}
        for family in ('alert', 'badge', 'toast'):
            for tone in GEN.STATUSES:
                with self.subTest(family=family, tone=tone):
                    m = Mock(f'<div class="{family} {tone}">word</div>', {})
                    content = m.styles(m.find(''), 'before').get('content')
                    self.assertEqual(content, glyphs[tone], 'colour never carries a status alone')
        self.assertEqual(Mock('<span class="badge count">4</span>', {}).styles(
            Mock('<span class="badge count">4</span>', {}).find(''), 'before').get('content'), 'none')

    def test_every_family_is_documented_in_the_stylesheet(self):
        for cid in GEN.UI_COMPONENTS:
            self.assertTrue(any(f'({cid}.json)' in c for c in self.comments), cid)


class LockTests(unittest.TestCase):
    def setUp(self):
        self.lock = json.loads((ROOT / 'theme.lock.json').read_text())

    def test_the_lock_records_the_browser_ui_integration(self):
        self.assertEqual(self.lock['integration'], {'id': 'omctl', 'version': '3', 'kind': 'other'})
        self.assertTrue(set(GEN.UI_COMPONENTS) <= set(self.lock['components']))
        rows = [d for d in self.lock['deviations'] if d['component'] == GEN.UI_LOCK_COMPONENT]
        self.assertEqual({d['kind'] for d in rows}, {'substituted', 'host-rule', 'omitted'})
        targets = ' '.join(d['target'] for d in rows)
        for surface in ('select', 'forced colours', 'number', 'overflow'):
            self.assertIn(surface, targets)
        self.assertEqual(GEN.validate(self.lock, json.loads(GEN.LOCK_SCHEMA.read_text())), [])

    def test_the_lock_records_the_approved_compact_buttons_and_neutral_hover(self):
        hover = browser_deviation(INPUT_HOVER_TARGET)
        self.assertEqual(hover['applied'], '#141111')
        self.assertIn('D83', hover['reason'])
        self.assertEqual(hover['kind'], 'substituted')
        compact = browser_deviation('compact buttons in the shared bar')
        self.assertEqual(compact['kind'], 'substituted')
        self.assertIn('D82', compact['reason'])
        for dimension in ('34', '36', '44'):
            self.assertRegex(compact['applied'], r'\b' + dimension + r'\s*px\b')

    def test_the_deviation_report_follows_the_themes_format(self):
        report = GEN.deviation_report(self.lock).rstrip('\n').split('\n')
        fixed = [line.split('<', 1)[0] for line in GEN.deviation_format()]
        at = 0
        for prefix in fixed:
            while at < len(report) and not report[at].startswith(prefix):
                at += 1
            self.assertLess(at, len(report), 'the report lacks the line ' + prefix)
        self.assertEqual(report[0], '## j3w1/theme deviation report')
        self.assertEqual(report[1], 'theme: j3w1-theme 4.0.0 @ %s (%s) profile=default'
                         % (self.lock['revision'], self.lock['ref']))
        implemented = next(x for x in report if x.startswith('implemented: '))
        for cid in GEN.UI_COMPONENTS:
            n = len(component(cid)['states'])
            self.assertIn(f'{cid} ({n}/{n} states)', implemented)
        rows = [x for x in report if x.startswith('| browser-ui |')]
        self.assertEqual(len(rows), len([d for d in self.lock['deviations'] if d['component'] == 'browser-ui']))
        self.assertTrue(all(x.count(' | ') == 5 for x in rows))
        self.assertIn("style-src 'self'", next(x for x in report if x.startswith('host rules that took precedence: ')))
        self.assertEqual(report[-1], 'lock: theme.lock.json')

    def test_consume_md_is_pinned_by_its_blob(self):
        self.assertEqual(GEN.PINNED_BLOBS['agents/consume.md'], '2d317fdf9f6e76d644347fd2fdff827315c682ee')
        self.assertEqual(GEN.blob_id((VENDOR / 'agents/consume.md').read_bytes()), GEN.PINNED_BLOBS['agents/consume.md'])
        self.assertEqual(GEN.deviation_format()[0], '## j3w1/theme deviation report')


# ---------------------------------------------------------------- live: the same specimens in Chromium

DRIVER = r'''
const path = require('path'), fs = require('fs');
const { chromium } = require(path.join(process.env.CE_THEME_MODULES, 'playwright-core'));
function measure(targets) {
  const alpha = (c) => { const m = /rgba?\(([^)]+)\)/.exec(c); if (!m) return 1;
                         const p = m[1].split(/[\s,\/]+/).filter(Boolean); return p.length > 3 ? parseFloat(p[3]) : 1; };
  const sides = (s) => Object.fromEntries(['top', 'right', 'bottom', 'left'].map((d) =>
      [d, [s.getPropertyValue('border-' + d + '-style'), s.getPropertyValue('border-' + d + '-width'),
           s.getPropertyValue('border-' + d + '-color')]]));
  return targets.map((t) => {
    const wrap = document.getElementById(t.wrapper);
    const el = t.selector ? wrap.querySelector(t.selector) : wrap.firstElementChild;
    if (!el) return { missing: t.selector };
    const s = getComputedStyle(el, t.pseudo ? '::' + t.pseudo : null);
    let eff = s.backgroundColor, n = t.pseudo ? el : el.parentElement;
    while (alpha(eff) === 0 && n) { eff = getComputedStyle(n).backgroundColor; n = n.parentElement; }
    const chain = [sides(s)];
    for (let c = t.pseudo ? el : el.parentElement; chain.length < 3 && c; c = c.parentElement) chain.push(sides(getComputedStyle(c)));
    let thumb = null;
    if (t.thumb) {
      const th = el.querySelector(t.thumb);
      if (th) {
        const er = el.getBoundingClientRect(), tr = th.getBoundingClientRect();
        thumb = { track_left: er.left, track_right: er.right,
                  border_left: parseFloat(s.borderLeftWidth), border_right: parseFloat(s.borderRightWidth),
                  padding_left: parseFloat(s.paddingLeft), padding_right: parseFloat(s.paddingRight),
                  thumb_left: tr.left, thumb_right: tr.right };
      }
    }
    return { color: s.color, bg: s.backgroundColor, bg_effective: eff, chain,
             outline: [s.outlineStyle, s.outlineWidth, s.outlineColor, s.outlineOffset], radius: s.borderTopLeftRadius,
             font: s.fontFamily, props: Object.fromEntries(t.props.map((p) => [p, s.getPropertyValue(p)])),
             ...(t.thumb ? { thumb } : {}) };
  });
}
function forcedMeasure(items) {
  const probe = (cls) => getComputedStyle(document.querySelector('.' + cls)).color;
  const system = { Highlight: probe('probe-highlight'), HighlightText: probe('probe-highlighttext'), CanvasText: probe('probe-canvastext') };
  return { system, items: items.map((t) => {
    const el = document.getElementById(t.wrapper).querySelector(t.selector);
    return getComputedStyle(el, t.pseudo ? '::' + t.pseudo : null).getPropertyValue(t.prop); }) };
}
(async () => {
  const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const browser = await chromium.launch({ executablePath: input.chromium, headless: true });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 }, reducedMotion: 'reduce', colorScheme: 'dark' });
    const page = await context.newPage();
    await page.goto(input.url);
    const cdp = await context.newCDPSession(page);
    await cdp.send('DOM.enable');
    await cdp.send('CSS.enable');
    const { root } = await cdp.send('DOM.getDocument', { depth: -1 });
    for (const f of input.force) {
      const { nodeId } = await cdp.send('DOM.querySelector', { nodeId: root.nodeId, selector: f.selector });
      if (!nodeId) throw new Error('no element for ' + f.selector);
      await cdp.send('CSS.forcePseudoState', { nodeId, forcedPseudoClasses: f.classes });
    }
    await page.evaluate(() => { for (const el of document.querySelectorAll('[data-indeterminate]')) el.indeterminate = true; });
    const out = { version: browser.version(), hover: await page.evaluate(() => matchMedia('(hover: hover)').matches),
                  raw: await page.evaluate(measure, input.targets) };
    await page.emulateMedia({ forcedColors: 'active' });
    out.forced = await page.evaluate(forcedMeasure, input.forced);
    process.stdout.write(JSON.stringify(out));
  } finally {
    await browser.close();
  }
})().catch((e) => { console.error(e && e.stack || String(e)); process.exit(1); });
'''

#: Forced colours: (specimen index finder, selector, pseudo, property, system colour it must take).
FORCED = (
    (('button', 'focus-visible', ''), '.button', '', 'outline-color', 'Highlight'),
    (('text-field', 'focus-visible', ''), '.text-field', '', 'outline-color', 'Highlight'),
    (('table', 'selected', ''), '[data-s]', '', 'background-color', 'Highlight'),
    (('list', 'selected+container-inactive', ''), '[data-s]', '', 'color', 'HighlightText'),
    (('switch', 'checked', 'thumb'), '.switch-thumb', '', 'background-color', 'CanvasText'),
    (('radio-group', 'checked', 'inner square'), 'input', 'before', 'background-color', 'CanvasText'),
)


def live_reason():
    if not (CHROMIUM.exists() and shutil.which('node') and node_major() >= 24):
        return None, 'needs Chromium (%s) and node 24 or newer' % CHROMIUM
    modules, why = engine_modules()
    return modules, why


# ---------------------------------------------------------------- diff markers (#755)

STATIC = ROOT / 'kit/browser/ui/static'
#: The three roles a diff marker reads from the shared theme (theme.css) and kit (ce-ui.css):
#: --color-diff-added-gutter / --diff-add, --color-diff-removed-gutter / --diff-del, and --color-text-muted / --muted.
DX_ROLES = {'dx-add': 'var(--color-diff-added-gutter)', 'dx-del': 'var(--color-diff-removed-gutter)', 'dx-zero': 'var(--color-text-muted)'}
#: What the sync defines those roles as, and what a marker computes to in a browser.
DX_VALUES = {'--color-diff-added-gutter': '#82d9a0', '--color-diff-removed-gutter': '#e53935', '--color-text-muted': '#d4868b'}
#: A signed count a page draws: `+${n}`, `-${n}` (not before a CSS unit), '+' + n, '−' + n, a removed count after '-', or a
#: literal +2/-1. Dates (T12:00:00+08:00), translate(-${x}px), IDs and numbers without a sign never match.
DX_MARKER = re.compile(
    r"""(?:(?<=^)|(?<=[\s'"`(>/·,:\[]))[+−-]\$\{[^}]*\}(?!\s*(?:px|%|ms|s\b|em|rem|deg|vh|vw))"""
    r"""|['"`][+−]['"`]\s*\+\s*[^'"`\s]"""
    r"""|['"`]-['"`]\s*\+\s*[\w.]*(?:del|removed|behind|minus)"""
    r"""|(?<![\w.])[+−][0-9]+\s?/\s?[+−-]?[0-9]+""", re.I)
#: Where a signed count or sign is drawn, each through the shared class: file -> lines that must carry it.
DX_VERIFIED = {
    'ce-dashboard.js': ['C.diff(w.add, w.del)'],
}
#: The carried CEUI.diff renderer is the only place that emits the new marker markup directly.
CE_UI_DIFF_RENDERER = (
    'const diff = (add, del) => `<span class="diff" aria-label="ahead ${esc(add)}, behind ${esc(del)}">'
    '<span class="${add > 0 ? \'diff-add\' : \'diff-zero\'}">+${esc(add)}</span>'
    '<span class="diff-sep">/</span>'
    '<span class="${del > 0 ? \'diff-del\' : \'diff-zero\'}">−${esc(del)}</span></span>`;'
)


def uncoloured_markers(name, text):
    """Lines that draw a signed count with no diff-marker class on the same line."""
    return ['%s:%d: %s' % (name, n, line.strip()[:100]) for n, line in enumerate(text.splitlines(), 1)
            if DX_MARKER.search(line) and 'dx-' not in line and 'dxClass' not in line
            and (name, line.strip()) != ('ce-ui.js', CE_UI_DIFF_RENDERER)]


class DiffMarkerTests(unittest.TestCase):
    """#755: wherever dev.example.com draws a diff marker, + is green, - is red and a zero is muted, through one class.

    Mocked and static: the source of every page script is read, never a page's pixels, so a remote stream's content,
    a date or another number can not match. The computed colours of the real renderers are held in Chromium by
    test_om_ui.py (Sleeping work, +0/-0 included)."""

    def test_no_signed_count_is_drawn_uncoloured(self):
        findings = []
        for path in sorted(STATIC.glob('*.js')):
            findings += uncoloured_markers(path.name, path.read_text())
        for path in sorted((ROOT / 'kit/browser/ui/pages').glob('*.html')):
            findings += uncoloured_markers(path.name, path.read_text())
        self.assertEqual(findings, [], 'use CEUI.diff')

    def test_the_scan_flags_an_uncoloured_marker_and_spares_other_numbers(self):
        for flagged in ("return `+${w.ahead}/-${w.behind}`;", "text: '−' + counts.del", "text: '+' + counts.add",
                        "el('b', {text: '-' + removed})", "const none = '+0/-0';", "html`<li>${n} · -${w.behind}</li>`"):
            with self.subTest(flagged=flagged):
                self.assertEqual(len(uncoloured_markers('x.js', flagged)), 1)
        for spared in ("Date.parse(key + 'T12:00:00+08:00')", "style.transform = `translate(-${x}px, 0)`",
                       "const id = `${repo}-${n}`;", "label = 'item-' + n;", "const t = '2026-12-03 19:02';",
                       "return CEUI.diff(w.ahead, w.behind);",
                       "html`<span class=\"dx dx-add\">+${n}</span>`", "diffAdd = n => html`<span class=\"${dxClass('add', n)}\">+${n}</span>`",
                       "box.textContent = n + '+'", "rows.push(['+', 0, j + 1, b[j]]);"):
            with self.subTest(spared=spared):
                self.assertEqual(uncoloured_markers('x.js', spared), [])
        self.assertEqual(uncoloured_markers('ce-ui.js', CE_UI_DIFF_RENDERER), [])
        self.assertEqual(len(uncoloured_markers('x.js', CE_UI_DIFF_RENDERER)), 1)
        self.assertEqual(len(uncoloured_markers('x.js', 'return `${CEUI.diff(a, b)} +${n}`;')), 1)

    def test_the_carried_renderer_exports_the_three_coloured_diff_markers(self):
        helper = (STATIC / 'ce-ui.js').read_text()
        self.assertIn(CE_UI_DIFF_RENDERER, [line.strip() for line in helper.splitlines()])
        self.assertRegex(helper, r'window\.CEUI = \{[^}]*\bdiff,')

        css = (STATIC / 'ce-ui.css').read_text()
        for marker, role, colour in (('add', 'diff-add', DX_VALUES['--color-diff-added-gutter']),
                                     ('del', 'diff-del', DX_VALUES['--color-diff-removed-gutter']),
                                     ('zero', 'disabled', '#a3676b')):
            with self.subTest(marker=marker):
                rules = re.findall(r'(?m)^\.diff-' + marker + r'\s*\{([^}]*)\}', css)
                self.assertEqual(len(rules), 1)
                self.assertEqual(re.findall(r'\bcolor:\s*([^;]+);', rules[0]), [f'var(--{role})'])
                self.assertEqual(re.findall(r'--' + role + r'\s*:\s*([^;]+);', css), [colour])

    def test_every_verified_source_draws_through_the_shared_class(self):
        for name, needles in DX_VERIFIED.items():
            text = (STATIC / name).read_text()
            for needle in needles:
                with self.subTest(file=name, needle=needle):
                    self.assertIn(needle, text)
    def test_shared_theme_defines_the_three_roles(self):
        theme = (STATIC / 'theme.css').read_text()
        for name, value in DX_VALUES.items():
            with self.subTest(role=name):
                self.assertEqual(re.findall(r'(?m)^\s*%s: ([^;]+);' % re.escape(name), theme), [value])
        kit = (STATIC / 'ce-ui.css').read_text()
        self.assertIn('--diff-add: #82d9a0;', kit)
        self.assertIn('--diff-del: #e53935;', kit)

    def test_nothing_that_looks_like_a_diff_marker_is_left_for_the_other_families(self):
        # Checked in #755 and left as they are: Releases, Agents, popups and Steps ("N behind" is a count of releases,
        # "N+" a count with more behind it), Browser, Phone and Passwords (no signed counts).
        for name in ('ce-releases.js', 'ce-steps.js', 'ce-work-read.js', 'ce-work-pages.js', 'ce-agents.js',
                     'ce-usage.js', 'viewer.js', 'ce-phone.js', 'ce-phone-link.js', 'ce-passwords.js'):
            with self.subTest(file=name):
                self.assertEqual(uncoloured_markers(name, (STATIC / name).read_text()), [])


@unittest.skipUnless(live_reason()[0] is not None, live_reason()[1] or '')
class ChromiumComputedColourTests(unittest.TestCase):
    """The theme's consumption judge in Chromium: every specimen's getComputedStyle against the component JSON."""

    @classmethod
    def setUpClass(cls):
        modules = live_reason()[0]
        cls.tmp = tempfile.TemporaryDirectory(prefix='ce-theme-')
        work = pathlib.Path(cls.tmp.name)
        shutil.copy(SHEET, work / 'theme.css')
        (work / 'probe.css').write_text('.probe-highlight { color: Highlight; } .probe-highlighttext { color: HighlightText; }\n'
                                        '.probe-canvastext { color: CanvasText; }\n')
        body = ''.join(f'<div class="specimen" id="s{i}">{specimen_html(spec, i)}</div>' for i, spec in enumerate(SPECS))
        (work / 'page.html').write_text('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>specimens</title>'
                                        '<link rel="stylesheet" href="theme.css"><link rel="stylesheet" href="probe.css"></head>'
                                        '<body>' + body + '<span class="probe-highlight"></span><span class="probe-highlighttext">'
                                        '</span><span class="probe-canvastext"></span></body></html>')
        targets, force = [], []
        for i, spec in enumerate(SPECS):
            selector, _, element = spec.target.partition('::')
            target = {'wrapper': f's{i}', 'selector': selector, 'pseudo': element or None,
                      'props': list(spec.props) + [k for k in list(spec.extra) + list(spec.expect or {})
                                                   if k.startswith('text-')]}
            if any(is_checked_switch_end(spec, p, v) for p, v in spec.props.items()):
                target['thumb'] = '.switch-thumb'
            targets.append(target)
            for sel, classes in spec.force.items():
                force.append({'selector': f'#s{i} > :first-child' if not sel else f'#s{i} {sel}', 'classes': classes})
        forced = []
        for key, selector, element, prop, _ in FORCED:
            i = next(i for i, s in enumerate(SPECS) if (s.cid, s.state, s.variant) == key)
            forced.append({'wrapper': f's{i}', 'selector': selector, 'pseudo': element or None, 'prop': prop})
        (work / 'input.json').write_text(json.dumps({'chromium': str(CHROMIUM), 'url': (work / 'page.html').as_uri(),
                                                     'targets': targets, 'force': force, 'forced': forced}))
        (work / 'driver.cjs').write_text(DRIVER)
        env = dict(os.environ, CE_THEME_MODULES=str(modules))
        p = subprocess.run(['node', str(work / 'driver.cjs'), str(work / 'input.json')], cwd=work, env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
        if p.returncode:
            raise AssertionError('the Chromium driver failed:\n' + (p.stdout + p.stderr)[-4000:])
        cls.result = json.loads(p.stdout)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_browser_is_hover_capable_and_every_specimen_was_found(self):
        self.assertTrue(self.result['hover'], 'hover rules apply only for hover-capable pointers')
        missing = [SPECS[i] for i, r in enumerate(self.result['raw']) if 'missing' in r]
        self.assertEqual(missing, [])

    def test_computed_colours_follow_the_component_json(self):
        findings = []
        for spec, raw in zip(SPECS, self.result['raw']):
            findings += judge(spec, raw, live=True)
        self.assertEqual(findings, [], 'in Chromium ' + self.result['version'])

    def test_forced_colours_keep_the_ring_selection_and_marks(self):
        system = self.result['forced']['system']
        for (key, selector, _, prop, want), got in zip(FORCED, self.result['forced']['items']):
            with self.subTest(key=key, prop=prop):
                self.assertEqual(colour(got), colour(system[want]), f'{selector} {prop} under forced colours')


if __name__ == '__main__':
    unittest.main()
