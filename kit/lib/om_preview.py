"""Public expiring previews: the owner-facing workflow and the local registry.

Two halves of one subject: `deploy_*` runs as j3w1 and orchestrates, `local_*`
runs as root and owns `/var/lib/om-preview-local` plus the generated units.

Nothing here deletes source or application data. A failed stop keeps the unit and
the registry record so the state stays diagnosable, and expiry stops a service
without touching a worktree.
"""
from __future__ import annotations

import http.client
import json
import pathlib
import ssl
import subprocess
import sys
import time

from om_core import (DEV_HOST, DEV_LAN, close_preview, gateway_health_path, edge_call, edge_preview_lock,
                     edge_raw_routes, edge_routes, edge_route, edge_route_bytes, edge_route_digest,
                     ensure_edge_preview_lock, changed_route,
                     ENTRY as ENTRY_PATH, INSTALLED, LOCAL_REG, LOCKS, OWNER, atomic,
                     capture, config, inspectable, iso_now, lock, name, records, require_host, run,
                     user_dir, utc_parse, validate_manifest)

UNIT_DIR = pathlib.Path('/etc/systemd/system')
APP_HOMES = LOCAL_REG / 'homes'
ENTRY = str(ENTRY_PATH)
PROBE_TIMEOUT = 5
EDGE_UNREACHABLE = 'Gateway request failed. Check the restricted connection and route grants. '
EDGE_UNAVAILABLE = 'EDGE-UNAVAILABLE gateway list could not be verified'


def preview_params(record):
    minutes = record['ttl_minutes']
    if type(minutes) is not int or not 60 <= minutes <= 10080 or minutes % 60:
        raise ValueError('Gateway previews require a whole number of hours, from 1 to 168.')
    return dict(hostname=record['hostname'], target=f"{DEV_LAN}:{record['port']}", ttl_hours=minutes // 60,
                health_path=gateway_health_path(record['health_path']))


def preview_plan(call, record):
    params = preview_params(record)
    plan = call('route.preview.set', params, check=True)
    after = edge_route(plan.get('after'))
    if (plan.get('operation') != 'route.preview.set' or plan.get('undo') != 'route.undo'
            or plan.get('before', False) is not None or after['kind'] != 'preview'
            or after['hostname'] != params['hostname'] or after['target'] != params['target']
            or after['health_path'] != record['health_path']):
        raise ValueError('Preview would replace a route or does not match the grant.')
    return after


def _check_real_address(after, *, timeout=PROBE_TIMEOUT) -> str | None:
    """Open the real public HTTPS preview URL and require trusted cert, 2xx and X-Gateway-Route."""
    host = after['hostname']
    path = after['health_path']
    expected = edge_route_digest(after)
    client = None
    try:
        context = ssl.create_default_context()
        client = http.client.HTTPSConnection(host, timeout=timeout, context=context)
        client.request('GET', path)
        response = client.getresponse()
        status = response.status
        header = response.getheader('X-Gateway-Route')
    except (OSError, http.client.HTTPException) as error:
        return f'{type(error).__name__}: {error}' if str(error) else type(error).__name__
    finally:
        if client is not None:
            try:
                client.close()
            except OSError:
                pass
    if type(status) is not int or not 200 <= status < 300:
        return f'HTTP {status}'
    if header is None:
        return 'missing X-Gateway-Route header'
    if header != expected:
        return 'X-Gateway-Route mismatch'
    return None


def _confirm_undo(result, host, broken_after) -> str | None:
    """Return a clear disposition when route.undo is confirmed, else None (unknown)."""
    if (not isinstance(result, dict) or result.get('changed') != host
            or result.get('tested') != ['nginx', 'gateway']
            or result.get('undo') != 'route.undo' or 'after' not in result):
        return None
    after = result['after']
    if after is None:
        return 'gateway route was undone'
    try:
        restored = edge_route(after)
        if restored['hostname'] == host and edge_route_bytes(after) != edge_route_bytes(broken_after):
            return 'gateway restored the previous route via route.undo'
    except (ValueError, TypeError):
        pass
    return None


def publish(call, record, planned):
    params = preview_params(record)
    host = params['hostname']
    with edge_preview_lock():
        after = changed_route(call('route.preview.set', params), host, planned=planned)
        failure = 'preview already expired' if after['expires_at'] <= time.time() else _check_real_address(after)
        if failure is None:
            return after
        try:
            listed = edge_raw_routes(call)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            raise ValueError(
                f'Preview {host} failed real-address check ({failure}); could not read gateway routes ({error}), '
                'so no undo was sent. Gateway state is unknown; check routes before retrying.'
            ) from None
        current = listed.get(host)
        if current is None:
            raise ValueError(
                f'Preview {host} failed real-address check ({failure}); route is no longer present on the gateway, '
                'so no undo was sent.'
            )
        try:
            unchanged = edge_route_bytes(current) == edge_route_bytes(after)
        except (ValueError, TypeError):
            unchanged = False
        if not unchanged:
            raise ValueError(
                f'Preview {host} failed real-address check ({failure}); gateway route changed after set, '
                'so no undo was sent. Check routes before retrying.'
            )
        try:
            undo_reply = call('route.undo', {'hostname': host})
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            raise ValueError(
                f'Preview {host} failed real-address check ({failure}); route.undo did not confirm ({error}). '
                'Gateway state is unknown; check routes before retrying.'
            ) from None
        disposition = _confirm_undo(undo_reply, host, after)
        if disposition is None:
            raise ValueError(
                f'Preview {host} failed real-address check ({failure}); route.undo returned an unconfirmed reply. '
                'Gateway state is unknown; check routes before retrying.'
            )
        raise ValueError(f'Preview {host} failed real-address check ({failure}); {disposition}.')


def edge_unreachable(consequence):
    """Say what an unreachable edge cost this particular command, not a generic failure.

    The same unreachable edge means 'nothing was published' to apply, 'the route
    outlives the app until it expires' to down, and 'this half of the listing is
    missing' to list. A message that says the wrong one of those is worse than
    none, because it tells the owner not to go look.
    """
    print(EDGE_UNREACHABLE + consequence, file=sys.stderr)


def manifest_path(raw) -> pathlib.Path:
    p = pathlib.Path(raw).resolve()
    if p.name != 'deploy.yaml' or p.parent.name not in ('.om', '.ce'):
        raise ValueError('Manifest path must end in .om/deploy.yaml.')
    return p


def load(path):
    p = manifest_path(path)
    if p.stat().st_size > 65536:
        raise ValueError('Manifest too large.')
    import yaml
    return validate_manifest(yaml.safe_load(p.read_text()), p.parent.parent, config()['repos'])


# ---------- local registry (root) ----------

def unit(d) -> str:
    apphome = APP_HOMES / d['id']
    props = [
        'NoNewPrivileges=yes', 'ProtectSystem=strict', 'ProtectHome=tmpfs',
        'PrivateTmp=yes', 'ProtectKernelTunables=yes', 'ProtectKernelModules=yes',
        'ProtectControlGroups=yes', 'RestrictSUIDSGID=yes',
        'InaccessiblePaths=-/root -/run/user -/run/dbus',
        'BindReadOnlyPaths=' + d['root'],
        'ReadWritePaths=' + str(apphome),
    ]
    for rel in d.get('writable_paths', []):
        props.append('ReadWritePaths=' + str(pathlib.Path(d['root']) / rel))
    # Public applications do not get coding-agent profiles or cloud credentials.
    text = ('[Unit]\nDescription=OS public ephemeral preview\nAfter=network-online.target\n'
            'RequiresMountsFor=/home\n')
    text += (f'[Service]\nType=simple\nUser={OWNER}\nGroup={OWNER}\nSlice=om-workloads.slice\n'
             'Restart=no\nKillMode=control-group\nTimeoutStopSec=30\nUMask=0077\n')
    text += 'ExecStart=' + str(INSTALLED / 'bin/om-preview-exec') + ' ' + d['id'] + '\n'
    text += '\n'.join(props) + '\n'
    return text + '\n[Install]\nWantedBy=multi-user.target\n'


def remove(ident):
    name(ident)
    u = 'om-preview-' + ident + '.service'
    up = UNIT_DIR / u
    rc, state = capture(['systemctl', 'show', u, '-p', 'LoadState', '-p', 'ActiveState', '-p', 'MainPID'])
    values = dict(x.split('=', 1) for x in state.splitlines() if '=' in x)
    absent = values.get('LoadState') == 'not-found'
    if not values or (rc and not absent):
        raise ValueError('Cannot inspect preview unit; registry preserved.')
    if not absent:
        run(['systemctl', 'stop', u])
        rc, after = capture(['systemctl', 'show', u, '-p', 'ActiveState', '-p', 'MainPID'])
        if rc or 'MainPID=0' not in after or not any('ActiveState=' + x in after
                                                     for x in ('inactive', 'failed')):
            raise ValueError('Preview did not stop; unit and registry retained for recovery.')
        if up.exists():
            run(['systemctl', 'disable', u])
    up.unlink(missing_ok=True)
    run(['systemctl', 'daemon-reload'])
    (LOCAL_REG / f'{ident}.json').unlink(missing_ok=True)
    # Runtime data is retained; no source/data deletion hides behind down/expiry.


def apply_local(path):
    d = load(path)
    p = LOCAL_REG / f"{d['id']}.json"
    if p.exists():
        raise ValueError('Deployment ID already exists. Use omctl preview down PREVIEW_ID apply, '
                         'then apply. No implicit overwrite/restart.')
    for r in records(LOCAL_REG):
        if r['port'] == d['port'] or r['hostname'] == d['hostname']:
            raise ValueError('Hostname/port already registered.')
    # Fail if a non-registry listener owns the port.
    import socket as s
    with s.socket() as sock:
        sock.bind((DEV_LAN, d['port']))
    user_dir(APP_HOMES / d['id'])
    atomic(p, json.dumps(d, indent=2) + '\n')
    up = UNIT_DIR / f"om-preview-{d['id']}.service"
    atomic(up, unit(d))
    run(['systemctl', 'daemon-reload'])
    try:
        run(['systemctl', 'enable', '--now', up.name])
        ok = False
        for _ in range(30):
            code, _ = capture(['curl', '--fail', '--silent', '--max-time', '2',
                               '-H', 'Host: ' + d['hostname'],
                               f"http://{DEV_LAN}:{d['port']}{d['health_path']}"], timeout=4)
            if code == 0:
                ok = True
                break
            time.sleep(1)
        if not ok:
            raise ValueError('Preview failed health check; inspect journalctl -u ' + up.name)
    except Exception:
        try:
            remove(d['id'])
        except Exception as cleanup:
            print('Cleanup also failed: ' + str(cleanup), file=sys.stderr)
        raise
    return d


def expire_local():
    for d in records(LOCAL_REG):
        if utc_parse(d['expires_at']) <= iso_now():
            remove(d['id'])
            print('Expired ' + d['id'])


def local_main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    require_host(DEV_HOST)
    LOCAL_REG.mkdir(parents=True, exist_ok=True)
    action = argv[0] if argv else ''
    with lock(LOCKS['preview-local']):
        if action == 'apply' and len(argv) == 2:
            ensure_edge_preview_lock()
            # stdout is JSON; systemctl/nginx diagnostics go to stderr.
            print(json.dumps(apply_local(argv[1])))
        elif action == 'remove' and len(argv) == 2:
            ensure_edge_preview_lock()
            remove(argv[1])
        elif action == 'expire':
            expire_local()
        elif action == 'list':
            # One record per line: the console reads each line on its own, and a
            # warning merged into the stream cannot corrupt the records around it.
            for record in records(LOCAL_REG):
                print(json.dumps(record, sort_keys=True))
        else:
            raise ValueError('Usage: omctl preview local apply MANIFEST|remove ID|expire|list')
    return 0


# ---------- owner workflow (j3w1) ----------

def local_list() -> None:
    """The local previews, through root's helper. sudo's own complaint ("no new
    privileges", "a password is required") becomes one sentence that says where the
    command does work, instead of sudo's lines followed by a Python argv."""
    try:
        run(['sudo', '-n', ENTRY, 'preview', 'local', 'list'], stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as e:
        said = (e.stderr or '').strip()
        if not inspectable(e.returncode, said):
            raise ValueError('Local previews cannot be listed from this context: sudo is refused here ('
                             + said.splitlines()[0].removeprefix('sudo: ').rstrip('.')
                             + '). Run omctl preview list in an owner shell.') from None
        if said:
            print(said, file=sys.stderr)
        raise ValueError('Listing local previews failed (exit ' + str(e.returncode) + ').') from None


def deploy_main(argv=None) -> int:
    import os
    argv = list(sys.argv[1:] if argv is None else argv)
    require_host(DEV_HOST, root=False)
    if os.geteuid() == 0:
        import om_settings
        raise ValueError(f"Run omctl preview as {om_settings.core_snapshot()['linux_user']}, not through sudo; it invokes the root "
                         'helper itself.')
    action = argv[0] if argv else ''
    if action in ('plan', 'apply') and len(argv) == 2:
        p = manifest_path(argv[1])
        import yaml
        d = validate_manifest(yaml.safe_load(p.read_text()), p.parent.parent, config()['repos'])
        planned = preview_plan(edge_call, d)
        if action == 'plan':
            print(json.dumps(d, indent=2))
            return 0
        out = run(['sudo', '-n', ENTRY, 'preview', 'local', 'apply', str(p)],
                  stdout=subprocess.PIPE, timeout=150).stdout
        live = json.loads(out)
        try:
            if any(live.get(k) != v for k, v in d.items() if k != 'expires_at'):
                raise ValueError('Local record changed after planning.')
            publish(edge_call, live, planned)
        except Exception:
            print('Publication did not complete; stopping local app. Any remaining edge route '
                  'will expire independently.', file=sys.stderr)
            try:
                cleanup = run(['sudo', '-n', ENTRY, 'preview', 'local', 'remove', live['id']],
                              check=False, timeout=150)
            except (OSError, subprocess.SubprocessError) as cleanup_error:
                print(f'LOCAL CLEANUP FAILED ({cleanup_error}): inspect the preview service immediately; '
                      'its expiry timer remains the fallback.', file=sys.stderr)
            else:
                if cleanup.returncode:
                    print('LOCAL CLEANUP FAILED: inspect the preview service immediately; its expiry '
                          'timer remains the fallback.', file=sys.stderr)
            raise
    elif action == 'down' and len(argv) == 2:
        ident = name(argv[1])
        listing = run(['sudo', '-n', ENTRY, 'preview', 'local', 'list'], stdout=subprocess.PIPE)
        selected = [r for r in map(json.loads, listing.stdout.splitlines()) if r['id'] == ident]
        if len(selected) > 1:
            raise ValueError('Ambiguous local deployment ID.')
        # Stopping the local application first prevents new or existing requests from
        # reaching it even if edge connectivity is down.
        run(['sudo', '-n', ENTRY, 'preview', 'local', 'remove', ident])
        try:
            if not selected:
                print('No local hostname mapping. Remote state unknown. Check the gateway route list.')
                return 1
            if not close_preview(edge_call, selected[0]['hostname']):
                print('Preview already absent from gateway.')
        except Exception:
            edge_unreachable('The local application is stopped; the edge route remains '
                         'until its own expiry removes it.')
            raise
    elif action == 'list':
        # The markers and the children's own output share this stream. Without the
        # flush they are block-buffered whenever stdout is not a terminal, so every
        # marker lands after the section it labels -- which is how the console's
        # parser came to read a healthy fleet as zero previews.
        print('LOCAL', flush=True)
        local_list()
        print('EDGE', flush=True)
        try:
            import datetime as dt
            for host, row in sorted(edge_routes(edge_call).items()):
                if row['kind'] == 'preview':
                    expiry = dt.datetime.fromtimestamp(row['expires_at'], dt.timezone.utc).isoformat()
                    print(json.dumps(dict(id=host, hostname=host, expires_at=expiry), sort_keys=True))
        except Exception:
            print(EDGE_UNAVAILABLE, flush=True)
            edge_unreachable('The local previews above are complete; edge previews were '
                         'not listed.')
            raise
    else:
        raise ValueError('Usage: omctl preview plan PATH/.om/deploy.yaml; '
                         'omctl preview apply PATH/.om/deploy.yaml; '
                         'omctl preview down PREVIEW_ID apply; omctl preview list')
    return 0
