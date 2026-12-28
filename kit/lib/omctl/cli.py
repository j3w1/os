"""omctl: one entry point, and a command line that helps repair itself.

A wrong command should end with the user knowing what to type next. argparse
alone answers "invalid choice" and stops, so this module walks the registry
itself: it suggests the command you meant, names the argument you left out,
explains what that argument is, and lists what exists on this machine right now.

The public surface supplies exact, structured discovery and an explicit apply gate.
Internal helpers remain private implementation details.

Import discipline matters here: this module and the registry must import without
pulling in yaml or any domain module, so that `--help`, completion and
discovery work everywhere. Delegates are imported when one is actually run.
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import sys

from . import live, model, registry
from .model import Refused, Usage
from .style import PLAIN, Style

KIT = pathlib.Path(__file__).resolve().parents[2]
PROG = 'omctl'
HELP_FLAGS = ('--help', '-h')


def detect_role() -> str:
    """Same source of truth as om_core.require_host: the kernel hostname."""
    host = socket.gethostname().split('.')[0]
    return next((role for role, name in _hosts().items() if name == host), registry.DEV)


# ---------- resolution ----------

def resolve(tokens, role: str):
    """(spec, rest) for a command line, or a Usage that explains the mistake."""
    tokens = list(tokens)
    prefix: tuple = ()
    index = 0
    while index < len(tokens) and not tokens[index].startswith('-'):
        if registry.by_path(prefix) and tokens[index] not in registry.children(prefix, role):
            break
        token = tokens[index]
        options = registry.children(prefix, role)
        if token not in options:
            moved = registry.RETIRED.get(prefix + (token,))
            if moved and (registry.by_path(moved) or registry.children(moved, role)):
                raise Usage(PROG + ' ' + ' '.join(prefix + (token,)) + ' is now ' + PROG + ' ' + ' '.join(moved) + '.',
                            'Run:\n  ' + moved_command(moved, tokens[index + 1:], role) + '\n\nIts options:\n  '
                            + PROG + ' help ' + ' '.join(moved))
            raise Usage('Unknown command: ' + ' '.join(prefix + (token,)),
                        unknown_guidance(prefix, token, tokens[index + 1:], options, role))
        prefix += (token,)
        index += 1
    spec = registry.by_path(prefix)
    if spec is None:
        if index < len(tokens) and tokens[index].startswith('-'):
            raise Usage('Unknown option: ' + tokens[index], option_guidance(prefix))
        raise Usage('Incomplete command: ' + (' '.join(prefix) or PROG),
                    incomplete_guidance(prefix, role))
    return spec, list(tokens[index:])


def moved_command(moved, tail, role) -> str:
    """Where a retired spelling's command lives now, with the command words that followed it (an ACTION that
    is one of the command's own choices included) and sudo when the command needs root; arguments never."""
    words = list(moved)
    rest = list(tail)
    while rest and not rest[0].startswith('-') and not registry.by_path(tuple(words)) \
            and rest[0] in registry.children(tuple(words), role):
        words.append(rest.pop(0))
    spec = registry.by_path(tuple(words))
    if spec is None:
        return PROG + ' help ' + ' '.join(words)
    first = spec.required_args()[:1]
    if first:
        if not (rest and first[0].choices and rest[0] in first[0].choices):
            return PROG + ' help ' + ' '.join(words)
        words.append(rest[0])
    return ('sudo ' if spec.root is True else '') + PROG + ' ' + ' '.join(words)


def option_guidance(prefix) -> str:
    target = ' '.join(prefix)
    return ('Options belong to a complete command. Inspect its supported syntax:\n'
            '  ' + PROG + ' help' + (' ' + target if target else '') + '\n\n'
            'Discover commands with:\n'
            '  ' + PROG + ' --help')


def suggested_command(prefix, replacement, tail, role) -> str:
    """Return a suggestion made only from registered command words.

    Arguments and rejected flags must never be copied into a suggestion: doing so
    turns an error about an obsolete spelling into apparent current guidance.
    """
    path = prefix + (replacement,)
    for token in tail:
        if token.startswith('-') or registry.by_path(path):
            break
        if token not in registry.children(path, role):
            break
        path += (token,)
    return PROG + (' ' + ' '.join(path) if registry.by_path(path) else ' help ' + ' '.join(path))


def _listing(label, words) -> list:
    """`label: a, b, c`, wrapped so a long list stays readable in a terminal."""
    import textwrap
    return textwrap.wrap(label + ': ' + ', '.join(words), width=80, subsequent_indent='  ',
                         break_long_words=False, break_on_hyphens=False)


def unknown_guidance(prefix, token, tail, options, role) -> str:
    near = live.suggest(token, options)
    lines = []
    if near:
        lines.append('Did you mean:')
        lines += ['  ' + suggested_command(prefix, n, tail, role) for n in near]
        lines.append('')
    other = [r for r in registry.ROLES if r != role]
    for spec in registry.REGISTRY:
        if spec.path[:len(prefix)] == tuple(prefix) and len(spec.path) > len(prefix) \
                and spec.path[len(prefix)] == token and role not in spec.roles:
            lines.append('`' + spec.name + '` exists, but only on: ' + ', '.join(spec.roles))
            lines.append('This host is ' + role + '.')
            lines.append('')
            break
    if options:
        lines += _listing('Available commands' if prefix else 'Available groups', options)
    lines += ['', 'Do not guess command names.', 'Discover commands with:',
              '  ' + PROG + ' --help',
              '  ' + PROG + ' help <group>']
    return '\n'.join(lines)


def incomplete_guidance(prefix, role) -> str:
    options = registry.children(prefix, role)
    rows = []
    for token in options:
        spec = registry.by_path(tuple(prefix) + (token,))
        rows.append((token, registry.render_help_text(spec.summary) if spec else ''))
    return ('Pick one of:\n' + '\n'.join(PLAIN.columns(rows)) + '\n\nTry:\n  ' + PROG + ' help '
            + ' '.join(prefix)).rstrip()


# ---------- argument assistance ----------

def _help_words(spec, rest):
    if spec.path == ('tasks', 'reply'):
        return registry.reply_argv(rest)[0]
    if spec.path == ('tasks', 'ask') and '--' in rest:
        return rest[:rest.index('--')]
    return rest


def wants_help(spec, rest) -> bool:
    """True when a help flag is for us rather than for the tool we would launch.

    `agents run PROJECT bash --help` means bash's help, not ours: the last
    argument is repeating and the required ones are already satisfied.
    Commands with `strict_flags=True` reject inline `--help`/`-h` so mixed or
    unsupported flags always reach strict validation (help stays at `omctl help ...`).
    """
    if spec.strict_flags:
        return False
    rest = _help_words(spec, rest)
    if spec.path == ('tasks', 'reply'):
        return any(flag in rest for flag in HELP_FLAGS)
    rest, _ = registry.split_gate(spec, own_words(spec, rest))
    if not any(flag in rest for flag in HELP_FLAGS):
        return False
    if spec.args and spec.args[-1].repeating \
            and len(positional(rest)) >= len(spec.required_args()):
        return False
    return True


def positional(rest) -> list:
    return registry.positional_words(rest)


def own_words(spec, rest) -> list:
    """The words that belong to omctl: for a passthrough command, those before --."""
    rest = list(rest)
    return rest[:rest.index('--')] if spec.path in registry.PASSTHROUGH and '--' in rest else rest


def check_arguments(spec, rest):
    """Explain a missing or unrecognised value before the implementation sees it."""
    if spec.path == ('tasks', 'reply'):
        _, given = registry.reply_argv(rest)
    else:
        rest, _ = registry.split_gate(spec, own_words(spec, rest))
        given = positional(rest)
    required = spec.required_args()
    if spec.path == ('tasks', 'ask'):
        flags = _help_words(spec, rest)
        review_cap = '--kind=review-cap' in flags or any(
            flag == '--kind' and value == 'review-cap' for flag, value in zip(flags, flags[1:])
        )
        if not review_cap:
            required = spec.args
    if len(given) < len(required):
        raise Usage('Missing information: ' + PROG + ' ' + spec.name + ' needs '
                    + ' '.join(a.label for a in required), missing_guidance(spec, given))
    maximum = len(spec.args)
    if not any(arg.repeating for arg in spec.args) and len(given) > maximum:
        raise Usage('Unexpected trailing arguments: ' + ' '.join(given[maximum:]),
                    'Run: ' + PROG + ' help ' + spec.name)
    for arg, value in zip(spec.args, given):
        if arg.repeating:
            break
        if arg.exists and not pathlib.Path(value).expanduser().exists():
            raise Usage(arg.label.capitalize().replace('_', ' ') + ' not found: ' + value,
                        missing_path_guidance(spec, arg, value))
        options = arg.choices or live.values(arg.live)
        if options and value not in options:
            retired = registry.RETIRED_VALUES.get((spec.path, value))
            if retired:
                raise Usage(retired[0], 'Run:\n  ' + PROG + ' ' + ' '.join(retired[1]))
            raise Usage('Unknown ' + arg.label.lower().replace('_', ' ') + ': ' + value,
                        value_guidance(spec, arg, value, options))


def missing_guidance(spec, given) -> str:
    lines = []
    for arg in spec.args[len(given):]:
        if not arg.required:
            continue
        lines.append(arg.describe(live.values(arg.live)))
        lines.append('')
    lines += example_block(spec)
    return '\n'.join(lines)


def missing_path_guidance(spec, arg, value) -> str:
    """A path that is not there is the user's mistake; a raw Errno is ours.

    Caught here rather than in the implementation so the message can name the
    command, show a real example and say how to find the real thing.
    """
    resolved = str(pathlib.Path(value).expanduser())
    lines = ([] if resolved == value else ['  resolved to ' + resolved, '']) + [registry.render_help_text(arg.help), '']
    if arg.list_command:
        lines += ['To find one:', '  ' + arg.list_command, '']
    lines += example_block(spec)
    return '\n'.join(lines)


def value_guidance(spec, arg, value, options) -> str:
    lines = []
    near = live.suggest(value, options)
    if near:
        lines += ['Did you mean:'] + ['  ' + n for n in near] + ['']
    label = 'Available' if arg.choices else 'Registered on this machine'
    shown = list(options)[:20]
    lines.append(label + ':')
    lines += ['  ' + o for o in shown]
    if len(options) > len(shown):
        lines.append('  ... and ' + str(len(options) - len(shown)) + ' more')
    lines.append('')
    lines += example_block(spec)
    return '\n'.join(lines)


def example_block(spec, role=None) -> list:
    lines = []
    examples = registry.examples_for(spec, role)
    if examples:
        lines += ['Examples:'] + ['  ' + e for e in examples] + ['']
    lines += ['Run:', '  ' + PROG + ' help ' + spec.name]
    return lines


# ---------- help ----------

def _all_children(prefix) -> tuple:
    seen = []
    for spec in registry.REGISTRY:
        if spec.path[:len(prefix)] == tuple(prefix) and len(spec.path) > len(prefix):
            word = spec.path[len(prefix)]
            if word not in seen:
                seen.append(word)
    return tuple(seen)


def help_target(tokens, role: str):
    """Resolve an exact help path; never turn an unknown path into parent help."""
    prefix = ()
    for token in tokens:
        options = _all_children(prefix)
        if token not in options:
            import difflib
            matches = difflib.get_close_matches(token, options, n=2, cutoff=0.8)
            lines = ['Available ' + ('groups and commands' if not prefix else 'commands') + ':']
            lines += ['  ' + word for word in options]
            if len(matches) == 1:
                lines += ['', 'Did you mean:', '  ' + PROG + ' ' + ' '.join(prefix + (matches[0],))]
            lines += ['', 'Do not guess command names.', 'Discover commands with:',
                      '  ' + PROG + ' --help', '  ' + PROG + ' help <group>']
            label = 'group' if not prefix else 'command'
            raise Usage("unknown " + label + " '" + token + "'", '\n'.join(lines))
        prefix += (token,)
    return prefix, registry.by_path(prefix)


def _descriptor(spec, role):
    return {'name': spec.path[-1], 'path': list(spec.path), 'summary': spec.summary,
            'roles': list(spec.roles), 'available_here': role in spec.roles,
            'internal': spec.internal}


def takes_gate(spec) -> bool:
    """Whether any invocation of `spec` waits for the word apply before it changes state."""
    if spec.internal:
        return False
    if spec.path in registry.ACTION_HELP:
        return any(row[0] for row in registry.ACTION_HELP[spec.path].values())
    return spec.apply or spec.path in registry.MUTATING_SIMPLE


def usage_for(spec) -> str:
    usage = PROG + ' ' + spec.name
    if spec.path in registry.AGENT_LAUNCH:
        usage += ' [apply]'
    for arg in spec.args:
        usage += ' ' + (arg.label if arg.required else '[' + arg.label + ']') \
            + ('...' if arg.repeating else '')
    if registry.HELP_OPTIONS[spec.path] and spec.path not in registry.AGENT_LAUNCH:
        usage += ' [OPTIONS]'
    if takes_gate(spec) and spec.path not in registry.AGENT_LAUNCH:
        usage += ' [apply]'
    return usage


def help_data(path, spec, role, *, example_domain=None, public_defaults=False):
    rt = lambda text: registry.render_help_text(text, example_domain=example_domain, public_defaults=public_defaults)
    base = {'schema_version': 1, 'host_role': role}
    if not path:
        base.update(kind='catalog',
                    commands=[dict(_descriptor(s, role),
                                   summary=s.rendered('summary', example_domain=example_domain, public_defaults=public_defaults))
                              for s in registry.REGISTRY if len(s.path) == 1],
                    groups={})
        if role == registry.DEV:
            base['global_options'] = [{'name': registry.FOR_REQUEST_USAGE, 'description': rt(registry.FOR_REQUEST_HELP)}]
        for group in _all_children(()):
            if registry.by_path((group,)):
                continue
            base['groups'][group] = {
                'summary': rt(_group_summary(group)),
                'workflows': registry.workflows_for(group, role, example_domain=example_domain,
                                                    public_defaults=public_defaults),
                'commands': [dict(_descriptor(s, role),
                                  summary=s.rendered('summary', example_domain=example_domain, public_defaults=public_defaults))
                             for s in registry.REGISTRY if s.path[0] == group]}
        return base
    if spec is None:
        base.update(kind='group', path=list(path), summary=rt(_group_summary(path[0])),
                    workflows=registry.workflows_for(path[0], role, example_domain=example_domain,
                                                     public_defaults=public_defaults),
                    commands=[dict(_descriptor(s, role),
                                   summary=s.rendered('summary', example_domain=example_domain, public_defaults=public_defaults))
                              for s in registry.REGISTRY
                              if len(s.path) == len(path) + 1 and s.path[:len(path)] == path])
        return base
    args = [{'name': a.label, 'description': rt(a.help), 'required': a.required,
             'repeating': a.repeating, 'choices': list(a.choices)} for a in spec.args]
    variants = []
    if spec.path == ('auth', 'login'):
        for provider, (options, effect) in registry.PROVIDER_HELP.items():
            variants.append({'when': {'PROVIDER': provider}, 'mutates': True,
                             'requires_apply': True, 'supports_json': False,
                             'options': [{'name': o, 'description': registry.option_description(spec.path, o, role, public_defaults=public_defaults)}
                                         for o in options], 'effect': effect})
    elif spec.path in registry.ACTION_HELP:
        for action, (mutates, supports_json, options, effect) in registry.ACTION_HELP[spec.path].items():
            variants.append({'when': {'ACTION': action}, 'mutates': mutates,
                             'requires_apply': mutates and not spec.internal and action != registry.ADOPT_ROLE_TAB,
                             'supports_json': supports_json,
                             'options': [{'name': o, 'description': registry.option_description(spec.path, o, role, public_defaults=public_defaults)}
                                         for o in options], 'effect': effect})
        if spec.path == ('host', 'orca'):
            pair = next(v for v in variants if v['when'] == {'ACTION': 'pair'})
            pair['when']['TARGET'] = 'mobile'
            variants.append({'when': {'ACTION': 'pair', 'TARGET': 'desktop or omitted'},
                             'mutates': False, 'requires_apply': False, 'supports_json': False,
                             'options': [], 'effect': 'Read the current desktop pairing offer.'})
            variants.append({'when': {'ACTION': 'pair', '--mobile': 'present'},
                             'mutates': True, 'requires_apply': False, 'supports_json': False,
                             'options': [{'name': '--mobile', 'description': registry.option_description(spec.path, '--mobile', role, public_defaults=public_defaults)}],
                             'effect': 'Show Orca\'s native mobile QR without restarting.'})
    elif spec.path == ('tasks', 'start-ready'):
        variants.append({'when': {'--dry-run': 'present'}, 'mutates': False,
                         'requires_apply': False, 'supports_json': False,
                         'options': [{'name': '--dry-run',
                                      'description': registry.option_description(spec.path, '--dry-run', role, public_defaults=public_defaults)}],
                         'effect': registry.START_READY_DRY_RUN_EFFECT})
        variants.append({'when': {'--issue': '<number>'}, 'mutates': True,
                         'requires_apply': False, 'supports_json': False,
                         'options': [{'name': '--issue <number>',
                                      'description': registry.option_description(spec.path, '--issue <number>', role, public_defaults=public_defaults)}],
                         'effect': registry.START_READY_ISSUE_EFFECT})
        for flag in ('--freeze-window', '--cleanup-window', '--release-window'):
            option = flag + ' <name>'
            effect = registry.option_description(spec.path, option, role, public_defaults=public_defaults)
            variants.append({'when': {flag: '<name>'}, 'mutates': True,
                             'requires_apply': False, 'supports_json': False,
                             'options': [{'name': option, 'description': effect}], 'effect': effect})
    else:
        cases = (({}, []),)
        if spec.path == ('host', 'update', 'apply'):
            cases = (({'--check-only': 'omitted'}, []), ({'--check-only': 'present'}, ['--check-only']))
        elif spec.path == ('tasks', 'roles', 'temporary'):
            cases = (({'--record': 'omitted'}, []), ({'--record': 'present'}, ['--record']))
        elif spec.path == ('tasks', 'afk'):
            cases = (({'ACTION': 'status or omitted'}, []), ({'ACTION': 'on'}, ['on']),
                     ({'ACTION': 'off'}, ['off']), ({'ACTION': 'select'}, ['select']))
        for when, tokens in cases:
            op = registry.operation(spec, tokens, example_domain=example_domain, public_defaults=public_defaults)
            options = op['options']
            if when.get('--check-only') == 'omitted':
                options = [o for o in options if o.split()[0] != '--check-only']
            variants.append({'when': when, 'mutates': op['mutates'],
                             'requires_apply': op['gated'] and not spec.internal,
                             'supports_json': op['json'],
                             'options': [{'name': o, 'description': registry.option_description(spec.path, o, role, public_defaults=public_defaults)}
                                         for o in options], 'effect': op['effect']})
    for variant in variants:
        variant['effect'] = rt(variant['effect'])
        action = variant['when'].get('ACTION')
        if action:
            variant['notes'] = rt(registry.ACTION_NOTES.get(spec.path, {}).get(action, ''))
    usage = usage_for(spec)
    safety = [line for line in spec.safety(public_defaults=public_defaults)
              if spec.path not in registry.ACTION_HELP or
              (not line.startswith('Prints a plan;') and line != 'Supports --json.')]
    if spec.path in registry.MUTATING_SIMPLE:
        safety.append('Prints a plan; ' + (
            'put the word apply right after the verb to change anything.' if spec.path in registry.AGENT_LAUNCH
            else 'end the command with the word apply to change anything.'))
    base.update(kind='command', path=list(path),
                summary=spec.rendered('summary', example_domain=example_domain, public_defaults=public_defaults),
                usage=usage,
                arguments=args, operations=variants,
                examples=list(registry.examples_for(spec, role, example_domain=example_domain,
                                                    public_defaults=public_defaults)),
                warnings=([spec.rendered('warning', example_domain=example_domain, public_defaults=public_defaults)]
                          if spec.warning else [])
                    + [rt(note) for note in registry.HELP_NOTES.get(spec.path, ())],
                roles=list(spec.roles), available_here=role in spec.roles,
                internal=spec.internal, preconditions=safety,
                exit_behavior=rt(registry.EXIT_HELP.get(spec.path,
                    '0: successful read, plan, or action; 1: warning/partial when reported; '
                    '2: usage or operation error; 3: explicit refusal; 130: interrupted.')))
    return base


def render_help(tokens, role: str, *, short=False, as_json=False, style: Style = PLAIN) -> str:
    """Help text for a path. `style` decides the look; JSON is always plain."""
    path, spec = help_target(list(tokens), role)
    if as_json:
        return json.dumps(help_data(path, spec, role), indent=2, sort_keys=True)
    if not path:
        return top_help(role, short=short, style=style)
    if spec is None:
        return group_help(path, role, short=short, style=style)
    return leaf_help(spec, short=short, style=style, role=role)


def agent_pointer(path, style: Style = PLAIN) -> str:
    """The last line of every help page: where an agent gets the same page as data."""
    return (style.icon('json') + style.muted('For agents: ')
            + style.command(PROG + ' help' + (' ' + ' '.join(path) if path else '') + ' --json'))


def _section(lines, title, icon, style, body):
    """A heading, its lines, and one blank line after; nothing at all when empty."""
    if body:
        lines += [style.heading(title, icon)] + list(body) + ['']


def top_help(role: str, short=False, style: Style = PLAIN) -> str:
    lines = [style.title(PROG, 'command') + ' - the OS control surface (' + role + ')', '']
    usage = [(PROG + ' <group> <command> [ARGS]', 'run one command')]
    _section(lines, 'Usage', 'usage', style, style.columns(usage, left=style.command, cap=40))
    if role == registry.DEV:
        _section(lines, 'Owner SSH', 'options', style, style.columns([
            ('sudo ' + PROG + ' ' + registry.FOR_REQUEST_USAGE + ' COMMAND [ARGS]',
             registry.render_help_text(registry.FOR_REQUEST_HELP)),
        ], left=style.command))
    groups = []
    for group in registry.groups(role):
        # A group that is itself a command describes itself; the rest get a
        # group line, so `update` never advertises whichever single subcommand
        # this role happens to expose.
        spec = registry.by_path((group,))
        groups.append((group, registry.render_help_text(spec.summary) if spec else _group_summary(group)))
    _section(lines, 'Groups', 'group', style, style.columns(groups, left=style.command))
    if short:
        lines += [style.icon('next') + 'Discover: ' + style.command(PROG + ' help <group> [<command>]')
                  + '  (add --json for a catalog)', agent_pointer((), style)]
        return '\n'.join(lines)
    steps = ['Inspect a group: ' + PROG + ' help <group>',
             'Inspect a command: ' + PROG + ' help <group> <command>',
             'Do not guess names. Unlisted commands are unsupported.',
             'Use --json for reads only when command help lists it.',
             'For a state-changing command, inspect its help and plan where provided. Most end '
             'with the word apply; host update apply and preview apply act by themselves. '
             'Additional confirmations still apply.']
    body = []
    for n, step in enumerate(steps, 1):
        body += style.wrap(str(n) + '. ' + step, indent=2, hang=5)
    _section(lines, 'Agent / automation discovery', 'next', style, body)
    _section(lines, 'Examples', 'examples', style,
             ['  ' + style.command(e) for e in
              (PROG + ' net status --json', PROG + ' help tasks', PROG + ' help agents run')])
    lines += [style.icon('notes') + style.muted('Compact text help: ') + style.command(PROG + ' help --short'),
              agent_pointer((), style)]
    return '\n'.join(lines)


_GROUP_SUMMARIES = {
    'net': 'Network overview and health',
    'projects': 'create, clone and manage registered projects',
    'tasks': 'task worktrees under ~/worktrees/<project>/<task>',
    'agents': 'restricted coding workers and audited ADMIN agents',
    'preview': 'public expiring previews',
    'host': 'health, updates, Orca, Hermes, the OS administrator, limits, databases and disks',
    'link': 'DNS, SSH/nftables access and preflight',
    'auth': 'provider credentials',
    'secrets': 'approved vault metadata, owner retrieval, runtime injection and the Password Manager',
    'evidence': 'browse redacted reports and recorded evidence',
}


def _group_summary(group: str) -> str:
    return _GROUP_SUMMARIES.get(group, '')


def group_help(prefix, role: str, short=False, style: Style = PLAIN) -> str:
    lines = [style.title(PROG + ' ' + ' '.join(prefix), 'group')]
    lines += style.wrap(_group_summary(prefix[0])) + ['']
    here = registry.children(prefix, role)
    rows = [(token, registry.render_help_text(spec.summary) if (spec := registry.by_path(tuple(prefix) + (token,)))
             else 'Inspect with: omctl help ' + ' '.join((*prefix, token))) for token in here]
    if here:
        _section(lines, 'Commands', 'command', style, style.columns(rows, left=style.command))
    else:
        lines += ['No ' + ' '.join(prefix) + ' command runs on ' + role + '.', '']
    # A group's summary describes the whole group, so a group that silently hides
    # its edge half reads as though those commands were dropped. The owner drives
    # edge from here; say what is there and where.
    other = [(spec.path[-1], registry.render_help_text(spec.summary) + '  [' + ', '.join(spec.roles) + ']')
             for spec in registry.REGISTRY
             if spec.path[:len(prefix)] == tuple(prefix) and len(spec.path) == len(prefix) + 1
             and role not in spec.roles]
    _section(lines, 'On other appliances', 'info', style, style.columns(other, left=style.command))
    if not short:
        tasks = registry.workflows_for(prefix[0], role)
        body = []
        for task in tasks:
            body += style.wrap(task['task']) + ['    ' + style.command(task['command']), '']
        _section(lines, 'Common tasks', 'examples', style, body[:-1])
        lines.append(style.icon('next') + 'Run: ' + style.command(PROG + ' help ' + ' '.join(prefix) + ' <command>'))
    lines.append(agent_pointer(prefix, style))
    return '\n'.join(lines)


def _hosts():
    from om_core import DEV_HOST
    return {registry.DEV: DEV_HOST}


def __getattr__(name):
    # The command reference reads cli.HOSTS. Keep discovery imports lightweight.
    if name == 'HOSTS':
        return _hosts()
    raise AttributeError(name)


def _mode_line(spec):
    """(icon, text) for what running the command costs, said once.

    Before, "Behavior" and "This command" each said it, in different words."""
    varied = spec.path in registry.ACTION_HELP or spec.path == ('auth', 'login')
    op = registry.operation(spec, [])
    mutates = (any(row[0] for row in registry.ACTION_HELP[spec.path].values())
               if spec.path in registry.ACTION_HELP else op['mutates'])
    if spec.path == ('host', 'update', 'pins'):
        return ('warn', registry.PINS_UNAVAILABLE)
    if spec.path == ('tasks', 'start-ready'):
        return ('plan', 'Read-only with --dry-run; --issue changes state directly after verification. Window controls also take effect directly.')
    if spec.path == ('tasks', 'afk'):
        return ('plan', 'Status reads AFK mode. On and off change it without an apply word.')
    if spec.internal and mutates:
        return ('warn', 'Internal helper: changes state directly.')
    if varied:
        return ('plan', 'What it changes depends on the action or provider, listed below.')
    if op['gated']:
        return ('plan', 'Prints a plan; only the word apply changes state.')
    if op['mutates']:
        return ('warn', 'Changes state directly after its own plan and verification; no apply word needed.')
    return ('ok', 'Read only.')


def _safety_rows(spec):
    if spec.path == ('host', 'update', 'apply'):
        return [('ok', 'With --check-only, verify without installing. No sudo or terminal needed.'),
                ('sudo', 'Installation needs sudo and a terminal for any unanswered prompts.'),
                ('json', 'No --json output.')]
    rows = [_mode_line(spec)]
    if spec.root is True:
        rows.append(('sudo', 'Needs an owner shell (sudo).'))
    elif spec.root is False:
        rows.append(('sudo', registry.render_help_text('Runs as {linux_user}, never as root.')))
    if spec.confirm:
        rows.append(('warn', 'Asks for the exact word ' + spec.confirm + ' on a terminal.'))
    if spec.drains_orca:
        rows.append(('drain', 'ENDS live Orca terminals and agents.'))
    if spec.interactive:
        rows.append(('info', 'Needs a real terminal.'))
    if spec.path not in registry.ACTION_HELP and spec.path != ('auth', 'login'):
        supports = registry.operation(spec, [])['json']
        rows.append(('json', 'Supports --json.' if supports else 'No --json output.'))
    return rows


def elsewhere(spec, role, style: Style = PLAIN) -> list:
    """Where to run a command that belongs to the other appliance.

    Edge is administered from dev, so asking about the other appliance is ordinary:
    answer with the command and where to run it, never as though it did not exist."""
    if role is None or role in spec.roles:
        return []
    target = _hosts().get(spec.roles[0], spec.roles[0])
    return [style.icon('next') + 'This command runs on: ' + ', '.join(spec.roles),
            'This host is ' + role + '. Run it there, for example:',
            '  ' + style.command('ssh ' + target + ' ' + ('sudo ' if spec.root is True else '')
                                 + PROG + ' ' + spec.name), '']


def leaf_help(spec, short=False, style: Style = PLAIN, role=None) -> str:
    usage = usage_for(spec)
    sudo = 'sudo ' if spec.root is True else ''
    lines = [style.title(PROG + ' ' + spec.name, 'command')]
    lines += style.wrap(registry.render_help_text(spec.summary)) + ['']
    _section(lines, 'Usage', 'usage', style, ['  ' + style.command(sudo + usage)])
    if short:
        lines.append(style.icon(_mode_line(spec)[0]) + _mode_line(spec)[1])
        names = registry.HELP_OPTIONS[spec.path]
        if names:
            lines += style.wrap('Options: ' + ', '.join(names), indent=0, hang=2)
        if spec.path in registry.HELP_NOTES:
            lines += style.wrap('Note: ' + registry.render_help_text(registry.HELP_NOTES[spec.path][0]), indent=0, hang=6)
        lines += [style.icon('next') + 'Full help: ' + style.command(PROG + ' help ' + spec.name)]
        lines += [''] + elsewhere(spec, role, style) if elsewhere(spec, role, style) else []
        lines.append(agent_pointer(spec.path, style))
        return '\n'.join(lines) + '\n'
    if spec.warning:
        _section(lines, 'WARNING', 'warn', style,
                 [style.paint(line, 'warn')
                  for line in style.wrap(' '.join(registry.render_help_text(spec.warning).splitlines()))])
    safety = []
    for icon, text in _safety_rows(spec):
        safety += style.wrap(style.icon(icon) + text)
    _section(lines, 'Before you run it', 'safety', style, safety)
    _section(lines, 'Examples', 'examples', style,
             ['  ' + style.command(e) for e in registry.examples_for(spec, role)])
    notes = []
    for note in registry.HELP_NOTES.get(spec.path, ()):
        notes += style.wrap(registry.render_help_text(note)) + ['']
    _section(lines, 'Important notes', 'notes', style, notes[:-1])
    args = []
    for arg in spec.args:
        args += arg.describe(live.values(arg.live), style=style).split('\n')
    _section(lines, 'Arguments', 'args', style, args)
    if spec.path in registry.ACTION_HELP:
        rows = []
        for action, (mutates, supports_json, options, effect) in registry.ACTION_HELP[spec.path].items():
            display = 'pair mobile' if spec.path == ('host', 'orca') and action == 'pair' else action
            # --json is already said by the JSON note.
            extra = [o for o in options if o != '--json']
            text = (registry.render_help_text(effect) + ' ' + (('Internal helper; executes directly.' if spec.internal
                                     else 'Its own verb.' if action in (registry.GATE, registry.ADOPT_ROLE_TAB)
                                     else 'Plan, then apply.')
                                    if mutates else 'Read only.')
                    + (' Supports --json.' if supports_json else '')
                    + (' Options: ' + ', '.join(extra) + '.' if extra else '')
                    + (' ' + registry.render_help_text(registry.ACTION_NOTES.get(spec.path, {}).get(action, ''))).rstrip())
            rows.append((display, text))
        if spec.path == ('host', 'orca'):
            rows.append(('pair desktop', 'Reads the current offer (also when the target is omitted). Read only.'))
        _section(lines, 'Behavior by action', 'actions', style, style.columns(rows, left=style.command))
    if spec.path == ('auth', 'login'):
        rows = []
        for provider, (options, effect) in registry.PROVIDER_HELP.items():
            rows.append((provider, registry.render_help_text(effect) + (' Options: ' + ', '.join(options) + '.' if options else '')))
        _section(lines, 'Behavior by provider', 'actions', style,
                 ['  Every provider prints a plan until the command ends with the word apply.']
                 + style.columns(rows, left=style.command))
    options = registry.HELP_OPTIONS[spec.path]
    _section(lines, 'Options', 'options', style,
             style.columns([(o, registry.option_description(spec.path, o, role)) for o in options], left=style.flag)
             if options else ['  None.'])
    _section(lines, 'Exit codes', 'exit', style, style.wrap(registry.render_help_text(registry.EXIT_HELP.get(
        spec.path, '0 success or plan; 1 warning or partial where reported; 2 usage or operation '
                   'error; 3 explicit refusal; 130 interrupted.'))))
    lines += elsewhere(spec, role, style)
    lines.append(agent_pointer(spec.path, style))
    return '\n'.join(lines).rstrip() + '\n'


# ---------- dispatch ----------

def replace_process(program, argv) -> None:
    """Become another program: exec, not subprocess.

    An agent needs the real tty, and signals and the exit code must belong to the
    command the user actually ran.

    stdio is flushed first because execv does not. Python block-buffers stdout
    whenever it is not a terminal, so anything printed before the handover -- the
    release-manifest verdict, a manifest regeneration, the commits a fast-forward
    brought in -- was discarded from every run that was piped or logged, while
    appearing normally on a terminal. What an update did must not depend on where
    its output went.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, str(program), *argv])


def dispatch(spec, rest, inv) -> int:
    if spec.handler:
        import importlib
        module_name, _, function = spec.handler.partition(':')
        module = importlib.import_module(module_name)
        return int(getattr(module, function)(spec, rest, inv) or 0)
    delegate = spec.delegate
    if delegate is None:
        raise Usage('No implementation is wired for ' + spec.name, '')
    import importlib
    module = importlib.import_module(delegate.target)
    return int(module.main(list(delegate.verb) + list(rest)) or 0)


_SAFE_PLANNERS = {
    ('projects', 'create'),
    ('projects', 'add'), ('projects', 'clone'), ('projects', 'rename'),
    ('projects', 'migrate'),
    ('projects', 'unregister'),
    ('tasks', 'add'), ('tasks', 'remove'),
    ('tasks', 'roles', 'director'), ('tasks', 'roles', 'lead'), ('tasks', 'presentation'),
    ('host', 'orca'), ('host', 'hermes'), ('host', 'admin'), ('host', 'limits'), ('host', 'db'),
    ('host', 'disk'), ('link', 'dns'),
    ('auth', 'heal'),
    ('secrets', 'create'), ('secrets', 'set'), ('secrets', 'delete'), ('secrets', 'recover'),
    ('secrets', 'domain'), ('secrets', 'remove'), ('secrets', 'account'), ('secrets', 'password-manager'),
    ('secrets', 'password'), ('secrets', 'default'), ('secrets', 'note'), ('secrets', 'import'), ('secrets', 'sync'),
    ('secrets', 'restore'), ('secrets', 'adopt'), ('secrets', 'backup'),
    ('host', 'browser'),
}


def public_dispatch(spec, rest, inv, style: Style = PLAIN) -> int:
    """A public write must display a plan before the word apply executes it."""
    if spec.internal or spec.path == ('tasks', 'reply'):
        return dispatch(spec, rest, inv)
    if spec.path in registry.PASSTHROUGH and '--' in rest:
        # Everything after -- belongs to the program the command runs (chat -- sessions list
        # --limit 5): never a omctl option, never the apply gate.
        at = rest.index('--')
        tail = rest[at:]
        return _public_dispatch(spec, rest[:at], inv, style, lambda spec_, head, inv_: dispatch(spec_, head + tail, inv_))
    return _public_dispatch(spec, rest, inv, style, dispatch)


def _public_dispatch(spec, rest, inv, style, dispatch):
    rest, has_apply = registry.split_gate(spec, list(rest))
    op = registry.operation(spec, rest)
    if spec.path not in registry.AGENT_LAUNCH:
        allowed = {option.split()[0] for option in op['options']}
        value_options = {option.split()[0] for option in op['options'] if len(option.split()) > 1}
        skip_value = False
        for token in rest:
            if skip_value:
                skip_value = False
                continue
            flag, has_eq, _ = token.partition('=')
            if flag in {option.split()[0] for option in registry.OPTION_HELP} and flag not in allowed:
                raise Usage(flag + ' is not supported for this operation',
                            'Run: ' + PROG + ' help ' + spec.name)
            if spec.path[:2] == ('host', 'update') and flag.startswith('--') and flag not in allowed:
                raise Usage(flag + ' is not supported for this operation',
                            'Run: ' + PROG + ' help ' + spec.name)
            if spec.strict_flags and token.startswith('-'):
                if flag not in allowed or (has_eq and flag not in value_options):
                    raise Usage(token + ' is not supported for this operation',
                                'Run: ' + PROG + ' help ' + spec.name)
            if not has_eq and flag in value_options:
                skip_value = True
    if not op['mutates']:
        if has_apply:
            raise Usage('apply is not valid for this read operation',
                        'Run: ' + PROG + ' help ' + spec.name)
        if '--json' in rest and not op['json']:
            raise Usage('--json is not supported for this operation',
                        'Run: ' + PROG + ' help ' + spec.name)
        return dispatch(spec, rest, inv)
    if not op['gated']:
        # Mutating by its verb: the implementation plans, verifies and confirms itself.
        if has_apply:
            raise Usage(spec.name + ' acts by itself; drop the word apply',
                        'Run: ' + PROG + ' help ' + spec.name)
        return dispatch(spec, rest, inv)
    if op['action'] == registry.GATE:
        # network access ROLE apply: the action is the verb, and the verb is the gate.
        has_apply = True
    if not has_apply:
        if spec.path == ('tasks', 'roles', 'lead') and any(flag.split('=', 1)[0] == '--agent' for flag in rest):
            return dispatch(spec, rest, inv)
        if '--json' not in rest:
            print(plan_only(spec, rest, op, style))
        if spec.path in _SAFE_PLANNERS:
            return dispatch(spec, rest, inv)
        if spec.path in registry.AGENT_LAUNCH:
            caveat = ('Tool launch and any tool arguments take effect only with the word apply, '
                      'placed right after ' + spec.path[-1] + ', before PROJECT.')
        elif spec.path == ('auth', 'login'):
            caveat = ('The provider may prompt for credentials or use a remote login flow; '
                      'its final response cannot be known before execution.')
        else:
            caveat = 'Remote responses and live preconditions may change before execution.'
        print('\n'.join(style.wrap(caveat, indent=0)))
        where = ('right after ' + spec.path[-1] if spec.path in registry.AGENT_LAUNCH else 'at the end')
        print(style.icon('next') + 'Repeat with ' + style.flag('apply') + ' ' + where + ' to execute.')
        return 0
    if spec.apply:
        # A module that plans for itself receives the decision as one canonical trailing word.
        rest = rest + [registry.GATE]
    return dispatch(spec, rest, inv)


def plan_only(spec, rest, op, style: Style = PLAIN) -> str:
    """The header a gated command prints instead of acting, before its own plan."""
    lines = [style.icon('plan') + style.paint('PLAN ONLY:', 'heading') + ' '
             + style.command(PROG + ' ' + spec.name),
             'Action: ' + registry.render_help_text(op['effect'])]
    if spec.path in (('preview', 'down'), ('auth', 'login'),
                     ('agents', 'test'), ('agents', 'stop')) and rest:
        lines.append('Target: ' + rest[0])
    elif spec.path == ('agents', 'run') and len(positional(rest)) >= 2:
        project, tool = positional(rest)[:2]
        lines.append('Project: ' + project + '; tool: ' + tool)
    elif spec.path == ('link', 'access') and len(positional(rest)) >= 2:
        lines.append('Appliance: ' + positional(rest)[0] + '; step: ' + positional(rest)[1])
    return '\n'.join(lines)


def interrupted(stream=None) -> str:
    """The one line a Ctrl+C leaves behind, in place of a traceback."""
    from .style import detect
    return detect(stream or sys.stderr).status('warn', 'Interrupted.')


def run(argv=None) -> int:
    import om_settings
    argv = list(sys.argv[1:] if argv is None else argv)
    owner_child = argv[:1] == [registry.OWNER_CHILD]
    argv = argv[owner_child:]
    request = None
    at = 1 if argv[:1] == ['--json'] else 0
    if len(argv) >= at + 3 and argv[at] == registry.FOR_REQUEST and not argv[at + 1].startswith('-'):
        request = argv[at + 1]
        del argv[at:at + 2]

    # Role detection imports om_core. Parse the command prefix once so the
    # snapshot is available only to the acceptance command we will dispatch.
    if argv[:4] == ['--json', 'host', 'update', 'accept']:
        argv = [*argv[1:], '--json']
    activated = False
    try:
        if argv[:3] == ['host', 'update', 'accept']:
            activated = om_settings.activate_return_snapshot()
        return _run(argv, owner_child, request)
    except om_settings.SettingsError as error:
        print('Refused: ' + str(error).partition('\n')[0], file=sys.stderr)
        return 3
    finally:
        if activated:
            om_settings.clear_return_snapshot()


def _run(argv, owner_child, request) -> int:
    import om_settings
    role = detect_role()
    # Decided once, for each real stream. Everything below prints through these two.
    from .style import detect, problem
    out, err = detect(sys.stdout), detect(sys.stderr)

    def fail(kind, message, guidance=''):
        print(problem(kind, message, guidance, err), file=sys.stderr)

    if argv[:1] == [registry.FOR_REQUEST] or (request is not None and role != registry.DEV):
        fail('error', 'Usage on dev: sudo ' + PROG + ' ' + registry.FOR_REQUEST_USAGE + ' COMMAND [ARGS]')
        return 2

    if not argv:
        print(top_help(role, short=True, style=out))
        return 0

    if request is None and argv and argv[0] in (*HELP_FLAGS, '--short') and all(a in (*HELP_FLAGS, '--short', '--json') for a in argv):
        if '--short' in argv and '--json' in argv:
            fail('error', '--short and --json cannot be combined')
            return 2
        print(render_help([], role, short='--short' in argv, as_json='--json' in argv, style=out))
        return 0

    if request is None and argv[0] == '__complete':
        from . import completion
        print('\n'.join(completion.complete(argv[1:], role)))
        return 0

    if request is None and argv[0] == 'completion':
        from . import completion
        if len(argv) < 2:
            fail('error', 'completion needs a shell', 'Usage: ' + PROG + ' completion zsh|bash')
            return 2
        try:
            print(completion.script(argv[1]), end='')
        except ValueError as e:
            fail('error', str(e))
            return 2
        return 0

    if request is None and argv[0] == 'help':
        words = argv[1:]
        if '--short' in words and '--json' in words:
            fail('error', '--short and --json cannot be combined')
            return 2
        try:
            print(render_help([x for x in words if x not in ('--short', '--json')], role,
                              short='--short' in words, as_json='--json' in words, style=out))
            return 0
        except Usage as e:
            fail('error', str(e), e.guidance)
            return 2

    spec = None
    try:
        spec, rest = resolve(argv, role)
        if wants_help(spec, rest):
            if request is not None:
                raise Usage(registry.FOR_REQUEST + ' requires a command invocation without help.', '')
            flags = _help_words(spec, rest)
            print(render_help(list(spec.path), role, short='--short' in flags,
                              as_json='--json' in flags, style=out))
            return 0
        check_arguments(spec, rest)
    except Usage as e:
        help_argv = [*spec.path, *_help_words(spec, rest)] if spec and spec.path == ('tasks', 'ask') else argv
        if (request is None and (spec is None or (spec.path != ('tasks', 'reply') and not spec.strict_flags))
                and any(flag in help_argv for flag in HELP_FLAGS)):
            try:
                print(render_help([x for x in help_argv if x not in (*HELP_FLAGS, '--short', '--json')],
                                  role, short='--short' in help_argv, as_json='--json' in help_argv, style=out))
                return 0
            except Usage as help_error:
                e = help_error
        fail('error', str(e), e.guidance)
        return 2

    try:
        if spec.path == ('host', 'update', 'pins'):
            raise Refused(registry.PINS_UNAVAILABLE)
        name, child = PROG + ' ' + spec.name, [sys.executable, str(KIT / 'bin' / PROG), registry.OWNER_CHILD, *argv]
        if request is not None:
            if spec.internal:
                raise Refused('Owner request receipts require a public OS command.')
            from om_owner_requests import run_owner_command

            return run_owner_command(request, name, child, command_argv=(PROG, *argv))
        if role == registry.DEV and not owner_child and not spec.internal and os.environ.get('SUDO_UID'):
            from om_owner_requests import run_step_command

            status = run_step_command(name, child, command_argv=(PROG, *argv))
            if status is not None:
                return status
        return public_dispatch(spec, rest, model.Invocation(role=role), style=out)
    except Usage as e:
        fail('error', str(e), e.guidance)
        return 2
    except Refused as e:
        fail('refused', str(e))
        return 3
    except om_settings.SettingsError:
        raise
    except KeyboardInterrupt:
        # A person pressed Ctrl+C. One line, exit 130, never a traceback.
        print(interrupted(sys.stderr), file=sys.stderr)
        return 130
    except Exception as e:
        fail('error', str(e))
        return 2
