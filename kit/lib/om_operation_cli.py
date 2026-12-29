"""Thin stdin JSON client for the verified typed-operation endpoint."""
from __future__ import annotations

import argparse
import json
import os
import sys

import om_admin_capabilities as caps
from om_owner_requests import SOCKET
from om_peer import Refusal as PeerRefusal, no_duplicates
from om_telegram_relay import exchange

LIMIT = 1024 * 1024


def register_dispatch_wake(dispatch_id, *, title=None, timeout=180):
    """Register a one-shot helper end-notice wake for the caller's own bound Orca Run."""
    request = {'v': 1, 'op': 'work.wake', 'dispatch': dispatch_id,
               'sender': {'handle': os.environ.get('ORCA_TERMINAL_HANDLE'), 'pane': os.environ.get('ORCA_PANE_KEY')}}
    if isinstance(title, str) and title.strip():
        request['title'] = title.strip()
    return exchange(SOCKET, request, timeout=timeout)


def wake_main(argv=None):
    parser = argparse.ArgumentParser(prog='omctl tasks wake')
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument('--at')
    choice.add_argument('--ci-run')
    choice.add_argument('--dispatch')
    parser.add_argument('--repo')
    parser.add_argument('--title')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.repo is not None and not args.ci_run:
        parser.error('--repo applies only with --ci-run')
    if args.title is not None and not args.dispatch:
        parser.error('--title applies only with --dispatch')
    request = {'v': 1, 'op': 'work.wake', 'sender': {'handle': os.environ.get('ORCA_TERMINAL_HANDLE'),
               'pane': os.environ.get('ORCA_PANE_KEY')}}
    if args.at:
        request['at'] = args.at
    elif args.dispatch:
        request['dispatch'] = args.dispatch
        if args.title is not None:
            request['title'] = args.title
    else:
        request['ci_run'] = args.ci_run
        if args.repo is not None:
            request['repo'] = args.repo
    try:
        reply = exchange(SOCKET, request, timeout=180)
    except (OSError, ValueError):
        reply = {'ok': False, 'message': 'No answer from OS. Run the same command again: it says whether the '
                                         'wake is already waiting, and never records it twice.'}
    fired = ('That helper wake already fired; its one mail to your Run is not sent again.' if args.dispatch else
             'That wake already fired: this attempt of the CI run completed and its one mail to your Run '
             'is not sent again. Nothing was recorded; read the run, or set the wake again after a re-run.')
    words = {'recorded': 'Wake recorded; OS mails your Run when it is due.',
             'waiting': 'That wake was already waiting; nothing changed.',
             'sending': 'That wake is due; its mail to your Run is being sent now.',
             'fired': fired}
    print(json.dumps(reply, ensure_ascii=False) if args.json else
          (words.get(reply.get('state'), 'Wake ' + str(reply.get('state'))) if reply.get('ok')
           else reply.get('message', 'Wake refused.')))
    return 0 if reply.get('ok') else 3


def main(argv=None):
    parser = argparse.ArgumentParser(prog='omctl tasks operation')
    parser.add_argument('action', choices=('request', 'show', 'capabilities'))
    parser.add_argument('id', nargs='?')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if (args.action == 'show') != bool(args.id):
        parser.error('show takes one exact operation id; request/capabilities take no positional input')
    sender = {'handle': os.environ.get('ORCA_TERMINAL_HANDLE'), 'pane': os.environ.get('ORCA_PANE_KEY')}
    request = {'v': 1, 'op': 'operation.' + args.action, 'sender': sender}
    if args.action == 'show':
        from om_admin_store import OP_ID
        if not OP_ID.fullmatch(args.id):
            parser.error('show needs op- followed by 12 hex digits')
        request['id'] = args.id
    elif args.action == 'request':
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT:
            parser.error('operation input exceeds 1 MiB')
        try:
            payload = json.loads(raw, object_pairs_hook=no_duplicates)
            if (not isinstance(payload, dict)
                    or set(payload) - {'capability', 'args', 'client_ref', 'authority', 'ephemeral'}
                    or {'capability', 'args', 'client_ref', 'authority'} - set(payload)):
                raise ValueError('shape')
            caps.get(payload['capability'])
        except (ValueError, TypeError, RecursionError, PeerRefusal):
            parser.error('stdin must hold capability, args, client_ref and authority, with optional ephemeral, '
                         'for an existing typed row')
        request.update(payload)
    try:
        reply = exchange(SOCKET, request, timeout=180)
    except (OSError, ValueError):
        reply = {'ok': False, 'error': 'operation_unavailable',
                 'message': 'The operation reply is unknown; retry the same request and client_ref, never a new action.'}
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    elif reply.get('ok'):
        print(json.dumps(reply.get('result', reply.get('capabilities')), ensure_ascii=False, indent=2))
    else:
        print(reply.get('message', 'The typed operation was refused.'), file=sys.stderr)
    return 0 if reply.get('ok') else 3
