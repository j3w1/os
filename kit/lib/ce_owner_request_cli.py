"""Owner question ingress CLI; retirement requires the SSH owner principal."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

from ce_owner_requests import (
    APPEND_CARD_MISMATCH, ASK_OPTIONS_REQUIRED, ASK_QUESTION_REQUIRED, IDENT, LOGIN_GUIDANCE, PHONE_START_SECONDS,
    AFK_OPTION_TYPES, POD_AFK_EXCLUSIONS, PRIOR_ANSWER_EXIT_CODE, REPLY_CONFLICT,
    REVISION_CONFLICT, SIGN_IN_REQUEST, SOCKET, Refused, _pod_card_binding, authored_option_fixes, card_format_fixes,
    decision_option_fixes, has_recommended_mark, markdown_to_owner_html, normalize_option, option_identity,
    owner_html_markdown_bold, owner_text_style_warnings, placeholder_question, plain_owner_html_fix,
    render_owner_html, text, validate_authored_options, validate_decision_options,
)
from ce_phone_cards import FOLD_START_OPTIONS, FOLD_START_PROMPTS, FOLD_START_REFERENCE
from ce_pod_reads import NAME as POD_OBJECTIVE, RUN as POD_RUN, loads as pod_loads, valid_status_decisions
from ce_redact import credential_literals
from ce_telegram_relay import exchange
from ce_work.parts import (MAX_PARTS, add_part_arguments, part_credential_literals, part_texts, validate_card_size,
                           validate_part, validate_parts)

_normalize_option = normalize_option


REVIEW_CAP_CARD_MAX_CHARS = 900
_REVIEW_CAP_MANUAL_WARNING = (
    'pod_card not bound: this review-cap recommendation cannot be AFK-delegated; this card stays manual'
)
_AFK_UNTYPED_WARNING = 'This card has no AFK types, so AFK cannot answer it and it waits for j3w1. To type it, '
_REPLACED_CARD = {
    'sent': 'That card had been sent, and j3w1 can no longer answer it.',
    'not_sent': 'That card had not been sent, so it never reached j3w1 as a Telegram card. If you still need '
                'its question, ask it again under its own reference.',
    'unknown': 'Whether that card had been sent is not known. j3w1 can no longer answer it.',
}
_REVIEW_CAP_OPTION_TYPES = {
    'Fix this one point and ship': 'progress',
    'Ship with a known limit': 'owner',
    'Split and retry': 'progress',
    'One more round': 'progress',
    'Park': 'park',
}
_REVIEW_CAP_OPTION_MEANINGS = {
    'Fix this one point and ship': 'fix the one remaining point, then ship through the usual gates.',
    'Split and retry': 'split into smaller slices and retry.',
    'One more round': 'run one more review round on this branch.',
    'Park': 'stop work on this branch for now.',
}


def _caller_run_for_handle(handle: str):
    orca_cli = os.environ.get('ORCA_CLI_COMMAND') or 'orca'
    try:
        result = subprocess.run(
            [orca_cli, 'orchestration', 'run-current', '--environment', 'local', '--full', '--json'],
            check=True, capture_output=True, text=True, timeout=15,
        )
        payload = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return False
    if not isinstance(payload, dict) or payload.get('ok') is not True:
        return False
    res = payload.get('result')
    if not isinstance(res, dict) or 'run' not in res:
        return False
    run = res['run']
    if run is None:
        return None
    if not isinstance(run, dict):
        return False
    if run.get('coordinator_handle') != handle:
        return None
    run_id = run.get('id')
    return run_id if isinstance(run_id, str) and POD_RUN.fullmatch(run_id) else False


def _require_pod_job_holder(status, *, kind: str) -> None:
    handle = os.environ.get('ORCA_TERMINAL_HANDLE')
    if not handle:
        return
    objective = status.get('objective') if isinstance(status, dict) else None
    label = objective if isinstance(objective, str) and objective else 'this objective'
    valid_open = isinstance(status, dict) and status.get('state') == 'open'
    job_run = status.get('run') if valid_open else None
    if not isinstance(job_run, str) or not POD_RUN.fullmatch(job_run):
        raise Refused(
            f"Could not read an open job Run from Pod status for {label}; no {kind} card was saved or sent. "
            'Confirm the objective is open with a recorded Run and ask from its coordinator seat.'
        )
    caller_run = _caller_run_for_handle(handle)
    if caller_run is False:
        raise Refused(
            f"Could not read this seat's current Orca Run for {label}; no {kind} card was saved or sent. "
            f"Ask from the job's coordinator seat holding {job_run}."
        )
    if caller_run != job_run:
        held = caller_run or 'no Run'
        raise Refused(
            f"Ask {kind} for {label} from its coordinator seat holding {job_run} "
            f'(this seat holds {held}); mail that coordinator to run omctl tasks ask. '
            'Nothing was saved or sent.'
        )


def _short_words(value: str, limit: int = 36) -> str:
    """Trim a title to whole words within limit characters without cutting mid-word."""
    cleaned = ' '.join(value.split()).strip()
    if ':' in cleaned:
        before_colon = cleaned.split(':', 1)[0].strip()
        if 0 < len(before_colon) <= limit:
            return before_colon
    if len(cleaned) <= limit:
        return cleaned
    words = []
    total = 0
    for word in cleaned.split():
        added = len(word) + (1 if words else 0)
        if words and total + added > limit:
            break
        if not words and len(word) > limit:
            return word
        words.append(word)
        total += added
    return ' '.join(words)


def _bracket_name(title: str) -> str:
    """Words from an issue title that can stand inside '#N (...)', or '' when it has none.

    The card check allows no brackets or further bare issue numbers inside that name.
    """
    title = re.sub(r'^\s*\w+\([^()]*\)!?:', '', title)     # fix(ui): what it does -> what it does
    title = re.sub(r'\(|\)(?=\w)', ' ', title).replace(')', '')
    title = re.sub(r'(?<![\w#&])#(?=\d+\b)', '', title)
    short = _short_words(title)
    return short if re.search(r'\w', short) else ''


def _review_cap_subject(status: dict) -> str:
    source = status.get('source') if isinstance(status.get('source'), str) else ''
    objective = status.get('objective') if isinstance(status.get('objective'), str) else ''
    match = re.search(r'#(\d+)(?:\s+(.+))?', source.strip())
    if match:
        number = match.group(1)
        title = (match.group(2) or '').strip()
        short = _bracket_name(title) or objective.strip() or f'issue-{number}'
        return f'#{number} ({short})'
    obj_match = re.fullmatch(r'issue-(\d+)', objective.strip())
    if obj_match:
        number = obj_match.group(1)
        return f'#{number} ({objective.strip()})'
    if objective.strip():
        return _short_words(objective.strip())
    return 'This review'


def _failed_times_label(failed: int) -> str:
    if failed == 1:
        return 'once'
    if failed == 2:
        return 'twice'
    return f'{failed} times'


def _review_cap_failed_reviews(status: dict) -> list[str] | None:
    pending = status.get('pending_decisions')
    if isinstance(pending, list):
        for item in pending:
            if isinstance(item, dict) and item.get('kind') == 'review_cap':
                failures = item.get('failed_reviews')
                if (isinstance(failures, list) and failures
                        and all(isinstance(ref, str) and ref.strip() for ref in failures)):
                    return sorted(set(failures))
    return None


def _review_cap_unbound_warning(status: dict) -> str:
    rounds = status.get('review_rounds') if isinstance(status.get('review_rounds'), dict) else {}
    rescope, automatic = (type(rounds.get(key)) is int and rounds[key] > 0
                          for key in ('rescope_left', 'auto_round_left'))
    if rescope or automatic:
        available = ['a rescope'] * rescope + ['an automatic review round'] * automatic
        steps = ['for a risk-free fix run `pod record --auto-round --why "WHY"` (no card needed)'] * automatic
        if rescope:
            steps.append('if something can honestly be cut, run `pod record --scope "WHAT WAS CUT"` (no card needed)')
        # Pod refuses --nothing-to-cut while its automatic round is still available; when both are left,
        # the job's own coordinator gives up the automatic round first, then the re-scope.
        if automatic and rescope:
            steps.append('when a risk or the risk-path check forbids the automatic round and nothing can be cut, '
                         "the job's own coordinator runs `pod record --auto-round-not-allowed \"WHY\"`, "
                         'then `pod record --nothing-to-cut "WHY"`, then sends the same card with the next --revision')
        elif automatic:
            steps.append('when a risk or the risk-path check forbids the automatic round, '
                         "the job's own coordinator runs `pod record --auto-round-not-allowed \"WHY\"`, "
                         'then sends the same card with the next --revision')
        else:
            steps.append('if not, run `pod record --nothing-to-cut "WHY"`, then send the same card with the next --revision')
        return (f"pod_card not bound: Pod reports {' and '.join(available)} available; this card stays manual. "
                f"Next: {'; '.join(steps)}.")
    return 'pod_card not bound: Pod reported no pending review_cap decision with failed_reviews; this card stays manual'


def review_cap_card(status, reason, recommendation, *, plain_summary, known_limit, second_cap, no_split,
                    allow_historical=False):
    if isinstance(status, dict) and not valid_status_decisions(status):
        raise Refused('Pod objective status contains malformed decision fields.')
    rounds = status.get('review_rounds', {}) if isinstance(status, dict) else {}
    failed, cap = (rounds.get('failed'), rounds.get('cap')) if isinstance(rounds, dict) else (None, None)
    if type(failed) is not int or type(cap) is not int or cap < 1:
        raise Refused('Pod status did not report the review cap.')
    if status.get('state') != 'open' or failed < cap:
        raise Refused('A review-cap card requires an open Pod objective at its review cap.')

    findings = status.get('open_required_findings', [])
    if not isinstance(findings, list) or any(not isinstance(item, str) for item in findings):
        raise Refused('Pod status did not report readable required findings.')
    if not findings:
        raise Refused('Pod reports no open required findings for this review-cap card.')
    for finding in findings:
        match = re.fullmatch(r'((a[0-9]+)\.[0-9]+) (?:\(basis: [^)]*\) )?([^\n]+)', finding)
        if match is None:
            raise Refused('Pod status did not report readable required findings.')

    if plain_summary is None or not isinstance(plain_summary, str) or not plain_summary.strip():
        raise Refused('Provide --plain-summary with 2–4 short plain lines on what is wrong (no file paths).')
    summary_checked = text(plain_summary, 600)
    summary_lines = [line.strip() for line in summary_checked.splitlines() if line.strip()]
    if not 1 <= len(summary_lines) <= 4:
        raise Refused('Provide --plain-summary with 2–4 short plain lines (at most 4 lines).')

    options = []
    narrow = len(findings) == 1
    if narrow:
        options.append('Fix this one point and ship')
    limit_text = None
    if known_limit is not None:
        limit_text = text(known_limit, 240)
        options.append('Ship with a known limit')
    if not no_split:
        options.append('Split and retry')
    if not narrow:
        options.append('One more round')
    options.append('Park')

    repeated = second_cap or failed > cap
    if narrow or (repeated and recommendation is None):
        automatic = 'Fix this one point and ship' if narrow else 'Park' if no_split else 'Split and retry'
        number = str(options.index(automatic) + 1)
        if recommendation is not None and recommendation != number:
            raise Refused('The review-cap case determines the recommended option.')
        recommendation = number
    elif reason is None or recommendation is None:
        raise Refused('Give the reason as QUESTION and mark a generated choice with --recommend N.')
    elif not re.fullmatch(r'[1-9][0-9]{0,9}', str(recommendation)) or not 1 <= int(recommendation) <= len(options):
        raise Refused('--recommend must name an offered option (one-based: 1 is the first).')
    elif repeated and options[int(recommendation) - 1] not in ('Split and retry', 'One more round'):
        raise Refused('At a repeated cap, recommend only Split and retry or One more round.')

    rec_index = int(recommendation) - 1
    option_lines = []
    for idx, option in enumerate(options):
        meaning = (f'ship now and waive: {limit_text}' if option == 'Ship with a known limit'
                   else _REVIEW_CAP_OPTION_MEANINGS[option])
        rec_tag = ' (Recommended)' if idx == rec_index else ''
        option_lines.append(f'- {option}{rec_tag} — {meaning}')

    subject = _review_cap_subject(status)
    sections = [
        f'Review decision\n{subject}: review failed {_failed_times_label(failed)}; how to continue?',
        '\n'.join(summary_lines),
    ]
    if reason is not None:
        sections.append(text(reason, 240))
    sections.append('\n'.join(option_lines))
    sections.append('Full findings with paths are on the Workboard.')

    legacy = text('\n\n'.join(sections))
    body = text('\n\n'.join((
        '**Review decision**',
        f'**TL;DR** {subject}: review failed {_failed_times_label(failed)}; how to continue?',
        '\n'.join(summary_lines),
        *([text(reason, 240)] if reason is not None else []),
        *([f'Known limit: {limit_text}'] if limit_text else []),
        'Full findings with paths are on the Workboard.',
    )))
    if len(body) > REVIEW_CAP_CARD_MAX_CHARS and not (
            allow_historical and len(legacy.partition('\n')[2]) <= REVIEW_CAP_CARD_MAX_CHARS):
        raise Refused(
            f'Review-cap card is {len(body)} characters (limit {REVIEW_CAP_CARD_MAX_CHARS}); '
            'shorten --plain-summary so nothing is cut.'
        )
    return body, options, recommendation, legacy


def check_ask_draft(parsed, *, source, options, recommended, phone_start, explicit_html, pod_card_warning=None,
                    afk_warning=None):
    fixes = []
    visible, wire = None, None
    allow_blockquote = explicit_html and parsed.append_options is None
    if not explicit_html and (fix := plain_owner_html_fix(source)):
        fixes.append(fix)
    try:
        question = text(parsed.question)
        wire, visible = (render_owner_html(question, allow_blockquote=allow_blockquote)
                         if parsed.html else (None, question))
    except Refused as error:
        fixes.append(f'Question: {error}')
    if SIGN_IN_REQUEST.search(source.strip()) or SIGN_IN_REQUEST.search(visible or ''):
        fixes.append(LOGIN_GUIDANCE)
    elif visible is not None and placeholder_question(visible):
        fixes.append(ASK_QUESTION_REQUIRED)
    if len(options) == 1:
        fixes.append('A single --option is not a choice. Add the other choice.')
    elif not 2 <= len(options) <= 4:
        fixes.append(ASK_OPTIONS_REQUIRED)
    if recommended is None and not phone_start:
        fixes.append('Name a recommended option with --recommend N (one-based: 1 is the first).')
    elif recommended is not None and not 0 <= recommended < len(options):
        fixes.append('--recommend must name an offered option (one-based: 1 is the first).')
    seen = set()
    for number, option in enumerate(options, 1):
        try:
            checked = text(option, len(option))
        except Refused as error:
            fixes.append(f'Option {number}: {error}')
            continue
        fixes.extend(authored_option_fixes(checked, number))
        identity = option_identity(checked)
        if identity in seen:
            fixes.append(f'Option {number} must be distinct from the preceding choices.')
        seen.add(identity)
    if parsed.decision_option:
        labels = [label for label, _ in parsed.decision_option]
        for number, label in enumerate(labels, 1):
            if label != 'Recommended' and has_recommended_mark(label):
                fixes.append(f'Decision label {number} must not include ★ or a Recommended mark. '
                             'Use --recommend N to mark the recommended option once.')
        fixes.extend(decision_option_fixes(options, labels, recommended, parsed.exact_first))
    parts = []
    if len(parsed.parts or []) > MAX_PARTS:
        fixes.append(f'Card parts must be 1 to {MAX_PARTS} typed parts (instruction, command or prompt).')
    for number, part in enumerate(parsed.parts or [], 1):
        try:
            parts.append(validate_part(part))
        except Refused as error:
            fixes.append(f'Part {number}: {error}')
            parts.append(None)
    if visible is not None and parts and all(parts):
        try:
            validate_card_size(visible, parts)
        except Refused as error:
            fixes.append(str(error))
    fixes.extend(card_format_fixes(parsed.question, visible, wire, options, parts,
                                  append=parsed.append_options is not None, phone_start=phone_start,
                                  allow_blockquote=allow_blockquote))
    if (visible is not None and parsed.append_options is None and explicit_html
            and owner_html_markdown_bold(parsed.question, include_incomplete=True,
                                         allow_blockquote=allow_blockquote)):
        bold_fix = 'Use <b>...</b> instead of Markdown ** or __ in --html.'
        if bold_fix not in fixes:
            fixes.append(bold_fix)
    warnings = owner_text_style_warnings(visible)
    for warning in warnings:
        print('Telegram style: ' + warning + ' (docs/agents/HERMES.md#telegram-text-standard).', file=sys.stderr)
    if pod_card_warning:
        print(pod_card_warning, file=sys.stderr)
    from ce_coordinator_launch import route_switch_card_check

    switch = (route_switch_card_check(parsed.reference, parsed.question, options, has_parts=bool(parts))
              if visible is not None else None)
    if switch:
        for route, answers in switch.items():
            print(f'Route switch: {route} is approved by the answer ' + ' or '.join(answers) + '.', file=sys.stderr)
    elif switch is not None:
        print('Route switch: no answer on this card would pass resume --route --owner-card. Name the route as '
              'AGENT/MODEL/EFFORT and put nothing after that sentence (docs/run/ADMIN.md#route-switch-card).', file=sys.stderr)
    if parsed.json:
        payload = {'ok': not fixes, 'checked': True, 'fixes': fixes, 'owner_text_warnings': warnings,
                   **({'afk_warning': afk_warning} if afk_warning else {})}
        if switch is not None:
            payload['route_switch'] = switch
        if pod_card_warning:
            payload['pod_card_warning'] = pod_card_warning
        print(json.dumps(payload, ensure_ascii=False))
    elif fixes:
        for fix in fixes:
            print(f'omctl tasks ask refused: {fix}', file=sys.stderr)
    else:
        print('Telegram card format check passed.')
        if afk_warning:
            print(afk_warning)
    return 1 if fixes else 0


def main(args=None):
    parser = argparse.ArgumentParser(prog='omctl tasks')
    commands = parser.add_subparsers(dest='command', required=True)
    ask = commands.add_parser('ask', allow_abbrev=False)
    ask.add_argument('reference')
    ask.add_argument('question', nargs='?')
    ask.add_argument('--kind', choices=('review-cap', 'pod-scope'))
    ask.add_argument('--option-types')
    ask.add_argument('--afk-exclusions')
    ask.add_argument('--plain-summary')
    ask.add_argument('--known-limit')
    ask.add_argument('--second-cap', action='store_true')
    ask.add_argument('--no-split', action='store_true')
    ask.add_argument('--option', action='append', default=[])
    ask.add_argument('--decision-option', action='append', nargs=2, metavar=('LABEL', 'TEXT'), default=[])
    ask.add_argument('--exact-first', action='store_true')
    ask.add_argument('--recommend')
    ask.add_argument('--revision', default='1')
    ask.add_argument('--append-options', metavar='TAP_UPDATE')
    ask.add_argument('--expires-in')
    ask.add_argument('--html', action='store_true')
    add_part_arguments(ask)
    ask.add_argument('--readback', action='store_true')
    ask.add_argument('--check', action='store_true')
    ask.add_argument('--new-question', action='store_true')
    ask.add_argument('--json', action='store_true')
    show = commands.add_parser('show-request')
    show.add_argument('id', metavar='REQUEST')
    show.add_argument('--json', action='store_true')
    for read in ('needs-you', 'status'):
        commands.add_parser(read).add_argument('--json', action='store_true')
    close = commands.add_parser('resolve-request')
    close.add_argument('id')
    close.add_argument('--takeover', action='store_true')
    close.add_argument('--reason')
    close.add_argument('--json', action='store_true')
    retire = commands.add_parser('retire-request')
    retire.add_argument('action', choices=('plan', 'show', 'apply'))
    retire.add_argument('id', nargs='?')
    retire.add_argument('--notices', action='store_true')
    retire.add_argument('--expect')
    retire.add_argument('--json', action='store_true')
    ack = commands.add_parser('acknowledge-request')
    ack.add_argument('id')
    ack.add_argument('retry_id')
    ack.add_argument('--json', action='store_true')
    response = commands.add_parser('reply')
    response.add_argument('id', metavar='REQUEST')
    response.add_argument('text', metavar='TEXT')
    response.add_argument('--html', action='store_true')
    response.add_argument('--json', action='store_true')
    afk = commands.add_parser('afk')
    afk.add_argument('action', nargs='?', default='status', choices=('status', 'on', 'off', 'select'))
    afk.add_argument('--words')
    afk.add_argument('--card')
    afk.add_argument('--revision')
    afk.add_argument('--window')
    afk.add_argument('--json', action='store_true')
    args = list(sys.argv[1:] if args is None else args)
    if args[:1] == ['reply']:
        from ce_dev.registry import reply_argv

        flags, words = reply_argv(args[1:])
        args = ['reply', *flags, '--', *words]
    parsed = parser.parse_args(args)
    if parsed.command == 'retire-request':
        if bool(parsed.id) == parsed.notices or parsed.notices and parsed.action == 'show':
            parser.error('Name one REQUEST, or use --notices with plan or apply.')
        return retirement_main(parsed)
    legacy_review = None
    pod_card = None
    pod_card_warning = None
    option_types = None
    if parsed.command == 'ask':
        if parsed.option_types is not None:
            option_types = parsed.option_types.split(',')
            if parsed.kind == 'review-cap':
                parser.error('Review-cap mode types its own options; pass only --afk-exclusions.')
            if parsed.afk_exclusions is None or not set(option_types) <= set(AFK_OPTION_TYPES):
                parser.error('--option-types needs --afk-exclusions and one comma-separated type per option: '
                             + ', '.join(AFK_OPTION_TYPES) + '.')
        if parsed.afk_exclusions is not None:
            if (parsed.kind is None and option_types is None or parsed.readback
                    or parsed.append_options is not None):
                parser.error('--afk-exclusions requires a new question with --option-types, or a review-cap or '
                             'pod-scope question.')
            excluded = [] if parsed.afk_exclusions == 'none' else parsed.afk_exclusions.split(',')
            if not set(excluded) <= POD_AFK_EXCLUSIONS:
                parser.error('Choose none or a comma-separated list of ' + ', '.join(sorted(POD_AFK_EXCLUSIONS)) + '.')
        if parsed.afk_exclusions is not None and parsed.kind is not None:
            try:
                pod_card = pod_loads(subprocess.run(['pod', 'status', '--local', '--json'], check=True,
                                                  capture_output=True, text=True, timeout=15).stdout)
                if (not isinstance(pod_card, dict) or pod_card.get('state') != 'open'
                        or not isinstance(pod_card.get('objective'), str)
                        or not POD_OBJECTIVE.fullmatch(pod_card['objective'])):
                    raise ValueError('No open objective.')
            except (OSError, subprocess.SubprocessError, ValueError):
                parser.error('Could not read the open Pod objective for AFK binding.')
        if parsed.check and parsed.readback:
            parser.error('--check requires a draft question and cannot be combined with --readback.')
        if parsed.kind == 'review-cap':
            if (parsed.option or parsed.decision_option or parsed.exact_first or parsed.append_options is not None
                    or parsed.readback or parsed.html):
                parser.error('Review-cap mode builds its own question and options from Pod status.')
            try:
                status = pod_card
                if status is None:
                    result = subprocess.run(['pod', 'status', '--local', '--json'], check=True,
                                            capture_output=True, text=True, timeout=15)
                    status = pod_loads(result.stdout)
                _require_pod_job_holder(status, kind='review-cap')
                parsed.question, parsed.option, parsed.recommend, legacy_review = review_cap_card(
                    status, parsed.question, parsed.recommend,
                    plain_summary=parsed.plain_summary, known_limit=parsed.known_limit,
                    second_cap=parsed.second_cap, no_split=parsed.no_split, allow_historical=not parsed.check,
                )
            except Refused as error:
                parser.error(str(error))
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
                parser.error('Could not read Pod review status in this worktree.')
        elif parsed.plain_summary is not None or parsed.known_limit is not None or parsed.second_cap or parsed.no_split:
            parser.error('--plain-summary, --known-limit, --second-cap and --no-split require --kind review-cap.')
        elif parsed.question is None:
            parser.error('The following arguments are required: question')
        if parsed.kind == 'pod-scope':
            try:
                status = pod_card
                if status is None and os.environ.get('ORCA_TERMINAL_HANDLE'):
                    result = subprocess.run(['pod', 'status', '--local', '--json'], check=True,
                                            capture_output=True, text=True, timeout=15)
                    status = pod_loads(result.stdout)
                if status is not None:
                    _require_pod_job_holder(status, kind='pod-scope')
            except Refused as error:
                parser.error(str(error))
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
                parser.error('Could not read Pod status in this worktree.')
    literal = None
    bold_readback_only = False
    format_refusal = None
    review_size = len(parsed.question) if legacy_review else 0
    explicit_html = getattr(parsed, 'html', False)
    if parsed.command in ('ask', 'reply') and not parsed.html:
        # Telegram does not render Markdown. Keep the converted form for exact historical retries too.
        field = 'question' if parsed.command == 'ask' else 'text'
        converted = markdown_to_owner_html(getattr(parsed, field))
        if converted is not None:
            literal = getattr(parsed, field)
            setattr(parsed, field, converted)
            parsed.html = True
    if parsed.command == 'show-request':
        if not IDENT.fullmatch(parsed.id):
            parser.error('show-request requires an exact oq- request ID.')
        req = {'v': 1, 'op': 'owner.read', 'id': parsed.id}
    elif parsed.command == 'ask':
        append_tap = None
        if parsed.append_options is not None:
            if not re.fullmatch(r'[1-9][0-9]{0,18}', parsed.append_options):
                parser.error('--append-options requires a positive Telegram update ID.')
            append_tap = int(parsed.append_options)
        recommended = None
        if parsed.recommend is not None:
            if not re.fullmatch(r'[1-9][0-9]{0,9}', parsed.recommend):
                parser.error('--recommend must name an offered option (one-based: 1 is the first).')
            recommended = int(parsed.recommend) - 1
        expires_in = None
        if parsed.expires_in is not None:
            if not re.fullmatch(r'[1-9][0-9]{0,9}', parsed.expires_in):
                parser.error('--expires-in must be a positive integer number of seconds.')
            expires_in = int(parsed.expires_in)
        decision = parsed.decision_option
        raw_parts = parsed.parts or []
        if append_tap is not None:
            if decision or parsed.exact_first:
                parser.error('Use --option (without --decision-option or --exact-first) with --append-options.')
            if parsed.readback:
                parser.error('--append-options cannot be combined with --readback.')
            if expires_in is not None:
                parser.error('--append-options cannot change --expires-in on an existing card.')
            if raw_parts:
                parser.error('--append-options cannot change parts on an existing card.')
            if parsed.new_question:
                parser.error('--append-options cannot be combined with --new-question.')
        if decision and (parsed.option or parsed.readback):
            parser.error('Use --decision-option without --option or --readback.')
        if parsed.exact_first and not decision:
            parser.error('--exact-first requires --decision-option.')
        options = [option for _, option in decision] if decision else parsed.option
        if parsed.readback and (parsed.option or raw_parts or parsed.new_question):
            parser.error('--readback is for an existing request with no options or parts.')
        source = parsed.question if literal is None else literal
        raw_part_strings = [v for part in raw_parts for v in part.values() if isinstance(v, str)]
        if (any(isinstance(v, str) and credential_literals(v)
                for v in (parsed.reference, str(parsed.revision), source, parsed.question,
                          *options, *(label for label, _ in decision)))
                or part_credential_literals(raw_part_strings)):
            parser.error('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
        phone_start = (
            append_tap is None and not decision and not explicit_html and not parsed.html and recommended is None
            and not raw_parts and not parsed.readback
            and parsed.reference == FOLD_START_REFERENCE
            and parsed.question in FOLD_START_PROMPTS
            and tuple(options) == FOLD_START_OPTIONS
            and expires_in == PHONE_START_SECONDS
            and re.fullmatch(r'[0-9a-f]{32}', str(parsed.revision)) is not None
        )
        if parsed.kind == 'review-cap' and pod_card is not None:
            option_types = [_REVIEW_CAP_OPTION_TYPES[option] for option in options]
        if option_types is not None and (len(option_types) != len(options) or recommended is None):
            parser.error('Give --option-types one type per --option, in order, with --recommend N.')
        afk_flags = '--afk-exclusions' if parsed.kind == 'review-cap' else '--option-types and --afk-exclusions'
        afk_warning = (_AFK_UNTYPED_WARNING + 'add ' + afk_flags + '.' if option_types is None and append_tap is None
                       and not (parsed.readback or phone_start) else None)
        binding = None
        if pod_card is not None:
            binding = {'objective': pod_card['objective'], 'kind': 'scope' if parsed.kind == 'pod-scope'
                       else 'review-cap', 'excluded': excluded}
            if binding['kind'] == 'review-cap':
                failures = _review_cap_failed_reviews(pod_card)
                if failures is not None:
                    binding['failed_reviews'] = failures
                else:
                    pod_card_warning = _review_cap_unbound_warning(pod_card)
        if parsed.check:
            if (parsed.kind == 'review-cap' and binding is not None and pod_card_warning is None
                    and not _pod_card_binding(binding, options, recommended, option_types)):
                pod_card_warning = _REVIEW_CAP_MANUAL_WARNING
            return check_ask_draft(parsed, source=source, options=options, recommended=recommended,
                                   phone_start=phone_start, explicit_html=explicit_html,
                                   pod_card_warning=pod_card_warning, afk_warning=afk_warning)
        if recommended is not None and not 0 <= recommended < len(options):
            parser.error('--recommend must name an offered option (one-based: 1 is the first).')
        if len(options) == 1:
            parser.error('A single --option is not a choice. Add the other choice.')
        # Preserve admission's protected sign-in refusal and its recovery instructions.
        # A converted question is checked as the words the caller typed (placeholder, length) and as the words
        # j3w1 will read, so a sign-in prompt keeps its protected refusal either way.
        visible = source.strip()
        shown = visible
        wire = None
        allow_blockquote = explicit_html and append_tap is None and not parsed.readback
        if parsed.html:
            try:
                checked_question = text(parsed.question)
                wire, shown = render_owner_html(checked_question, allow_blockquote=allow_blockquote)
            except Refused as error:
                parser.error(str(error))
            if literal is None:
                visible = shown
        protected_prompt = bool(SIGN_IN_REQUEST.search(source.strip()) or SIGN_IN_REQUEST.search(shown))
        if not parsed.readback and not protected_prompt and placeholder_question(visible):
            parser.error(ASK_QUESTION_REQUIRED)
        bold_readback_only = (explicit_html and append_tap is None and not parsed.readback and not protected_prompt
                              and owner_html_markdown_bold(parsed.question, include_incomplete=True,
                                                           allow_blockquote=allow_blockquote))
        if len(options) > 4 or (not options and not parsed.readback and not protected_prompt):
            parser.error(ASK_OPTIONS_REQUIRED)
        if not parsed.readback and not protected_prompt:
            if append_tap is not None:
                try:
                    validate_authored_options(
                        options, recommended, require_recommend=True,
                        single_option_message='A single --option is not a choice. Add the other choice.',
                    )
                except Refused as error:
                    parser.error(str(error))
            else:
                for number, option in enumerate(options, 1):
                    try:
                        checked = text(option, len(option) if isinstance(option, str) else 100)
                    except Refused as error:
                        parser.error(str(error))
                    if fix := next(authored_option_fixes(checked, number), None):
                        parser.error(fix)
                if recommended is None and not phone_start:
                    parser.error('Name a recommended option with --recommend N (one-based: 1 is the first).')
        req = {'v': 1, 'op': 'owner.ask', 'reference': parsed.reference, 'question': parsed.question,
               'options': options, 'revision': parsed.revision}
        if raw_parts and not protected_prompt:
            try:
                checked_parts = validate_parts(
                    raw_parts,
                    count_message='Card parts must be 1 to 10 typed parts (instruction, command or prompt). '
                                  'Nothing was recorded.',
                    check_secret=False,
                )
                validate_card_size(shown, checked_parts)
            except Refused as error:
                parser.error(str(error))
            if part_credential_literals(part_texts(checked_parts)):
                parser.error('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
            req['parts'] = checked_parts
        if append_tap is not None:
            req['append_options'] = append_tap
        if decision and not protected_prompt:
            labels = [label for label, _ in decision]
            for number, label in enumerate(labels, 1):
                if label != 'Recommended' and has_recommended_mark(label):
                    parser.error(
                        f'Decision label {number} must not include ★ or a Recommended mark. '
                        'Use --recommend N to mark the recommended option once.'
                    )
            try:
                validate_decision_options(options, labels, recommended, parsed.exact_first)
            except Refused as error:
                parser.error(str(error))
            req['option_labels'] = labels
            if parsed.exact_first:
                req['exact_first'] = True
        if parsed.readback:
            req['readback'] = True
        if parsed.new_question:
            req['new_question'] = True
        if recommended is not None:
            req['recommend'] = recommended  # owner.ask and stored indexes are zero-based.
        if binding is not None:
            req['pod_card'] = binding
        if option_types is not None:
            req['afk'] = {'types': option_types, 'excluded': excluded}
        if expires_in is not None:
            req['expires_in_s'] = expires_in
        if append_tap is None and not (parsed.readback or protected_prompt or phone_start):
            if not explicit_html:
                format_refusal = plain_owner_html_fix(source)
            if format_refusal is None:
                format_refusal = next(card_format_fixes(parsed.question, shown, wire, options, req.get('parts'),
                                                       allow_blockquote=allow_blockquote), None)
    elif parsed.command == 'resolve-request':
        if parsed.takeover and parsed.reason is not None:
            parser.error('Use either --takeover or --reason, not both.')
        req = {'v': 1, 'op': 'owner.close', 'id': parsed.id}
        if parsed.takeover:
            req['takeover'] = True
        if parsed.reason is not None:
            if credential_literals(parsed.reason):
                parser.error('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
            req['reason'] = parsed.reason
    elif parsed.command == 'acknowledge-request':
        req = {'v': 1, 'op': 'owner.ack', 'id': parsed.id, 'retry_id': parsed.retry_id}
    elif parsed.command == 'reply':
        req = {'v': 1, 'op': 'owner.reply', 'id': parsed.id, 'text': parsed.text}
    elif parsed.command == 'status':
        req = {'v': 1, 'op': 'work.status'}  # the cached OS OM view; the same read the /om page uses
    elif parsed.command == 'afk':
        if parsed.action == 'select':
            if (parsed.words is not None or not parsed.card or not IDENT.fullmatch(parsed.card)
                    or not parsed.revision or not parsed.window):
                parser.error('afk select requires the exact --card, --revision and --window from the Watch wake.')
            req = {'v': 1, 'op': 'owner.afk.select', 'id': parsed.card,
                   'revision': parsed.revision, 'window': parsed.window}
        elif any(value is not None for value in (parsed.card, parsed.revision, parsed.window)):
            parser.error('Only afk select accepts --card, --revision and --window.')
        elif parsed.action == 'on':
            if not parsed.words or not parsed.words.strip():
                parser.error('afk on requires --words with j3w1\'s words.')
            if credential_literals(parsed.words):
                parser.error('Expected bounded nonsecret text; use the existing protected input handler for secrets.')
            req = {'v': 1, 'op': 'owner.afk.start', 'words': parsed.words}
        else:
            if parsed.words is not None:
                parser.error('Only afk on accepts --words.')
            req = {'v': 1, 'op': 'owner.afk.status' if parsed.action == 'status' else 'owner.afk.end'}
    else:
        req = {'v': 1, 'op': 'owner.needs_you'}
    if parsed.command in ('ask', 'reply') and parsed.html:
        req['html'] = True
    if parsed.command == 'afk':
        if os.environ.get('ORCA_TERMINAL_HANDLE') and os.environ.get('ORCA_PANE_KEY'):
            req['sender'] = {'handle': os.environ.get('ORCA_TERMINAL_HANDLE'), 'pane': os.environ.get('ORCA_PANE_KEY')}
    elif parsed.command not in ('needs-you', 'status'):
        req['sender'] = {'handle': os.environ.get('ORCA_TERMINAL_HANDLE'), 'pane': os.environ.get('ORCA_PANE_KEY')}
    retry_bad_format = format_refusal and not parsed.new_question
    if bold_readback_only or retry_bad_format:
        req['retry_only'] = True
        req.pop('new_question', None)
    historical_only = review_size > REVIEW_CAP_CARD_MAX_CHARS
    reply = None if historical_only else (
        {'ok': False} if format_refusal and not retry_bad_format else send(parsed, req)
    )
    if bold_readback_only and reply.get('ok') is False:
        parser.error('Use <b>...</b> instead of Markdown ** or __ in --html.')
    if legacy_review and (historical_only or reply.get('ok') is False and reply.get('message') == REVISION_CONFLICT):
        for legacy in (legacy_review, legacy_review.partition('\n')[2]):
            converted = markdown_to_owner_html(legacy)
            previous = dict(req, question=converted or legacy, retry_only=True)
            previous.pop('new_question', None)
            if converted:
                previous['html'] = True
            else:
                previous.pop('html', None)
            reply = send(parsed, previous)
            if reply.get('ok') or reply.get('message') != REVISION_CONFLICT:
                break
        if historical_only and reply.get('ok') is False and reply.get('error') != 'owner_request_unavailable':
            parser.error(f'Review-cap card is {review_size} characters (limit {REVIEW_CAP_CARD_MAX_CHARS}); '
                         'shorten --plain-summary so nothing is cut.')
    if not historical_only and literal is not None and reply.get('ok') is False and reply.get('message') in (
            REVISION_CONFLICT, REPLY_CONFLICT, APPEND_CARD_MISMATCH):
        # A row stored before the conversion holds these words literally: the same words stay the same request.
        req = dict(req, **{'question' if parsed.command == 'ask' else 'text': literal})
        del req['html']
        reply = send(parsed, req)
    if format_refusal and reply.get('ok') is False and reply.get('message') != REVISION_CONFLICT:
        reply = {'ok': False, 'error': 'owner_request', 'message': format_refusal}
    if (parsed.command == 'ask' and reply.get('ok') is True and not parsed.readback
            and not protected_prompt and not phone_start):
        for style_warn in owner_text_style_warnings(shown):
            print('Telegram style: ' + style_warn + ' (docs/agents/HERMES.md#telegram-text-standard).',
                  file=sys.stderr)
        if (parsed.kind == 'review-cap' and pod_card is not None and pod_card_warning is None
                and isinstance(reply.get('request'), dict) and not reply['request'].get('pod_card')):
            pod_card_warning = _REVIEW_CAP_MANUAL_WARNING
        if pod_card_warning:
            print(pod_card_warning, file=sys.stderr)
            reply = dict(reply, pod_card_warning=pod_card_warning)
        if append_tap is None and isinstance(row := reply.get('request'), dict):
            # The stored card decides: asking again never types a card that was first asked without types.
            afk_warning, stored = None, str(row.get('revision'))
            if row.get('state') == 'open' and 'afk' not in row:
                new = str(int(stored) + 1) if re.fullmatch(r'[0-9]{1,9}', stored) else 'NEW'
                afk_warning = (_AFK_UNTYPED_WARNING + 'ask again with ' + afk_flags + ' and --revision ' + new
                               + '; that card replaces this one.')
        if afk_warning:
            reply = dict(reply, afk_warning=afk_warning)
        if append_tap is None and (replaced := (reply.get('request') or {}).get('replaced_cards')):
            reply = dict(reply, replaced_warning='\n'.join(
                f'This card replaced your open card {old["id"]} (same reference, revision {old["revision"]}). '
                + _REPLACED_CARD[old['card']] for old in replaced))
    if parsed.json:
        print(json.dumps(reply, ensure_ascii=False))
    elif reply.get('ok') is False and reply.get('error') == 'earlier_answers_found':
        print('Earlier answers from j3w1 found (no card created; pass --new-question to send anyway):')
        for item in reply.get('earlier_answers') or ():
            stamp = item.get('time') or ''
            source_label = item.get('source') or 'earlier answer'
            meta = f'{stamp} · {source_label}' if stamp else source_label
            print(f'- [{meta}] {item.get("answer", "")}')
    elif reply.get('ok') is not True:
        print(str(reply.get('message') or reply.get('error') or 'Request refused.'), file=sys.stderr)
    elif parsed.command == 'status':
        print(reply['text'])
    elif parsed.command == 'reply':
        if reply['state'] == 'sent':
            print('Threaded reply sent · Telegram message ' + str(reply['message_id']))
        elif reply['state'] == 'legacy_unverified':
            print('Legacy reply record, unverified · historical Telegram message ' + str(reply['historical_message_id']))
        else:
            print('Threaded reply queued. Reuse the exact reference, text and --html choice to check delivery.')
    elif parsed.command == 'needs-you':
        rows = reply.get('requests') or []
        print('Needs you: ' + str(len(rows)))
        for row in rows:
            detail = ' · ' + row['card_status'] + ' card' if row['kind'] == 'question' and row['card_status'] != 'sent' else ''
            if row.get('detail'):
                detail += ' · ' + row['detail']
            if row.get('recommendation'):
                detail += ' · ' + row['recommendation']
            print(row['task'] + ' (' + row['project'] + ') · ' + row['state'] + ' · ' + row['kind'] + detail + ' · '
                  + ' '.join(str(row.get('question') or '').split())[:100] + ' · ' + row['id'])
        steps = reply.get('steps')
        print('Open Workboard steps: ' + ('could not be read' if steps is None else str(len(steps))))
        for step in steps or ():
            print(step['id'] + ' · ' + step['title'])
    elif parsed.command == 'afk' and parsed.action == 'select':
        print('Recorded the AFK selection for ' + reply['selection']['id'] + '.')
    elif parsed.command == 'afk':
        import time
        import ce_afk
        print(ce_afk.format_status_line(reply.get('afk'), reply.get('now') or time.time()))
    else:
        row = reply['request']
        print(row['thread']['task'] + ' (' + row['thread']['project'] + ') · ' + row['state'] + ' · ' + row['id'])
        if parsed.command == 'show-request' and row.get('answer') is not None:
            delivery = (' · delivery: ' + str(row['delivery_status'])) if row.get('delivery_status') else ''
            print('Answer: ' + ' '.join(str(row['answer']).split()) + delivery)
        if parsed.command == 'ask' and reply.get('earlier_answers'):
            print('Earlier answers from j3w1 on this subject (card still created):')
            for item in reply['earlier_answers']:
                stamp = item.get('time') or ''
                source_label = item.get('source') or 'earlier answer'
                meta = f'{stamp} · {source_label}' if stamp else source_label
                print(f'- [{meta}] {item.get("answer", "")}')
        if parsed.command == 'ask' and reply.get('card_delivery'):
            print(reply['card_delivery'])
        elif parsed.command == 'ask' and not parsed.readback:
            if parsed.append_options is not None:
                print('OS appended options to the existing question card. See tasks needs-you.')
            else:
                print('OS recorded the question. A card receipt and answer delivery are separate; see tasks needs-you.')
            if reply.get('afk_warning'):
                print(reply['afk_warning'])
        if reply.get('replaced_warning'):
            print(reply['replaced_warning'])
    if reply.get('ok') is True:
        return 0
    if reply.get('error') == 'earlier_answers_found':
        return PRIOR_ANSWER_EXIT_CODE
    return 3


def send(parsed, req):
    try:
        return exchange(SOCKET, req, timeout=30)
    except (OSError, ValueError) as error:
        retry = (': AFK selection outcome unknown. Retry the exact --card, --revision and --window while that AFK window is active.'
                 if parsed.command == 'afk' and parsed.action == 'select'
                 else ': AFK outcome unknown. Read omctl tasks afk status before retrying.' if parsed.command == 'afk'
                 else ': no reply receipt. Reuse the exact follow-up reference, text and --html choice.' if parsed.command == 'reply'
                 else ': no readback receipt; retry `omctl tasks show-request ' + parsed.id + ' --json`.'
                      if parsed.command == 'show-request'
                 else ': no acceptance receipt; retry the same reference, revision, --append-options and options.'
                      if getattr(parsed, 'append_options', None) is not None
                 else ': no acceptance receipt; retry the same reference and revision.')
        reply = {'ok': False, 'error': 'owner_request_unavailable', 'message': type(error).__name__ + retry}
        if parsed.command == 'reply':
            reply.update(state='unknown', request_id=parsed.id)
        return reply


def retirement_control(admin):
    import ce_admin
    import ce_admin_store as st
    from ce_owner_requests import Refused
    state = admin.state()
    owner = ce_admin.read_policy(admin.registered).get('owner')
    if (not admin.ready() or not owner or admin.store.foreign() or state.get('mode') not in ('normal', 'stopped')
            or type(state.get('epoch')) is not int or state['epoch'] < 1):
        raise Refused('Owner retirement requires intact administration and its exact current control state.')
    return {'instance': admin.store.meta()['instance'], 'epoch': state['epoch'], 'mode': state['mode'],
            'setup': st.digest(state.get('setup')), 'owner': st.digest(owner)}


def retirement_authority(admin, scope, *, expected=None, locked=False):
    """Genuine SSH checks bracket reads; the transaction checks only fresh local principal facts."""
    import time
    import ce_admin
    import ce_admin_store as st
    from ce_owner_requests import Refused, principal_context
    control = retirement_control(admin)
    context = principal_context()
    if locked:
        age = time.monotonic() - expected['verified_at'] if expected else -1
        if (not expected or expected['purpose'] != 'owner-request-retirement' or expected['scope'] != scope
                or not 0 <= age <= 15 or st.canonical(expected['control']) != st.canonical(control)
                or st.canonical(expected['context']) != st.canonical(context)):
            raise Refused('The owner SSH session, retirement scope or control state became stale before the write.')
        return expected
    who = ce_admin.owner_principal()     # active sshd/loginctl/uid/TTY checks; never under Store.lock
    if (st.canonical(context) != st.canonical(principal_context())
            or st.canonical(control) != st.canonical(retirement_control(admin))
            or set(who) != {'kind', 'peer', 'session', 'tty'} or who.get('kind') != 'owner' or who.get('peer') != 'owner'
            or not isinstance(who.get('session'), str) or not re.fullmatch(r'[0-9]+', who['session'])
            or not isinstance(who.get('tty'), str)
            or context['euid'] != 0 or context['loginuid'] != context['sudo_uid'] or context['tty'] != who['tty']
            or not context['cgroup'].endswith('/session-' + who['session'] + '.scope')):
        raise Refused('Only the actual active owner SSH principal may retire owner requests.')
    proof = {'purpose': 'owner-request-retirement', 'scope': scope, 'control': control,
             'principal': who, 'context': context, 'verified_at': time.monotonic()}
    if expected and any(st.canonical(proof[k]) != st.canonical(expected[k])
                        for k in ('purpose', 'scope', 'control', 'principal', 'context')):
        raise Refused('The actual owner principal or exact retirement binding changed during the read.')
    return proof


def retirement_view(row, control):
    from ce_owner_requests import Requests
    return {'id': row['id'], 'kind': row['kind'], 'revision': row['revision'], 'row_epoch': row.get('epoch'),
        'state': row['state'], 'binding': Requests.retirement_binding(row),
        'actionable': (row['state'] == 'open' and not row.get('owner_retirement')
            and control['mode'] == 'normal' and row.get('epoch') in (None, control['epoch'])),
        'answer_recorded': row.get('answer') is not None, 'delivery': row['delivery'],
        'retirement': row.get('owner_retirement')}


def retire_request(admin, action, ident, *, expected=None):
    import ce_admin_store as st
    from ce_owner_requests import IDENT, Refused, Requests
    if action not in ('plan', 'show', 'apply') or not isinstance(ident, str) or not IDENT.fullmatch(ident):
        raise Refused('Name one exact ordinary owner request and plan, show or apply.')
    if action == 'apply':
        if (not isinstance(expected, dict) or set(expected) != {'schema', 'id', 'revision', 'row_epoch', 'binding', 'row', 'control'}
                or expected.get('schema') != 'ce-owner-request-retirement-expect/v1' or expected.get('id') != ident):
            raise Refused('Apply requires the exact expectation object returned by this request plan.')
    elif expected is not None:
        raise Refused('Only apply accepts a retirement expectation.')
    scope = st.digest(expected if action == 'apply' else ['owner-request-retirement', action, ident])
    proof = retirement_authority(admin, scope)
    requests = Requests(admin.store, clock=admin.wall)
    row = requests.get(ident)
    if row.get('kind') != 'question':
        raise Refused('This retirement command handles ordinary questions, never decision authority.')
    expectation = Requests.retirement_expectation(row, proof['control'])
    if action == 'apply' and not row.get('owner_retirement') and st.canonical(expected) != st.canonical(expectation):
        raise Refused('The row, source, revision, epoch or control state no longer matches the plan.')
    proof = retirement_authority(admin, scope, expected=proof)
    refresh = None
    if action == 'apply':
        row = requests.retire(ident, 'superseded', expected=expected,
            owner_guard=lambda: retirement_authority(admin, scope, expected=proof, locked=True))
        expectation = row['owner_retirement']['expectation']
        try:
            refresh = admin.relay({'v': 1, 'op': 'owner.requests.refresh'})
        except (OSError, ValueError):
            refresh = {'ok': False, 'message': 'Retirement is recorded; ordinary card refresh is unconfirmed.'}
    return {'ok': True, 'schema': 'ce-owner-request-retirement-result/v1', 'action': action,
            'expectation': expectation, 'request': retirement_view(row, proof['control']), 'card_refresh': refresh}


def retirement_installed():
    import stat
    import ce_core as c
    from ce_admin_exec import trusted_path
    from ce_owner_requests import Refused
    path = pathlib.Path(__file__).absolute()
    if os.geteuid() != 0 or path != c.INSTALLED / 'lib/ce_owner_request_cli.py':
        raise Refused('Use the installed root implementation from the owner active SSH session.')
    trusted_path()
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise Refused('Owner retirement needs a root-owned, non-writable installed path without symlinks.')


def retire_notices(admin, action, *, expected=None):
    import ce_admin_store as st
    from ce_owner_requests import Refused, Requests
    if action not in ('plan', 'apply') or (action == 'apply') != (expected is not None):
        raise Refused('Use plan --notices, then apply --notices with its exact expectation digest.')
    scope = st.digest(['owner-notices-retirement', expected if action == 'apply' else 'plan'])
    proof = retirement_authority(admin, scope)
    requests = Requests(admin.store, clock=admin.wall)
    if action == 'apply':
        proof = retirement_authority(admin, scope, expected=proof)
        rows, digest = requests.retire_notices(expected=expected,
            owner_guard=lambda: retirement_authority(admin, scope, expected=proof, locked=True))
    else:
        rows, digest = requests.retire_notices()
        retirement_authority(admin, scope, expected=proof)
    return {'ok': True, 'schema': 'ce-owner-notices-retirement-result/v1', 'action': action,
        'expectation': digest, 'count': len(rows), 'requests': [
            {'id': r['id'], 'revision': r['revision'], 'project': r['thread']['project'], 'task': r['thread']['task'],
             'state': r['state'], 'age_s': max(0, admin.wall() - r['created_at']),
             'retirement': r.get('owner_retirement')} for r in rows]}


def retirement_main(parsed):
    import ce_admin
    from ce_owner_requests import Refused
    try:
        retirement_installed()
        if parsed.expect is not None and len(parsed.expect) > 8192:
            raise Refused('The exact retirement expectation is bounded; use the plan object unchanged.')
        if parsed.notices:
            reply = retire_notices(ce_admin.Admin(), parsed.action, expected=parsed.expect)
        else:
            expected = json.loads(parsed.expect) if parsed.expect is not None else None
            reply = retire_request(ce_admin.Admin(), parsed.action, parsed.id, expected=expected)
    except (OSError, ValueError, ce_admin.Refusal, subprocess.TimeoutExpired) as error:
        reply = {'ok': False, 'error': 'owner_retirement_refused', 'message': str(error)}
    print(json.dumps(reply, ensure_ascii=True, **({} if parsed.json else {'indent': 2})))
    if reply.get('ok') is True:
        return 0
    if reply.get('error') == 'earlier_answers_found':
        return PRIOR_ANSWER_EXIT_CODE
    return 3


if __name__ == '__main__':
    sys.exit(main())
