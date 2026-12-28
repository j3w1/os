"""Claude's managed-agent question adapter; existing tasks ask owns cards and answer delivery."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys

from om_owner_requests import (
    AFK_TERMS_REQUIRED, ASK_QUESTION_REQUIRED, OWNER_HTML_TOKEN, REVISION_CONFLICT, markdown_to_owner_html,
    placeholder_question, text,
)

OPT_OUT = 'OM_OWNER_SESSION'
ENTRYPOINT = '/usr/local/lib/om/bin/om-agent-question-hook'
# The shell checks scope before starting Python: even a missing adapter leaves owner sessions alone.
# No tool input is ever interpolated into this fixed command.
COMMAND_MARKER = ': ce-dev-managed-question-hook; '
# Exact unmarked command shipped in 4.6.196. Keep this spelling for migration.
LEGACY_COMMAND = ('if [ "${CE_DEV_OWNER_SESSION:-}" = 1 ]; then exit 0; fi; '
                  'if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ "${CE_CONTEXT:-}" = coding ] '
                  '|| [ -n "${CE_AGENT_UNIT:-}" ]; then exec /usr/bin/python3 -I '
                  '/usr/local/lib/ce-dev/bin/ce-agent-question-hook; fi')
PREVIOUS_MARKER = ': ce-devbox-managed-question-hook; '
CURRENT_COMMAND = ('if [ "${OM_OWNER_SESSION:-}" = 1 ]; then exit 0; fi; '
                  'if [ -n "${ORCA_TERMINAL_HANDLE:-}" ] || [ "${OM_CONTEXT:-}" = coding ] '
                  '|| [ "${CE_CONTEXT:-}" = coding ] || [ -n "${OM_AGENT_UNIT:-}" ] '
                  '|| [ -n "${CE_AGENT_UNIT:-}" ]; then exec /usr/bin/python3 -I '
                  '/usr/local/lib/om/bin/om-agent-question-hook; fi')
COMMAND = COMMAND_MARKER + CURRENT_COMMAND
CODEX_MARKER = 'OS managed questions (#450): '
MAX_MAIL_EVENT = 8 * 1024 * 1024


def settings():
    return {'matcher': '^AskUserQuestion$', 'hooks': [
        {'type': 'command', 'command': COMMAND, 'timeout': 45, 'onFailure': 'block'}]}


def mail_settings():
    return {'matcher': '^Bash$', 'hooks': [
        {'type': 'command', 'command': COMMAND_MARKER + ': mail-check; '
         + CURRENT_COMMAND.replace(ENTRYPOINT, ENTRYPOINT + ' --mail-check'), 'timeout': 5}]}


def _shell_command_lines(command):
    """Exclude here-document data while keeping the header and any following commands."""
    pending = []
    for line in command.splitlines(keepends=True):
        if pending:
            delimiter, strip_tabs = pending[0]
            candidate = line.lstrip('\t') if strip_tabs else line
            if candidate.rstrip('\r\n') == delimiter:
                pending.pop(0)
            continue
        yield line
        if '<<' not in line:
            continue
        lexer = shlex.shlex(line, posix=False, punctuation_chars='|&;()<>')
        lexer.whitespace_split = True
        try:
            tokens = iter(lexer)
            for token in tokens:
                if token != '<<':
                    continue
                word = next(tokens, '')
                strip_tabs = word.startswith('-')
                if strip_tabs:
                    word = word[1:] or next(tokens, '')
                if word:
                    delimiter, = shlex.split(word)
                    pending.append((delimiter, strip_tabs))
        except ValueError:
            continue  # The full tokenizer handles a quoted argument spanning multiple lines.


def truncated_mail_check(command):
    """Recognize consuming Orca checks followed by common shell output limiters."""
    if 'orchestration' not in command or '|' not in command:
        return False
    program = ''.join(_shell_command_lines(command)).replace('\\\n', '')
    lexer = shlex.shlex(program, posix=True, punctuation_chars='|&;()<>\n')
    lexer.whitespace = ' \t\r'
    lexer.whitespace_split = True
    consuming = False
    words = []
    for token in [*lexer, '\n']:
        separator = re.fullmatch(r'[|&;()\n]+', token)
        if not separator:
            words.append(token)
            continue
        if words:
            while words and (words[0] in ('command', 'env', '!') or re.match(r'^\w+=', words[0])):
                words.pop(0)
            if words:
                executable, *args = words
                executable = os.path.basename(executable)
                if consuming and _mail_limiter(executable, args):
                    return True
                if executable in ('orca', 'orca-ide', 'orca-dev', '$ORCA_CLI_COMMAND', '${ORCA_CLI_COMMAND}'):
                    consuming |= (any(args[i:i + 2] == ['orchestration', 'check'] for i in range(len(args)))
                                  and not {'--peek', '--all', '--help', '-h'}.intersection(args))
        if token.strip() not in ('|', '|&'):
            consuming = False
        words = []
    return False


def _mail_limiter(executable, args):
    if executable in ('head', 'tail', 'cut'):
        return True
    if executable == 'sed':
        return any(arg in ('--quiet', '--silent') or re.match(r'^-[a-zA-Z]*n', arg) for arg in args)
    return executable in ('awk', 'gawk', 'mawk') and any(
        re.search(r'\b(?:F?NR|exit|substr)\b', arg) for arg in args)


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def managed(env):
    return env.get(OPT_OUT) != '1' and bool(env.get('ORCA_TERMINAL_HANDLE')
        or env.get('OM_CONTEXT') == 'coding' or env.get('CE_CONTEXT') == 'coding'
        or env.get('OM_AGENT_UNIT') or env.get('CE_AGENT_UNIT'))


def _literal_card_text(value):
    # Style the opening angle bracket, including for literal </code>, so the renderer
    # keeps the visible spelling and the format checker never treats it as markup.
    return OWNER_HTML_TOKEN.sub(lambda token: token[0].replace('<', '<code><</code>'), value)


def questions(data):
    session, call = text(data['session_id'], 200), text(data['tool_use_id'], 200)
    batch = data['tool_input']['questions']
    if not isinstance(batch, list) or not 1 <= len(batch) <= 4:
        raise ValueError('Question batch')
    result = []
    for index, question in enumerate(batch):
        prompt = text(question['question'])
        if placeholder_question(prompt):
            raise ValueError(ASK_QUESTION_REQUIRED)
        header = text(question['header'], 12)
        multiple = question.get('multiSelect', False)
        options = question['options']
        if type(multiple) is not bool or not isinstance(options, list) or not 2 <= len(options) <= 4:
            raise ValueError('Question options')
        labels = [text(option['label'], 100) for option in options]
        if len(set(labels)) != len(labels) or any(label != option['label'] for label, option in zip(labels, options)):
            raise ValueError('Question labels')
        descriptions = [label + ': ' + text(option['description']) for label, option in zip(labels, options)]
        legacy = '[' + header + ']\n' + prompt + '\n\n' + '\n'.join(descriptions)
        body = '<b>Owner question</b>\n\n<b>TL;DR</b> ' + (markdown_to_owner_html(prompt) or prompt)
        body += '\n\n[' + _literal_card_text(header) + ']\n\n' + '\n\n'.join(map(_literal_card_text, descriptions))
        if multiple:
            hint = 'Reply to the card with all selected labels; a button selects just that one option.'
            legacy += '\n' + hint
            body += '\n\n' + hint
        reference = 'claude-ask-' + hashlib.sha256(json.dumps([session, call, index]).encode()).hexdigest()[:24]
        result.append((reference, text(body), labels, legacy))
    return result


def deny(reason):
    print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
        'permissionDecision': 'deny', 'permissionDecisionReason': reason}}))
    return 0


def ask_argv(reference, question, options, *, html=True):
    return ['/usr/local/bin/omctl', 'tasks', 'ask', reference, question, '--revision', '1',
            *['--option=' + option for option in options], '--recommend', '1', '--json',
            *(['--html'] if html else [])]


def mail_main():
    if not managed(os.environ):
        return 0
    try:
        raw = sys.stdin.read(MAX_MAIL_EVENT + 1)
        if len(raw) > MAX_MAIL_EVENT:
            return 0
        data = json.loads(raw, object_pairs_hook=unique)
        if (data['hook_event_name'] == 'PreToolUse' and data['tool_name'] == 'Bash'
                and truncated_mail_check(data['tool_input']['command'])):
            return deny('A consuming Orca check marks the whole batch read. Write its output to a file '
                        'and read the whole file.')
    except (ValueError, TypeError, KeyError):
        pass  # Bash owns validation of unrelated or incomplete commands.
    return 0


def main():
    if not managed(os.environ):
        return 0
    try:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            raise ValueError('Oversize hook input')
        data = json.loads(raw, object_pairs_hook=unique)
        if data['hook_event_name'] != 'PreToolUse' or data['tool_name'] != 'AskUserQuestion':
            return 0
        if not os.environ.get('ORCA_TERMINAL_HANDLE'):
            return deny('The in-tab question is blocked. Outside Orca, a CE agent cannot send a Telegram card. '
                        'Put the question and options in your final result to your caller; never invent an Orca sender.')
        batch = [(reference, ask_argv(reference, question, options), ask_argv(reference, legacy, options, html=False))
                 for reference, question, options, legacy in questions(data)]
        for _, argv, legacy_argv in batch:  # Verify every command before the first card.
            for argument in (*argv, *legacy_argv):
                argument.encode('utf-8')  # Reject lone surrogates even where the OS encoding can preserve them.
                os.fsencode(argument)
    except (ValueError, KeyError, TypeError):
        return deny('No cards admitted: invalid or oversized nonsecret question payload. '
                    'The in-tab question is blocked. Recast it within tasks ask limits; do not ask in the tab.')
    notes = ['The in-tab question is blocked.']
    for index, (reference, argv, legacy_argv) in enumerate(batch):
        rejection = None
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=8)
            if result.returncode == 2 and not result.stdout.strip():
                rejection = 'draft format or arguments'
                raise ValueError('Draft refused before admission')
            receipt = json.loads(result.stdout, object_pairs_hook=unique)
            if result.returncode != 0 and isinstance(receipt, dict) and receipt.get('message') == REVISION_CONFLICT:
                # Reuse the old envelope only on an exact revision collision. The CLI applies its
                # historical retry gate to the old plain shape, making a fresh send impossible.
                result = subprocess.run(legacy_argv, capture_output=True, text=True, timeout=8)
                receipt = json.loads(result.stdout, object_pairs_hook=unique)
            if not isinstance(receipt, dict):
                raise ValueError('Not a receipt')
            if (result.returncode != 0 and receipt.get('ok') is False
                    and receipt.get('error') in ('owner_request', 'owner_request_unavailable')):
                rejection = AFK_TERMS_REQUIRED if receipt.get('message') == AFK_TERMS_REQUIRED else receipt['error']
            row = receipt['request']
            if not isinstance(row, dict):
                raise ValueError('Not a request receipt')
            if receipt.get('ok') is True and row.get('state') in ('closed', 'superseded', 'expired'):
                rejection = 'request state: ' + row['state']
            if (result.returncode != 0 or receipt.get('ok') is not True or receipt.get('accepted') is not True
                    or not re.fullmatch(r'oq-[0-9a-f]{24}', row['id'])
                    or row.get('state') not in ('open', 'answered', 'unknown', 'delivered')):
                raise ValueError('No current admission receipt')
        except (Exception, KeyboardInterrupt):
            if rejection == 'owner_request_unavailable':
                notes.append('OS question admission is unavailable for ' + reference + ' (revision 1). '
                             'Check omctl tasks needs-you --json. Once administration and the same Orca Run '
                             'can be verified, retry with the same reference and revision using the command below.')
            elif rejection == AFK_TERMS_REQUIRED:
                notes.append(AFK_TERMS_REQUIRED + ' Add both flags to the command below for ' + reference + '.')
            elif rejection:
                notes.append('OS has no current admission (' + rejection + ') for ' + reference + ' (revision 1). '
                             'Do not retry unchanged or increase the revision to bypass the rejection. '
                             'Check omctl tasks needs-you --json and report the rejection to your caller for resolution.')
            else:
                notes.append('Admission unconfirmed for ' + reference + ' (revision 1). '
                             'Check omctl tasks needs-you --json; retry with the same reference and revision '
                             'using the exact command below. Do not generate a new reference or assume an answer.')
            if index + 1 < len(batch):
                notes.append('Not attempted: ' + ', '.join(item[0] + ' (revision 1)' for item in batch[index + 1:]) + '.')
            for pending_reference, pending_argv, _ in batch[index:]:
                command = shlex.join(pending_argv)
                fence = '`' * max(3, 1 + max((len(backticks) for backticks in re.findall(r'`+', command)), default=0))
                notes.append('\nExact card command for ' + pending_reference + ' (after resolving any rejection):\n'
                             + fence + 'sh\n' + command + '\n' + fence + '\n')
            break
        notes.append('Recorded ' + row['id'] + ' for ' + reference + ' (revision 1).')
    notes.append('Admission is separate from Telegram delivery; inspect tasks needs-you for delivery status. '
                 'Answers arrive as Orca mail to the asking Run. Read the exact answer before using the '
                 'acknowledgment command supplied by that mail. End your turn while waiting; do not poll or ask in the tab.')
    return deny(' '.join(notes))
