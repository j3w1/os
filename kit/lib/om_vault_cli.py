"""The ordinary domains' CLI. Values arrive only on exact stdin or a hidden prompt entered twice."""
from __future__ import annotations

import getpass
import json
import resource
import sys

import om_pm_cli
import om_secrets as s
import om_vault_api as api

NO_ADMISSION = 'No alias or runtime admission was created or changed.'
NO_REVOCATION = 'Deleting a vault object does not revoke or rotate it at its provider or remove copies elsewhere.'


def emit(data, compact=False):
    # Both forms carry every annotation, including incomplete and excluded branches.
    print(json.dumps(data, ensure_ascii=False, indent=None if compact else 2))


def human_tree(data):
    """A hierarchy carrying every field of the JSON tree, including the opaque references and partial reasons."""
    # Unaddressable provider names can hold terminal or bidi controls; display them as escaped JSON.
    print('OS secrets (live tree)')
    emit({k: value for k, value in data.items() if k != 'domains'}, True)
    for domain in data['domains']:
        print('├─ ' + json.dumps(domain['domain'], ensure_ascii=True) + ' ' + json.dumps({k: value for k, value in domain.items()
                                                          if k != 'environments'}, ensure_ascii=True))
        for environment in domain['environments']:
            print('│  ├─ ' + json.dumps(environment['environment'], ensure_ascii=True) + ' ' + json.dumps({k: value for k, value in environment.items()
                        if k not in ('folders', 'keys')}, ensure_ascii=True))
            by_path = {}
            for key in environment['keys']:
                by_path.setdefault(key['path'], []).append(key)
            for folder in environment['folders']:
                print('│  │  ├─ ' + json.dumps(folder['path'], ensure_ascii=True) + ' ' + json.dumps(folder, ensure_ascii=True))
                for key in by_path.get(folder['path'], ()):
                    print('│  │  │  └─ ' + json.dumps(key['key'], ensure_ascii=True) + ' ' + json.dumps(key, ensure_ascii=True))


def input_value(stdin):
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if stdin:
        raw = sys.stdin.buffer.read(api.MAX_VALUE + 1)
        if len(raw) > api.MAX_VALUE:
            raise s.Coded('too_large')
        value = None
        try:
            value = raw.decode('utf-8')
        except UnicodeError:
            pass
        raw = None
        if value is None:
            raise s.Coded('refused')
    else:
        if not sys.stdin.isatty():
            raise s.Coded('unknown_target')
        value = getpass.getpass('Value (hidden): ')
        repeated = getpass.getpass('Repeat value (hidden): ')
        equal = value == repeated
        repeated = None
        if not equal:
            raise s.Coded('refused')
    invalid = False
    try:
        api.value_from_b64(api.to_b64(value))
    except (ValueError, UnicodeError):
        invalid = True
    if invalid:
        raise s.Coded('too_large' if len(value.encode('utf-8', errors='replace')) > api.MAX_VALUE else 'refused')
    return api.to_b64(value)


def target_args(parser):
    parser.add_argument('target_parts', nargs='*')
    parser.add_argument('--target', dest='target_ref')
    parser.add_argument('--expect-version', type=int, dest='expected_version')
    parser.add_argument('--label')


def target_fields(args):
    if args.target_ref:
        if args.target_parts:
            raise s.Coded('ambiguous')
        return {'target_ref': args.target_ref}
    if len(args.target_parts) == 1:
        return {'target': args.target_parts[0]}
    if len(args.target_parts) == 2:
        return dict(zip(('alias', 'name'), args.target_parts))
    raise s.Coded('unknown_target')


def main(verb, args):
    args, apply = om_pm_cli.split_apply(args)
    p = om_pm_cli.parser(verb)
    try:
        if verb == 'get':
            if apply:
                raise s.Coded('refused')
            target_args(p)
            p.add_argument('--field', choices=('VALUE', 'NOTE', 'TAGS'), default='VALUE')
            a = p.parse_args(args)
            if a.expected_version is not None or a.label is not None:
                raise s.Coded('refused')
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            result = api.call({'operation': 'vault.get', **target_fields(a), 'field': a.field})
            value = result.get('value')
            if a.field == 'TAGS':
                if not isinstance(value, list):
                    raise s.Coded('malformed')
                value = json.dumps(value, ensure_ascii=False)
            if not isinstance(value, str):
                raise s.Coded('malformed')
            sys.stdout.buffer.write(value.encode('utf-8'))
            sys.stdout.buffer.flush()
            return 0
        if verb == 'tree':
            if apply:
                raise s.Coded('refused')
            p.add_argument('domain', nargs='?'); p.add_argument('environment', nargs='?')
            p.add_argument('--json', action='store_true'); p.add_argument('--label')
            a = p.parse_args(args)
            request = {'operation': 'vault.tree', **{k: v for k, v in vars(a).items() if k != 'json' and v is not None}}
            result = api.call(request)
            if not a.json and result.get('schema') == api.TREE_SCHEMA:
                human_tree(result)
            else:
                emit(result, a.json)
            return 0 if result.get('complete') is True else 1
        if verb in ('create', 'set', 'delete'):
            target_args(p)
            p.add_argument('--acknowledge-unknown', action='store_true')
            if verb == 'create':
                p.add_argument('--create-folders', action='store_true')
            if verb in ('create', 'set'):
                p.add_argument('--stdin', action='store_true')
            if verb == 'set':
                p.add_argument('--json', action='store_true')
            a = p.parse_args(args)
            fields = target_fields(a)
            for name in ('expected_version', 'label'):
                value = getattr(a, name)
                if value is not None:
                    fields[name] = value
            if getattr(a, 'create_folders', False):
                fields['create_folders'] = True
            if apply:
                if a.acknowledge_unknown:
                    fields['acknowledge_unknown'] = True
                if verb in ('create', 'set'):
                    fields['value_b64'] = input_value(a.stdin)
                result = api.call({'operation': 'vault.' + verb, **fields})
            else:
                result = api.call({'operation': 'vault.plan', 'op': verb, **fields})
            as_json = getattr(a, 'json', False)
            emit(result, as_json)
            if not as_json:
                print(NO_ADMISSION)
                if verb == 'delete':
                    print(NO_REVOCATION)
            if not apply and result.get('code'):
                print(api.MESSAGES[result['code']], file=sys.stderr)
                return 3
            return 0
        if verb != 'recover':
            raise s.Coded('refused')
        p.add_argument('items', nargs='*'); p.add_argument('--json', action='store_true')
        p.add_argument('--acknowledge-unknown', action='store_true')
        p.add_argument('--expect-version', type=int, dest='expected_version'); p.add_argument('--label')
        a = p.parse_args(args)
        fields = {k: getattr(a, k) for k in ('label', 'expected_version') if getattr(a, k) is not None}
        if a.items[:1] == ['purge']:
            items = a.items[1:]
            if not items or a.acknowledge_unknown or a.expected_version is not None:
                raise s.Coded('refused')
            if apply:
                result = api.call({'operation': 'vault.purge', 'items': items, **fields})
            else:
                listed = api.call({'operation': 'vault.recovery', **fields})['items']
                known = {i['id'] for i in listed}
                if len(set(items)) != len(items) or any(i not in known for i in items):
                    raise s.Coded('not_found')
                result = {'mode': 'plan', 'op': 'purge', 'items': items}
        elif len(a.items) == 1 and api.RECOVERY_ITEM.fullmatch(a.items[0]):
            fields['item'] = a.items[0]
            if apply:
                if a.acknowledge_unknown:
                    fields['acknowledge_unknown'] = True
                result = api.call({'operation': 'vault.restore', **fields})
            else:
                result = api.call({'operation': 'vault.plan', 'op': 'restore', **fields})
        else:
            if apply or len(a.items) > 1 or a.acknowledge_unknown or a.expected_version is not None:
                raise s.Coded('refused')
            if a.items:
                fields['domain'] = a.items[0]
            emit(api.call({'operation': 'vault.recovery', **fields}), a.json)
            return 0
        emit(result, a.json)
        if not a.json:
            print(NO_ADMISSION)
        if result.get('code'):
            print(api.MESSAGES[result['code']], file=sys.stderr)
            return 3
        return 0
    except s.Coded as e:
        print(api.MESSAGES.get(e.code, api.MESSAGES['refused']), file=sys.stderr)
        return 4 if e.code in ('unknown_outcome', 'readback_mismatch') else 3
    except (OSError, ValueError, KeyError, TypeError, EOFError):
        print(api.MESSAGES['unavailable'], file=sys.stderr)
        return 3
