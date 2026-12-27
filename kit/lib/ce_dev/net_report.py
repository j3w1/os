"""Headless fleet report: for terminals, cron and tests."""
import json

from ce_core import DEV_HOST
from ce_redact import sanitize, scrub_json

from . import net_machines as machines, net_probes as probes
from .theme import GLYPHS

GLYPH = {probes.OK: GLYPHS['ok'], probes.FAIL: GLYPHS['fail'], probes.WARN: GLYPHS['warn'],
         probes.INFO: GLYPHS['info'], probes.NA: GLYPHS['neutral']}


def gather(deep=False):
    fleet = machines.fleet()
    ctx = probes.context()
    owner = bool((ctx.data or {}).get('owner'))
    machines.snapshot(fleet, owner, deep)
    # A one-shot report needs a completed answer.
    fleet[DEV_HOST].refresh_auth()
    conds = machines.conditions(fleet)
    return fleet, ctx, conds, owner


LEVEL_WORD = {probes.OK: 'PASS', probes.FAIL: 'FAIL', probes.WARN: 'WARN', probes.INFO: 'INFO',
              probes.NA: 'NOT_TESTED'}


#: The report's first line; _paint styles exactly this line as the title.
TITLE = 'OS — fleet report'


def render(fleet, ctx, conds, owner, style=None):
    """The report as text. Redaction runs on the plain text first; colour, when a
    styled `style` asks for it, is added afterwards, so no escape code can hide a
    secret from sanitize() or be mangled by it."""
    lines = [TITLE, 'context: ' + ctx.summary +
             ('' if owner else '  (read-only observer; heal disabled)'), '']
    for m in fleet.values():
        lines.append(f'{GLYPH.get(m.level(), "?")} {m.name:<14} link={m.link.state:<11} {m.note}')
        for p in m.probes.values():
            lines.append(f'    {GLYPH.get(p.level, "?")} {p.name:<18} {p.summary}')
    if conds:
        lines += ['', 'conditions:']
        lines += [f'  {GLYPHS["warn"]} {c["id"]}: {c["detail"]}' for c in conds]
    lines += ['', 'NA rows are refused probes (not inspectable from this context), not failures.']
    text = sanitize('\n'.join(lines))[0]
    return text if style is None or style.plain else _paint(text, style)


def _paint(text, style):
    """Colour a sanitized report by the glyph that opens each row. Words are unchanged."""
    from ce_dev.style import decorate
    by_glyph = {glyph: LEVEL_WORD[level] for level, glyph in GLYPH.items()}
    out = []
    for line in text.split('\n'):
        body = line.lstrip(' ')
        indent = line[:len(line) - len(body)]
        glyph, _, rest = body.partition(' ')
        if glyph in by_glyph and rest:
            out.append(indent + style.mark(by_glyph[glyph], glyph) + ' ' + rest)
        elif line == TITLE:
            out.append(style.title(line, 'plan'))
        else:
            out.append(decorate(line, style))
    return '\n'.join(out)


def payload(fleet, ctx, conds, owner):
    """The fleet object, unscrubbed. Callers serialise it through scrub_json.

    Split out so `omctl net status --json` can put this object inside the
    versioned envelope without changing its command payload.
    """
    return {'context': ctx.summary, 'owner': owner,
            'machines': {m.name: {'link': m.link.state, 'level': m.level(),
                                  'probes': [p.as_dict() for p in m.probes.values()]}
                         for m in fleet.values()},
            'conditions': conds}


def worst_exit(fleet):
    worst = max((probes.LEVELS.get(m.level(), 0) for m in fleet.values()), default=0)
    return 2 if worst >= 3 else 1 if worst == 2 else 0


def main(as_json=False, deep=False):
    fleet, ctx, conds, owner = gather(deep)
    if as_json:
        # This goes to cron, to a pipe, to a paste. Probe rows are whatever the
        # underlying command printed, so scrub before serialising, not after.
        print(json.dumps(scrub_json(payload(fleet, ctx, conds, owner)), indent=2))
    else:
        from ce_dev import style
        print(render(fleet, ctx, conds, owner, style.stdout()))
    return worst_exit(fleet)
