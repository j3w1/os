#!/usr/bin/env python3
"""Fail when a guide teaches a command, syntax or name the current release rejects.

Guides are part of the product: an agent reads /etc/ce-dev/AGENTS.md and the
docs before it acts, so a stale instruction is a stale machine. Two checks run:

  * FORBIDDEN syntax, in every tracked text file except CHANGELOG.md (history) and
    this tool. tests/ is skipped too: the suite spells retired forms on purpose, to
    prove they are rejected.
  * RETIRED command names, in the prose people and agents read: README.md,
    AGENTS.md, docs/, site/ and the kit/templates guidance. A name that is part of a unit,
    path or longer identifier (ce-agent-HEX.service, /etc/ce-preview-edge/) is
    not a command and is not flagged.

Files come from `git ls-files`; outside a git checkout the tree is walked.
"""
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP = {'.git', '.venv', '__pycache__', 'dist', 'vendor'}

#: pattern -> why it is wrong now.
FORBIDDEN = {
    r'update apply\s+--apply': 'update apply is the verb; it does not take --apply',
    # The public gate is the word apply.
    r'--apply\b': ('--apply is not an option: end the command with apply '
                                         '(agents run: right after the verb; update apply, update pins '
                                         'and deploy apply act by themselves)'),
    r'update apply[^\n`]*--packages': '--packages does not exist; use --system, --orca or --all where documented',
    r'--maintenance\b': '--maintenance is not an option; use --system (Orca keeps running), --orca or --all',
    r'install\.sh\s+\w+\s+configure': 'releases are installed with: sudo omctl host update apply',
    r'install\.sh\s+\w+\s+update': 'releases are installed with: sudo omctl host update apply',
    r'install\.sh\s+\w+\s+code-only': 'releases are installed with: sudo omctl host update apply',
    r'install\.sh\s+\w+\s+tools': 'foundation installs the pinned tools; later: update apply --system',
    r'install\.sh\s+\w+\s+orca': 'use: omctl host orca ...',
    r'install\.sh\s+\w+\s+access': 'use: omctl link access ROLE ...',
    r'(?i)(always|before (?:any |every )?(?:task|work)|first)[^\n.]{0,40}run\b[^\n.]{0,30}(?:workspaces doctor|projects check)':
        'the check is for diagnosis; OS commands enforce the project rules themselves',
    r'(?i)(?:workspaces doctor|projects check) first and at the end':
        'the doctor is for diagnosis, not a ritual around every task',
    r'(?i)ignore\s+(?:the\s+)?workspace[- ]doctor\s+failures?': 'findings are acted on or explained, never ignored',
    # Instructing a relocation, not forbidding one: the prohibition is the rule.
    r'(?i)(?<!not )(?<!never )(?<!n\'t )manually move (?:the |any )?(?:misplaced )?(?:repositor|worktree|project)':
        'never relocate files to satisfy a checker',
}

#: Command names the kit no longer installs. `omctl` is the only command.
RETIRED = ('ce-network', 'forge-doctor', 'ce-kit', 'ce-kit-status', 'ce-workspace',
           'workspace-doctor', 'ce-worktree', 'ce-agent', 'ce-deploy', 'ce-preview-local',
           'ce-preview-edge', 'ce-context', 'ce-orca', 'ce-resources', 'ce-database', 'ce-home',
           'ce-dns', 'ce-access', 'ce-preflight', 'ce-dev-tls', 'ce-edge-route', 'ce-auth')
RETIRED_NAME = re.compile(r'(?<![\w./-])(' + '|'.join(re.escape(n) for n in RETIRED) + r')(?![\w./-])')

#: The one file that records history rather than prescribing behaviour.
HISTORY = {'CHANGELOG.md'}
TEXT = {'.md', '.txt', '.sh', '.py', '.json', '.yaml', '.yml', ''}


def tracked_files():
    rc = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z'], capture_output=True, text=True)
    if rc.returncode == 0 and rc.stdout:
        return sorted(p for p in rc.stdout.split('\0') if p)
    return sorted(str(p.relative_to(ROOT)) for p in ROOT.rglob('*')
                  if p.is_file() and not {'.git', '.venv', '__pycache__', 'dist'} & set(p.relative_to(ROOT).parts))


def files():
    """(path, relative name) for every file the syntax check reads."""
    for rel in tracked_files():
        parts = pathlib.PurePosixPath(rel).parts
        if rel.startswith('site/node_modules/'):
            continue
        if SKIP & set(parts) or rel in HISTORY or parts[0] == 'tests' or rel.startswith('tools/check-command-guidance'):
            continue
        path = ROOT / rel
        site_text = rel.startswith('site/') and path.suffix.lower() in {'.html', '.js'}
        if path.is_file() and (site_text or path.suffix.lower() in TEXT):
            yield path, rel


def is_prose(rel: str) -> bool:
    """Where a retired command name would reach a reader as an instruction."""
    return (rel in ('README.md', 'AGENTS.md') or rel.startswith(('docs/', 'site/'))
            or (rel.startswith('kit/templates/') and rel.endswith(('.md', '.txt'))))


def scan_text(text, rel=''):
    """(line number, pattern, reason) for each forbidden form in active guidance."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        for pattern, reason in FORBIDDEN.items():
            if re.search(pattern, line):
                out.append((n, pattern, reason))
        if is_prose(rel):
            alias = re.search(r'omctl\s+(?:help\s+)?(workspaces|worktrees|deploy|network|system|update|doctor|status)\b', line)
            if alias:
                out.append((n, alias.group(0), 'Not a omctl command; use the canonical one (see omctl help).'))
            for m in RETIRED_NAME.finditer(line):
                out.append((n, m.group(1), m.group(1) + ' is retired; use omctl (see omctl help)'))
    return out


def main() -> int:
    problems = []
    for path, rel in files():
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        for n, _, reason in scan_text(text, rel):
            problems.append(rel + ':' + str(n) + ': ' + reason)
    if problems:
        print('FAIL command guidance: a guide names an unsupported command or syntax.')
        for row in problems:
            print('  ' + row)
        print('History belongs in CHANGELOG.md.')
        return 1
    print('PASS command guidance: no guide names an unsupported command or syntax.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
