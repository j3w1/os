"""The one command catalogue.

Parsing, help, typo suggestions, missing-argument guidance, shell completion and
the generated command reference in docs/reference/COMMANDS.md all read this table, and a
test resolves every command the fleet probes run through it.

Stdlib only, and no kit imports at module scope: `omctl --help`, completion
and discovery must work without pulling in yaml or a domain module.
Handlers and delegates are named as strings and resolved when one is actually run.
A command reaches its implementation either through a handler in
omctl.handlers or through a Delegate to a kit module's main(). Confirmation
phrases stay at the mutation site; the table only describes them.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

DEV = 'dev'
PINS_UNAVAILABLE = 'Publishing tool versions is not set up yet; it comes with a pull request in part 6.'
AGENT_TOOLS = ('claude', 'codex', 'junie', 'agy', 'bash')
# Login command choices include two configuration operations; a registry-completeness test
# keeps the native login subset aligned without importing provider runtime code into help.
PROVIDERS = ('github', 'codex', 'vercel', 'doctl', 'neon-account', 'neon-org',
             'neon-context', 'neon-wrappers')
ENGINES = ('postgresql', 'mariadb')
ROLES = (DEV,)


@dataclass(frozen=True)
class ArgSpec:
    """One argument, described well enough to explain itself when it is missing."""
    label: str                       # semantic placeholder: PROJECT, AGENT_TOOL, ...
    help: str = ''
    choices: tuple = ()              # static vocabulary
    live: str = ''                   # live.values() key: projects, worktrees, agent_units, ...
    required: bool = True
    repeating: bool = False          # swallows the rest of the command line
    exists: bool = False             # a filesystem path that must be there already
    list_command: str = ''           # how to see the full set when the list is capped

    #: Long lists are cut, but never silently: a reader who sees twelve of fifteen
    #: projects and no note concludes the other three are not registered.
    SHOWN = 12

    def describe(self, values=(), style=None) -> str:
        """The argument, what it is, and what exists: wrapped, and styled when asked.

        `style` is a omctl.style.Style; None is plain, which is what error guidance
        carries (it is styled where it is printed)."""
        from .style import PLAIN
        style = style or PLAIN
        help_text = render_help_text(self.help)
        lines = ['  ' + style.label(self.label)] + style.wrap(help_text, indent=4)
        # An ACTION whose help already spells every choice would only say them twice.
        if self.choices and not all(c in help_text.split(' | ') or c in help_text.split() for c in self.choices):
            lines += style.wrap('Available: ' + ', '.join(self.choices), indent=4, hang=6)
        values = list(values)
        if values:
            shown = values[:self.SHOWN]
            hidden = len(values) - len(shown)
            line = 'On this machine: ' + ', '.join(shown)
            if hidden:
                line += ', +' + str(hidden) + ' more'
            lines += style.wrap(line, indent=4, hang=6)
            if hidden and self.list_command:
                lines.append('    All of them: ' + style.command(self.list_command))
        return '\n'.join(lines)


@dataclass(frozen=True)
class Delegate:
    """A kit module whose ``main(verb + rest)`` implements the command.

    Its own refusals and confirmations remain at the mutation site.
    """
    target: str
    verb: tuple = ()


@dataclass(frozen=True)
class CommandSpec:
    path: tuple
    summary: str
    args: tuple = ()
    roles: tuple = (DEV,)
    handler: str = ''                # 'module:function' in omctl.handlers
    delegate: Delegate | None = None
    root: bool | None = False        # True needs sudo; False refuses root; None either
    json: bool = False
    apply: bool = False
    mutating: bool = False           # changes state behind its own plan/verify; no apply word
    confirm: str = ''                # exact phrase the implementation asks for
    drains_orca: bool = False
    interactive: bool = False        # needs a real tty: PTY, getpass, browser login
    internal: bool = False           # plumbing: units and other commands call it
    strict_flags: bool = False       # reject all unlisted flags (including inline --help/-h); use `omctl help ...`
    warning: str = ''                # shown before anything else in help

    def __getattribute__(self, name: str):
        value = object.__getattribute__(self, name)
        if name in ('summary', 'warning') and isinstance(value, str) and '{' in value:
            return render_help_text(value)
        return value

    def rendered(self, field: str, *, example_domain=None, public_defaults: bool = False) -> str:
        """Render one text field with live settings or public defaults (for generated docs)."""
        return render_help_text(
            object.__getattribute__(self, field),
            example_domain=example_domain,
            public_defaults=public_defaults,
        )

    @property
    def name(self) -> str:
        return ' '.join(self.path)

    def required_args(self) -> tuple:
        return tuple(a for a in self.args if a.required)

    def safety(self, *, public_defaults=False) -> tuple:
        """Human lines about what running this costs. Used by help and the palette."""
        out = []
        if self.root is True:
            out.append('Needs an owner shell (sudo).' if self.path != ('host', 'update', 'apply')
                       else 'Installation needs sudo. The --check-only option needs neither sudo nor a terminal.')
        if self.root is False:
            out.append('Runs as {linux_user}, never as root.')
        if self.apply:
            out.append('Prints a plan; end the command with the word apply to change anything.')
        elif self.path == ('host', 'update', 'pins'):
            out.append(PINS_UNAVAILABLE)
        elif self.path == ('tasks', 'start-ready'):
            out.append('Read-only with --dry-run; --issue changes state directly after verification. Window controls also take effect directly.')
        elif self.path == ('tasks', 'resume-stopped'):
            out.append('Read-only with --dry-run; --objective changes state directly after its own verification.')
        elif self.path == ('tasks', 'coordinators', 'resume-all'):
            out.append('Read-only with --dry-run; resumes open coordinators directly as the verified lead.')
        elif self.path == ('tasks', 'roles', 'temporary'):
            out.append('Read-only without --record; --record saves one seat-route exception annotation in protected OS state.')
        elif self.mutating:
            # Point at a plan command only where one exists (host update plan, preview plan).
            out.append('Changes state directly after its own verification'
                       + ('; preview with the matching plan command.' if by_path(self.path[:-1] + ('plan',)) else '.'))
        if self.confirm:
            out.append('Asks for the exact word ' + self.confirm + ' on a terminal.')
        if self.drains_orca:
            out.append('ENDS live Orca terminals and agents.')
        if self.interactive:
            out.append('Installation needs a terminal for any unanswered prompts.' if self.path == ('host', 'update', 'apply')
                       else 'Needs a real terminal.')
        if self.json:
            out.append('Supports --json.')
        return tuple(render_help_text(line, public_defaults=public_defaults) for line in out)


P = ArgSpec   # local shorthand keeps the table readable

PROJECT = P('PROJECT', 'A repository registered with OS. Its canonical clone '
                       'lives at ~/dev/<project>.', live='projects',
            list_command='omctl projects list')
TASK = P('TASK', 'Short flat directory slug for the task worktree, created at '
                 '~/worktrees/<project>/<task>. The default branch is agent/<task>.')
AGENT_TOOL = P('AGENT_TOOL', 'The interactive coding program to launch.', choices=AGENT_TOOLS)
UNIT = P('UNIT', 'Exact generated unit name, e.g. om-agent-4f2a91c8bd10.service.',
         live='agent_units')
PREVIEW_ID = P('PREVIEW_ID', 'Deployment id from `omctl preview list`.', live='previews')
MANIFEST = P('MANIFEST', 'Path to a reviewed .om/deploy.yaml inside a registered project.',
             exists=True,
             list_command="find ~/dev -type f -path '*/.om/deploy.yaml'")
ROLE = P('ROLE', 'Which appliance this run targets.', choices=ROLES)
ENGINE = P('ENGINE', 'Which development database.', choices=ENGINES)
PROVIDER = P('PROVIDER', 'Which account to authenticate.', choices=PROVIDERS)
PM_ALIASES = ('password-manager', 'password-manager-dev')
PM_ALIAS = P('ALIAS', 'password-manager (the prod environment) or password-manager-dev (dev, when bound).',
             choices=PM_ALIASES)
PM_NAME = P('NAME', 'SERVICE_ACCOUNT_FIELD, or CATEGORY_SERVICE_ACCOUNT_FIELD when the short name is ambiguous; '
                    'FIELD is PASSWORD, TOTP_SEED or USERNAME.')
PM_ACCOUNT = P('ACCOUNT', 'An account: its path /CATEGORY/SERVICE/ACCOUNT/, its id, or its name SERVICE_ACCOUNT '
                          '(secrets tree password-manager lists them; use password-manager-dev for dev).')
PM_ENTRY = P('ENTRY', 'A password history entry id: e and 16 hex digits (secrets show lists them).')
PM_ACCOUNT_ACTIONS = ('add', 'edit', 'move', 'remove')
PM_PASSWORD_ACTIONS = ('add', 'remove')
PM_PROPOSAL_ACTIONS = ('show', 'wait')
PM_SYNC_ACTIONS = ('on', 'off', 'now', 'seed-on', 'seed-off')
PM_CERT_ACTIONS = ('list', 'accept', 'revoke')
PM_RECORD_OPTIONS = ('--label <text>', '--service <name>', '--username <login>', '--site <text>',
                     '--origin <origin>', '--login-url <url>', '--auth-method <kind>', '--idp-account <id>',
                     '--totp-auto <yes|no>')
#: In an agent context a Default change is a proposal the command waits on; these say how and what it prints.
PM_PROPOSAL_OPTIONS = ('--wait <seconds>', '--json')
PM_PROPOSAL_GUIDANCE = (
    'OS shows the owner both passwords on the private UI\'s Passwords page and in its own Telegram message '
    'when delivered. The initial response may contain the passwords labelled old (current Default) and '
    'new (proposed Default). Keep both passwords out of agent chat. Report the account, proposal ID and actual '
    'confirmation channels. Use --wait 0 to get the proposal before waiting with secrets proposal wait. '
    'Only the owner\'s confirmation applies the change. The command never retries a change.')


def _m(target, *verb):
    return Delegate(target, verb)


REGISTRY = (
    # ---------- top level ----------
    CommandSpec(('net', 'status'), 'Network status from the command line.',
                handler='omctl.handlers:net_status', json=True),
    CommandSpec(('host', 'check'), 'Full machine health report.',
                handler='omctl.handlers:host_check', json=True, root=None),

    # ---------- update ----------
    CommandSpec(('host', 'update', 'accept', 'plan'), 'Inspect dev kit acceptance and the next recovery step.',
                handler='om_kit:host_update_accept', json=True, root=True, roles=(DEV,)),
    CommandSpec(('host', 'update', 'accept'), 'Accept the dev kit or restore its exact prior kit.',
                handler='om_kit:host_update_accept', json=True, root=True, apply=True, roles=(DEV,)),
    CommandSpec(('host', 'update', 'plan'), 'Show release changes without modifying the machine.',
                handler='omctl.handlers:host_update', json=True, root=None, roles=ROLES),
    CommandSpec(('host', 'update', 'apply'), 'Install and reconcile the reviewed OS release.',
                handler='omctl.handlers:host_update', root=True, mutating=True, roles=ROLES,
                interactive=True),
    CommandSpec(('host', 'update', 'status'), 'Installed release, configuration, policy and maintenance state.',
                handler='omctl.handlers:host_update_status', json=True, root=None, roles=ROLES),
    CommandSpec(('host', 'update', 'integrity'), 'Verify installed source and generated configuration.',
                handler='omctl.handlers:host_update_integrity', roles=ROLES, root=None),
    CommandSpec(('host', 'update', 'pins'), 'Publish reviewed tool versions.',
                handler='omctl.handlers:host_update_pins', mutating=True, roles=(DEV,), root=False),

    # ---------- projects ----------
    CommandSpec(('projects', 'create'), 'Create a GitHub repository and its canonical project checkout.',
                args=(P('PROJECT', 'New exact project name under GitHub account {github_user}.'),),
                delegate=_m('om_project_create', 'create'), root=False, apply=True, json=True),
    CommandSpec(('projects', 'list'), 'Registered repositories and their on-disk state.',
                delegate=_m('om_projects', 'list'), json=True, root=None),
    CommandSpec(('projects', 'add'), 'Register a repository name.',
                args=(P('PROJECT', 'Local exact slug, not owner/repository.'),),
                delegate=_m('om_projects', 'add-repo'), root=True, apply=True),
    CommandSpec(('projects', 'clone'), 'Register if needed and clone a GitHub project, or every registered one.',
                args=(P('PROJECT', 'Exact repository name under GitHub account {github_user}; leave it out with --all.',
                        required=False),),
                delegate=_m('om_project_create', 'clone'), root=False, apply=True, json=True),
    CommandSpec(('projects', 'migrate'), 'Migrate an occupied registration to a new name.',
                args=(P('PROJECT', 'The existing registered name.'),
                      P('NEW_NAME', 'An unused name, or a registered placeholder whose managed roots are all empty.')),
                delegate=_m('om_projects', 'migrate'), root=True, apply=True),
    CommandSpec(('projects', 'rename'), 'Rename an empty registration.',
                args=(P('PROJECT', 'The existing registered name.', live='projects'),
                      P('NEW_NAME', 'An unused name. Nonempty roots are refused.')),
                delegate=_m('om_projects', 'rename'), root=True, apply=True),
    CommandSpec(('projects', 'unregister'), 'Unregister an empty repository.',
                args=(PROJECT,), delegate=_m('om_projects', 'unregister'), root=True, apply=True,
                warning='Removes the local Orca setup for the exact checkout path. Refuses ambiguous setups '
                        'or listed Orca terminals or worktrees. If Orca cleanup cannot run, prints the command owed.'),
    CommandSpec(('projects', 'check'), 'Project placement and policy audit.',
                handler='omctl.handlers:projects_check', json=True, roles=(DEV,), root=None),
    CommandSpec(('projects', 'orca-default'), "Check Orca's own default worktree folder.",
                args=(P('PATH', 'Absolute path in the approved worktree layout.'),),
                delegate=_m('om_orca', 'orca-default'), root=True,
                warning='Changes nothing. When Orca uses another folder it fails and names the step in Orca Settings.'),

    # ---------- worktrees ----------
    CommandSpec(('tasks', 'list'), 'Task worktrees for a project.',
                args=(PROJECT,), handler='omctl.handlers:tasks'),
    CommandSpec(('tasks', 'roles', 'director'), 'Start, inspect or recover the Director.',
                args=(P('ACTION', 'start | status | park | resume | reconcile | retire | reestablish | switch | bring-back | relaunch-in-pane | adopt-this-tab',
                        choices=('start', 'status', 'park', 'resume', 'reconcile', 'retire', 'reestablish',
                                 'switch', 'bring-back', 'relaunch-in-pane', 'adopt-this-tab')),),
                handler='omctl.handlers:roles', root=True, json=True, apply=True,
                warning='Only {owner} starts it. Use SSH with sudo for start and the Director shell for relaunch-in-pane.'),
    CommandSpec(('tasks', 'roles', 'lead'), 'Start, inspect or recover one repository lead.',
                args=(PROJECT, P('ACTION', 'start | status | park | resume | reconcile | retire | reestablish | switch | bring-back | adopt-this-tab',
                                 choices=('start', 'status', 'park', 'resume', 'reconcile', 'retire', 'reestablish',
                                          'switch', 'bring-back', 'adopt-this-tab'))),
                handler='omctl.handlers:roles', root=True, json=True, apply=True),
    CommandSpec(('tasks', 'roles', 'report'), 'Read-only seat recovery report for roles, coordinators and Lab Analysts.',
                handler='omctl.handlers:roles_report', root=True, json=True),
    CommandSpec(('tasks', 'roles', 'temporary'),
                'View active seat-route exceptions and Pod temporary rules, or record one.',
                handler='omctl.handlers:roles_temporary', root=True, json=True, mutating=True),
    CommandSpec(('tasks', 'board', 'build'), 'Write local diagnostic Workboard datasets; the live board at / refuses agents.',
                handler='omctl.handlers:board', json=True,
                warning='Reads the monitor\'s generated rows, {owner}\'s steps and the pending cards; writes '
                        '~/.cache/om/board/ for local diagnostics. The private Workboard at / reads OS records directly.'),
    CommandSpec(('tasks', 'board', 'step', 'add'), 'Put one step with typed parts for {owner} on the board (at most 40 open).',
                handler='omctl.handlers:board', json=True, mutating=True, root=None,
                warning='The Director writes from its own tab (no sudo); {owner} writes with sudo from their own SSH '
                        'session; a lead mails the Director. Give 1 to 10 parts in order with --instruction TEXT, '
                        '--command WHERE|TEXT (non-empty WHERE) or --prompt TO|TEXT (non-empty TO). Never a secret value.'),
    CommandSpec(('tasks', 'board', 'step', 'done'), 'Mark one of {owner}\'s board steps done.',
                args=(P('STEP', 'The id the step was added with.'),), handler='omctl.handlers:board',
                json=True, mutating=True, root=None),
    CommandSpec(('tasks', 'board', 'step', 'drop'), 'Take one of {owner}\'s board steps off the board.',
                args=(P('STEP', 'The id the step was added with.'),), handler='omctl.handlers:board',
                json=True, mutating=True, root=None),
    CommandSpec(('tasks', 'board', 'step', 'list'), 'List {owner}\'s board steps, open ones first.',
                handler='omctl.handlers:board', json=True),
    CommandSpec(('tasks', 'wake'), 'Mail this agent’s own Run once, at a time or when a CI run ends.',
                handler='omctl.handlers:wake', json=True, mutating=True,
                warning='Choose exactly one: --at with a timezone (within seven days), or --ci-run in your registered repository (or a registered repository named by --repo). Admitted over the verified Orca socket into Watch (watch.json), which mails this agent’s own bound Run once via direct Orca orchestration mail (from service:ce-dev) on the first monitor sweep after it is due or after the CI run completes with any conclusion, reporting run id, SHA, conclusion and failing jobs (a timed wake typically up to about six minutes late; a CI completion mail measured 1.3 minutes median delay and 8.8 minutes maximum over 313 mails; Watch polls CI wakes at the start of each sweep and, when time is left, once more at its end, batching multiple waiting runs per repository into one GitHub read and sends due timed wakes before those reads). Four waiting wakes per Run, not counting finished CI runs; no list and no cancel.'),
    CommandSpec(('tasks', 'operation', 'request'), 'Request a typed operation as this verified native caller.',
                handler='omctl.handlers:operation', json=True, mutating=True,
                warning='JSON on stdin: capability, args, client_ref and exactly one authority: {"request": ID}, {"duty": NAME} or {"card": "one-line reason"}. A card admits nothing: it asks {owner} on Telegram for an operation on the confirmation list, and OS runs it after their tap.'),
    CommandSpec(('tasks', 'operation', 'show'), 'Read the exact existing operation of this native caller.',
                args=(P('OPERATION', 'Exact OS operation reference.'),), handler='omctl.handlers:operation', json=True),
    CommandSpec(('tasks', 'operation', 'capabilities'), 'List typed operations available to this verified native caller.',
                handler='omctl.handlers:operation', json=True),
    CommandSpec(('tasks', 'ask'), 'Record an ordinary owner question from this verified Orca agent.',
                args=(P('REFERENCE', 'Stable question reference; reuse on retry.'),
                      P('QUESTION', 'One quoted nonsecret question, or the coordinator’s reason in review-cap mode. '
                                    'Required for ordinary questions. Put flags before -- to pass text starting with a dash.',
                        required=False)),
                handler='omctl.handlers:owner_requests', json=True, mutating=True),
    CommandSpec(('tasks', 'show-request'), 'Read an answered ordinary request as its verified sender or current role seat.',
                args=(P('REQUEST', 'The exact oq- reference OS returned.'),),
                handler='omctl.handlers:owner_requests', json=True),
    CommandSpec(('tasks', 'result'), 'Record a nonsecret result for 30s Telegram pickup, or check a draft locally.',
                args=(P('ID', 'Stable result identifier; reuse on retry. With --check, omit ID to pass TEXT directly.'),
                      P('TEXT', 'One quoted nonsecret result summary.', required=False)),
                handler='omctl.handlers:work_result', json=True, mutating=True),
    CommandSpec(('tasks', 'needs-you'), 'Open questions, results owed, unknown deliveries and Workboard steps.',
                handler='omctl.handlers:owner_requests', json=True),
    CommandSpec(('tasks', 'status'), 'The generated OS status status view, read from its cache.',
                handler='omctl.handlers:owner_requests', json=True),
    CommandSpec(('tasks', 'afk'), 'Read or toggle AFK mode; stays on until {owner} ends it.',
                args=(P('ACTION', 'status | on | off | select (defaults to status).', choices=('status', 'on', 'off', 'select'), required=False),),
                handler='omctl.handlers:owner_requests', json=True, mutating=True),
    CommandSpec(('tasks', 'resolve-request'), 'Retire a resolved question, or take over or retire an orphaned answer.',
                args=(P('REQUEST', 'The exact oq- reference OS returned.'),),
                handler='omctl.handlers:owner_requests', json=True, mutating=True),
    CommandSpec(('tasks', 'retire-request'), 'Retire a historical question or bulk OS notices from the owner SSH session.',
                args=(P('ACTION', 'plan | show | apply', choices=('plan', 'show', 'apply')),
                      P('REQUEST', 'One exact stored oq- reference, or omit with --notices for plan/apply.', required=False)),
                handler='omctl.handlers:owner_requests', root=True, json=True, mutating=True),
    CommandSpec(('tasks', 'acknowledge-request'), 'Acknowledge reading your exact owner-answer delivery.',
                args=(P('REQUEST', 'The exact oq- reference.'), P('RETRY', 'Delivery retry id from OS\'s answer.')),
                handler='omctl.handlers:owner_requests', json=True, mutating=True),
    CommandSpec(('tasks', 'reply'), 'Queue a Telegram reply to an owner follow-up sent to this Orca agent.',
                args=(P('REQUEST', 'The exact follow-up oq- reference from its Orca delivery.'),
                      P('TEXT', 'One quoted nonsecret reply. Reuse the exact reference, text and --html choice for delivery status. '
                                'Use -- before a literal option name and put flags before --.')),
                handler='omctl.handlers:owner_requests', json=True, mutating=True),
    CommandSpec(('tasks', 'add'), 'Create a task worktree and a new Git branch.',
                args=(PROJECT, TASK,
                      P('BASE', 'Commit-ish to branch from. Defaults to main.', required=False)),
                handler='omctl.handlers:tasks', apply=True),
    CommandSpec(('tasks', 'remove'), 'Remove a clean task worktree. Dirty ones are refused.',
                args=(PROJECT, P('TASK', 'The worktree to remove. Its branch is kept.',
                                 live='worktrees',
                                 list_command='omctl tasks list PROJECT')),
                handler='omctl.handlers:tasks', apply=True),
    CommandSpec(('tasks', 'start-ready'),
                'Preview or start ready issues and control Watch during restart windows.',
                handler='omctl.handlers:start_ready', mutating=True, strict_flags=True),
    CommandSpec(('tasks', 'resume-stopped'),
                'Preview stopped coordinators (--dry-run) or resume one (--objective ID).',
                handler='omctl.handlers:resume_stopped', mutating=True, strict_flags=True),
    CommandSpec(('tasks', 'coordinators', 'resume-all'),
                'Resume every open coordinator that does not sleep in Orca.',
                handler='omctl.handlers:coordinators_resume_all', json=True, mutating=True, strict_flags=True),

    # ---------- agents ----------
    CommandSpec(('agents', 'status'), 'What this execution context is and what it may do.',
                delegate=_m('om_context'), json=True, roles=ROLES, root=None),
    CommandSpec(('agents', 'list'), 'Running workers and live ADMIN agents.',
                handler='omctl.handlers:agents', root=None),
    CommandSpec(('agents', 'sessions'), 'ADMIN agent session audit records.',
                handler='omctl.handlers:agents', root=None),
    CommandSpec(('agents', 'test'), 'Bounded runtime boundary test for a worker.',
                args=(PROJECT,), handler='omctl.handlers:agents'),
    CommandSpec(('agents', 'run'), 'Start a restricted coding agent: NNP=1, one project, no sudo.',
                args=(PROJECT, AGENT_TOOL,
                      P('ARGS', 'Passed to the tool unchanged.', required=False, repeating=True)),
                handler='omctl.handlers:agents', interactive=True),
    CommandSpec(('agents', 'stop'), 'Stop one worker or ADMIN agent.',
                args=(UNIT,), handler='omctl.handlers:agents', apply=True),

    # ---------- deploy ----------
    CommandSpec(('preview', 'list'), 'Local and edge preview registries.',
                handler='omctl.handlers:preview'),
    CommandSpec(('preview', 'plan'), 'Validate a deployment manifest. Changes nothing.',
                args=(MANIFEST,), handler='omctl.handlers:preview'),
    CommandSpec(('preview', 'apply'), 'Publish a public expiring preview.',
                args=(MANIFEST,), handler='omctl.handlers:preview', mutating=True),
    CommandSpec(('preview', 'down'), 'Stop a preview. Source and application data are kept.',
                args=(PREVIEW_ID,), handler='omctl.handlers:preview'),
    CommandSpec(('preview', 'local'), 'Local preview registry (plumbing for units).',
                args=(P('ACTION', 'apply | remove | expire | list',
                        choices=('apply', 'remove', 'expire', 'list')),
                      P('TARGET', 'Manifest path or deployment id.', required=False)),
                handler='omctl.handlers:preview_local', root=True, internal=True),

    # ---------- system ----------
    CommandSpec(('host', 'context'), 'Execution context: uid, NNP, cgroup, mounts.',
                delegate=_m('om_context'), json=True, roles=ROLES, root=None),
    CommandSpec(('host', 'orca'), 'Orca lifecycle, policy, pairing and updates.',
                args=(P('ACTION', 'status | reconcile | stage | activate | start | stop | '
                        'restart | pair | pair-complete | skills | repos | update | update-recover | resume-owed | retire-resume',
                        choices=('status', 'reconcile', 'stage', 'activate', 'start', 'stop',
                                 'restart', 'pair', 'pair-complete', 'skills', 'repos', 'update',
                                 'update-recover', 'resume-owed', 'retire-resume')),
                      P('TARGET', 'desktop | mobile for pair, or window ID for retire-resume.', required=False)),
                delegate=_m('om_orca'), json=True, root=None, apply=True,
                warning='stop, restart, activate, pair mobile and updates can END live Orca\n'
                        'sessions. With a running service they require DRAINED. Desktop pairing is read-only; pair --mobile does not restart.'),
    CommandSpec(('host', 'hermes'), 'OM Hermes: the OM Hermes service, its chat and preservation.',
                args=(P('ACTION', 'status | chat | start | stop | restart | probe | telegram | preserve | restore | recover',
                        choices=('status', 'chat', 'start', 'stop', 'restart', 'telegram', 'preserve', 'restore',
                                 'recover', 'probe')),
                      P('REVISION', 'Full commit id of the state repository, for restore (with --import, the one '
                        'EXPORT.json names).', required=False)),
                delegate=_m('om_hermes'), json=True, root=None, apply=True,
                warning='chat pauses the Telegram gateway while it is open (one process owns the\n'
                        'Hermes home at a time); systemd restarts it when the chat ends.'),
    CommandSpec(('host', 'browser'), 'Viewer and backups for OM Browser.',
                args=(P('ACTION', 'status | setup | start | stop | restart | doctor | version | viewer | backup | restore',
                        choices=('status', 'setup', 'start', 'stop', 'restart', 'doctor', 'version', 'viewer', 'backup',
                                 'restore')),
                      P('TARGET', 'For viewer: status | enable | disable | renew (default status). For backup: DEST, a '
                        'new file to write instead of publishing to the state repository.', required=False)),
                delegate=_m('om_browser'), json=True, root=None, apply=True,
                warning='stop and restart close Chromium over its pipe (the session is saved); setup never\n'
                        'replaces, wipes or re-seeds a profile; backup stops the browser for the copy and starts it\n'
                        'again; restore --target live apply replaces the profile only after RESTORE-BROWSER.'),
    CommandSpec(('host', 'admin'), 'OS operations: status, setup, controls and native receipts.',
                args=(P('ACTION', 'status | capabilities | ops | show | setup | stop | resume | resolve | reconcile | '
                        'probe | monitor',
                        choices=('status', 'capabilities', 'ops', 'show', 'setup', 'stop', 'resume', 'resolve',
                                 'reconcile', 'probe', 'monitor')),
                      P('TARGET', 'The operation id (op-…) for show and resolve.', required=False),
                      P('OUTCOME', 'For resolve, the outcome established by native inspection.', required=False,
                        choices=('succeeded', 'failed'))),
                delegate=_m('om_admin_cli'), json=True, root=None, apply=True,
                warning='OM Hermes acts on your instructions with owner-level authority; it is not a sandbox.\n'
                        'Stop it at once with sudo omctl host admin stop apply, or /os_stop in Telegram.'),
    CommandSpec(('host', 'limits'), 'Shared workload slice limits.',
                args=(P('ACTION', 'status | configure', choices=('status', 'configure')),),
                handler='omctl.handlers:host_limits', root=None, apply=True),
    CommandSpec(('host', 'db'), 'Optional loopback development databases.',
                args=(ENGINE, P('ACTION', 'setup | status', choices=('setup', 'status'))),
                handler='omctl.handlers:host_db', root=True, apply=True),
    CommandSpec(('host', 'rebuild'), 'How far this machine is from a finished rebuild, stage by stage.',
                args=(P('ACTION', 'status', choices=('status',)),),
                delegate=_m('om_rebuild'), json=True, roles=ROLES, root=None),
    CommandSpec(('host', 'disk'), 'Home data disk verification and handover retirement.',
                args=(P('ACTION', 'status | finalize', choices=('status', 'finalize')),),
                handler='omctl.handlers:host_disk', root=True, apply=True),

    # ---------- network ----------
    CommandSpec(('link', 'status'), 'Tailscale peer paths and optional direct-path probe.',
                delegate=_m('om_tailnet'), json=True, roles=(DEV,)),
    CommandSpec(('link', 'dns'), 'Resolver health, ACME challenge probe, resolver repair.',
                args=(P('ACTION', 'check | challenge | fix-dns',
                        choices=('check', 'challenge', 'fix-dns')),),
                delegate=_m('om_network'), json=True, roles=ROLES, root=None,
                apply=True),
    CommandSpec(('link', 'access'), 'Two-phase SSH/nftables change with bounded rollback.',
                args=(ROLE, P('ACTION', 'plan | apply | commit | rollback | status',
                              choices=('plan', 'apply', 'commit', 'rollback', 'status'))),
                delegate=_m('om_access'), roles=ROLES, root=True),
    CommandSpec(('link', 'preflight'), 'Role-aware admission checks before an install stage.',
                args=(ROLE,), delegate=_m('om_preflight'), json=True, roles=ROLES, root=None,
                ),

    # ---------- secrets ----------
    CommandSpec(('secrets', 'configure'), 'Plan or apply a protected root-only vault setup bundle; never print values.',
                args=(P('BUNDLE', 'Root-owned 0600 JSON bundle path; secret values never in argv.'),),
                delegate=_m('om_secrets_setup'), root=True, apply=True),
    CommandSpec(('secrets', 'status'), 'Metadata-only vault configuration status; no authentication.',
                delegate=_m('om_secrets', 'status')),
    CommandSpec(('secrets', 'list'), 'List approved alias names and readiness without values.',
                args=(P('PROJECT', 'Reviewed vault alias, not a repository or project ID.'),), delegate=_m('om_secrets', 'list')),
    CommandSpec(('secrets', 'info'), 'Show nonsecret binding and recovery metadata.',
                args=(P('PROJECT', 'Reviewed vault alias.'), P('SECRET', 'Exact catalog secret name.')), delegate=_m('om_secrets', 'info')),
    CommandSpec(('secrets', 'get'), 'Private ordinary values, notes and tags, or a Password Manager field.',
                args=(P('TARGET', 'DOMAIN:ENVIRONMENT:/PATH/KEY, --target REF, ALIAS NAME, or password-manager NAME; '
                                  'with --field a Password Manager account path or id.', required=False, repeating=True),),
                delegate=_m('om_secrets', 'get'),
                warning='Private transport on stdout: capture or pipe it, never display it or put values in argv, logs '
                        'or evidence. Provider credentials, SSH/private keys and bootstrap remain protected.'),
    CommandSpec(('secrets', 'run'), 'Inject only the reviewed alias runtime allowlist and exec a command.',
                args=(P('PROJECT', 'Reviewed vault alias; command follows --.'),), delegate=_m('om_secrets', 'run'), mutating=True,
                warning='The child can disclose its injected values. Only run reviewed consumers; no vault authentication material is inherited.'),
    CommandSpec(('secrets', 'tree'), 'Live ordinary-domain tree; use a Password Manager alias for its accounts.',
                args=(P('DOMAIN', 'Approved ordinary domain, or password-manager or password-manager-dev.', required=False),
                      P('ENVIRONMENT', 'Recorded environment of an ordinary domain.', required=False)),
                delegate=_m('om_secrets', 'tree'), json=True),
    CommandSpec(('secrets', 'create'), 'Create one ordinary key from exact stdin or a hidden prompt.',
                args=(P('TARGET', 'DOMAIN:ENVIRONMENT:/PATH/KEY, --target REF, or ALIAS NAME.', required=False, repeating=True),),
                delegate=_m('om_secrets', 'create'), apply=True),
    CommandSpec(('secrets', 'set'), 'Set an existing ordinary key or a Password Manager field from protected input.',
                args=(P('TARGET', 'DOMAIN:ENVIRONMENT:/PATH/KEY, --target REF, ALIAS NAME, or password-manager NAME.',
                        required=False, repeating=True),), delegate=_m('om_secrets', 'set'), apply=True,
                warning='The value never goes in arguments: a hidden prompt entered twice, or --stdin with exact bytes.'),
    CommandSpec(('secrets', 'delete'), 'Delete exactly one ordinary key, keeping a private recovery copy for 30 days.',
                args=(P('TARGET', 'DOMAIN:ENVIRONMENT:/PATH/KEY, --target REF, or ALIAS NAME.', required=False, repeating=True),),
                delegate=_m('om_secrets', 'delete'), apply=True),
    CommandSpec(('secrets', 'recover'), 'List ordinary recovery metadata, restore an ITEM, or purge named ITEMs.',
                args=(P('ACTION', 'DOMAIN to list, ITEM to restore, or purge ITEM... (owner shell).',
                        required=False, repeating=True),), delegate=_m('om_secrets', 'recover'), apply=True, json=True),
    CommandSpec(('secrets', 'domain'), 'Record the owner-observed grant and environments for an ordinary domain.',
                args=(P('DOMAIN', 'One approved ordinary domain; never owner-recovery.'),),
                delegate=_m('om_secrets_setup', 'domain'), root=True, apply=True),
    CommandSpec(('secrets', 'remove'), 'Remove one field of a Password Manager account.',
                args=(PM_ALIAS, PM_NAME), delegate=_m('om_secrets', 'remove'), apply=True),
    CommandSpec(('secrets', 'account'), 'Add, edit, move or remove a Password Manager account record.',
                args=(P('ACTION', 'add | edit | move | remove', choices=PM_ACCOUNT_ACTIONS), PM_ALIAS,
                      P('ACCOUNT_PATH', '/CATEGORY/SERVICE/ACCOUNT/ in lowercase slugs (a-z, 0-9, - and _).')),
                delegate=_m('om_secrets', 'account'), apply=True),
    CommandSpec(('secrets', 'search'), 'Find Password Manager accounts by site, label, username, path or note text.',
                args=(PM_ALIAS, P('QUERY', 'Text to find, 1 to 200 characters; case-insensitive substring. Notes '
                                           'are searched, never shown.')),
                delegate=_m('om_secrets', 'search'), json=True),
    CommandSpec(('secrets', 'show'), 'One Password Manager account: entries, Default, sync and last use; no values.',
                args=(PM_ALIAS, PM_ACCOUNT), delegate=_m('om_secrets', 'show'), json=True),
    CommandSpec(('secrets', 'password'), 'Add a password to an account\'s history, or remove a history entry.',
                args=(P('ACTION', 'add | remove', choices=PM_PASSWORD_ACTIONS), PM_ALIAS, PM_ACCOUNT,
                      P('ENTRY', 'With remove: the history entry id to remove (secrets show lists them).',
                        required=False)),
                delegate=_m('om_secrets', 'password'), apply=True, interactive=True,
                warning='The value never goes in arguments: a hidden prompt entered twice, or --stdin with the exact '
                        'bytes.'),
    CommandSpec(('secrets', 'default'), 'Make a history entry the Default; an agent needs the owner\'s confirmation.',
                args=(PM_ALIAS, PM_ACCOUNT, PM_ENTRY), delegate=_m('om_secrets', 'default'), apply=True),
    CommandSpec(('secrets', 'proposal'), 'Show a Default proposal, or wait for the owner\'s answer; never values.',
                args=(P('ACTION', 'show | wait', choices=PM_PROPOSAL_ACTIONS), PM_ALIAS,
                      P('PROPOSAL', 'The proposal id (p and 16 hex digits) a Default change printed.')),
                delegate=_m('om_secrets', 'proposal'), json=True),
    CommandSpec(('secrets', 'note'), 'Set or clear an account\'s note from a hidden prompt or exact stdin.',
                args=(PM_ALIAS, PM_ACCOUNT), delegate=_m('om_secrets', 'note'), apply=True, interactive=True,
                warning='A note is a value: never an argument. Read it with secrets get ALIAS SERVICE_ACCOUNT_NOTE.'),
    CommandSpec(('secrets', 'import'), 'Import an Edge- or Chrome-style password CSV: preview, then exactly that file.',
                args=(PM_ALIAS, P('FILE', 'The exported CSV on this machine, read with your own rights; at most 1 MiB.',
                                  exists=True)),
                delegate=_m('om_secrets', 'import'), apply=True, json=True),
    CommandSpec(('secrets', 'sync'), 'Mark, unmark or sync named accounts to Infisical, one result per account.',
                args=(P('ACTION', 'on | off | now | seed-on | seed-off', choices=PM_SYNC_ACTIONS), PM_ALIAS,
                      P('NAME', 'A site, label, service or path to match (case-insensitive substring); several may '
                                'follow.', repeating=True)),
                delegate=_m('om_secrets', 'sync'), apply=True, json=True),
    CommandSpec(('secrets', 'audit'), 'The Password Manager\'s audit trail, newest first; never values.',
                args=(PM_ALIAS, P('ACCOUNT', 'Only this account: its path, id or name.', required=False)),
                delegate=_m('om_secrets', 'audit'), json=True),
    CommandSpec(('secrets', 'removed'), 'Removed accounts and history entries that can still be restored.',
                args=(PM_ALIAS,), delegate=_m('om_secrets', 'removed'), json=True),
    CommandSpec(('secrets', 'restore'), 'Restore a removed account or history entry.',
                args=(PM_ALIAS, P('ITEM', 'The removed item id (r and 16 hex digits) secrets removed lists.')),
                delegate=_m('om_secrets', 'restore'), apply=True),
    CommandSpec(('secrets', 'purge'), 'Any Password Manager writer may purge named removed items now.',
                args=(PM_ALIAS, P('ITEM', 'Removed item ids (r and 16 hex digits) secrets removed lists; or --all.',
                                  required=False, repeating=True)),
                delegate=_m('om_secrets', 'purge'), apply=True),
    CommandSpec(('secrets', 'cert'), 'Private-host certificate exceptions: list, accept a LAN device\'s, revoke.',
                args=(P('ACTION', 'list | accept | revoke', choices=PM_CERT_ACTIONS), PM_ALIAS,
                      P('ACCOUNT', 'The account the exception belongs to (path, id or name); optional with list.',
                        required=False),
                      P('HOST', 'With accept: HOST[:PORT] of a private host among the account\'s origins (an IPv6 '
                                'literal in brackets; port 443 by default). With revoke: HOST.', required=False)),
                delegate=_m('om_secrets', 'cert'), apply=True, json=True),
    CommandSpec(('secrets', 'adopt'), 'Adopt the bound Password Manager project into the local store.',
                delegate=_m('om_secrets', 'adopt'), root=True, apply=True),
    CommandSpec(('secrets', 'backup'), 'Encrypted backup of the Password Manager store, and its restore.',
                args=(P('ACTION', 'restore (omit it to back up)', choices=('restore',), required=False),),
                delegate=_m('om_pm_preserve', 'backup'), root=True, apply=True,
                warning='backup publishes to the om-password-manager branch of the state repository only on apply;\n'
                        'restore --target live apply replaces the store only after RESTORE-PASSWORD-MANAGER and keeps\n'
                        'the previous one in /var/lib/om/password-manager/restore-rollback.'),
    CommandSpec(('secrets', 'password-manager'), 'Bind the Password Manager project in the catalog; bootstrap unchanged.',
                args=(P('PROJECT_ID', 'The Infisical project id of password-manager, a lowercase UUID.'),),
                delegate=_m('om_secrets_setup', 'password-manager'), root=True, apply=True),

    # ---------- auth ----------
    CommandSpec(('auth', 'check'), 'Provider authentication and identity from native status. Never values.',
                delegate=_m('om_auth_heal', 'check'), json=True, root=False),
    CommandSpec(('auth', 'heal'), 'Repair failed provider logins one at a time, headlessly.',
                delegate=_m('om_auth_heal', 'heal'), json=True, apply=True, root=False, interactive=True),
    CommandSpec(('auth', 'status'), 'Credential file placement and permissions. Never values.',
                delegate=_m('om_auth', 'status'), root=False),
    CommandSpec(('auth', 'login'), 'Authenticate one provider account.',
                args=(PROVIDER,), delegate=_m('om_auth'), root=False, interactive=True),
    CommandSpec(('evidence', 'list'), 'List recorded evidence and OS reports, read only.',
                delegate=_m('om_evidence', 'list'), json=True, root=False),
    CommandSpec(('evidence', 'view'), 'Read a redacted evidence file.',
                args=(P('PATH', 'A regular file under ~/evidence or the OS reports folder.'),),
                delegate=_m('om_evidence', 'view'), root=False),
)


def by_path(path) -> CommandSpec | None:
    path = tuple(path)
    for spec in REGISTRY:
        if spec.path == path:
            return spec
    return None


def for_role(role: str) -> tuple:
    return tuple(s for s in REGISTRY if role in s.roles)


def groups(role: str) -> dict:
    """Top-level group -> specs, for help and completion."""
    out: dict = {}
    for spec in for_role(role):
        out.setdefault(spec.path[0], []).append(spec)
    return out


def children(prefix, role: str) -> tuple:
    """Next path segments available under ``prefix``."""
    prefix = tuple(prefix)
    seen = []
    for spec in for_role(role):
        if len(spec.path) > len(prefix) and spec.path[:len(prefix)] == prefix:
            token = spec.path[len(prefix)]
            if token not in seen:
                seen.append(token)
    return tuple(seen)


# Public option and action metadata. Keep this beside REGISTRY: help, JSON discovery
# and the public mutation gate must describe the same command that dispatch runs.
# Options here are the options accepted by the underlying command, not promises
# that every action within a mixed command accepts every option.
FOR_REQUEST = '--for-request'
OWNER_CHILD = '--owner-child'   # omctl's own child of j3w1's command: its parent settles the Workboard step
FOR_REQUEST_USAGE = FOR_REQUEST + ' REQUEST'
FOR_REQUEST_HELP = ('From the owner’s SSH session with sudo, mail the command name, exit status and '
                    'completion time to the Run recorded on the owner request.')

OPTION_HELP = {
    '--first-review': 'Print the first-review profile for a Standard, Complex or unproved coordinator tier.',
    '--mobile': 'Show Orca\'s native phone QR in {owner}\'s own terminal, without a restart or mode switch.',
    '--at <ISO-8601-time>': 'Self-set wake time with explicit timezone, within seven days.',
    '--ci-run <ID>': 'Self-set wake when this GitHub Actions run in the caller’s registered repository (or --repo) completes (any conclusion, mailed once via Watch with run id, SHA, conclusion and failing jobs).',
    '--repo <repository>': 'Registered OS project name or owner/repo slug for --ci-run when outside that project’s worktree.',
    '--model <model>': 'Owner-only Claude lead model for this invocation; preserves global defaults.',
    '--effort <level>': 'Owner-only lead effort (low, medium, high, xhigh, max) for this invocation; normal exit required before changing a live choice.',
    '--agent <claude|codex|antigravity>': "Owner-only role provider choice, with --model and --effort; a non-Claude route must be enabled in Pod; the role must have ended normally.",
    '--agent <claude>': "Owner-only Claude route choice, with --model and --effort.",
    '--instance <name>': 'OM Browser instance: main.',
    '--handoff <file>': 'Director start only: one HANDOFF-YYYYMMDD-HHMM.md file in ~/evidence/os/director/, admitted and copied once as context, never authority.',
    '--client-ref <ref>': 'Accepted for compatibility and ignored by the role CLI, including reconcile.',
    '--expect <json-or-digest>': 'Exact plan expectation: a JSON object for one question, or the digest for --notices; required by apply.',
    '--notices': 'Plan or retire eligible open/unknown OS notices, including notices that need owner action. Omit REQUEST.',
    '--': 'End helper arguments; execute the remaining command argument vector.',
    '--role <role>': 'The role to report on: dev.',
    '--private': 'Create a private GitHub repository.',
    '--public': 'Create a public GitHub repository, visible to everyone.',
    '--empty': 'Initialize without files or commits; task creation waits for an initial commit.',
    '--readme': 'Initialize main with a minimal README (default).',
    '--json': 'Print the supported machine-readable result.',
    '--short': 'Show compact text help.',
    '--deep': 'Include the deeper checks.',
    '--full': 'Run the full machine check.',
    '--edge': 'Include edge checks.',
    '--auth': 'Include live provider authentication and identity checks; never print values.',
    '--details': 'Show detailed rows and native references where supported.',
    '--system': 'Also upgrade Arch and the developer tools after the release. Orca keeps running.',
    '--orca': 'Also update Orca itself after the release. Ends live Orca sessions (DRAINED).',
    '--all': 'Both parts: --system, then --orca. Ends live Orca sessions (DRAINED).',
    '--missing': 'Also install declared packages and OS tools that are missing, at the reviewed pins; nothing installed changes.',
    '--yes': 'Answer the documented install/package prompts, not DRAINED.',
    '--activate': 'With --orca or --all, pre-answer the DRAINED the Orca part asks.',
    '--pull': 'Approve a fast-forward on a legacy checkout only.',
    '--no-pull': 'Skip the Git pull. Installed OS still verifies the published release.',
    '--tag <v0.6.N>': 'Select a published release. Installation requires --commit and typing that full commit. Targets without the locked release check require manual installation.',
    '--check-only': 'Download and verify the release in temporary storage without installing or asking for confirmation.',
    '--commit <sha>': 'Install only the full commit you reviewed. Without this option, root asks you to type the commit.',
    '--detach': 'Start the installation in a transient unit and mail the result to the caller’s bound Orca Run.',
    '--resume-job <job>': 'With a detached dev install, resume pending checks or service activation for the exact job and installed commit.',
    '--transaction <id>': 'Install lane recovery only: the exact transaction id from the recorded recovery command; recovery refuses any other.',
    '--only <tools>': 'Only these tools (comma-separated: claude, junie, agy, pnpm, codex, vercel, neonctl, '
                      'oh-my-zsh, hermes), at their newest, with the installed release\'s installers: no release, no '
                      'Arch transaction, no prompt. hermes builds OM Hermes side by side and restarts '
                      'only Hermes. agy repairs the reviewed version from its pinned tarball.',
    '--allow-similar': 'Approve a distinct name close to an existing registration.',
    '--pid <number>': 'Inspect the specified process context.',
    '--check-sudo': 'Run a bounded noninteractive sudo availability probe.',
    '--probe': 'Run an explicit Tailscale direct-path probe.',
    '--quick': 'Check only the default resolver.',
    '--resolver <address>': 'Resolver for the ACME TXT challenge probe.',
    '--device <name>': 'NetworkManager device to repair (default: the interface of the default route).',
    '--servers <addresses...>': 'Replacement DNS servers.',
    '--nonce <value>': 'Exact nonce from the armed access transaction.',
    '--offline': 'Skip online preflight probes.',
    '--replace': 'Deliberately replace an existing credential.',
    '--force': 'With viewer renew: renew the private name\'s certificate now, due or not (one order).',
    '--controller': 'With host browser restart: restart only the browser\'s controller.',
    '--org-id <id>': 'Neon organization ID.',
    '--profile <id>': 'Choose an Orca profile when the stored default is ambiguous.',
    '--branch <branch>': 'Create this literal Git branch instead of om/TASK (tasks add only).',
    '--branch-prefix <prefix>': 'Create PREFIX/TASK instead of om/TASK (tasks add only; exclusive with --branch).',
    '--parent <selector>': 'Override the Orca parent as the verified lead of the target project.',
    '--no-parent': 'Explicit top-level work for the verified lead of the target project (exclusive with --parent).',
    '--display-name <name>': 'Override the default `Short job #N` Orca name of the new worktree.',
    '--dry-run': 'List what would change without modifying Git, GitHub, Pod or Orca.',
    '--freeze-window <name>': 'As lead, freeze Watch starts and restarts, save a snapshot and notify coordinator Runs.',
    '--cleanup-window <name>': 'As lead, record disconnected or orphaned panes and missing worker terminals. Leave all panes and dispatches untouched.',
    '--release-window <name>': 'As lead, release only the named Watch freeze.',
    '--issue <number>': 'Start one explicit eligible GitHub issue as the verified os lead.',
    '--record': 'Record one annotation-only exceptional seat route bound to an exact GitHub issue in protected OS state.',
    '--seat <id>': 'Exact seat identity for a recorded exception (director, coordinator seat ID, or Analyst seat ID).',
    '--route <agent/model/effort>': 'Exceptional seat route as AGENT/MODEL/EFFORT (normal defaults and permanent fallbacks are refused).',
    '--issue <owner/repo#N>': 'Exact GitHub issue (owner/repo#N) whose confirmed closure ends the recorded seat exception.',
    '--reason <text>': 'Optional single-line note explaining why a temporary seat exception was recorded.',
    '--takeover': 'Take over an orphaned answered ordinary question from a verified successor seat for the same role or open objective.',
    '--objective <id>': 'Resume one explicit stopped coordinator objective as the verified os lead.',
    '--option <text>': 'Choice button. Supply two to four distinct options of up to 100 characters each. '
                       'Use only real choices and let --recommend supply the recommendation mark.',
    '--kind <kind>': 'Use review-cap to build a decision card from Pod status, or pod-scope to ask a scope question.',
    '--option-types <types>': 'One AFK type per option, in order and comma-separated: progress, park, drop, hold, stop, '
                              'or owner for a choice only {owner} can make. AFK answers with progress options only.',
    '--afk-exclusions <flags>': 'With --option-types or --kind: none, or comma-separated flags that keep the card for '
                                '{owner}: money, secrets, replace, drained, default-password, waiver, data-integrity.',
    '--plain-summary <text>': 'Required for review-cap: 2–4 short plain lines on what is wrong, with no file paths.',
    '--known-limit <text>': 'For review-cap, describe the limit {owner} would have to waive to ship.',
    '--second-cap': 'For review-cap, mark a repeated cap decision for the same issue. With several findings, '
                    'use QUESTION and --recommend N together to recommend an offered Split and retry or One more round.',
    '--no-split': 'For review-cap, omit Split and retry when the work cannot be split.',
    '--decision-option <label> <text>': 'Decision choice. Give each of two to four choices a label and use --recommend. '
                                       'Displayed decision buttons have a 30-character limit.',
    '--html': 'Interpret flat `<b>`, `<i>` and `<code>` tags, at most one optional `<blockquote expandable>...</blockquote>` '
              'pair (not on line 1, holding only flat `<b>`, `<i>` and `<code>`), and explicit `\\<`, `\\>`, `\\&` and '
              '`\\\\` literal escapes. Other authored tags, duplicate/nested/first-line quotes, inline or reference '
              'Markdown links, Markdown headings and Markdown bold in HTML are refused outside code. Without this flag, '
              'balanced `**bold**` and `` `code` `` still convert when the visible words can be preserved. Reuse the flag on retry.',
    '--check': 'Run the Telegram format, wording and style checks locally without requiring a role, opening sockets, '
               'recording or sending anything.',
    '--exact-first': 'Record the first decision option verbatim for a Pod authorization sentence. Its button '
                     'is exempt from the 30-character limit and shows ★ when recommended.',
    '--reply-to <message-id>': 'Original Telegram message ID to reply to.',
    '--ack-message <message-id>': 'Acknowledgement message ID to edit in place for one-bubble delivery.',
    '--dedupe-key <key>': 'Optional stable deduplication key for the recorded Telegram result.',
    '--chat': 'Director only: send the result as a plain chat reply threaded to --reply-to, without a notice header.',
    '--interim': 'With --chat: one short holding line, posted only if the answer is still pending after 20 s. '
                 'The answer then replaces it in the same bubble. One per answer; none after the answer.',
    '--follow-up-owed': 'Director only. Mark a reply as owing a follow-up to the same --reply-to message.',
    '--post-kind <kind>': 'Post kind: plan_so_far (with --chat and --post-*; requires a bold TL;DR directly below '
                          'the heading) or release_notice (requires an italic final line, and for an OS release '
                          'the line "Finished but still there: N"; above 0, name each on that line).',
    '--post-analyst <name>': 'With --post-kind plan_so_far: Analyst seat name shown in Needs-you.',
    '--post-tldr <text>': 'With --post-kind plan_so_far: single-line TL;DR summary shown in Needs-you.',
    '--post-evidence <relpath>': 'With --post-kind plan_so_far: relative .md path under ~/evidence opened at /files/evidence/<relpath>.',
    '--readback': 'Read an exact existing optionless question as its verified sender. Creates and sends nothing.',
    '--new-question': 'Create the card even when earlier {owner} answers match this subject, recording that earlier answers were shown.',
    '--help': 'Print command help without sending a card.',
    '--recommend <N>': 'Required for ordinary questions. Mark one offered option with ★; '
                       'one-based (1 is the first). While AFK mode is on, it also decides which typed option AFK applies. '
                       'Grants no consent.',
    '--revision <reference>': 'New revision for changed question content; reuse it on retry. After a stop/resume refusal, use a new revision.',
    '--revision <sha256>': 'Exact current owner-requirements revision from tasks work show (sha256: followed by 64 hex digits).',
    '--append-options <tap-update>': 'Append two to four genuine new choices to the existing open card for this exact '
                                     'Other options tap update ID. Reuse the original REFERENCE, QUESTION, --revision, '
                                     '--html choice and tap update ID on retry; moves ★ to the new --recommend choice.',
    '--expires-in <seconds>': 'Expire this question after 60 seconds to seven days; no expiry by default.',
    '--id <id>': 'The step id: 1 to 64 of a-z, 0-9, ., _ and -; adding it again while open replaces the step.',
    '--title <text>': 'What {owner} does, one line of at most 200 characters.',
    '--why <text>': 'Why and when, one line of at most 300 characters.',
    '--instruction <text>': 'One instruction part {owner} reads and does (repeatable, ordered with --command and --prompt).',
    '--command <where|text>': 'One shell command or typed word part (repeatable, ordered): WHERE|TEXT with non-empty '
                              'WHERE (for example "on dev, in your own SSH shell|sudo systemctl reboot"). '
                              'Use --instruction for prose.',
    '--prompt <to|text>': 'One prompt part {owner} pastes to an agent (repeatable, ordered): TO|TEXT with non-empty TO '
                          'naming the agent or tab (for example "Director tab|Check the release status").',
    '--expect <text>': 'What {owner} should see when it worked, one line.',
    '--from <role>': 'Who needs the step, e.g. "os lead"; default: the writer.',
    '--release <commit>': 'Bind the step to this OS release commit (40 lowercase hexadecimal digits).',
    '--note <text>': 'One line saying what happened, kept with the done or dropped step.',
    '--words <text>': '{owner}\'s exact AFK start words (required for tasks afk on).',
    '--card <id>': 'The exact owner question ID named by the AFK selection wake.',
    '--window <id>': 'The exact active window ID named by the AFK selection wake.',
    '--limit <n>': 'List at most N files (default 400), shared fairly across the folders; the total is always counted.',
    '--project <name>': 'With chat: the registered project whose one task this chat may edit.',
    '--task <name>': 'With chat: the task worktree ~/worktrees/PROJECT/TASK (branch hermes/TASK).',
    '--evidence <dir>': 'With probe: also record the result as a new JSON file in this existing folder.',
    '--import-prepare': 'With restore: make the one-use transport key for an export on your workstation; prints only its recipient.',
    '--import <dir>': 'With restore: the folder Export-HermesRestore.ps1 wrote on your workstation, copied to this machine.',
    '--payload <name>': 'With browser or secrets backup restore: the published backup to re-encrypt on your workstation (default: the newest).',
    '--import <file>': 'With browser or secrets backup restore: the file Export-BrowserRestore.ps1 wrote on your workstation, copied to this machine.',
    '--stdin': 'Read the value as the exact bytes of standard input; no newline is stripped (use printf \'%s\').',
    '--expect-version <n>': 'Refuse with a conflict unless the stored version is N (0: the field must not exist yet).',
    '--acknowledge-unknown': 'Write again after an unknown or interrupted outcome you have checked; never a replay.',
    '--label <text>': 'The account\'s label in lists.',
    '--service <name>': 'The human service name (default: the SERVICE folder).',
    '--username <login>': 'The login identifier, kept as nonsecret ACCOUNT metadata.',
    '--origin <origin>': ('An origin the account signs in on: https://HOST[:PORT], or http:// for a private-network '
                          'host (repeatable; on edit it replaces the list).'),
    '--site <text>': 'The site as it was saved or imported; kept as text, with no fill origin of its own.',
    '--login-url <url>': 'The sign-in page, on one of the account\'s origins.',
    '--auth-method <kind>': 'password (default), sso, passkey or other.',
    '--idp-account <id>': 'The id of the account this one signs in through (SSO).',
    '--totp-auto <yes|no>': 'Whether OS may use the enrolled TOTP seed without asking (default no).',
    '--clear <field>': 'With edit: remove username, site, login_url or idp_account (repeatable).',
    '--with-password': 'With add: also store the first password (a hidden prompt, or --stdin); not a Default change.',
    '--entry <id>': 'A password history entry (e and 16 hex digits) instead of the Default.',
    '--field <field>': 'Ordinary: VALUE (default), NOTE or TAGS. Password Manager: PASSWORD, TOTP_SEED, NOTE, USERNAME or ACCOUNT.',
    '--successor <entry>': ('When the Default entry goes: the history entry that becomes the Default; required while '
                            'other entries remain.'),
    '--default': 'Make the added password the Default (in an agent context, propose it to the owner).',
    '--wait <seconds>': ('In an agent context, how long to wait for the owner\'s answer to a Default proposal: 0 to '
                         '900 seconds, default 300. The owner\'s own changes need no wait.'),
    '--clear-note': 'Remove the note instead of setting one.',
    '--sha256 <hex>': 'Apply only when the file still has this sha256, the one its plan printed.',
    '--digest <hex>': 'Apply only when the listed items still have this digest, the one the plan printed.',
    '--to <path>': 'With move: the new /CATEGORY/SERVICE/ACCOUNT/ path.',
    '--create-folders': 'Create missing folders inside this ordinary domain and environment.',
    '--target <ref>': 'The opaque target_ref from the ordinary-domain tree.',
    '--environments <slugs>': 'One to eight unique environment slugs, comma separated; no default is guessed.',
    '--writable <yes|no>': 'Whether the owner observed a Member write grant for this domain.',
    '--reference <text>': 'Nonsecret reference for the recorded grant, at most 256 characters.',
    '--with-dev': 'Also bind the dev environment, as the alias password-manager-dev.',
    '--target <where>': 'With restore --import: scratch (an isolated home; nothing live changes) or live (RESTORE-HERMES).',
}

# Every registry leaf has an entry, including plumbing that is visible in group
# help. A variant has its own supported options and effect; the selected ACTION
# is an argument value, not another unregistered CLI command.
HELP_OPTIONS = {
    ('secrets', 'configure'): (),
    ('secrets', 'status'): (),
    ('secrets', 'list'): (),
    ('secrets', 'info'): (),
    ('secrets', 'get'): ('--target <ref>', '--entry <id>', '--field <field>'),
    ('secrets', 'run'): ('--',),
    ('secrets', 'tree'): ('--json', '--label <text>'),
    ('secrets', 'create'): ('--target <ref>', '--create-folders', '--expect-version <n>', '--acknowledge-unknown', '--stdin', '--label <text>'),
    ('secrets', 'delete'): ('--target <ref>', '--expect-version <n>', '--acknowledge-unknown', '--label <text>'),
    ('secrets', 'recover'): ('--json', '--expect-version <n>', '--acknowledge-unknown', '--label <text>'),
    ('secrets', 'domain'): ('--environments <slugs>', '--writable <yes|no>', '--reference <text>'),
    ('secrets', 'set'): ('--target <ref>', '--label <text>', '--stdin', '--expect-version <n>', '--acknowledge-unknown') + PM_PROPOSAL_OPTIONS,
    ('secrets', 'remove'): ('--successor <entry>', '--expect-version <n>', '--acknowledge-unknown')
                           + PM_PROPOSAL_OPTIONS,
    ('secrets', 'account'): PM_RECORD_OPTIONS + ('--clear <field>', '--to <path>', '--with-password', '--stdin',
                                                 '--expect-version <n>', '--acknowledge-unknown'),
    ('secrets', 'search'): ('--json',),
    ('secrets', 'show'): ('--json',),
    ('secrets', 'password'): ('--stdin', '--default', '--successor <entry>', '--expect-version <n>')
                             + PM_PROPOSAL_OPTIONS,
    ('secrets', 'default'): ('--expect-version <n>',) + PM_PROPOSAL_OPTIONS,
    ('secrets', 'proposal'): PM_PROPOSAL_OPTIONS,
    ('secrets', 'note'): ('--stdin', '--clear-note', '--expect-version <n>'),
    ('secrets', 'import'): ('--sha256 <hex>', '--json'),
    ('secrets', 'sync'): ('--all', '--json'),
    ('secrets', 'audit'): ('--limit <n>', '--json'),
    ('secrets', 'removed'): ('--json',),
    ('secrets', 'restore'): (),
    ('secrets', 'purge'): ('--all', '--digest <hex>'),
    ('secrets', 'cert'): ('--sha256 <hex>', '--json'),
    ('secrets', 'adopt'): (),
    ('secrets', 'backup'): ('--payload <name>', '--import-prepare', '--import <file>', '--target <where>'),
    ('secrets', 'password-manager'): ('--with-dev',),

    ('projects', 'create'): ('--private', '--public', '--empty', '--readme', '--json'),
    ('evidence', 'list'): ('--json', '--limit <n>'),
    ('evidence', 'view'): (),
    ('net', 'status'): ('--json', '--deep'),
    ('host', 'check'): ('--json', '--full', '--edge', '--auth', '--details'),
    ('host', 'update', 'plan'): ('--system', '--orca', '--all', '--missing', '--only <tools>', '--json',
                                 '--no-pull', '--commit <sha>'),
    ('host', 'update', 'apply'): ('--system', '--orca', '--all', '--missing', '--only <tools>', '--yes', '--activate',
                                  '--pull', '--no-pull', '--commit <sha>', '--tag <v0.6.N>', '--check-only', '--detach', '--resume-job <job>'),
    ('host', 'update', 'accept', 'plan'): ('--json',),
    ('host', 'update', 'accept'): ('--json',),
    ('host', 'update', 'status'): ('--json',),
    ('host', 'update', 'integrity'): (),
    ('host', 'update', 'pins'): (),
    ('projects', 'list'): ('--json',),
    ('projects', 'add'): ('--allow-similar',),
    ('projects', 'clone'): ('--all', '--json'),
    ('projects', 'migrate'): (),
    ('projects', 'rename'): (),
    ('projects', 'unregister'): (),
    ('projects', 'check'): ('--json', '--deep'),
    ('projects', 'orca-default'): ('--profile <id>',),
    ('tasks', 'list'): (),
    ('tasks', 'roles', 'director'): ('--json', '--client-ref <ref>', '--model <model>', '--effort <level>', '--handoff <file>'),
    ('tasks', 'roles', 'lead'): ('--json', '--client-ref <ref>', '--model <model>', '--effort <level>'),
    ('tasks', 'roles', 'report'): ('--json',),
    ('tasks', 'roles', 'temporary'): ('--json', '--record', '--role <role>', '--seat <id>',
                                      '--route <agent/model/effort>', '--issue <owner/repo#N>', '--reason <text>'),
    ('tasks', 'board', 'build'): ('--details', '--json'),
    ('tasks', 'board', 'step', 'add'): ('--id <id>', '--title <text>', '--why <text>',
                                        '--instruction <text>', '--command <where|text>', '--prompt <to|text>',
                                        '--expect <text>', '--from <role>', '--release <commit>', '--json'),
    ('tasks', 'board', 'step', 'done'): ('--note <text>', '--json'),
    ('tasks', 'board', 'step', 'drop'): ('--note <text>', '--json'),
    ('tasks', 'board', 'step', 'list'): ('--json',),
    ('tasks', 'wake'): ('--at <ISO-8601-time>', '--ci-run <ID>', '--repo <repository>', '--json'),
    ('tasks', 'operation', 'request'): ('--json',),
    ('tasks', 'operation', 'show'): ('--json',),
    ('tasks', 'operation', 'capabilities'): ('--json',),
    ('tasks', 'ask'): ('--check', '--option <text>', '--recommend <N>', '--kind <kind>', '--option-types <types>',
                       '--afk-exclusions <flags>',
                       '--plain-summary <text>',
                       '--known-limit <text>', '--second-cap', '--no-split', '--revision <reference>',
                       '--append-options <tap-update>', '--expires-in <seconds>', '--decision-option <label> <text>',
                       '--exact-first', '--html', '--instruction <text>', '--command <where|text>',
                       '--prompt <to|text>', '--readback', '--new-question', '--json', '--help', '--'),
    ('tasks', 'show-request'): ('--json',),
    ('tasks', 'result'): ('--check', '--reply-to <message-id>', '--ack-message <message-id>', '--dedupe-key <key>',
                          '--chat', '--html', '--interim', '--follow-up-owed', '--post-kind <kind>', '--post-analyst <name>',
                          '--post-tldr <text>', '--post-evidence <relpath>', '--json', '--help'),
    ('tasks', 'needs-you'): ('--json',),
    ('tasks', 'status'): ('--json',),
    ('tasks', 'afk'): ('--words <text>', '--card <id>', '--revision <reference>', '--window <id>', '--json'),
    ('tasks', 'resolve-request'): ('--takeover', '--reason <text>', '--json'),
    ('tasks', 'retire-request'): ('--notices', '--expect <json-or-digest>', '--json'),
    ('tasks', 'acknowledge-request'): ('--json',),
    ('tasks', 'reply'): ('--html', '--json'),
    ('tasks', 'add'): ('--branch <branch>', '--branch-prefix <prefix>', '--parent <selector>', '--no-parent',
                       '--display-name <name>'),
    ('tasks', 'remove'): (),
    ('tasks', 'start-ready'): ('--dry-run', '--issue <number>',
                               '--freeze-window <name>', '--cleanup-window <name>', '--release-window <name>'),
    ('tasks', 'resume-stopped'): ('--dry-run', '--objective <id>'),
    ('tasks', 'coordinators', 'resume-all'): ('--dry-run', '--json'),
    ('agents', 'status'): ('--json', '--pid <number>', '--check-sudo'),
    ('agents', 'list'): (),
    ('agents', 'sessions'): (),
    ('agents', 'test'): (),
    ('agents', 'run'): (),
    ('agents', 'stop'): (),
    ('preview', 'list'): (),
    ('preview', 'plan'): (),
    ('preview', 'apply'): (),
    ('preview', 'down'): (),
    ('preview', 'local'): (),
    ('host', 'context'): ('--json', '--pid <number>', '--check-sudo'),
    ('host', 'orca'): ('--json', '--mobile'),
    ('host', 'browser'): ('--instance <name>', '--json', '--controller', '--force', '--payload <name>', '--import-prepare', '--import <file>',
                          '--target <where>',),
    ('host', 'hermes'): ('--json', '--project <name>', '--task <name>', '--import-prepare', '--import <dir>',
                         '--target <where>'),
    ('host', 'admin'): ('--json', '--all', '--evidence <dir>'),
    ('host', 'limits'): (),
    ('host', 'db'): (),
    ('host', 'disk'): (),
    ('host', 'rebuild'): ('--role <role>', '--json'),
    ('link', 'status'): ('--json', '--probe'),
    ('link', 'dns'): ('--json', '--quick', '--resolver <address>', '--device <name>', '--servers <addresses...>'),
    ('link', 'access'): ('--nonce <value>',),
    ('link', 'preflight'): ('--json', '--offline'),
    ('auth', 'check'): ('--json',),
    ('auth', 'heal'): ('--json',),
    ('auth', 'status'): (),
    ('auth', 'login'): ('--org-id <id>', '--replace'),
}

MUTATING_SIMPLE = {
    ('agents', 'test'), ('agents', 'run'),
    ('preview', 'down'),
    ('auth', 'login'),
}

# Commands whose words after -- belong to the program they run, untouched by option and gate
# checks: host hermes chat -- ARGS runs the native Hermes CLI.
PASSTHROUGH = (('host', 'hermes'), ('secrets', 'run'))

# Commands whose gate is the word apply right after the verb, because everything after
# PROJECT belongs to the launched tool. Every other gated command ends with it.
AGENT_LAUNCH = (('agents', 'run'),)
GATE = 'apply'

# action -> (changes state, supports --json, action-specific options, effect)
ACTION_HELP = {
    ('tasks', 'retire-request'): {
        'plan': (False, True, ('--notices', '--json'), 'Read one question expectation, or list the exact OS notice set and its digest.'),
        'show': (False, True, ('--json',), 'Read one ordinary question and its honest retirement and delivery receipts.'),
        'apply': (True, True, ('--notices', '--expect <json-or-digest>', '--json'), 'Retire exactly the planned question or OS notice set under the genuine owner SSH principal.'),
    },
    ('tasks', 'roles', 'director'): {
        'start': (True, True, ('--json', '--model <model>', '--effort <level>', '--handoff <file>'),
                  'From {owner}\'s SSH terminal only: start the one Director on the lead default route, with an optional admitted handoff.'),
        'status': (False, True, ('--json',), 'Read the Director record and native status.'),
        'park': (True, True, ('--json',), 'End the idle Director session gracefully and park its role.'),
        'resume': (True, True, ('--json', '--model <model>', '--effort <level>'), 'Resume the Director binding; per-session choices require normal exit before relaunch.'),
        'reconcile': (True, True, ('--json', '--client-ref <ref>'),
                      'Check the recorded Director pane or rebind a verified reopened pane without launching. '
                      'Without apply it names each field it would change, with its old and new value.'),
        'retire': (True, True, ('--json',), 'Retire the Director. If Orca shows the recorded terminal connected, '
                   'request its closure before marking the role retired. Keep its files and history.'),
        'reestablish': (True, True, ('--json', '--model <model>', '--effort <level>'), 'Reestablish an explicitly retired Director after positive old exit proof.'),
        'switch': (True, True, ('--json', '--agent <claude|codex|antigravity>', '--model <model>', '--effort <level>', '--client-ref <ref>'),
                   'Save a handoff and switch the Director after verifying the old session and pane exited.'),
        'bring-back': (True, True, ('--json', '--client-ref <ref>'), 'Bring back the Director on its retained route.'),
        'relaunch-in-pane': (True, False, (), 'Prepare the fenced exec from the idle restored Director shell. '
                             'Use the supervised command substitution documented in Manual role recovery.'),
        'adopt-this-tab': (True, False, (), 'Use your own sudo in this Director tab to adopt it and resume the retained session if idle.'),
    },
    ('tasks', 'roles', 'lead'): {
        'start': (True, True, ('--json', '--model <model>', '--effort <level>'), 'Start the lead on its default or owner-chosen Claude route.'),
        'status': (False, True, ('--json',), 'Read this repository lead record and native status.'),
        'park': (True, True, ('--json',), 'End an idle lead session gracefully and park its role when its repository has no open work.'),
        'resume': (True, True, ('--json', '--model <model>', '--effort <level>', '--agent <claude>'), 'Resume the lead binding. End the running session before selecting a different Claude model or effort.'),
        'reconcile': (True, True, ('--json', '--client-ref <ref>'),
                      'Check the recorded lead pane or rebind a verified reopened pane without launching. '
                      'Without apply it names each field it would change, with its old and new value.'),
        'retire': (True, True, ('--json',), 'Retire the lead. If Orca shows the recorded terminal connected, '
                   'request its closure before marking the role retired. Keep its files and history.'),
        'reestablish': (True, True, ('--json', '--model <model>', '--effort <level>', '--agent <claude>'), 'Reestablish an explicitly retired lead on its retained route or a chosen Claude route after positive exit proof.'),
        'switch': (True, True, ('--json', '--agent <claude>', '--model <model>', '--effort <level>', '--client-ref <ref>'),
                   'Start a fresh lead session after verifying the old session and pane exited. Select a Claude model or effort, or use the retained route.'),
        'bring-back': (True, True, ('--json', '--client-ref <ref>'), 'Bring back the lead on its retained route.'),
        'adopt-this-tab': (True, False, (), 'Use your own sudo in this lead tab to adopt it and resume the retained session if idle.'),
    },
    ('secrets', 'account'): {
        'add': (True, False, PM_RECORD_OPTIONS + ('--with-password', '--stdin', '--acknowledge-unknown'),
                'Create the account at that path, optionally with its first password (which becomes its Default).'),
        'edit': (True, False, PM_RECORD_OPTIONS + ('--clear <field>', '--expect-version <n>', '--acknowledge-unknown'),
                 'Change the account\'s metadata; its passwords, TOTP seed and note are untouched.'),
        'move': (True, False, ('--to <path>', '--acknowledge-unknown'),
                 'Give the account a new path; the id stays, and a synced account follows in Infisical.'),
        'remove': (True, False, ('--acknowledge-unknown',),
                   'Remove the account, restorable for 30 days; a synced account is unsynced first.'),
    },
    ('secrets', 'password'): {
        'add': (True, True, ('--stdin', '--default', '--expect-version <n>') + PM_PROPOSAL_OPTIONS,
                'Add a password to the account\'s history; with --default make it the Default (a proposal to the '
                'owner in an agent context).'),
        'remove': (True, True, ('--successor <entry>', '--expect-version <n>') + PM_PROPOSAL_OPTIONS,
                   'Remove one history entry, restorable for 30 days; removing the Default entry is a Default change.'),
    },
    ('secrets', 'cert'): {
        'list': (False, True, ('--json',), 'List the certificate exceptions of the partition, or of one account: host, '
                 'leaf sha256, error, who accepted it and when.'),
        'accept': (True, True, ('--sha256 <hex>', '--json'),
                   'The plan reads the certificate HOST:PORT presents now (not verified) and prints its sha256, subject, '
                   'issuer, validity and names; apply with that --sha256 records exactly that certificate for the '
                   'account.'),
        'revoke': (True, False, (), 'Remove every exception of HOST from the account; a tab still let through closes at '
                   'its next load.'),
    },
    ('secrets', 'proposal'): {
        'show': (False, True, ('--json',), 'Show the proposal\'s state, account and entries; never values.'),
        'wait': (False, True, PM_PROPOSAL_OPTIONS,
                 'Wait, bounded, until the owner answers or the proposal ends, then print the outcome.'),
    },
    ('secrets', 'sync'): {
        'on': (True, True, ('--all', '--json'), 'Mark each account for sync and write its Default, note and ACCOUNT record.'),
        'off': (True, True, ('--all', '--json'),
                'Unmark each account and delete exactly the objects sync manages in Infisical.'),
        'now': (True, True, ('--all', '--json'), 'Compare each marked account with Infisical and write what differs.'),
        'seed-on': (True, True, ('--all', '--json'),
                    'Also keep each marked account\'s TOTP seed in Infisical; whoever reads the project then has both the '
                    'password and the code.'),
        'seed-off': (True, True, ('--all', '--json'), 'Delete each marked account\'s TOTP seed from Infisical again.'),
    },
    ('preview', 'local'): {
        'apply': (True, False, (), 'Publish the local preview (internal helper).'),
        'remove': (True, False, (), 'Stop the local preview (internal helper).'),
        'expire': (True, False, (), 'Expire due local previews (internal timer).'),
        'list': (False, False, (), 'List local preview records as JSON.'),
    },
    ('host', 'orca'): {
        'status': (False, True, ('--json',), 'Inspect Orca state.'),
        'reconcile': (True, False, (), 'Reconcile stopped Orca policy, or retire a proved-stale activation marker while running.'),
        'stage': (True, False, (), 'Stage and verify Orca policy.'),
        'activate': (True, False, (), 'Activate staged policy and end live sessions.'),
        'start': (True, False, (), 'Start Orca.'),
        'stop': (True, False, (), 'Stop Orca and end live sessions.'),
        'restart': (True, False, (), 'Restart Orca and end live sessions.'),
        'pair': (True, False, (), 'Enter mobile pairing mode and end live sessions.'),
        'pair-complete': (True, False, (), 'Leave mobile pairing mode and end live sessions.'),
        'skills': (True, False, (), 'Install reviewed Orca skills.'),
        'repos': (True, True, ('--json',), 'Add cloned registered projects to Orca with their worktree base.'),
        'update': (True, True, ('--json',), 'Run the protected Orca release update.'),
        'update-recover': (True, True, ('--json',), 'Recover an interrupted Orca update.'),
        'resume-owed': (True, False, (), 'Bring owed seats back now, and check readiness and outstanding entries in sealed Orca maintenance manifests.'),
        'retire-resume': (True, False, (), 'Retire one sealed resume manifest after proving every handle absent from a complete connected-terminal snapshot. Needs sudo from the owner, Director or lead.'),
    },
    ('host', 'browser'): {
        'status': (False, True, ('--instance <name>', '--json'), 'Units, profile, key store, controller, agents\' MCP registration, versions, disk '
                   'and memory of OM Browser.'),
        'setup': (True, False, ('--instance <name>',), 'Create the key store credential and folders, seed the {linux_user} profile once, enable the units, '
                  'register the MCP server with Claude Code and Codex.'),
        'start': (True, False, ('--instance <name>',), 'Start the OM Browser units: display, key store, browser and controller.'),
        'stop': (True, False, ('--instance <name>',), 'Stop the browser gracefully; it stays stopped until started or the machine boots.'),
        'restart': (True, False, ('--instance <name>', '--controller'), 'Restart the browser gracefully on the same profile; '
                    'with --controller, only the controller (its sockets, Chromium and the display keep running).'),
        'doctor': (False, True, ('--instance <name>', '--json'), 'OM Browser checks: programs, profile, group, credential, units, version, key store.'),
        'version': (False, True, ('--instance <name>', '--json'), 'Chromium, TigerVNC, gnome-keyring, openbox and OS versions.'),
        'viewer': (True, True, ('--instance <name>', '--json', '--force'), 'The private viewer: its Tailscale Serve mapping and, '
                   'with a private name, its TLS terminator and certificates: status, enable, disable, renew.'),
        'backup': (True, False, ('--instance <name>',), 'Encrypt the profile, session and key store secret to your recovery recipient; '
                   'publish to the state repository (branch om-browser), or write DEST.'),
        'restore': (True, False, ('--instance <name>', '--payload <name>', '--import-prepare', '--import <file>', '--target <where>'),
                    'List published backups; import one re-encrypted on your workstation into scratch, or replace the live profile.'),
    },
    ('secrets', 'backup'): {
        'restore': (True, False, ('--payload <name>', '--import-prepare', '--import <file>', '--target <where>'),
                    'List published Password Manager backups; import one re-encrypted on your workstation: verify in memory '
                    '(scratch), or replace the live store.'),
    },
    ('host', 'hermes'): {
        'status': (False, True, ('--json',), 'Inspect source, installed and running Hermes, boundary and state.'),
        'chat': (False, False, ('--project <name>', '--task <name>'), 'Open the confined Hermes CLI in this terminal.'),
        'start': (True, False, (), 'Enable, start and verify OM Hermes; record the boundary probe.'),
        'stop': (True, False, (), 'Stop and disable OM Hermes; personal state is kept.'),
        'restart': (True, False, (), 'Restart Hermes, activating a staged release with runtime rollback.'),
        'probe': (True, False, (), 'Renew current-boot boundary acceptance without restarting Hermes.'),
        'telegram': (True, False, (), 'Store the Telegram bot token root-only, from a hidden prompt.'),
        'preserve': (True, False, (), 'Publish readable and encrypted Hermes state to the private state repository.'),
        'restore': (True, False, ('--import-prepare', '--import <dir>', '--target <where>'),
                    'Restore Hermes state from one preserved revision, decrypted by the owner on your workstation and imported.'),
        'recover': (True, False, (), 'On a fresh machine: deploy key, then the transport key and your workstation export of the '
                    'latest preserved state.'),
    },
    ('host', 'admin'): {
        'status': (False, True, ('--json',), 'Setup, mode, epoch, operation counts and unknown outcomes.'),
        'capabilities': (False, True, ('--json',), 'The typed operations OS runs reliably, with their class and status.'),
        'ops': (False, True, ('--json', '--all'), 'Recent operations, newest first: open ones, or all with --all.'),
        'show': (False, True, ('--json',), 'One operation\'s record: its source, notice, steps and outcome.'),
        'setup': (True, False, (), 'Bind the owner, write the policy and native placements, and bring the administrator '
                  'up, once.'),
        'stop': (True, False, (), 'Stop all administration: nothing new starts, running work stops at a safe point.'),
        'resume': (True, False, (), 'Resume administration after a stop.'),
        'resolve': (True, False, (), 'Settle an unknown outcome as succeeded or failed, from what you checked natively.'),
        'reconcile': (True, False, (), 'Settle operations whose executor ended without a result.'),
        'probe': (False, True, ('--json', '--evidence <dir>'),
                  'The executor-boundary probe: what the confinement does on this machine, with synthetic values.'),
        'monitor': (False, True, ('--json',), 'The monitor\'s last sweep: open incidents, what it suppressed, the outbox.'),
    },
    ('host', 'limits'): {
        'status': (False, False, (), 'Inspect workload limits.'),
        'configure': (True, False, (), 'Configure workload limits.'),
    },
    ('host', 'db'): {
        'status': (False, False, (), 'Inspect the selected database.'),
        'setup': (True, False, (), 'Initialize the selected database.'),
    },
    ('host', 'rebuild'): {
        'status': (False, True, ('--role <role>', '--json'), 'Every rebuild stage, read from this machine, with the next step.'),
    },
    ('host', 'disk'): {
        'status': (False, False, (), 'Inspect the home disk.'),
        'finalize': (True, False, (), 'Finalize the home disk handover.'),
    },
    ('link', 'dns'): {
        'check': (False, True, ('--json', '--quick'), 'Check resolvers.'),
        'challenge': (False, False, ('--resolver <address>',), 'Probe the ACME TXT challenge.'),
        'fix-dns': (True, False, ('--device <name>', '--servers <addresses...>'), 'Reapply reviewed DNS properties.'),
    },
    ('link', 'access'): {
        'plan': (False, False, (), 'Print proposed SSH and firewall policy.'),
        'status': (False, False, (), 'Inspect the access transaction.'),
        'apply': (True, False, (), 'Arm a five-minute SSH/firewall rollback.'),
        'commit': (True, False, ('--nonce <value>',), 'Commit an armed access transaction.'),
        'rollback': (True, False, (), 'Restore the recorded SSH/firewall state.'),
    },
}

# Provider login is a single registered command whose meaningful flags differ by
# provider. Public help lists only options accepted by the current command.
PROVIDER_HELP = {
    'github': ((), 'Start GitHub browser login and configure Git credentials.'),
    'codex': ((), 'Start Codex device login.'),
    'vercel': ((), 'Start Vercel login.'),
    'doctl': ((), 'Configure the doctl Example Co context.'),
    'neon-account': (('--replace',), 'Set or preserve the Neon account key.'),
    'neon-org': (('--replace',), 'Set or preserve the Neon organization key.'),
    'neon-context': (('--org-id <id>',), 'Set the Neon organization context.'),
    'neon-wrappers': ((), 'Install the managed Neon wrappers.'),
}

#: Spellings earlier releases used, and where that command lives now. An answer names the current command
#: and nothing else; arguments are never carried into it.
RETIRED = {
    ('doctor',): ('host', 'check'),
    ('update',): ('host', 'update'),
    ('orca',): ('host', 'orca'),
    ('hermes',): ('host', 'hermes'),
    ('admin',): ('host', 'admin'),
}
#: Values a command no longer takes, with what replaced them.
RETIRED_VALUES = {
    (('host', 'admin'), 'approve'): ('There are no approvals on this retired path; OS uses verified requests and '
                                     'reports what it did.', ('host', 'admin', 'ops')),
}

PM_DEFAULT_EXIT = ('0: a plan, a direct change, or a Default proposal the owner confirmed (applied); 3: refused or '
                   'unavailable, nothing written; in an agent context, after a Default proposal: 4 still pending when '
                   'the wait ended, 5 declined, 6 expired, 7 stale, 8 undelivered; 2: usage error.')

EXIT_HELP = {
    ('secrets', 'tree'): '0: a complete listing; 1: a partial one (its partial_reasons say why); 3: refused or unavailable.',
    ('secrets', 'get'): '0: the value was printed; 3: refused, absent or unavailable (nothing printed); 2: usage error.',
    ('secrets', 'set'): 'Ordinary targets: 0 done or planned; 3 refused; 4 unknown outcome. Password Manager: ' + PM_DEFAULT_EXIT,
    ('secrets', 'create'): '0 done or planned; 3 refused; 4 unknown outcome; 2 usage error.',
    ('secrets', 'delete'): '0 done or planned; 3 refused; 4 unknown outcome; 2 usage error.',
    ('secrets', 'recover'): '0 listed, planned or done; 3 refused; 4 unknown outcome; 2 usage error.',
    ('secrets', 'domain'): '0 planned or recorded; 3 refused or incomplete; 2 usage error.',
    ('secrets', 'remove'): PM_DEFAULT_EXIT,
    ('secrets', 'password'): PM_DEFAULT_EXIT,
    ('secrets', 'default'): PM_DEFAULT_EXIT,
    ('secrets', 'proposal'): ('The proposal\'s state: 0 applied, 4 pending, 5 declined, 6 expired, 7 stale, 8 '
                              'undelivered; 3: refused or unavailable; 2: usage error.'),
    ('secrets', 'import'): ('0: previewed or imported with no refused row; 1: the same, with refused rows listed by '
                            'number and reason; 3: refused whole (too large, not UTF-8, no valid row, or a file changed '
                            'since its plan); 2: usage error.'),
    ('secrets', 'sync'): ('0: every name resolved and every account\'s result is unchanged, added, updated or removed; '
                          '1: a name was ambiguous or not found, or an account failed (unavailable, rate_limited, '
                          'conflict, refused, unknown: it stays marked and pending); 3: refused before any account; '
                          '2: usage error.'),
    ('secrets', 'cert'): ('0: a listing, a plan, an exception recorded (or already there) or revoked; 3: refused '
                          'or unavailable, nothing written (a public host or one not among the account\'s origins, a name '
                          'that resolves outside the private ranges, no TLS answer within 10 s, a certificate that '
                          'changed since its plan, no exception to revoke); 2: usage error.'),
    ('secrets', 'adopt'): ('0: the plan, or the adoption unit finished successfully; 1: it finished with a failure '
                           '(its report follows); 3: refused (not root, or not bound); 2: usage error.'),
    ('secrets', 'backup'): ('backup plan: 0, or 1 when the state repository is not ready (apply without a deploy key '
                            'creates one, prints how to add it and returns 1); backup apply: 0 once published and read '
                            'back, or when nothing changed since the last verified backup; restore, its listing, '
                            '--import-prepare and imports: 0 on success (a preview included); 2: usage or operation '
                            'error, a backup published but not read back yet (the next apply reads it back), a live '
                            'restore that did not read back (the previous store is put back); 3: refusal (no sudo, a '
                            'store in a refused state, an open journal entry, no recovery recipient, the LFS cap, an '
                            'import that does not verify, a store that changed or a word not typed).'),
    ('agents', 'run'): 'Returns the launched tool exit status.',
    ('agents', 'list'): 'Returns systemctl exit status.',
    ('tasks', 'list'): 'Returns git worktree list exit status.',
    ('host', 'browser'): ('status and viewer status: 0, or 1 when something needs attention; viewer renew: 0 when '
                          'everything due was renewed or nothing was due (Serve mode, viewer off), 2 when a renewal '
                          'failed; doctor: 0, or 1 on any '
                          'FAIL row; backup and restore plans: 0, or 1 when the state repository is not ready (backup '
                          'apply without a deploy key creates one, prints how to add it and returns 1); plans and '
                          'applied changes: 0 on success; 2: usage or operation error; 3: refusal.'),
    ('host', 'admin'): ('0: success, plan, a sound status or a PASS probe; 1: a probe that is not PASS, or a status that '
                        'reports a restored or copied store, operations in state unknown, or that this account cannot '
                        'read; 2: usage or operation error; 3: refusal '
                        '(no sudo, not the owner\'s SSH terminal, wrong state, not set up); 130: interrupted.'),
    ('host', 'check'): ('0: every row passed or is information; 1: a WARN or DRIFT row; 2: a FAIL row. NOT_TESTED rows '
                        'and your pending decisions (reboot, tool pins) never change it. --json carries schema_version 2 '
                        'with a summary and, per row, id, category and remedy.'),
    ('auth', 'check'): '0 when every applicable required provider is healthy; 1 otherwise. 2: usage or operation error; 3: explicit refusal; 130: interrupted.',
    ('auth', 'heal'): 'The plan returns 1 when anything is planned for repair or a required provider is unhealthy; 0 otherwise. apply returns 1 for any failed, cancelled or still-unhealthy repair, or an unhealthy required provider; 0 otherwise. 2: usage or operation error; 3: explicit refusal, including refused owner contexts or concurrent apply runs; 130: interrupted.',
    ('tasks', 'roles', 'report'): ('0: complete read-only seat report; 1: incomplete or mixed-runtime evidence or any '
                                   'UNKNOWN seat (report still printed); 2: usage error; 3: refused (run with sudo); '
                                   '130: interrupted.'),
    ('tasks', 'roles', 'temporary'): ('0: complete temporary-rules view or recorded seat exception; 1: incomplete view '
                                      '(unreadable state, unavailable/malformed GitHub issue state, or unavailable/malformed '
                                      'Pod temporary view; report still printed); 2: usage error; 3: refused (run with sudo, '
                                      'invalid binding, closed or unverified issue, or normal/fallback route); '
                                      '130: interrupted.'),
}

HELP_NOTES = {
    ('tasks', 'roles', 'report'): ('Strictly read-only: writes no records, sends no mail, closes no panes and starts no seats. '
                                   'Run with sudo to read root-owned role records; works with no Director and monitoring off. '
                                   'Stdout --json (`ce-seat-report/v1`) is the stable read interface for #684.',),
    ('tasks', 'roles', 'temporary'): (
        'Without --record, strictly read-only: lists active OS seat-route exceptions alongside Pod\'s '
        'temporary entries (`pod models overlay list --json`) without modifying any seat, Run, route or Pod preference. '
        'Confirmed GitHub closure ends the exception in the view, including after reopening. Unavailable or malformed '
        'GitHub or Pod evidence stays distinguishable from closure or an empty list.',
        'With the exact --record flag (root only), verifies that the issue is open and saves one annotation under '
        '`seat_exceptions` in protected OS state (`/var/lib/om/admin/state.json`), refusing normal '
        'configured routes and permanent fallback steps.',
    ),
    ('tasks', 'retire-request'): ('All actions require the installed root implementation and the actual active owner SSH principal. '
                                'Run plan REQUEST, then apply REQUEST --expect with its exact JSON expectation. '
                                'For bulk notices use plan --notices, then apply --notices --expect DIGEST. '
                                'Eligible open/unknown OS notices include notices that need owner action. '
                                'Changed ids or revisions refuse before writes. '
                                'An attempted unknown answer stays unknown; no answer, approval, work or resume is created. '
                                'A stopped administration may retire under its exact current stopped epoch.',),
    ('secrets', 'tree'): ('Without an argument: all approved ordinary domains, live, without values, comments or '
                          'secret metadata. Missing grants, pagination, depth limits, denied or missing environments '
                          'and outages are explicitly partial. With password-manager or password-manager-dev: '
                          'the existing Password Manager accounts, history, Defaults and sync state.',),
    ('secrets', 'create'): ('Ordinary values are at most 64 KiB of exact UTF-8, without NUL. No alias or runtime '
                            'admission is created. Plans read no input value; apply takes --stdin or a hidden prompt '
                            'entered twice. Writes require a recorded grant; reserved authentication keys are excluded.',),
    ('secrets', 'delete'): ('Deletes one exact ordinary key, never a folder. Keeps a private recovery copy for 30 days. '
                            'Deletion does not revoke or rotate it at the provider or remove copies elsewhere.',),
    ('secrets', 'recover'): ('Lists metadata only. An ITEM restores its exact kept value, under the write contract; '
                             'Orca and coding workers may restore too. Only the owner shell may purge '
                             'named ITEMs early. Plans change nothing.',),
    ('secrets', 'domain'): ('Root only. Record an owner-observed Member grant and the exact environments through the '
                            'configure transaction, converting schemas 2-4 to 5 and retaining the previous catalog '
                            'and the unchanged bootstrap. This command does not change Infisical membership.',),
    ('secrets', 'get'): ('On a Password Manager alias PASSWORD is the Default unless --entry names a history entry; '
                         'NOTE is the account\'s note. Agents may read every value (OD4); the broker records each '
                         'read in the audit trail. Never a run or runtime target.',
                         'The <alias> <KEY> example requires an owner context. Coding agents select an ordinary '
                         'target from secrets tree.'),
    ('secrets', 'set'): ('An ordinary TARGET changes only an existing key, keeps its comment, tags and metadata, '
                         'and saves the old stored form for 30 days. No alias or runtime admission changes. '
                         'Without apply it plans and reads no value; apply takes --stdin or a hidden prompt twice. '
                         'For a Password Manager alias: any context the broker serves. PASSWORD (at most 4096 UTF-8 bytes) and TOTP_SEED (uppercase '
                         'base32) are stored exactly; USERNAME changes the account\'s metadata. Setting PASSWORD '
                         'changes the Default: in the owner\'s login shell directly; in an agent context it is a '
                         'proposal unless the account has no password yet. docs/secure/SECRETS.md has the encoding contract.',
                         PM_PROPOSAL_GUIDANCE),
    ('secrets', 'remove'): ('Removing PASSWORD removes the Default entry, a Default change: directly in the owner\'s '
                            'login shell, a proposal elsewhere; --successor names the entry that becomes the Default '
                            'while others remain. Removed entries stay restorable for 30 days (secrets removed).',),
    ('secrets', 'account'): ('Any context the broker serves. Paths are /CATEGORY/SERVICE/ACCOUNT/; the account '
                             'answers to SERVICE_ACCOUNT_FIELD and CATEGORY_SERVICE_ACCOUNT_FIELD. A note is set with '
                             'secrets note, never as an argument. A removed account stays restorable for 30 days.',),
    ('secrets', 'search'): ('Case-insensitive, Unicode-aware substring search over label, service, site, origins, '
                            'username, path and notes. It says which fields matched and whether an account has a note, '
                            'never the note itself: read that with secrets get.',),
    ('secrets', 'show'): ('The account\'s history entries with ids, sources, dates and last logins, which one is the '
                          'Default and whether it is confirmed, sync state and pending proposals; never a value.',),
    ('secrets', 'password'): ('add stores a history entry (the first one becomes the Default; a value already in the '
                              'history is refused as duplicate_value). --default, and remove of the Default entry, '
                              'are Default changes: direct in the owner\'s login shell; in an agent context a '
                              'proposal. Any other entry is removed without a question, restorable for 30 days.',
                              PM_PROPOSAL_GUIDANCE),
    ('secrets', 'default'): ('In the owner\'s login shell the Default changes at once. In an agent context the command '
                             'proposes it and reports the outcome after a wait bounded by --wait. Naming the current '
                             'provisional Default (Default not confirmed) requests its confirmation.',
                             PM_PROPOSAL_GUIDANCE),
    ('secrets', 'proposal'): ('Reads proposal state without password values. A pending proposal expires 15 minutes '
                              'after it was made.',),
    ('secrets', 'note'): ('A note is handled like a password: at most 16384 UTF-8 bytes, stored exactly, searched but '
                          'never listed. A synced account keeps its note in Infisical as well, as NOTE; the note '
                          'of any other account does not go to Infisical. The encrypted backup (secrets backup) '
                          'holds every note.',),
    ('secrets', 'import'): ('The plan sends the file to the broker for a preview: new and updated accounts, new history '
                            'entries, duplicates, notes, provisional Defaults, site kinds and refused rows by number and '
                            'reason, never a value. apply sends the same bytes with their sha256 and imports all or '
                            'nothing in one store write; a second import of the same file changes nothing. Import '
                            'never deletes, never syncs and never changes an existing account\'s Default. Delete the '
                            'exported file from your device afterwards; OS does not erase it.',),
    ('secrets', 'sync'): ('The plan resolves every name to accounts (a name matching several is ambiguous unless '
                          '--all; none is not found). apply handles each account on its own, with one result each: '
                          'unchanged, added, updated (what changed, Infisical versions before and after), removed, or '
                          'a failure that leaves the account marked and pending. One failure neither stops nor undoes '
                          'the others. Sync writes the Default as PASSWORD, the note as NOTE and the nonsecret ACCOUNT '
                          'record to the environment of ALIAS, never the history. seed-on also keeps the TOTP seed of an '
                          'account that is synced, and seed-off deletes it there again; it is off until turned on. A '
                          'seed changed in Infisical is left there and reported, while the rest syncs.',),
    ('secrets', 'cert'): ('PES #149 R12 c. An exception belongs to one account: a private host among its origins (an '
                          'address in 10/8, 172.16/12, 192.168/16, 169.254/16, fd00::/8 or fe80::/10, or a .local, .lan '
                          'or .home.arpa name; never a public host) and the SHA-256 of the leaf certificate accepted. '
                          'OM Browser lets its tabs through that host\'s certificate warning for exactly that '
                          'certificate; a changed one needs a new acceptance. The accept plan connects to HOST:PORT '
                          'from your own context with a 10 s timeout and no verification, after checking that every '
                          'address the name resolves to is private. Any context the broker serves may accept and '
                          'revoke; neither is a Default change, so nobody is asked.',),
    ('secrets', 'audit'): ('Every value read, fill, login result, write, restore, import, sync result, proposal, '
                           'confirmation, decline, expiry and refusal, with the principal and, for a Default change, the '
                           'confirmation channel; never a value.',),
    ('secrets', 'removed'): ('Each item stays restorable for at least 30 days after its removal, then is purged.',),
    ('secrets', 'restore'): ('An entry comes back as a history entry, never as the Default; an account comes back with '
                             'its own Default. Restoring to a path that is taken is refused (exists). Not a Default '
                             'change, so no confirmation.',),
    ('secrets', 'purge'): ('The owner and agent writers may purge named removed items. A purged '
                           'item can never be restored. Purging frees the room removed items hold in the store, which '
                           'agents\' writes leave first: use it when an agent filled the store.',),
    ('secrets', 'adopt'): ('Root only. Starts om-pm-adopt.service, which reads every account of the bound '
                           'environments into the local store with their ids, marks accounts holding a PASSWORD as '
                           'synced and changes nothing in Infisical. A rate limit ends it incomplete; running it again '
                           'continues. The release install and a new binding start it too.',),
    ('secrets', 'backup'): ('Root only, and only when you run it (OD10): nothing schedules it. The store is read under '
                            'the broker\'s write lock and encrypted from memory to age_recipient in '
                            '/etc/om/hermes.json; nothing unencrypted is written. It publishes to the '
                            'om-password-manager branch of the private state repository (Git LFS, never main or '
                            'om-browser) and counts as backed up only after a fresh clone reads it back; then '
                            'pending_changes in secrets tree password-manager and secrets status starts again from its generation.',
                            'A store that is missing, corrupt, from a newer release or not adopted, and a broker journal '
                            'with an open entry, are refused. A generation already backed up publishes nothing.',
                            'restore: the recovery identity never comes to dev. --import-prepare makes a one-use '
                            'transport key; on your workstation, Export-BrowserRestore.ps1 -Store password-manager re-encrypts the '
                            'backup to it; --import FILE --target scratch verifies in memory and writes only its verdict; '
                            '--target live apply asks RESTORE-PASSWORD-MANAGER, copies the live store aside, never '
                            'deletes it, and replaces it. The transport key is destroyed after any apply that decrypted.'),
    ('secrets', 'password-manager'): ('Plans, then on apply writes the schema 4 binding through the configure '
                                      'transaction: lock, previous catalog kept, exact readback, bootstrap unchanged.',),
    ('host', 'update', 'plan'): ('Installed OS verifies the newest published release before planning. --system, --orca and --all add a network '
                         'lookup of the newest versions, for the selected part only.',
                         'When Orca GitHub metadata is unavailable, the plan downloads and reads the vendor AppImage without '
                         'running it. Updates from that source require its version, byte count and SHA-256 to match the reviewed pin.'),
    ('host', 'update', 'apply'): ('With --check-only, verify a GitHub release in temporary storage. No copy is kept and nothing is installed.',
                          'Installed OS verifies the GitHub archive and build proof. Legacy hosts still use the reviewed checkout.',
                          'Without maintenance flags, the updater promotes verified source, reconciles generated '
                          'configuration and stages changed Orca policy. It does '
                          'not update Arch or developer tools, and it never restarts Orca; a staged policy '
                          'is reported as pending activation. On dev it restarts a running Telegram relay '
                          'that runs older code than the one installed.',
                          '--system then upgrades Arch (PACKAGES) and the developer tools (INSTALL) with '
                          'Orca running; new sessions use the updated owner tools. --orca activates staged policy '
                          'and updates Orca itself; it asks DRAINED once, which --activate may pre-answer. '
                          '--all does both. --yes never answers DRAINED or REPLACE.'),
    ('host', 'update', 'integrity'): ('Use sudo for complete generated-file metadata inspection; an owner-only '
                              'inspection reports PARTIAL when root-only metadata cannot be read.',),
    ('host', 'admin'): ('Hermes records and hands over your requests; verified native callers invoke OS operations. '
                        'docs/agents/ROLES.md owns roles, routing and controls; docs/run/ADMIN.md owns operation '
                        'safety, source checks, native caller APIs and receipts.',),
    ('projects', 'migrate'): ('Two populated registrations are never merged. A registered target is absorbed only after all of its managed roots are independently verified empty.',),
    ('tasks', 'remove'): ('Dirty or uninspectable worktrees are refused; the Git branch is kept.',),
    ('tasks', 'start-ready'): (
        'Use `--dry-run` for a read-only preview of open GitHub issues in `{github_user}/os` labeled exactly '
        '`ready` (excluding `wait:*` and `on-hold:*` labels and open Pod objectives), or `--issue N` from the verified live '
        '`os` lead to start one explicit issue under serialized lock and capacity/memory/pause guards '
        'on the first eligible step of the issue tier (label `deep` selects high effort, otherwise medium; '
        '`Deliver #N` bound to `pod open --issue N --target main`). '
        'Wait for code dependencies to merge before starting work. '
        'The lead can use `--freeze-window NAME` to pause Watch starts and restarts, save a snapshot and notify '
        'coordinator Runs. During that freeze, `--cleanup-window NAME` saves a blocker report only. '
        'It never closes panes or changes workers. Use `--release-window NAME` to lift the freeze. Use one mode at a time. '
        'The command rejects `--json` and `apply`.',
    ),
    ('tasks', 'resume-stopped'): (
        'Use `--dry-run` for a read-only preview of open `{github_user}/os` Pod objectives classified as '
        'restartable, actionable, stale, or excluded (waits, holds, active seats, or unavailable evidence), '
        'or `--objective ID` from the verified live `os` lead to resume one stopped or quota-exhausted '
        'coordinator in its existing objective and Run. Flags are exclusive and strict: all other flags and '
        'arguments, including `--json` and `apply`, are rejected.',
    ),
    ('tasks', 'coordinators', 'resume-all'): (
        'After an Orca start the coordinators come back by themselves (by hand: `sudo omctl host orca resume-owed apply`, '
        'which also brings back a sleeping one; this command holds it as `coordinator_asleep`). '
        'Run as the verified live `os` lead at any other time to adopt restored '
        'coordinator panes (reusing them and sending `pod resume --objective ID`), keep each coordinator\'s '
        'recorded route unless paused or out of quota, close stale bare-shell tabs only after reading them, and '
        'launch a fresh pane only when no connected coordinator pane exists. Reports one line per objective: '
        'reused, launched or held, with the reason. Use `--dry-run` for a read-only preview.',
    ),
    ('tasks', 'add'): ('TASK always selects the destination directory. --branch names a literal Git '
                           'branch; --branch-prefix om derives om/internet-circle for TASK=internet-circle. '
                           'Without either option the branch is om/TASK. The two options are exclusive; '
                           'Git validates names, and shorthand such as @{-1} is refused. '
                           'The target project’s Lead worktree is the default Orca parent, including in an owner shell. '
                           'The plan shows the parent and its origin. Only the target project’s verified lead can '
                           'use --parent SELECTOR or --no-parent. An owner shell or verified Director preparing '
                           'TASK=lead on os/lead (os/PROJECT-lead outside os) uses the standard lead name and the Director parent. '
                           'Wait for code dependencies to merge before starting work.',),
    ('agents', 'run'): ('Put the word apply immediately after run, before PROJECT; everything after the agent tool belongs to it.',),
    ('preview', 'apply'): ('A reviewed .om/deploy.yaml is required. Preview routes are public and expire. '
                          'The verb is the gate: this publishes; omctl preview plan PATH shows the plan.',),
    ('preview', 'down'): ('Source and application data are preserved; failed stops retain diagnostic state.',),
    ('link', 'access'): ('Keep an independent console and a new SSH login for the five-minute rollback window.',),
    ('auth', 'login'): ('Run from an owner shell. Credential values are never printed in help or plans.',),
    ('auth', 'check'): ('Exit 0 only when every applicable required provider is authenticated; 1 when one is not, '
                        'or could not be tested. Native status is checked one provider at a time; Codex and Claude '
                        'report local credential state without a provider round trip.',),
    ('auth', 'heal'): ('Run apply from a direct owner SSH shell; device codes are approved on your workstation. Healthy logins '
                       'are skipped after a fresh check before each repair. GitHub helper-only gaps run setup-git '
                       'without re-login. Environment overrides and Hermes Codex use the reported owner procedure. '
                       'EOF or Ctrl+C cancels one provider; other exceptions record only their type, and the final '
                       'check and report still print. Apply exits 1 for failed, cancelled or still-unhealthy repairs '
                       'or unhealthy required providers, 0 otherwise. An exclusive owner-state lock refuses '
                       'concurrent apply runs with exit 3. Refused (exit 3) in Orca, coding-sandbox, Hermes or observer contexts.',),
}

EXAMPLES = {
    ('tasks', 'wake'): ('omctl tasks wake --at 2026-11-14T09:00:00+08:00 --json',
                        'omctl tasks wake --ci-run 123456789 --json',
                        'omctl tasks wake --ci-run 123456789 --repo {github_user}/os --json'),
    ('secrets', 'configure'): ('sudo omctl secrets configure /root/private-vault-bundle.json',
                               'sudo omctl secrets configure /root/private-vault-bundle.json apply'),
    ('secrets', 'status'): ('omctl secrets status',),
    ('secrets', 'list'): ('omctl secrets list <alias>',),
    ('secrets', 'info'): ('omctl secrets info <alias> <KEY>',),
    ('secrets', 'get'): ('omctl secrets get <alias> <KEY>',
                         'omctl secrets get password-manager EXAMPLE_DEMO_PASSWORD --entry e0123456789abcdef',
                         'omctl secrets get password-manager /personal/example/demo/ --field NOTE'),
    ('secrets', 'run'): ('omctl secrets run <alias> -- /usr/bin/env true',),
    ('secrets', 'create'): ('omctl secrets create example:dev:/om-fixtures/FIXTURE --create-folders',),
    ('secrets', 'delete'): ('omctl secrets delete example:dev:/om-fixtures/FIXTURE --expect-version 1',),
    ('secrets', 'recover'): ('omctl secrets recover', 'omctl secrets recover v0123456789abcdef',
                              'omctl secrets recover purge v0123456789abcdef'),
    ('secrets', 'domain'): ('sudo omctl secrets domain example --environments dev,staging,prod --writable yes',),
    ('secrets', 'tree'): ('omctl secrets tree', 'omctl secrets tree example dev --json', 'omctl secrets tree password-manager --json', 'omctl secrets tree password-manager-dev --json'),
    ('secrets', 'set'): ('omctl secrets set example:dev:/om-fixtures/FIXTURE --expect-version 1',
                         'omctl secrets set password-manager EXAMPLE_DEMO_PASSWORD apply',
                         'omctl secrets set password-manager EXAMPLE_DEMO_PASSWORD --stdin apply'),
    ('secrets', 'remove'): ('omctl secrets remove password-manager EXAMPLE_DEMO_TOTP_SEED apply',),
    ('secrets', 'search'): ('omctl secrets search password-manager example',
                            'omctl secrets search password-manager-dev demo --json'),
    ('secrets', 'show'): ('omctl secrets show password-manager /personal/example/demo/',
                          'omctl secrets show password-manager EXAMPLE_DEMO --json'),
    ('secrets', 'password'): ('omctl secrets password add password-manager EXAMPLE_DEMO apply',
                              'omctl secrets password add password-manager EXAMPLE_DEMO --stdin --default apply',
                              'omctl secrets password remove password-manager EXAMPLE_DEMO e0123456789abcdef apply'),
    ('secrets', 'default'): ('omctl secrets default password-manager EXAMPLE_DEMO e0123456789abcdef',
                             'omctl secrets default password-manager EXAMPLE_DEMO e0123456789abcdef apply',
                             'omctl secrets default password-manager EXAMPLE_DEMO e0123456789abcdef --wait 0 '
                             '--json apply'),
    ('secrets', 'proposal'): ('omctl secrets proposal show password-manager p0123456789abcdef',
                              'omctl secrets proposal wait password-manager p0123456789abcdef --wait 600'),
    ('secrets', 'note'): ('omctl secrets note password-manager EXAMPLE_DEMO apply',
                          'omctl secrets note password-manager EXAMPLE_DEMO --stdin apply'),
    ('secrets', 'import'): ('omctl secrets import password-manager {home}/passwords.csv',
                            'omctl secrets import password-manager {home}/passwords.csv --sha256 HEX apply'),
    ('secrets', 'sync'): ('omctl secrets sync on password-manager github.com vercel neon',
                          'omctl secrets sync on password-manager github.com vercel neon --all apply',
                          'omctl secrets sync now password-manager github.com apply'),
    ('secrets', 'audit'): ('omctl secrets audit password-manager',
                           'omctl secrets audit password-manager EXAMPLE_DEMO --limit 20 --json'),
    ('secrets', 'removed'): ('omctl secrets removed password-manager',),
    ('secrets', 'purge'): ('omctl secrets purge password-manager r0123456789abcdef',
                           'omctl secrets purge password-manager r0123456789abcdef apply',
                           'omctl secrets purge password-manager --all',
                           'omctl secrets purge password-manager --all --digest 0123abcd... apply'),
    ('secrets', 'restore'): ('omctl secrets restore password-manager r0123456789abcdef',
                             'omctl secrets restore password-manager r0123456789abcdef apply'),
    ('secrets', 'adopt'): ('sudo omctl secrets adopt', 'sudo omctl secrets adopt apply'),
    ('secrets', 'cert'): ('omctl secrets cert list password-manager',
                          'omctl secrets cert accept password-manager /lan/nas/admin/ nas.home.arpa:8443',
                          'omctl secrets cert accept password-manager /lan/nas/admin/ nas.home.arpa:8443 --sha256 HEX '
                          'apply',
                          'omctl secrets cert revoke password-manager /lan/nas/admin/ nas.home.arpa apply'),
    ('secrets', 'backup'): ('sudo omctl secrets backup',
                            'sudo omctl secrets backup apply',
                            'sudo omctl secrets backup restore',
                            'sudo omctl secrets backup restore --import-prepare',
                            'sudo omctl secrets backup restore --import /root/password-manager-import.age --target scratch apply',
                            'sudo omctl secrets backup restore --import /root/password-manager-import.age --target live apply'),
    ('secrets', 'account'): ('omctl secrets account add password-manager /personal/example/demo/ --label Demo '
                             '--username demo --origin https://{domain} apply',
                             'omctl secrets account move password-manager /personal/example/demo/ '
                             '--to /work/example/demo/ apply'),
    ('secrets', 'password-manager'): ('sudo omctl secrets password-manager PROJECT_ID',
                                      'sudo omctl secrets password-manager PROJECT_ID --with-dev apply'),
    ('projects', 'create'): ('omctl projects create demo-project --private',
                             'omctl projects create demo-project --private apply',
                             'omctl projects create demo-project --public --empty apply'),
    ('evidence', 'list'): ('omctl evidence list --json', 'omctl evidence list --limit 2000'),
    ('evidence', 'view'): ('omctl evidence view ~/evidence/os/task/report.md',),
    ('net', 'status'): ('omctl net status', 'omctl net status --json'),
    ('host', 'check'): ('omctl host check', 'omctl host check --full --edge --auth'),
    ('projects', 'add'): ('sudo omctl projects add demo-tagging-app',
                          'sudo omctl projects add demo-tagging-app apply'),
    ('projects', 'check'): ('omctl projects check', 'omctl projects check --deep'),
    ('agents', 'stop'): ('omctl agents stop om-admin-4f2a91c8bd10.service apply',),
    ('preview', 'plan'): ('omctl preview plan ~/dev/ce-preview-smoke/.om/deploy.yaml',),
    ('host', 'orca'): ('sudo omctl host orca status',
                          'sudo omctl host orca restart apply',
                          'sudo omctl host orca update',
                          'sudo omctl host orca update apply'),
    ('link', 'status'): ('omctl link status', 'omctl link status --probe'),
    ('link', 'dns'): ('omctl link dns check --json',
                          'sudo omctl link dns fix-dns apply'),
    ('host', 'update', 'plan'): ('omctl host update plan', 'omctl host update plan --system',
                         'omctl host update plan --orca --json', 'omctl host update plan --all'),
    ('host', 'update', 'status'): ('omctl host update status', 'omctl host update status --json'),
    ('host', 'update', 'apply'): ('sudo omctl host update apply',
                          'omctl host update apply --check-only',
                          'sudo omctl host update apply --system',
                          'sudo omctl host update apply --orca',
                          'sudo omctl host update apply --all',
                          'sudo omctl host update apply --no-pull --commit 0123456789abcdef0123456789abcdef01234567 --yes --detach'),
    ('host', 'update', 'integrity'): ('sudo omctl host update integrity',),
    ('host', 'update', 'accept', 'plan'): ('sudo omctl host update accept plan',
                                         'sudo omctl host update accept plan --json'),
    ('host', 'update', 'accept'): ('sudo omctl host update accept apply',),
    ('host', 'update', 'pins'): ('omctl host update pins',),
    ('projects', 'list'): ('omctl projects list --json',),
    ('projects', 'clone'): ('omctl projects clone demo-tagging-app',
                              'omctl projects clone demo-tagging-app apply',
                              'omctl projects clone --all apply'),
    ('projects', 'migrate'): ('sudo omctl projects migrate old-name new-name apply',),
    ('projects', 'rename'): ('sudo omctl projects rename wrong-name correct-name apply',),
    ('projects', 'unregister'): ('sudo omctl projects unregister wrong-name apply',),
    ('projects', 'orca-default'): ('sudo omctl projects orca-default {home}/worktrees',),
    ('tasks', 'list'): ('omctl tasks list os',),
    ('tasks', 'roles', 'director'): ('omctl tasks roles director status --json',
                                      'omctl tasks roles director start --handoff HANDOFF-20261107-0100.md --json',
                                      'sudo omctl tasks roles director start --handoff HANDOFF-20261107-0100.md apply'),
    ('tasks', 'roles', 'lead'): ('sudo omctl tasks roles lead os status --json',
                                'sudo omctl tasks roles lead os start apply',
                                'sudo omctl tasks roles lead os bring-back apply'),
    ('tasks', 'roles', 'report'): ('sudo omctl tasks roles report',
                                   'sudo omctl tasks roles report --json'),
    ('tasks', 'roles', 'temporary'): (
        'sudo omctl tasks roles temporary',
        'sudo omctl tasks roles temporary --json',
        'sudo omctl tasks roles temporary --record --role coordinator --seat coordinator:{github_user}/os:issue-751 '
        '--route claude/claude-sonnet-5-6/medium --issue {github_user}/os#751 --json',
    ),
    ('tasks', 'board', 'build'): ('omctl tasks board build --json', 'omctl tasks board build --details --json'),
    ('tasks', 'board', 'step', 'add'): (
        "omctl tasks board step add --id reboot-dev --title 'Reboot dev for the new kernel' --why 'Starts dev on "
        "the new kernel; about two minutes.' --command 'on dev, in your own SSH shell|sudo systemctl reboot' "
        "--expect 'dev answers again within two minutes' --from 'os lead' --json",),
    ('tasks', 'board', 'step', 'done'): ("omctl tasks board step done reboot-dev --note 'rebooted' --json",),
    ('tasks', 'board', 'step', 'drop'): ("omctl tasks board step drop reboot-dev --note 'not needed' --json",),
    ('tasks', 'board', 'step', 'list'): ('omctl tasks board step list --json',),
    ('tasks', 'operation', 'request'): ('omctl tasks operation request --json',),
    ('tasks', 'operation', 'show'): ('omctl tasks operation show op-0123456789ab --json',),
    ('tasks', 'operation', 'capabilities'): ('omctl tasks operation capabilities --json',),
    ('tasks', 'ask'): ('omctl tasks ask --help',),
    ('tasks', 'show-request'): ('omctl tasks show-request oq-0123456789abcdef01234567 --json',),
    ('tasks', 'result'): ("omctl tasks result tg-12345 'Done: check passed.' --json",
                          "omctl tasks result --check '<b>Done</b>\\nUse \\<br\\> literally.' --html --json"),
    ('tasks', 'needs-you'): ('omctl tasks needs-you --json',),
    ('tasks', 'status'): ('omctl tasks status',),
    ('tasks', 'afk'): ('omctl tasks afk status --json',
                      'omctl tasks afk on --words "AFK mode"',
                      'omctl tasks afk off'),
    ('tasks', 'resolve-request'): ('omctl tasks resolve-request oq-0123456789abcdef01234567 --json',
                                   'omctl tasks resolve-request oq-0123456789abcdef01234567 --takeover --json',
                                   "omctl tasks resolve-request oq-0123456789abcdef01234567 --reason 'Original sender gone; work finished.' --json"),
    ('tasks', 'retire-request'): ('sudo omctl tasks retire-request plan oq-0123456789abcdef01234567 --json',
                                 'sudo omctl tasks retire-request plan --notices --json'),
    ('tasks', 'acknowledge-request'): ('omctl tasks acknowledge-request oq-0123456789abcdef01234567 '
                                      '12345678-1234-4234-8234-123456789abc --json',),
    ('tasks', 'reply'): ("omctl tasks reply oq-0123456789abcdef01234567 'Both checks passed.' --json",),
    ('tasks', 'add'): ('omctl tasks add {domain} OM-0102',
                     'omctl tasks add os example-task main --branch-prefix om apply',
                     'omctl tasks add {domain} OM-0102 main --branch feature/OM-0102 apply'),
    ('tasks', 'remove'): ('omctl tasks remove os help-catalog apply',),
    ('tasks', 'start-ready'): (
        'omctl tasks start-ready --dry-run',
        'omctl tasks start-ready --issue 896',
        'omctl tasks start-ready --freeze-window window-a',
        'omctl tasks start-ready --cleanup-window window-a',
        'omctl tasks start-ready --release-window window-a',
    ),
    ('tasks', 'resume-stopped'): (
        'omctl tasks resume-stopped --dry-run',
        'omctl tasks resume-stopped --objective issue-894',
    ),
    ('tasks', 'coordinators', 'resume-all'): (
        'omctl tasks coordinators resume-all --dry-run',
        'omctl tasks coordinators resume-all',
    ),
    ('agents', 'status'): ('omctl agents status --json',),
    ('agents', 'list'): ('omctl agents list',),
    ('agents', 'sessions'): ('omctl agents sessions',),
    ('agents', 'test'): ('omctl agents test os',
                         'omctl agents test os apply'),
    ('agents', 'run'): ('omctl agents run {domain} codex',
                        'omctl agents run apply {domain} codex'),

    ('preview', 'list'): ('omctl preview list',),
    ('preview', 'apply'): ('omctl preview apply {home}/dev/ce-preview-smoke/.om/deploy.yaml',),
    ('preview', 'down'): ('omctl preview down ce-preview-smoke',
                         'omctl preview down ce-preview-smoke apply'),
    ('host', 'context'): ('omctl host context --json',),
    ('host', 'browser'): ('omctl host browser status',
                          'omctl host browser doctor --json',
                          'sudo omctl host browser setup apply',
                          'sudo omctl host browser restart apply',
                          'sudo omctl host browser restart --controller apply',
                          'omctl host browser viewer status',
                          'sudo omctl host browser viewer enable apply',
                          'sudo omctl host browser viewer renew apply',
                          'sudo omctl host browser backup apply',
                          'sudo omctl host browser restore --import-prepare',
                          'sudo omctl host browser restore --import /root/browser-import.age --target scratch apply'),
    ('host', 'hermes'): ('omctl host hermes status',
                         'omctl host hermes chat',
                         'omctl host hermes chat --project {domain} --task fix-footer',
                         'sudo omctl host hermes restart apply',
                         'sudo omctl host hermes preserve apply',
                         'sudo omctl host hermes restore --import {home}/hermes-export --target scratch apply'),
    ('host', 'admin'): ('omctl host admin status',
                        'omctl host admin capabilities',
                        'sudo omctl host admin ops --all',
                        'sudo omctl host admin show op-4f2a91c8bd10',
                        'sudo omctl host admin setup',
                        'sudo omctl host admin setup apply',
                        'sudo omctl host admin stop apply',
                        'sudo omctl host admin resume apply',
                        'sudo omctl host admin resolve op-4f2a91c8bd10 failed apply'),
    ('host', 'limits'): ('omctl host limits status',
                              'sudo omctl host limits configure apply'),
    ('host', 'db'): ('sudo omctl host db postgresql status',
                             'sudo omctl host db postgresql setup apply'),
    ('host', 'rebuild'): ('omctl host rebuild status', 'sudo omctl host rebuild status --json'),
    ('host', 'disk'): ('sudo omctl host disk status',
                         'sudo omctl host disk finalize apply'),
    ('link', 'access'): ('sudo omctl link access dev plan',
                            'sudo omctl link access dev apply'),
    ('link', 'preflight'): ('omctl link preflight dev --json',),
    ('auth', 'check'): ('omctl auth check', 'omctl auth check --json'),
    ('auth', 'heal'): ('omctl auth heal', 'omctl auth heal apply'),
    ('auth', 'status'): ('omctl auth status',),
    ('auth', 'login'): ('omctl auth login github',
                        'omctl auth login github apply'),
}


# Context overrides keep a planning flag from claiming it performs the operation.
OPTION_CONTEXT = {
    **{('secrets', verb): {'--label <text>': 'A nonsecret journal reference; never caller authority.'}
       for verb in ('tree', 'create', 'set', 'delete', 'recover')},
    ('tasks', 'afk'): {'--revision <reference>': 'The exact card revision named by the AFK selection wake.'},
    ('host', 'browser'): {
        '--instance <name>': 'Use the default browser instance (main).',
        '--controller': 'With restart: restart only the controller (the supported recovery when the doctor says its '
                        'display link or X bind is gone); its sockets, Chromium, its pages and the display keep running.',
        '--target <where>': 'With restore --import: scratch (a root-only folder; nothing live changes) or live '
                            '(the browser stopped; asks RESTORE-BROWSER).',
        '--import-prepare': 'With restore: make the one-use transport key for the re-encryption on your workstation; prints only '
                            'its recipient.',
    },
    ('projects', 'clone'): {'--all': 'Every registered project whose checkout is empty; checkouts with data are left alone.'},
    ('secrets', 'sync'): {'--all': 'Take every account a name matches; without it a name that matches several is '
                                   'reported ambiguous and left out.'},
    ('secrets', 'audit'): {'--limit <n>': 'At most N entries, newest first: 1 to 1000, default 100.'},
    ('secrets', 'purge'): {'--all': 'Every item removed now, instead of ITEMs; the plan prints their digest.',
                           '--digest <hex>': 'With --all apply: the digest the plan printed, so apply purges exactly the '
                                             'items it listed (never one removed since).'},
    ('secrets', 'cert'): {'--sha256 <hex>': 'With accept apply: the leaf sha256 its plan printed; the certificate is read '
                                            'again and must still be that one.'},
    ('secrets', 'backup'): {
        '--target <where>': 'With restore --import: scratch (verified in memory; only its verdict is written) or live '
                            '(asks RESTORE-PASSWORD-MANAGER; the previous store is kept).',
        '--import-prepare': 'With restore: make the one-use transport key for the re-encryption on your workstation; prints only '
                            'its recipient.',
    },
    ('secrets', 'proposal'): {'--wait <seconds>': ('With wait: how long to wait for the owner\'s answer, 0 to 900 '
                                                   'seconds, default 300.')},
    ('host', 'update', 'plan'): {
        '--system': 'Inspect proposed Arch and developer-tool maintenance; changes nothing.',
        '--orca': 'Inspect the proposed Orca update; changes nothing and does not end sessions.',
        '--all': 'Inspect both maintenance scopes; changes nothing.',
        '--missing': 'The plan always lists missing declared components; changes nothing.',
        '--no-pull': 'Plan never pulls; this flag has no additional effect.',
    },
    ('host', 'admin'): {'--all': 'With ops: include finished operations, not only open ones.'},
    ('host', 'update', 'apply'): {'--yes': 'Pre-answer INSTALL and package prompts; never PULL, DRAINED or REPLACE.'},
    ('tasks', 'ask'): {
        '--': 'End options. Read the remaining arguments literally.',
        '--check': 'Check the draft card locally and report all format and wording fixes without recording or sending it. For a coordinator route switch, also name the answers that would approve it.',
        '--command <where|text>': 'A confirmation word only: WHERE|DRAINED or WHERE|REPLACE. '
                                  'Put shell commands on a Workboard owner step.',
        '--html': 'Preserve line breaks and use balanced `<b>`, `<i>` and `<code>` tags, plus at most one optional '
                  '`<blockquote expandable>...</blockquote>` pair (not on line 1, holding only flat `<b>`, `<i>` and '
                  '`<code>`) in the question. Use `<b>` instead of Markdown `**` with this flag. Reuse the flag on retry.',
    },
    ('tasks', 'reply'): {
        '--html': 'Interpret flat `<b>`, `<i>` and `<code>` tags in the reply. Other authored tags (including '
                  '`<blockquote>`), inline or reference Markdown links, Markdown headings and Markdown bold in HTML '
                  'are refused outside code. Reuse the flag on retry.',
    },
    ('tasks', 'start-ready'): {
        '--dry-run': 'List eligible and excluded ready GitHub issues without changing Git, GitHub, Pod, Orca or OS state (exclusive with --issue).',
        '--issue <number>': 'Start one explicit eligible GitHub issue as the verified os lead on the issue tier (exclusive with --dry-run).',
    },
    ('tasks', 'resume-stopped'): {
        '--dry-run': 'List restartable, actionable, stale, and excluded open objectives without changing Pod, Orca, or OS state (exclusive with --objective).',
        '--objective <id>': 'Resume one explicit stopped or quota-exhausted coordinator objective as the verified os lead (exclusive with --dry-run).',
    },
    ('tasks', 'coordinators', 'resume-all'): {
        '--dry-run': 'Preview which open coordinators would be reused, launched, or held without changing Pod, Orca, or OS state.',
        '--json': 'Emit structured per-objective JSON results instead of one-line text summaries.',
    },
    ('tasks', 'roles', 'temporary'): {
        '--role <role>': 'With --record: exceptional seat role (director, coordinator, or analyst).',
    },
    ('tasks', 'resolve-request'): {
        '--reason <text>': 'As the current verified Director, retire an orphaned ordinary answer or recorded AFK review '
                           'with fresh Orca census exit proof and this audit reason (exclusive with --takeover).',
    },
}


def option_description(path, option, role=None, *, public_defaults=False):
    if option not in OPTION_HELP:       # a value option named without its placeholder: '--commit' for '--commit <sha>'
        option = next((k for k in OPTION_HELP if k.split()[0] == option), option)
    return render_help_text(
        OPTION_CONTEXT.get(tuple(path), {}).get(option, OPTION_HELP[option]),
        public_defaults=public_defaults,
    )


ACTION_NOTES = {
    ('host', 'orca'): {
        'reconcile': 'Applying needs sudo. Rewrites generated policy while stopped, or retires a proved-stale activation marker while running without DRAINED or restarting Orca.',
        'stage': 'Applying needs sudo; running sessions stay active.',
        'start': 'Applying needs sudo.',
        'stop': 'Applying needs sudo; asks DRAINED when running.',
        'restart': 'Applying needs sudo; asks DRAINED when running.',
        'activate': 'Applying needs sudo; asks DRAINED when running. No change if nothing is staged.',
        'pair': 'pair --mobile runs as {linux_user} in an owner terminal, without apply, sudo or a restart; an unused offer expires after 10 minutes. '
                'pair mobile apply needs sudo and asks DRAINED when running; desktop reads the current offer.',
        'pair-complete': 'Applying needs sudo; asks DRAINED when running.',
        'skills': 'Run as {linux_user}, never sudo. Without apply runs the skill installer dry-run.',
        'repos': 'Run as {linux_user}, never sudo, with Orca running. Adds each cloned registered project with orca repo add '
                 'and sets its worktree base to ~/worktrees; clone first with projects clone --all apply.',
        'update': 'Apply from an owner admin shell; asks DRAINED when running. Supports --json for both the plan and apply result.',
        'update-recover': 'Apply from an owner admin shell; recovery may end sessions and ask DRAINED. Supports --json for both the plan and apply result.',
    },
    ('host', 'browser'): {
        'setup': 'Applying needs sudo. Refuses before changing anything when a profile OS did not set up, missing programs or '
                 'group members are found; never starts the units.',
        'start': 'Applying needs sudo.',
        'stop': 'Applying needs sudo. Touches only the browser unit, which stays stopped; sudo systemctl stop '
                'om-browser.slice om-browser-controller.socket om-browser-ui.socket om-browser-ui-tls.socket '
                'om-browser-tls.socket om-browser-tls.service om-browser-tls-renew.service om-browser-tls-renew.timer '
                'stops all of it.',
        'restart': 'Applying needs sudo. Tabs come back through session restore. With --controller only the controller '
                   'restarts: agents\' sessions and the viewer reconnect, control returns to agents and the epoch '
                   'advances; without apply it says so first.',
        'viewer': 'status reads tailscale and the settings (the certificate store only with sudo); enable, disable '
                  'and renew apply need sudo. Serve mode needs tailnet HTTPS certificates (Tailscale admin console). '
                  'Enable refuses conflicts and Funnel. With the private name in the settings '
                  '("names"), enable checks the viewer certificate and listener, then maps the port to '
                  'it; disable removes only the viewer mapping, in either form, stops the terminator and the renewal, and '
                  'keeps /etc/om/browser-ui.json and the certificates; renew (the daily timer) renews the '
                  'private name\'s certificate when it is due, or with --force.',
        'backup': 'Needs sudo, also for the plan. Manual only. Without DEST it publishes to the om-browser branch of the '
                  'state repository through Hermes\'s deploy key, keeping room for Hermes\'s own preservation in the '
                  'LFS cap; with DEST it writes one new encrypted file there.',
        'restore': 'Needs sudo. The age identity never comes to this machine: --import-prepare makes a one-use '
                   'transport key, machines/windows/Export-BrowserRestore.ps1 re-encrypts a backup to it on your workstation, and --import '
                   'FILE --target scratch apply verifies it in a root-only folder; --target live apply needs the '
                   'browser stopped and asks RESTORE-BROWSER.',
    },
    ('host', 'hermes'): {
        'chat': 'Run as {linux_user} from an SSH owner shell. Everything after -- goes to the native hermes CLI, '
                'e.g. chat -- auth add openai-codex or chat -- model.',
        'start': 'Applying needs sudo. Never restarts Orca.',
        'stop': 'Applying needs sudo. OS, Pod and Orca keep working without Hermes.',
        'restart': 'Applying needs sudo. The only Hermes activation outside --system. Never restarts Orca.',
        'telegram': 'Needs sudo, also for the plan. Apply asks for the bot token without showing it and writes it '
                    'root-only to /etc/om/hermes/telegram.env; set telegram_enabled and telegram_user_id in '
                    '/etc/om/hermes.json, then restart apply.',
        'preserve': 'Needs sudo, also for the plan. Manual only; pauses only om-hermes.service while capturing.',
        'restore': 'Needs sudo. The age identity never comes to this machine: --import-prepare makes a one-use '
                   'transport key, machines/windows/Export-HermesRestore.ps1 re-encrypts to it on your workstation, and --import DIR '
                   '--target scratch apply imports into an isolated home; --target live apply asks RESTORE-HERMES.',
        'recover': 'Needs sudo. Without a deploy key, apply creates one and prints the gh commands to add it and '
                   'remove the old machine\'s; rerun it then. With a key, apply prepares the transport key and prints '
                   'the workstation export of the latest preserved revision.',
    },
    ('host', 'admin'): {
        'status': 'Without sudo, the public redacted view; with sudo, also the operations whose outcome is unknown.',
        'capabilities': 'No sudo needed. The same table is generated into docs/run/ADMIN.md. It is a catalogue of reliable '
                        'native operations; verified native callers use owner.exec within their admitted scope.',
        'ops': 'Needs sudo.',
        'show': 'Needs sudo. Long values are cut at 200 characters.',
        'setup': 'Needs sudo; applying needs your SSH terminal. Binds your GitHub login and numeric id from your own gh '
                 'login, gateway from /etc/ce-edge/client.conf and verified known_hosts, '
                 'and the native placements; then brings up relay custody, Hermes relay mode, the executor sockets, the '
                 'boundary probe and monitoring. Running it again changes nothing.',
        'stop': 'Needs sudo, from any root shell (the VM console too). Nothing new starts; running work stops at its '
                'next safe point, and a package or database transaction finishes first.',
        'resume': 'Needs sudo and your SSH terminal; see docs/agents/ROLES.md.',
        'resolve': 'Needs sudo and your SSH terminal. Only an operation in state unknown; it frees its locks and runs '
                   'nothing.',
        'reconcile': 'Needs sudo. Marks a gone executor unknown, never success; starts and retries nothing.',
        'probe': 'Needs sudo; no apply word: it changes nothing but the transient units it starts and stops. Shows that '
                 'Hermes- and worker-confined processes cannot read an executor\'s environment, credentials or memory. '
                 'Exit 0 only for PASS. --evidence DIR writes DIR/admin-probe-<UTC time>.json, never overwriting.',
        'monitor': 'Needs sudo; reads only. The same facts the monitor sends to Telegram, in full.',
    },
    ('host', 'limits'): {'configure': 'Applying needs sudo and asks APPLY-LIMITS when changing limits.'},
    ('host', 'db'): {'setup': 'Asks INIT-POSTGRESQL or INIT-MARIADB. Existing data is preserved.'},
    ('host', 'disk'): {'finalize': 'Asks FINALIZE-HOME after the post-reboot login check.'},
    ('link', 'dns'): {'fix-dns': 'Applying needs sudo and asks APPLY-DNS. Defaults: the default-route interface; 1.1.1.1 and 1.0.0.1.',
                       'challenge': 'Default resolver: 8.8.8.8.'},
    ('link', 'access'): {'apply': 'Asks APPLY-ACCESS; test a new SSH connection before committing.',
                          'commit': 'Requires the nonce from the armed transaction; end with apply.'},
}

# (task label, exact command, roles). Shared by group help, JSON and the reference.
WORKFLOWS = {
    'host': (
        ('Inspect installed state', 'omctl host update status', ROLES),
        ('Preview a release', 'omctl host update plan', ROLES),
        ('Install the kit release', 'sudo omctl host update apply', ROLES),
        ('Also upgrade Arch and developer tools; keep Orca running', 'sudo omctl host update apply --system', (DEV,)),
        ('Also update Orca; ends sessions after DRAINED', 'sudo omctl host update apply --orca', (DEV,)),
        ('Both maintenance scopes; ends sessions after DRAINED', 'sudo omctl host update apply --all', (DEV,)),
        ('Preview Orca maintenance', 'omctl host update plan --orca', (DEV,)),
        ('Tool version publication status', 'omctl host update pins', (DEV,)),
        ('Verify installed files and metadata', 'sudo omctl host update integrity', ROLES),
        ('Inspect Orca', 'omctl host orca status', (DEV,)),
        ('Preview an Orca-only update', 'sudo omctl host orca update', (DEV,)),
        ('Update Orca; ends sessions after DRAINED', 'sudo omctl host orca update apply', (DEV,)),
        ('Inspect OM Hermes', 'omctl host hermes status', (DEV,)),
        ('Activate a staged Hermes release; Orca keeps running', 'sudo omctl host hermes restart apply', (DEV,)),
        ('Inspect the OS administrator', 'omctl host admin status', (DEV,)),
        ('Set up OS administration', 'sudo omctl host admin setup apply', (DEV,)),
        ('Stop OS administration at once (or /os_stop in Telegram)', 'sudo omctl host admin stop apply', (DEV,)),
        ('Resume OS administration from the owner shell', 'sudo omctl host admin resume apply', (DEV,)),
        ('Inspect execution context', 'omctl host context --json', ROLES),
    ),
}


HELP_PLACEHOLDERS = ('{owner}', '{linux_user}', '{github_user}', '{home}', '{domain}')


def public_help_values(*, example_domain=None) -> dict:
    import om_settings
    defaults = om_settings.public_example_values()
    domain = example_domain if example_domain is not None else defaults['domain']
    return {
        'owner': 'the owner',
        'linux_user': str(defaults['linux_user']),
        'github_user': str(defaults['github_user']),
        'home': str(defaults['home']),
        'domain': str(domain),
    }


def _render_public_help_text(text: str, values: dict) -> str:
    """Render help placeholders for public guides: 'the owner' in prose, example values in code/commands."""
    stripped = text.lstrip()
    is_command = stripped.startswith(('omctl ', 'sudo omctl '))
    home_val = values['home'] if stripped.startswith('sudo ') else '~'
    if is_command:
        for key, val in (
            ('owner', values['owner']),
            ('linux_user', values['linux_user']),
            ('github_user', values['github_user']),
            ('home', home_val),
            ('domain', values['domain']),
        ):
            token = '{' + key + '}'
            if token in text:
                text = text.replace(token, val)
        return text
    parts = re.split(r'(`[^`\n]*`)', text)
    out = []
    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            for key, val in (
                ('owner', values['owner']),
                ('linux_user', values['linux_user']),
                ('github_user', values['github_user']),
                ('home', values['home']),
                ('domain', values['domain']),
            ):
                token = '{' + key + '}'
                if token in part:
                    part = part.replace(token, val)
        else:
            part = part.replace('earlier {owner} answers', 'earlier owner answers')
            part = part.replace('the {linux_user} profile', 'the owner profile')
            part = part.replace('under GitHub account {github_user}', "under the owner's GitHub account")
            if idx == 0 and part.startswith('{owner}'):
                part = 'The owner' + part[len('{owner}'):]
            part = part.replace('{owner}', values['owner'])
            part = part.replace('{linux_user}', 'the owner')
            part = part.replace('{github_user}', values['github_user'])
            part = part.replace('{home}', home_val)
            part = part.replace('{domain}', values['domain'])
        out.append(part)
    return ''.join(out)


def _help_values(*, example_domain=None, public_defaults=False) -> dict:
    if public_defaults:
        return public_help_values(example_domain=example_domain)
    import om_core
    import om_settings
    snap = om_settings.core_snapshot()
    if example_domain is not None:
        domain = example_domain
    else:
        core_domain = getattr(om_core, 'DOMAIN', None)
        _deploy = getattr(om_core, '_DEPLOY', None)
        deploy_domain = _deploy.get('domain') if isinstance(_deploy, dict) else getattr(_deploy, 'domain', None)
        domain = core_domain if (core_domain and core_domain != deploy_domain) else str(snap['domain'])
    return {
        'owner': str(snap['owner_name']),
        'linux_user': str(snap['linux_user']),
        'github_user': str(snap['github_user']),
        'home': str(snap['home']),
        'domain': str(domain),
    }


def render_help_text(text: str, *, example_domain=None, public_defaults=False) -> str:
    if not isinstance(text, str) or '{' not in text:
        return text
    values = _help_values(example_domain=example_domain, public_defaults=public_defaults)
    if public_defaults:
        return _render_public_help_text(text, values)
    for key, val in values.items():
        token = '{' + key + '}'
        if token in text:
            text = text.replace(token, val)
    return text


def render_help_value(value, *, example_domain=None, public_defaults=False):
    if isinstance(value, str):
        return render_help_text(value, example_domain=example_domain, public_defaults=public_defaults)
    if isinstance(value, list):
        return [render_help_value(v, example_domain=example_domain, public_defaults=public_defaults) for v in value]
    if isinstance(value, tuple):
        return tuple(render_help_value(v, example_domain=example_domain, public_defaults=public_defaults) for v in value)
    if isinstance(value, dict):
        return {k: render_help_value(v, example_domain=example_domain, public_defaults=public_defaults)
                for k, v in value.items()}
    return value


def workflows_for(group, role, *, example_domain=None, public_defaults=False):
    if group in WORKFLOWS:
        return [{'task': render_help_text(task, example_domain=example_domain, public_defaults=public_defaults),
                 'command': render_help_text(command, example_domain=example_domain, public_defaults=public_defaults)}
                for task, command, roles in WORKFLOWS[group] if role in roles]
    # Every other group gets its first canonical example per public command.
    return [{'task': spec.rendered('summary', example_domain=example_domain, public_defaults=public_defaults),
             'command': examples[0]}
            for spec in REGISTRY if spec.path[0] == group and role in spec.roles and not spec.internal
            and (examples := examples_for(spec, example_domain=example_domain, public_defaults=public_defaults))]


def examples_for(spec: CommandSpec, role=None, *, example_domain=None, public_defaults=False) -> tuple:
    examples = EXAMPLES.get(spec.path, ())
    return tuple(
        render_help_text(example, example_domain=example_domain, public_defaults=public_defaults)
        for example in examples
    )


VALUE_OPTIONS = frozenset({'--instance', '--pid', '--profile', '--from', '--resolver', '--role', '--client-ref',
                           '--expect',
                           '--device', '--nonce', '--org-id', '--branch',
                           '--branch-prefix', '--parent', '--display-name', '--limit', '--project', '--task', '--evidence',
                           '--import', '--target', '--commit', '--only',
                           '--label', '--service', '--username', '--origin', '--login-url', '--auth-method',
                           '--idp-account', '--totp-auto', '--note', '--clear', '--to', '--expect-version',
                           '--payload', '--site', '--entry', '--field', '--successor', '--wait', '--sha256'})
VALUE_OPTIONS |= frozenset(option.split()[0] for option in OPTION_HELP if ' <' in option)


def option_takes_value(word: str) -> bool:
    return word in VALUE_OPTIONS


def positional_indexes(rest: list[str]) -> list[int]:
    """Where the positional words sit in `rest`, skipping option values."""
    out, skip = [], 0
    for i, word in enumerate(rest):
        if skip:
            skip -= 1
        elif word == '--':
            out.extend(range(i + 1, len(rest)))
            break
        elif option_takes_value(word):
            skip = 2 if word == '--decision-option' else 1
        elif not word.startswith('-'):
            out.append(i)
    return out


def positional_words(rest: list[str]) -> list[str]:
    """Public positional values, excluding option values, without importing parsers."""
    return [rest[i] for i in positional_indexes(rest)]


def _action_index(spec: CommandSpec) -> int:
    return 1 if spec.path in (('host', 'db'), ('link', 'access'), ('tasks', 'roles', 'lead')) else 0


def selected_action(spec: CommandSpec, rest: list[str]) -> str:
    """The ACTION argument for mixed leaves, without importing their parser."""
    if spec.path not in ACTION_HELP:
        return ''
    words = positional_words(rest)
    index = _action_index(spec)
    return words[index] if len(words) > index else ''


def reply_argv(rest):
    """The reply's TEXT is opaque. Only its own named flags before -- belong to the CLI."""
    flags, words = [], []
    for index, word in enumerate(rest):
        if word == '--':
            words.extend(rest[index + 1:])
            break
        (flags if word in ('--html', '--json', '--help', '-h', '--short') else words).append(word)
    # The existing command accepted the literal word --html as its only TEXT.
    if ('--' not in rest and len(words) == 1 and flags.count('--html') == 1
            and rest.index(words[0]) < rest.index('--html')):
        flags.remove('--html')
        words.append('--html')
    return flags, words


def split_gate(spec: CommandSpec, rest: list[str]) -> tuple[list, bool]:
    """(the command line without its gate, whether the gate was given).

    The gate is the word apply. An agent launch takes it immediately after the verb,
    because everything after PROJECT belongs to the launched tool; every other command
    takes it as its last positional word, after its own arguments, with options free to
    sit on either side. Only positional words count, so an option value that happens to
    read apply is left alone, and an ACTION whose own name is apply (network access ROLE
    apply) is the verb, not a gate. Where no action has that name, apply is the gate even
    in the action's place (secrets backup apply).
    """
    rest = list(rest)
    if spec.path == ('tasks', 'reply'):
        return rest, False  # The gate is never a reply argument.
    if spec.path in AGENT_LAUNCH:
        return (rest[1:], True) if rest[:1] == [GATE] else (rest, False)
    if spec.path == ('tasks', 'ask') and '--' in rest:
        return rest, False  # Everything after -- is part of this question's arguments.
    at = positional_indexes(rest)
    if not at or rest[at[-1]] != GATE:
        return rest, False
    if GATE in ACTION_HELP.get(spec.path, ()) and len(at) - 1 == _action_index(spec):
        return rest, False
    return rest[:at[-1]] + rest[at[-1] + 1:], True


STANDING_ROLE_PATHS = (('tasks', 'roles', 'director'), ('tasks', 'roles', 'lead'))
ADOPT_ROLE_TAB = 'adopt-this-tab'
START_READY_DRY_RUN_EFFECT = 'Preview eligible and excluded ready GitHub issues without modifying state.'
START_READY_ISSUE_EFFECT = 'Start one explicit eligible GitHub issue as the verified os lead.'
RESUME_STOPPED_DRY_RUN_EFFECT = 'Preview restartable, actionable, stale, and excluded stopped coordinators without modifying state.'
RESUME_STOPPED_OBJECTIVE_EFFECT = 'Resume one explicit stopped coordinator objective as the verified os lead.'
COORDINATORS_RESUME_ALL_DRY_RUN_EFFECT = 'Preview post-restart coordinator recovery (reused, launched, or held) without modifying state.'
COORDINATORS_RESUME_ALL_EFFECT = 'Resume every open coordinator after an Orca update or drain as the verified os lead.'
ROLES_TEMPORARY_VIEW_EFFECT = 'View active OS seat-route exceptions and Pod temporary rules without modifying state.'
ROLES_TEMPORARY_RECORD_EFFECT = 'Record one annotation-only exceptional seat route bound to an exact GitHub issue in protected OS state.'


def operation(spec: CommandSpec, rest: list[str], *, example_domain=None, public_defaults: bool = False) -> dict:
    """Public behavior for one invocation; no live host lookup or mutation."""
    action = selected_action(spec, rest)
    summary = spec.rendered('summary', example_domain=example_domain, public_defaults=public_defaults)
    if spec.path == ('host', 'update', 'apply') and '--check-only' in rest:
        return {'action': '', 'mutates': False, 'gated': False, 'json': False,
                'options': ('--check-only', '--tag <v0.6.N>'), 'effect': OPTION_HELP['--check-only']}
    if spec.path == ('tasks', 'afk'):
        action = next(iter(positional_words(rest)), 'status')
        options = {'on': ('--words <text>', '--json'),
                   'select': ('--card <id>', '--revision <reference>', '--window <id>', '--json')}
        effect = ('Record a verified standing lead or Director AFK selection for the exact --card, --revision and --window.'
                  if action == 'select' else summary)
        return {'action': action, 'mutates': action in ('on', 'off', 'select'), 'gated': False, 'json': True,
                'options': options.get(action, ('--json',)), 'effect': effect}
    if spec.path == ('tasks', 'start-ready'):
        for flag in ('--freeze-window', '--cleanup-window', '--release-window'):
            if any(token.partition('=')[0] == flag for token in rest):
                option = flag + ' <name>'
                return {'action': '', 'mutates': True, 'gated': False, 'json': False,
                        'options': (option,), 'effect': option_description(spec.path, option, public_defaults=public_defaults)}
        has_issue = any(token == '--issue' or token.startswith('--issue=') for token in rest)
        has_dry_run = '--dry-run' in rest
        if has_dry_run and not has_issue:
            return {'action': '', 'mutates': False, 'gated': False, 'json': False,
                    'options': ('--dry-run',), 'effect': START_READY_DRY_RUN_EFFECT}
        if has_issue and not has_dry_run:
            return {'action': '', 'mutates': True, 'gated': False, 'json': False,
                    'options': ('--issue <number>',), 'effect': START_READY_ISSUE_EFFECT}
        return {'action': '', 'mutates': True, 'gated': False, 'json': False,
                'options': HELP_OPTIONS[spec.path], 'effect': summary}
    if spec.path == ('tasks', 'resume-stopped'):
        has_obj = any(token == '--objective' or token.startswith('--objective=') for token in rest)
        has_dry_run = '--dry-run' in rest
        if has_dry_run and not has_obj:
            return {'action': '', 'mutates': False, 'gated': False, 'json': False,
                    'options': ('--dry-run',), 'effect': RESUME_STOPPED_DRY_RUN_EFFECT}
        if has_obj and not has_dry_run:
            return {'action': '', 'mutates': True, 'gated': False, 'json': False,
                    'options': ('--objective <id>',), 'effect': RESUME_STOPPED_OBJECTIVE_EFFECT}
        return {'action': '', 'mutates': True, 'gated': False, 'json': False,
                'options': HELP_OPTIONS[spec.path], 'effect': summary}
    if spec.path == ('tasks', 'coordinators', 'resume-all'):
        has_dry_run = '--dry-run' in rest
        if has_dry_run:
            return {'action': '', 'mutates': False, 'gated': False, 'json': True,
                    'options': HELP_OPTIONS[spec.path], 'effect': COORDINATORS_RESUME_ALL_DRY_RUN_EFFECT}
        return {'action': '', 'mutates': True, 'gated': False, 'json': True,
                'options': HELP_OPTIONS[spec.path], 'effect': COORDINATORS_RESUME_ALL_EFFECT}
    if spec.path == ('tasks', 'roles', 'temporary'):
        if '--record' in rest:
            return {'action': '', 'mutates': True, 'gated': False, 'json': True,
                    'options': HELP_OPTIONS[spec.path], 'effect': ROLES_TEMPORARY_RECORD_EFFECT}
        return {'action': '', 'mutates': False, 'gated': False, 'json': True,
                'options': ('--json',), 'effect': ROLES_TEMPORARY_VIEW_EFFECT}
    if spec.path == ('auth', 'login'):
        provider = next((word for word in positional_words(rest) if word in PROVIDER_HELP), '')
        options, effect = PROVIDER_HELP.get(provider, ((), summary))
        return {'action': provider, 'mutates': True, 'gated': True, 'json': False,
                'options': options, 'effect': effect}
    if spec.path in ACTION_HELP:
        # Without its optional action a command does what its summary says, behind its own gate (secrets backup).
        bare = not action and spec.apply and not spec.args[_action_index(spec)].required
        mutable, supports_json, options, effect = ACTION_HELP[spec.path].get(
            action, (bare, False, (), summary))
        if spec.path in STANDING_ROLE_PATHS and action == ADOPT_ROLE_TAB:
            return {'action': action, 'mutates': True, 'gated': False, 'json': supports_json,
                    'options': options, 'effect': effect}
        if spec.path == ('host', 'orca') and action == 'pair' and '--mobile' in rest:
            return {'action': action, 'mutates': True, 'gated': False, 'json': False,
                    'options': ('--mobile',), 'effect': 'Show Orca\'s native mobile QR without restarting.'}
        if spec.path == ('host', 'orca') and action == 'pair' and \
                (len([x for x in rest if not x.startswith('-')]) < 2 or 'desktop' in rest):
            mutable, options, effect = False, (), 'Read the current desktop pairing offer.'
        return {'action': action, 'mutates': mutable, 'gated': mutable, 'json': supports_json,
                'options': options, 'effect': effect}
    options = HELP_OPTIONS[spec.path]
    gated = spec.apply or spec.path in MUTATING_SIMPLE
    return {'action': '', 'mutates': gated or spec.mutating, 'gated': gated,
            'json': '--json' in options, 'options': options, 'effect': summary}
