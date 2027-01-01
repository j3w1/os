"""The authenticated owner's Phone view and its selected-phone controls."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import re
import secrets
from time import monotonic
from types import SimpleNamespace

from om_browser_ui import web

from .control import Refused, Session, plain_label
from .fold import FoldPhone
from .fold_rfb import QUALITY
from .phone import FIELDS, FOLD, phone_adb_detail
from .phone_stream import MAX_IMAGE, WIDTH_LIMIT, PhoneStream, PictureRetired


CONTROL = {'takeover', 'resume', 'stop'}
INPUT = {action: FIELDS[action] | {'epoch'} for action in ('key', 'tap', 'swipe', 'type')}
INPUT.update(rotate={'epoch'}, type_draft={'epoch', 'text'}, launch={'epoch'})
INPUT['pointer'] = {'epoch', 'state', 'x', 'y', 'press_id'}
INPUT['paint'] = {'epoch'}
INPUT['profile'] = {'epoch', 'profile'}
KEYS = {'back': 'KEYCODE_BACK', 'home': 'KEYCODE_HOME', 'recents': 'KEYCODE_APP_SWITCH',
        'return': 'KEYCODE_ENTER', 'backspace': 'KEYCODE_DEL'}
ADB_KEYS = {key: 'KEYCODE_' + key.upper() for key in (
    'escape', 'tab', 'forward_del', 'dpad_up', 'dpad_down', 'dpad_left', 'dpad_right',
    'move_home', 'move_end', 'page_up', 'page_down',
)}
VIEW_LIMIT = 64
RETIREMENT_LIMIT = 8
ROTATION_SECONDS = 5
FRAME_TIMEOUT = 40
REFUSAL_QUIET_SECONDS = 60
REFUSAL_LIMIT = 64
PHONE_ACTIONS = CONTROL | INPUT.keys() | {'list', 'route', 'set_route', 'close', 'frame', 'forget_frame', 'connect', 'quality', 'set_quality'}
PERCENT_S_NOTE = ("This text has %s, which the phone's input would turn into a space. "
                  "Type those two characters with the keyboard.")


class PhoneView:
    def __init__(self, controller):
        self.ctl = controller
        self.incarnation = secrets.token_hex(8)
        self.views = {}
        self.frames = {}
        self.active = {}
        self.selections = {}  # tab -> (lifetime, selected phone); a closed tab selects None
        self.selection_occurrences = {}  # tab -> opaque identity for the active selection occurrence
        self.enrollments = {}  # tab -> (lifetime, selected phone, session, scope, route)
        self.retirements = {}  # tab -> (lifetime, phone, session, scope, {token: (reason, cause)})
        self.geometry = {}
        self.committed_geometry = {}  # phone -> (bounds, display)
        self.rotations = {}  # phone -> (target orientation, earliest time to verify unchanged, phone panel)
        self.sharp_tasks = {}
        self.refusals = {}
        self.streams = {}
        self.stream_controls = set()
        self.adb_samples = {}
        self.applied_quality = {}  # phone -> (vnc generation, applied saved quality revision, applied quality)
        self.preset_retired = {}  # frame_key -> (old stream id, lifetime, session, scope, target revision)

    def journal_refusal(self, doc, error):
        action = doc.get('action') if isinstance(doc, dict) else None
        phone = doc.get('phone') if isinstance(doc, dict) else None
        if not isinstance(action, str) or action not in PHONE_ACTIONS:
            action = 'request'
        if phone not in (FOLD, 'dev phone'):
            phone = 'unspecified'
        details = (getattr(error, 'connect_failure', None) or error).details
        details.setdefault('reason', error.code)
        key = (action, phone, error.code,
               *(details.get(k) for k in ('phase', 'reason', 'errno', 'exit_status', 'stderr')))
        now = monotonic()
        previous = self.refusals.pop(key, None)
        self.refusals[key] = now
        if len(self.refusals) > REFUSAL_LIMIT:
            self.refusals.pop(next(iter(self.refusals)))
        if previous is None or now - previous >= REFUSAL_QUIET_SECONDS:
            detail = f'phone={phone} ' + phone_adb_detail(error, action)
            self.ctl.journal(op='phone.owner.failure', principal='owner_viewer', kind=action,
                             outcome='refused:' + error.code, detail=detail)

    def phones(self):
        # The owner picker and app lookup share phone's ADB pairing prerequisite, including for VNC.
        return {name: phone for name, phone in self.ctl.phones.items()
                if phone is self.ctl.phone or phone.adb.paired()}

    def saved_quality(self, phone):
        routes = getattr(self.ctl, 'phone_routes', None)
        vnc = getattr(phone, 'vnc', None)
        if routes is not None and vnc is not None and hasattr(vnc, 'connected_profile'):
            return routes.vnc_quality(phone.name)
        return None

    def quality_revision(self, phone):
        routes = getattr(self.ctl, 'phone_routes', None)
        return routes.vnc_quality_version(phone.name) if routes is not None else None

    def applied_quality_revision(self, phone):
        applied = self.applied_quality.get(phone.name)
        vnc = getattr(phone, 'vnc', None)
        if applied is None or vnc is None:
            return None
        generation = vnc.generation()
        if (generation is None or applied[0] != generation
                or getattr(vnc, 'profile', None) != applied[2]
                or getattr(vnc, 'connected_profile', None) != applied[2]):
            return None
        return applied[1]

    def clear_preset_retired(self, name):
        for key in tuple(self.preset_retired):
            if key[0] == name:
                self.preset_retired.pop(key, None)

    def live_fold_vnc_stream(self, phone, generation, key, existing):
        name = phone.name
        if (key[0] != name or existing.phone is not phone or existing.route != 'vnc'
                or existing.vnc is not phone.vnc or existing.generation != generation):
            return False
        connection = existing.connection
        egress = existing.egress
        if (not existing.attached or connection is None or egress is None
                or existing.session is None or existing.session_live is None):
            return False
        if ((callable(getattr(connection, 'is_closing', None)) and connection.is_closing())
                or (callable(getattr(egress, 'is_closing', None)) and egress.is_closing())
                or existing.transport_closing()
                or not existing.session_live()):
            return False
        tab, lifetime = existing.lifetime
        if self.selections.get(tab) != (lifetime, name):
            return False
        if self.enrollments.get(tab) != (lifetime, name, existing.session, existing.scope, 'vnc'):
            return False
        if existing.scope is not None and self.ctl.phone_routes.version(existing.scope[0]) != existing.scope[1]:
            return False
        return True

    def quality_status(self, phone, *, stream=None):
        saved = self.saved_quality(phone)
        if saved is None:
            return {}
        vnc = phone.vnc
        revision = self.quality_revision(phone)
        applied = self.applied_quality_revision(phone)
        result = {
            'vnc_quality': saved,
            'vnc_quality_pending': vnc.connected_profile != saved,
            'vnc_incarnation': self.incarnation,
        }
        if revision is not None:
            result['vnc_quality_revision'] = revision
        if vnc.generation() is not None:
            effective = 'lq' if vnc.profile == 'saver' else vnc.profile
            if effective in QUALITY:
                result['vnc_effective_quality'] = effective
            if vnc.view_size is not None:
                nominal = QUALITY[saved].size
                mismatch = nominal is not None and tuple(sorted(vnc.view_size)) != nominal
                if mismatch or effective != saved:
                    width, height = vnc.view_size
                    result['vnc_quality_size'] = f'{width}×{height}'
            if vnc.profile_notice:
                result['vnc_notice'] = vnc.profile_notice
            if applied is not None:
                result['vnc_applied_revision'] = applied
                if (stream is not None and stream.replaced_stream_id is not None
                        and stream.applied_revision == applied):
                    result['vnc_replaced_stream_id'] = stream.replaced_stream_id
        return result

    def check_quality_enrollment(self, phone, route, frame_key, lifetime, scope, session):
        name, tab = frame_key
        enrolled = self.enrollments.get(tab)
        if enrolled is None:
            raise Refused('stale_view', 'Open the current Phone view.', reason='view_unregistered')
        enrolled_lifetime, enrolled_phone, enrolled_session, enrolled_scope, enrolled_route = enrolled
        if enrolled_lifetime != lifetime:
            raise Refused('stale_view', 'Open the current Phone view.', reason='lifetime_changed')
        if enrolled_phone != name:
            raise Refused('stale_view', 'Open the current Phone view.', reason='phone_changed')
        if session is None or enrolled_session is not session:
            raise Refused('stale_view', 'Open the current Phone view.', reason='session_mismatch')
        if enrolled_scope != scope:
            raise Refused('stale_view', 'Open the current Phone view.', reason='scope_mismatch')
        if enrolled_route != 'vnc' or (route or phone.route_name()) != 'vnc':
            raise Refused('stale_view', 'Open the current Phone view.', reason='route_changed')

    def quality_preference(self, doc, phone, session):
        saving = doc['action'] == 'set_quality'
        fields = {'action', 'phone', 'quality', 'expected_version'} if saving else {'action', 'phone'}
        if set(doc) != fields or session is None:
            raise Refused('invalid', 'Choose LQ, MQ or HQ for phone.', reason='invalid_fields')
        routes = getattr(self.ctl, 'phone_routes', None)
        if routes is None:
            raise Refused('phone_unavailable', 'Choose an available phone.')
        if phone.name != FOLD or routes.vnc_quality(phone.name) is None:
            raise Refused('invalid', 'Picture quality is only available for phone.', reason='invalid_quality')
        if not saving:
            return {'phone': phone.name, 'quality': routes.vnc_quality(phone.name),
                    'version': routes.vnc_quality_version(phone.name)}
        saved, version = routes.save_vnc_quality(
            phone.name, doc['quality'], expected_version=doc['expected_version'],
        )
        vnc = getattr(phone, 'vnc', None)
        if vnc is not None and hasattr(vnc, 'timed_out_quality'):
            vnc.timed_out_quality = None
        self.ctl.journal(op='phone.owner.quality', principal='owner_viewer', detail=phone.name, outcome='ok')
        return {'done': True, 'phone': phone.name, 'quality': saved, 'version': version}

    def app_route(self, doc, phones):
        saving = doc['action'] == 'set_route'
        fields = {'action', 'package', 'phone', 'route', 'route_version'} if saving else {'action', 'package'}
        if set(doc) != fields:
            raise Refused('invalid', 'Choose an Android package and, to save, a phone route.', reason='app_route_fields')
        routes = self.ctl.phone_routes
        if routes is None:
            raise Refused('phone_unavailable', 'Choose an available phone.')
        package = doc['package']
        name, route = routes.resolve(package)
        choices = [{'phone': name, 'route': route} for name, phone in phones.items() for route in phone.routes()]
        if saving:
            name, route = doc['phone'], doc['route']
            version = doc['route_version']
            if type(version) is not int or {'phone': name, 'route': route} not in choices:
                raise Refused('invalid', 'Choose an available phone route.', reason='unavailable_route_choice')
            routes.check(package, version)
            change = routes.save(package, name, route)
            if change is not None:
                _, affected = change

                def stale_scope(scope):
                    return (scope is not None and scope[0] in affected
                            and scope[1] != routes.version(scope[0]))

                for phone in self.ctl.phones.values():
                    phone.app_route_changed(affected)
                retire_keys = {
                    key for key, (identity, _) in self.frames.items()
                    if stale_scope(identity[-1])
                }
                retire_keys.update(
                    key for key, stream in self.streams.items()
                    if stale_scope(stream.scope)
                )
                for key in retire_keys:
                    self.retire_frame(key)
                for tab, entry in tuple(self.retirements.items()):
                    if stale_scope(entry[3]):
                        self.retirements.pop(tab, None)
                for key, info in tuple(self.preset_retired.items()):
                    if stale_scope(info[3]):
                        self.preset_retired.pop(key, None)
                for active_scope, _, task in tuple(self.active.values()):
                    if stale_scope(active_scope):
                        task.cancel('phone route changed')
                self.ctl.journal(op='phone.owner.set_route', principal='owner_viewer', detail=name, outcome='ok')
        return {'package': package, 'phone': name, 'route': route, 'route_version': routes.version(package),
                'available': {'phone': name, 'route': route} in choices, 'choices': choices}

    def forget_frame(self, name, token):
        key = (name, None)
        frame = self.frames.get(key)
        if frame is not None and frame[1] == token:
            del self.frames[key]
            _, active_token, task = self.active.get(name, (None, None, None))
            if active_token == token:
                task.cancel('phone view changed')

    async def request(self, doc, session=None, *, session_live=None):
        if not isinstance(doc, dict) or not isinstance(doc.get('action'), str):
            raise Refused('invalid', 'Choose a Phone action.', reason='missing_action')
        action = doc['action']
        phones = self.phones()
        if action == 'list' and set(doc) == {'action'}:
            return {'phones': [{'name': name, **({'platform': 'Android 15'} if phone is self.ctl.phone else {})}
                               for name, phone in phones.items()]}
        if action in ('route', 'set_route'):
            return self.app_route(doc, phones)
        if action == 'close':
            if set(doc) != {'action', 'view', 'lifetime'}:
                raise Refused('invalid', 'Use the current Phone view.', reason='invalid_view')
            tab, lifetime = self.view_id(doc)
            self.select(tab, lifetime, None, session=session)
            return {'done': True}
        name = doc.get('phone')
        if not isinstance(name, str) or name not in phones:
            raise Refused('phone_unavailable', 'Choose an available phone.')
        phone = phones[name]
        if action in ('quality', 'set_quality'):
            return self.quality_preference(doc, phone, session)
        fields = set(doc) - {'action', 'phone'}
        scope = route = None
        if 'package' in doc or 'route_version' in doc:
            if not {'package', 'route_version'} <= fields or type(doc['route_version']) is not int:
                raise Refused('invalid', 'Use the current app route.', reason='invalid_route_version')
            package = doc['package']
            target, route = self.ctl.phone_routes.resolve(package)
            scope = package, doc['route_version']
            self.ctl.phone_routes.check(*scope)
            if name != target:
                raise Refused('stale_route', 'The app route changed. Select it again before sending input.')
            fields -= {'package', 'route_version'}
        control = phone.control
        if action == 'forget_frame' and fields == {'epoch'} and type(doc['epoch']) is int:
            self.forget_frame(name, doc['epoch'])
            return {'done': True}
        if action in CONTROL:
            if action == 'resume':
                if fields != {'control_version'} or type(doc['control_version']) is not int:
                    raise Refused('invalid', 'Use the current Phone control version.', reason='invalid_control_version')
                # Compare and change in the same admission step, with no await before owner_change.
                if doc['control_version'] != control.epoch:
                    raise Refused('stale_control', 'Phone control changed. Try again from the current view.')
            elif fields:
                raise Refused('invalid', 'Use the fields for the requested Phone action.', reason='invalid_fields')
            phone.owner_change(action)
            self.ctl.journal(op='phone.owner.' + action, principal='owner_viewer', detail=name, outcome='ok')
            return {'mode': control.mode, 'control_version': control.epoch}
        tab, lifetime = None, None
        if fields & {'view', 'lifetime'}:
            tab, lifetime = self.view_id(doc)
            fields -= {'view', 'lifetime'}
        frame_key = (name, tab)

        selection_occurrence = None

        def check_view():
            if scope is not None:
                self.ctl.phone_routes.check(*scope)
            if tab is not None:
                selected = self.selections.get(tab)
                if selected is None:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='view_unregistered')
                if selected[0] != lifetime:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='lifetime_changed')
                if selected[1] is None:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='view_closed')
                if selected[1] != name:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='phone_changed')
                enrolled = self.enrollments.get(tab)
                if enrolled is not None:
                    if enrolled[2] is not session:
                        raise Refused('stale_view', 'Open the current Phone view.', reason='session_mismatch')
                    if isinstance(phone, FoldPhone) and enrolled[3] != scope:
                        raise Refused('stale_view', 'Open the current Phone view.', reason='scope_mismatch')
                if selection_occurrence is not None and self.selection_occurrences.get(tab) is not selection_occurrence:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='view_unregistered')

        refresh = doc.get('refresh', False)
        select_route = False
        stream = False
        if action == 'frame':
            requested = doc.get('select_route', False)
            stream = doc.get('stream', False)
            if (fields - {'refresh', 'select_route', 'stream'} or type(refresh) is not bool or type(requested) is not bool
                    or type(stream) is not bool or (stream and (session is None or tab is None))
                    or (requested and (tab is None or route is None or not refresh))):
                raise Refused('invalid', 'Use the fields for the requested Phone action.', reason='invalid_fields')
            # Record a switch before waiting on either phone's input lock.
            if tab is not None and refresh:
                select_route = self.select(
                    tab, lifetime, name, session=session, scope=scope, route=route or phone.route_name(),
                ) and requested
            if tab is not None:
                check_view()
                selection_occurrence = self.selection_occurrences.get(tab)
            if not stream and frame_key in self.streams:
                self.retire_frame(frame_key)
        elif action not in INPUT or fields != INPUT[action] or type(doc['epoch']) is not int:
            raise Refused('invalid', 'Use the fields for the requested Phone action.', reason='invalid_fields')
        elif action in {'rotate', 'type_draft', 'launch', 'pointer', 'paint'} and tab is None:
            raise Refused('invalid', 'Use the current Phone view.', reason='invalid_view')

        view = self.views.get(name)
        if view is None:
            view = self.views[name] = Session('phone-owner', SimpleNamespace(kind='owner'), kind='ui')
        control.tick()
        epoch = control.epoch
        if action == 'frame':
            return await self.frame(phone, view, epoch, frame_key, check_view, scope, route,
                                    refresh=refresh, select_route=select_route,
                                    stream_view=(session, lifetime) if stream else None,
                                    session=session)
        if action == 'paint':
            return await self.paint(phone, view, epoch, frame_key, check_view, scope, doc['epoch'],
                                    session=session, session_live=session_live)
        async with self.admitted(phone, epoch, check_view, frame_key, scope, doc['epoch']):
            return await self.input(phone, view, action, doc, epoch, frame_key, check_view, scope, session=session)

    @staticmethod
    def check_epoch(control, epoch):
        if control.epoch != epoch:
            raise Refused('phone_interrupted', 'Phone control changed. Refresh the phone screen.')

    @asynccontextmanager
    async def admitted(self, phone, epoch, check_view, frame_key, scope, token=None):
        control = phone.control
        async with control.lock:
            self.check_epoch(control, epoch)
            check_view()
            name, _ = frame_key
            task = phone.active = asyncio.current_task()
            self.active[name] = (scope, token, task)
            try:
                yield
            except asyncio.CancelledError:
                if control.epoch != epoch or (scope is not None and self.ctl.phone_routes.version(scope[0]) != scope[1]):
                    raise Refused('phone_interrupted', 'Phone control changed during the operation.') from None
                check_view()
                if token is not None and self.frames.get(frame_key, (None, None))[1] != token:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='frame_changed') from None
                raise
            finally:
                if self.active.get(name) == (scope, token, task):
                    self.active.pop(name, None)
                if phone.active is task:
                    phone.active = None

    @staticmethod
    def view_id(doc):
        tab, lifetime = doc.get('view'), doc.get('lifetime')
        if (not isinstance(tab, str) or not re.fullmatch(r'[0-9a-f]{32}', tab)
                or type(lifetime) is not int or not 0 < lifetime < 2 ** 53):
            raise Refused('invalid', 'Use the current Phone view.', reason='invalid_view')
        return tab, lifetime

    def select(self, tab, lifetime, name, *, session=None, scope=None, route=None):
        enrolled = self.enrollments.get(tab)
        if enrolled is not None and enrolled[2] is not session:
            raise Refused('stale_view', 'Open the current Phone view.', reason='session_mismatch')
        previous = self.selections.get(tab)
        if previous is not None:
            if lifetime <= previous[0]:
                return False
            self.retirements.pop(tab, None)
            self.retire_frame((previous[1], tab))
        self.selections[tab] = (lifetime, name)
        if name is None:
            self.selection_occurrences.pop(tab, None)
            self.enrollments.pop(tab, None)
        else:
            self.selection_occurrences[tab] = object()
            self.enrollments[tab] = (lifetime, name, session, scope, route)
        if len(self.selections) > VIEW_LIMIT:
            oldest = next(iter(self.selections))
            _, phone = self.selections.pop(oldest)
            self.selection_occurrences.pop(oldest, None)
            self.enrollments.pop(oldest, None)
            self.retirements.pop(oldest, None)
            self.retire_frame((phone, oldest))
        return True

    def retirement_reason(self, tab, lifetime, name, session, scope, token):
        if tab is None or lifetime is None or session is None or token is None:
            return None
        entry = self.retirements.get(tab)
        if entry is None:
            return None
        saved_lifetime, saved_phone, saved_session, saved_scope, records = entry
        if (saved_lifetime != lifetime or saved_phone != name
                or saved_session is not session or saved_scope != scope):
            return None
        return records.get(token)

    def fresh_token(self, tab, exclude=None):
        entry = self.retirements.get(tab) if tab is not None else None
        known = entry[4] if entry is not None else ()
        while True:
            token = secrets.randbits(52)
            if token and token != exclude and token not in known:
                return token

    def record_retirement(self, stamp, reason, cause):
        tab, lifetime = stamp.lifetime
        if tab is None or stamp.session is None:
            return False
        if self.selections.get(tab) != (lifetime, stamp.phone):
            return False
        enrolled = self.enrollments.get(tab)
        if enrolled is not None and (
                enrolled[0] != lifetime or enrolled[1] != stamp.phone
                or enrolled[2] is not stamp.session or enrolled[3] != stamp.scope):
            return False
        frame_key = (stamp.phone, tab)
        if self.streams.get(frame_key) is not stamp.stream:
            return False
        if (stamp.stream.connection is not stamp.writer
                or stamp.stream.attachment is not stamp.attachment):
            return False
        entry = self.retirements.get(tab)
        if (entry is None or entry[0] != lifetime or entry[1] != stamp.phone
                or entry[2] is not stamp.session or entry[3] != stamp.scope):
            records = {}
            self.retirements[tab] = (lifetime, stamp.phone, stamp.session, stamp.scope, records)
        else:
            records = entry[4]
        if stamp.token in records:
            return False
        records[stamp.token] = (reason, cause)
        while len(records) > RETIREMENT_LIMIT:
            records.pop(next(iter(records)))
        return True

    def invalidate_adb_sample(self, stamp):
        saved = self.adb_samples.get(stamp.phone)
        if saved is None:
            return
        key = (stamp.generation, stamp.control_epoch, stamp.geometry, stamp.display)
        if saved[0] == key:
            self.adb_samples.pop(stamp.phone, None)

    def retire_issued_picture(self, stamp, *, wake=False, invalidate_sample=False):
        frame_key = (stamp.phone, stamp.lifetime[0])
        expected = (stamp.identity, stamp.token)
        if self.streams.get(frame_key) is stamp.stream:
            if self.frames.get(frame_key) == expected:
                self.frames.pop(frame_key, None)
            if stamp.stream.picture == expected:
                if wake:
                    stamp.stream.retire_picture()
                else:
                    stamp.stream.epoch = stamp.stream.picture = stamp.stream.initial = None
            if (invalidate_sample and stamp.stream.connection is stamp.writer
                    and stamp.stream.attachment is stamp.attachment):
                self.invalidate_adb_sample(stamp)

    def retire_phone_pictures(self, name, *, exclude=None):
        self.adb_samples.pop(name, None)
        for key, stream in tuple(self.streams.items()):
            if key[0] == name and key != exclude:
                self.frames.pop(key, None)
                stream.retire_picture()

    def invalidate_geometry(self, phone, *, exclude=None):
        name = phone.name
        self.geometry[name] = self.geometry.get(name, 0) + 1
        self.committed_geometry.pop(name, None)
        view_session = self.views.get(name)
        if view_session is not None:
            if isinstance(phone, FoldPhone):
                phone.forget_observation(view_session)
            else:
                phone.bounds.pop(view_session, None)
        self.retire_phone_pictures(name, exclude=exclude)

    def committed_geometry_matches(self, phone, size, display):
        committed = self.committed_geometry.get(phone.name)
        if committed is not None:
            return committed[0] == size and (display is None or committed[1] == display)
        view_session = self.views.get(phone.name)
        if view_session is not None and phone.bounds.get(view_session) != size:
            return False
        if display is not None and (view_session is None or phone.picture_display(view_session) != display):
            return False
        return True

    def retire_stream(self, stream, *, stamp=None, geometry_changed=False):
        frame_key = (stream.phone.name, stream.lifetime[0])
        if self.streams.get(frame_key) is not stream:
            return False
        if stamp is not None and (
            stream.connection is not stamp.writer
            or stream.attachment is not stamp.attachment
            or stream.picture != (stamp.identity, stamp.token)
        ):
            return False
        if geometry_changed:
            self.invalidate_geometry(stream.phone, exclude=frame_key)
        self.retire_frame(frame_key)
        return True

    def retire_frame(self, frame_key):
        self.frames.pop(frame_key, None)
        self.preset_retired.pop(frame_key, None)
        stream = self.streams.pop(frame_key, None)
        if stream is not None:
            stream.stop()
            if not any(key[0] == frame_key[0] for key in self.streams):
                self.adb_samples.pop(frame_key[0], None)
        sharp = self.sharp_tasks.pop(frame_key, None)
        if sharp is not None:
            sharp.cancel()

    def check_stream(self, stream, *, source=True, writer=None, attachment=None):
        phone = stream.phone
        name = phone.name
        tab, lifetime = stream.lifetime
        if self.streams.get((name, tab)) is not stream:
            raise Refused('stale_view', 'Open the current Phone view.', reason='stream_retired')
        if writer is not None and stream.connection is not writer:
            raise Refused('stale_view', 'Open the current Phone view.', reason='stream_retired')
        if attachment is not None and stream.attachment is not attachment:
            raise Refused('stale_view', 'Open the current Phone view.', reason='stream_retired')
        if stream.transport_closing(writer):
            raise Refused('stale_view', 'Open the current Phone view.', reason='stream_disconnected')
        selected = self.selections.get(tab)
        if selected is None:
            raise Refused('stale_view', 'Open the current Phone view.', reason='view_unregistered')
        if selected[0] != lifetime:
            raise Refused('stale_view', 'Open the current Phone view.', reason='lifetime_changed')
        if selected[1] is None:
            raise Refused('stale_view', 'Open the current Phone view.', reason='view_closed')
        if selected[1] != name:
            raise Refused('stale_view', 'Open the current Phone view.', reason='phone_changed')
        enrolled = self.enrollments.get(tab)
        if enrolled is not None:
            if enrolled[0] != lifetime:
                raise Refused('stale_view', 'Open the current Phone view.', reason='lifetime_changed')
            if enrolled[1] != name:
                raise Refused('stale_view', 'Open the current Phone view.', reason='phone_changed')
            if enrolled[2] is not stream.session:
                raise Refused('stale_view', 'Open the current Phone view.', reason='session_mismatch')
            if enrolled[3] != stream.scope:
                raise Refused('stale_view', 'Open the current Phone view.', reason='scope_mismatch')
            if enrolled[4] != stream.route:
                raise Refused('stale_view', 'Open the current Phone view.', reason='route_changed')
        if phone.control.mode == 'stopped':
            raise Refused('stale_view', 'Open the current Phone view.', reason='phone_stopped')
        if name in self.rotations:
            raise Refused('stale_view', 'Open the current Phone view.', reason='phone_rotating')
        if phone.route_name() != stream.route:
            raise Refused('stale_view', 'Open the current Phone view.', reason='route_changed')
        if stream.route == 'vnc' and getattr(phone, 'vnc', None) is not stream.vnc:
            raise Refused('stale_view', 'Open the current Phone view.', reason='source_changed')
        if stream.session_live is not None and not stream.session_live():
            raise Refused('stale_view', 'Open the current Phone view.', reason='session_closed')
        if stream.scope is not None:
            self.ctl.phone_routes.check(*stream.scope)
        if source:
            current_generation = phone.generation()
            if current_generation != stream.generation:
                cause = 'offline' if current_generation is None else 'restarted'
                if stream.connection is not None and stream.attachment is not None:
                    live_stamp = stream.capture_stamp(stream.connection, stream.attachment)
                    if (live_stamp is not None
                            and self.frames.get((name, tab)) == (live_stamp.identity, live_stamp.token)
                            and phone.control.epoch == live_stamp.control_epoch
                            and self.geometry.get(name, 0) == live_stamp.geometry
                            and self.committed_geometry_matches(phone, live_stamp.size, live_stamp.display)):
                        self.record_retirement(live_stamp, 'service_generation_changed', cause)
                        self.retire_issued_picture(live_stamp, invalidate_sample=True)
                        stream.stop()
                raise Refused('stale_view', 'Open the current Phone view.',
                              reason='service_generation_changed', cause=cause)

    def check_stamp(self, stamp, *, source=True):
        stream = stamp.stream
        phone = stream.phone
        name = stamp.phone
        tab = stamp.lifetime[0]
        frame_key = (name, tab)
        self.check_stream(stream, source=False, writer=stamp.writer, attachment=stamp.attachment)
        if (stream.phone is not phone or stream.lifetime != stamp.lifetime
                or stream.session is not stamp.session or stream.scope != stamp.scope
                or stream.route != stamp.route or stream.vnc is not stamp.source
                or stream.size != stamp.size or stream.display != stamp.display):
            raise Refused('stale_view', 'Open the current Phone view.', reason='stream_retired')
        expected = (stamp.identity, stamp.token)
        geometry_ok = self.committed_geometry_matches(phone, stamp.size, stamp.display)
        if (stream.picture != expected or stream.epoch != stamp.token
                or self.frames.get(frame_key) != expected
                or phone.control.epoch != stamp.control_epoch
                or self.geometry.get(name, 0) != stamp.geometry
                or not geometry_ok):
            if stream.picture == expected:
                self.retire_issued_picture(stamp, wake=True)
            raise PictureRetired()
        if source:
            current_generation = phone.generation()
            if current_generation != stamp.generation:
                cause = 'offline' if current_generation is None else 'restarted'
                self.record_retirement(stamp, 'service_generation_changed', cause)
                self.retire_issued_picture(stamp, invalidate_sample=True)
                raise Refused('stale_view', 'Open the current Phone view.',
                              reason='service_generation_changed', cause=cause)

    def observe_source_loss(self, stamp):
        if stamp is None:
            return None
        stream = stamp.stream
        phone = stream.phone
        name = stamp.phone
        tab, lifetime = stamp.lifetime
        frame_key = (name, tab)
        if self.streams.get(frame_key) is not stream:
            return None
        if stream.connection is not stamp.writer or stream.attachment is not stamp.attachment:
            return None
        if self.selections.get(tab) != (lifetime, name):
            return None
        enrolled = self.enrollments.get(tab)
        if enrolled is not None and (
                enrolled[0] != lifetime or enrolled[1] != name
                or enrolled[2] is not stamp.session or enrolled[3] != stamp.scope
                or enrolled[4] != stamp.route):
            return None
        if phone.control.mode == 'stopped' or name in self.rotations:
            return None
        if stream.session_live is not None and not stream.session_live():
            return None
        if stamp.scope is not None and self.ctl.phone_routes.version(stamp.scope[0]) != stamp.scope[1]:
            return None
        expected = (stamp.identity, stamp.token)
        if (stream.picture != expected or stream.epoch != stamp.token
                or self.frames.get(frame_key) != expected
                or phone.control.epoch != stamp.control_epoch
                or self.geometry.get(name, 0) != stamp.geometry
                or stream.size != stamp.size or stream.display != stamp.display
                or not self.committed_geometry_matches(phone, stamp.size, stamp.display)):
            return None
        if phone.route_name() != stamp.route:
            return None
        if stamp.route == 'vnc' and getattr(phone, 'vnc', None) is not stamp.source:
            return None
        current_generation = phone.generation()
        if current_generation == stamp.generation:
            return None
        cause = 'offline' if current_generation is None else 'restarted'
        self.record_retirement(stamp, 'service_generation_changed', cause)
        self.retire_issued_picture(stamp, invalidate_sample=True)
        return 'service_generation_changed', cause

    def watch_control(self, phone):
        if phone.name in self.stream_controls:
            return
        self.stream_controls.add(phone.name)

        def changed(reason):
            self.adb_samples.pop(phone.name, None)
            if reason == 'stop':
                self.applied_quality.pop(phone.name, None)
                self.clear_preset_retired(phone.name)
            for key, stream in tuple(self.streams.items()):
                if key[0] == phone.name:
                    if reason == 'stop':
                        self.retire_frame(key)
                    else:
                        stream.pause()
        phone.control.listeners.append(changed)

    async def capture_stream(self, stream, interval, *, stamp=None):
        phone = stream.phone
        check_failed = False

        def check():
            nonlocal check_failed
            try:
                if stamp is not None:
                    self.check_stamp(stamp, source=True)
                else:
                    self.check_stream(stream)
            except BaseException:
                check_failed = True
                raise

        async with phone.control.lock:
            check()
            key = (
                (stamp.generation, stamp.control_epoch, stamp.geometry, stamp.display)
                if stamp is not None
                else (stream.generation, phone.control.epoch, self.geometry.get(phone.name, 0), stream.display)
            )
            saved = self.adb_samples.get(phone.name)
            if saved is not None and saved[0] == key and asyncio.get_running_loop().time() - saved[1] < interval:
                return saved[2]
            if stream.display is None:
                try:
                    picture = await phone.capture(check)
                except Refused:
                    if not check_failed:
                        self.observe_source_loss(stamp)
                    raise
            else:
                try:
                    async with asyncio.timeout(FRAME_TIMEOUT):
                        data, display = await phone.capture_display_picture(check)
                except TimeoutError:
                    self.observe_source_loss(stamp)
                    raise Refused('phone_frame_timeout', 'The phone picture timed out. Try again.',
                                  phase='frame', reason='adb_timeout') from None
                except Refused as error:
                    if not check_failed:
                        if error.code == 'stale_view' and error.details.get('reason') == 'display_changed':
                            try:
                                check()
                            except (Refused, PictureRetired):
                                pass
                            else:
                                self.retire_stream(stream, stamp=stamp, geometry_changed=True)
                        else:
                            self.observe_source_loss(stamp)
                    raise
                if display != stream.display:
                    check()
                    self.retire_stream(stream, stamp=stamp, geometry_changed=True)
                    raise Refused('stale_view', 'phone display changed. Refresh the phone screen.',
                                  phase='frame', reason='display_changed')
                picture = data, (display.width, display.height)
            check()
            if self.streams.get((phone.name, stream.lifetime[0])) is stream:
                self.adb_samples[phone.name] = key, asyncio.get_running_loop().time(), picture
            return picture

    @staticmethod
    def check(phone, epoch, generation, route):
        if phone.control.epoch != epoch:
            raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason='control_changed')
        if phone.route_name() != route:
            raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason='route_changed')
        if phone.generation() != generation:
            raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason='source_changed')

    @staticmethod
    async def display(phone, check, logical=0):
        output = await phone.adb.shell('dumpsys window displays', timeout=5, before_dispatch=check)
        check()
        sections = re.split(rb'^[ \t]*Display:[ \t]*mDisplayId=([0-9]+)\b', output, flags=re.M)
        for display, details in zip(sections[1::2], sections[2::2]):
            if display != str(logical).encode():
                continue
            rotation = re.search(rb'\bmRotation=([0-3])\b', details)
            bounds = re.search(rb'\bcur=([1-9][0-9]*)x([1-9][0-9]*)\b', details)
            if rotation and bounds:
                return int(rotation[1]), (int(bounds[1]), int(bounds[2]))
        raise Refused('phone_adb', 'Could not read the current phone display.', reason='display_unreadable')

    async def frame(self, phone, view, epoch, frame_key, check_view, scope, route, *,
                    refresh=False, select_route=False, stream_view=None, session=None):
        control = phone.control
        name, tab = frame_key

        def publish(result, previous, previous_bounds, *, display_changed=False, stream=False, initial=None):
            check_view()
            width, height = phone.bounds[view]
            committed = self.committed_geometry.get(name)
            committed_bounds = committed[0] if committed is not None else previous_bounds
            current_display = phone.picture_display(view) if isinstance(phone, FoldPhone) and route == 'adb' else None
            # Returning to an earlier size cannot restore an earlier picture's input token.
            if ((width, height) != committed_bounds or display_changed
                    or (committed is not None and committed[1] != current_display)):
                self.geometry[name] = self.geometry.get(name, 0) + 1
                self.retire_phone_pictures(name, exclude=frame_key)
            self.committed_geometry[name] = ((width, height), current_display)
            identity = (epoch, generation, (width, height), self.geometry.get(name, 0), scope)
            selection_lifetime = self.selections[tab][0] if tab is not None and tab in self.selections else None
            retired = self.retirement_reason(tab, selection_lifetime, name, session, scope, previous[1]) if (
                previous is not None and tab is not None and session is not None
            ) else None
            feed = self.streams.get(frame_key) if stream else None
            stream_matches = (not stream) or (
                previous is not None and feed is not None
                and feed.picture == previous and feed.epoch == previous[1]
            )
            if (not refresh and previous is not None and previous[0] == identity
                    and retired is None and stream_matches):
                token = previous[1]
            else:
                exclude = previous[1] if previous is not None else (feed.last_token if feed is not None else None)
                token = self.fresh_token(tab, exclude)
            frame = {'width': width, 'height': height, 'epoch': token}
            self.frames[frame_key] = (identity, token)
            link = None
            if stream:
                feed.publish(generation, token, initial, identity=identity)
                frame.update(stream=True, stream_id=feed.id)
                link = feed.link_snapshot()
            else:
                picture = result['content'][0]
                frame['data'] = picture['data']
                if picture['mimeType'] == 'image/jpeg':
                    frame['mime'] = 'image/jpeg'
            if len(self.frames) > VIEW_LIMIT:
                self.retire_frame(next(iter(self.frames)))
            reply = {**status, 'status': 'ready', 'route': route, 'frame': frame}
            if activity := control.activity():
                label = plain_label(activity['identity'].get('role') or activity['who'], 80)
                if label:
                    reply['agent_label'] = label
            if link is not None:
                reply['phone_link'] = link
            return reply

        def register(size, initial=None, display=None):
            if stream_view is None or not all(0 < n <= WIDTH_LIMIT for n in size):
                return False
            session, lifetime = stream_view
            existing = self.streams.get(frame_key)
            if (existing is not None and existing.size == size and existing.display == display
                    and existing.route == route and existing.scope == scope and existing.session is session
                    and existing.lifetime == (tab, lifetime)):
                return True
            if existing is not None:
                self.retire_frame(frame_key)
            self.watch_control(phone)
            replaced_id = applied_rev = None
            if route == 'vnc':
                retired = self.preset_retired.pop(frame_key, None)
                current_applied = self.applied_quality_revision(phone)
                if (retired is not None and current_applied is not None
                        and retired[1] == (tab, lifetime) and retired[2] is session
                        and retired[3] == scope and retired[4] == current_applied):
                    replaced_id, applied_rev = retired[0], current_applied
            self.streams[frame_key] = PhoneStream(
                self, phone, (tab, lifetime), session, scope, generation, route, size,
                initial=initial, display=display,
                replaced_stream_id=replaced_id, applied_revision=applied_rev,
            )
            return True

        def rotating():
            return {'mode': control.mode, 'control_version': epoch, 'status': 'rotating', 'route': route, 'frame': None}

        async with self.admitted(phone, epoch, check_view, frame_key, scope):
            status = {'mode': control.mode, 'control_version': epoch, 'status': 'offline', 'frame': None}
            requested = route or phone.route_name()
            if route is not None or isinstance(phone, FoldPhone):
                status['route'] = requested
            if tab is not None:
                enrolled = self.enrollments.get(tab)
                if (enrolled is not None and enrolled[:4] == (self.selections[tab][0], name, session, scope)
                        and scope is None and enrolled[4] != requested):
                    if enrolled[4] == 'vnc' and requested != 'vnc':
                        self.preset_retired.pop(frame_key, None)
                    self.enrollments[tab] = (enrolled[0], name, session, None, requested)
            quality = self.saved_quality(phone) if tab is not None and requested == 'vnc' else None
            if control.mode == 'stopped':
                self.retire_frame(frame_key)
                if quality is not None:
                    status.update(self.quality_status(phone))
                return status
            generation = phone.generation()
            if route is not None and route != phone.route_name():
                if not select_route or control.lease is not None:
                    self.retire_frame(frame_key)
                    if quality is not None:
                        status.update(self.quality_status(phone))
                    return {**status, 'status': 'busy', 'active_route': phone.route_name()}
                generation = None
            target_revision = self.quality_revision(phone) if quality is not None else None
            preset_switch = False
            if (quality is not None and requested == phone.route_name() and generation is not None
                    and phone.vnc.connected_profile != quality and control.lease is None):
                preset_switch = True
                retired_streams = {}
                for key, existing in tuple(self.streams.items()):
                    if self.live_fold_vnc_stream(phone, generation, key, existing):
                        retired_streams[key] = (existing.id, existing.lifetime, existing.session, existing.scope,
                                                target_revision)
                phone.vnc.stop()
                self.applied_quality.pop(name, None)
                for key in tuple(self.frames):
                    if key[0] == name:
                        self.retire_frame(key)
                for key in tuple(self.streams):
                    if key[0] == name:
                        self.retire_frame(key)
                for key, info in retired_streams.items():
                    self.preset_retired[key] = info
                    if len(self.preset_retired) > VIEW_LIMIT:
                        self.preset_retired.pop(next(iter(self.preset_retired)))
                generation = None
            if generation is None and control.lease is None:
                options = {'route': requested}
                if quality is not None:
                    options['profile'] = quality
                try:
                    if isinstance(phone, FoldPhone):
                        previous_route = phone.route_name()
                        captured_vnc = phone.vnc

                        def check_recovery():
                            self.check_epoch(control, epoch)
                            check_view()
                            if requested == 'adb' and phone.route_name() != previous_route:
                                raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                              reason='route_changed')
                            if requested == 'vnc' and phone.vnc is not captured_vnc:
                                raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                              reason='source_changed')

                        connected = await phone.connect_route(view, options, before_dispatch=check_recovery)
                    else:
                        connected = await phone.connect_route(view, options)
                except Refused as error:
                    if preset_switch:
                        self.clear_preset_retired(name)
                    if quality is None or error.code != 'phone_display':
                        raise
                    self.check_epoch(control, epoch)
                    check_view()
                    self.retire_frame(frame_key)
                    self.journal_refusal({'action': 'frame', 'phone': name}, error)
                    status.update(self.quality_status(phone))
                    if status['vnc_quality'] == quality:
                        status.update(status='refused', vnc_notice=str(error))
                    return status
                except BaseException:
                    if preset_switch:
                        self.clear_preset_retired(name)
                    raise
                self.check_epoch(control, epoch)
                check_view()
                if not connected and isinstance(phone, FoldPhone) and requested == 'adb':
                    failure = getattr(phone.adb, 'connect_failure', None)
                    if failure is not None:
                        self.journal_refusal({'action': 'connect', 'phone': name}, failure)
                if connected or route is None:
                    generation = phone.generation()
                if quality is not None:
                    effective = getattr(phone.vnc, 'profile', None)
                    if (connected and generation is not None
                            and phone.vnc.connected_profile == quality
                            and effective == quality):
                        self.applied_quality[name] = (generation, target_revision, quality)
                    else:
                        self.applied_quality.pop(name, None)
                        if preset_switch:
                            self.clear_preset_retired(name)
            route = phone.route_name()
            pending = self.rotations.get(name)
            if generation is None:
                self.retire_frame(frame_key)
                if pending is not None:
                    return rotating()
                if quality is not None:
                    status.update(self.quality_status(phone))
                if phone.status() == 'starting':
                    status['status'] = 'starting'
                return status

            def check():
                self.check(phone, epoch, generation, route)
                check_view()

            if route == 'adb':
                existing = self.streams.get(frame_key)
                previous_bounds = phone.bounds.get(view)
                fold = isinstance(phone, FoldPhone)
                previous_display = phone.picture_display(view) if fold else None
                committed = self.committed_geometry.get(name)
                if (pending is None and existing is not None and existing.route == route
                        and existing.generation == generation
                        and committed is not None and committed[0] == existing.size
                        and (previous_bounds is None or previous_bounds == existing.size)
                        and (not fold or (previous_display is not None and committed[1] == previous_display
                                          and existing.display == previous_display))
                        and register(existing.size, display=previous_display)):
                    phone.bounds[view] = existing.size
                    return publish(None, self.frames.get(frame_key), previous_bounds, stream=True)
                # A failed ADB frame must retire its old input token before releasing the lock.
                previous = self.frames.pop(frame_key, None)
                display = None
                if pending is not None:
                    target, deadline, panel = pending
                    probed_panel = None
                    if panel is not None:
                        probed_panel = (await phone.display_geometry(check, 'rotate')).panel
                        check()
                    if panel is None or probed_panel == panel:
                        display = await self.display(phone, check, panel[0] if panel is not None else 0)
                        if display[0] != target and control.clock() < deadline:
                            return rotating()
                check_failed = False

                def check_capture():
                    nonlocal check_failed
                    try:
                        check()
                    except BaseException:
                        check_failed = True
                        raise

                try:
                    async with asyncio.timeout(FRAME_TIMEOUT if fold else None):
                        if fold:
                            data, current = await phone.capture_display_picture(check_capture)
                            size = (current.width, current.height)
                        else:
                            data, size = await phone.capture(check_capture)
                            current = None
                except TimeoutError:
                    if not fold:
                        raise
                    raise Refused('phone_frame_timeout', 'The phone picture timed out. Try again.',
                                  phase='frame', reason='adb_timeout') from None
                except Refused as error:
                    if not check_failed and error.code == 'stale_view' and error.details.get('reason') == 'display_changed':
                        check()
                        if pending is not None:
                            return rotating()
                        self.invalidate_geometry(phone, exclude=frame_key)
                        self.retire_frame(frame_key)
                    raise
                check()
                if pending is not None:
                    if panel is None or current.panel == panel:
                        logical = panel[0] if panel is not None else 0
                        if (display is None or display[1] != size
                                or (current is not None and current.rotation != display[0])
                                or await self.display(phone, check, logical) != display):
                            return rotating()
                        if display[0] != target:
                            status['rotation'] = 'unchanged'
                check()
                if pending is not None and self.rotations.get(name) is pending:
                    del self.rotations[name]
                previous_bounds = phone.bounds.get(view)
                previous_display = phone.picture_display(view) if fold else None
                changed = previous_display is not None and current != previous_display
                if fold:
                    result = phone.observe_picture(view, data, current, epoch, generation=generation)
                else:
                    result = phone.observed_screenshot(view, data, *size, epoch)
                if stream_view is not None:
                    if (not fold or current is not None) and len(data) <= MAX_IMAGE and register(
                            size, data, display=current):
                        return publish(None, previous, previous_bounds, stream=True, initial=data,
                                       display_changed=changed)
                    if frame_key in self.streams:
                        self.retire_frame(frame_key)
                        previous = None
                return publish(result, previous, previous_bounds, display_changed=changed)
            if pending is not None:
                return rotating()
            vnc, previous = phone.vnc, self.frames.get(frame_key)
            profile = getattr(vnc, 'profile', None)
            if profile is not None:
                status['vnc_profile'] = {'lq': 'saver', 'mq': 'standard', 'hq': 'standard'}.get(profile, profile)
            notice = getattr(vnc, 'profile_notice', None)
            if notice:
                status['vnc_notice'] = notice
            if stream_view is not None and vnc.fenced and vnc.can_encode() and register(vnc.view_size):
                status.update(self.quality_status(phone, stream=self.streams[frame_key]))
                previous_bounds = phone.bounds.get(view)
                phone.bounds[view] = vnc.view_size
                return publish(None, previous, previous_bounds, stream=True)
            if frame_key in self.streams:
                self.retire_frame(frame_key)
                previous = None
            status.update(self.quality_status(phone))

        # VNC readback and encoding use their own lock, including just after reconnect.
        jpeg = profile == 'saver' or (profile in QUALITY and vnc.can_encode())
        try:
            sample = await vnc.screenshot(jpeg=True) if jpeg else await vnc.screenshot()
        except Refused:
            async with control.lock:
                if self.frames.get(frame_key) is previous:
                    self.frames.pop(frame_key, None)
            raise
        async with control.lock:
            self.check_epoch(control, epoch)
            if phone.route_name() != 'vnc' or phone.vnc is not vnc:
                raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                              reason='route_changed' if phone.route_name() != 'vnc' else 'source_changed')
            check()
            if name in self.rotations:
                return rotating()
            previous_bounds = phone.bounds.get(view)
            result = phone.observed_screenshot(view, *sample, epoch,
                                              mime='image/jpeg' if jpeg else 'image/png')
            return publish(result, self.frames.get(frame_key), previous_bounds)

    async def paint(self, phone, view, epoch, frame_key, check_view, scope, token, *, session=None, session_live=None):
        control = phone.control
        name, tab = frame_key
        async with control.lock:
            if session_live is not None and not session_live():
                raise Refused('stale_view', 'Open the current Phone view.', reason='session_closed')
            check_view()
            lifetime = self.selections[tab][0] if tab is not None and tab in self.selections else None
            enrolled = self.enrollments.get(tab) if tab is not None else None
            if enrolled is not None:
                if enrolled[2] is not session:
                    raise Refused('stale_view', 'Open the current Phone stream.', reason='session_mismatch')
                if enrolled[3] != scope:
                    raise Refused('stale_view', 'Open the current Phone stream.', reason='scope_mismatch')
            stream = self.streams.get(frame_key)
            if stream is not None:
                if stream.session is not session:
                    raise Refused('stale_view', 'Open the current Phone stream.', reason='session_mismatch')
                if stream.scope != scope:
                    raise Refused('stale_view', 'Open the current Phone stream.', reason='scope_mismatch')
            retired = self.retirement_reason(tab, lifetime, name, session, scope, token)
            if retired is not None:
                reason, cause = retired
                raise Refused('stale_view', 'Wait for the current Phone picture.', reason=reason, cause=cause)
            identity = self.frames.get(frame_key)
            if identity is None or identity[1] != token:
                raise Refused('stale_view', 'Wait for the current Phone picture.',
                              reason='paint_token_mismatch', cause='token_mismatch')
            self.check_epoch(control, epoch)
            if stream is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='no_stream')
            if stream.connection is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='stream_disconnected')
            self.check_stream(stream, source=False)
            if identity[0][0] != epoch:
                raise Refused('stale_view', 'Wait for the current Phone picture.', reason='control_changed')
            if identity[0][2] != phone.bounds.get(view) or identity[0][3] != self.geometry.get(name, 0):
                raise Refused('stale_view', 'Wait for the current Phone picture.', reason='geometry_changed')
            if stream.display is not None and phone.picture_display(view) != stream.display:
                raise Refused('stale_view', 'Wait for the current Phone picture.', reason='display_changed')
            if stream.epoch != identity[1] or stream.picture != identity:
                raise Refused('stale_view', 'Wait for the current Phone picture.', reason='stream_epoch_mismatch')
            self.check_stream(stream, source=True)
            if stream.sent != token:
                raise Refused('stale_view', 'Wait for the current Phone picture.', reason='picture_not_sent')
            stream.acknowledged = token
            return {'done': True}

    async def input(self, phone, view, action, doc, epoch, frame_key, check_view, scope, *, session=None):
        control = phone.control
        stream = self.streams.get(frame_key)
        if action == 'pointer' and doc['state'] == 'cancel':
            if stream is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='no_stream')
            if stream.session is not session:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='session_mismatch')
            if stream.scope != scope:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='scope_mismatch')
            if stream.connection is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='stream_disconnected')
            if stream.vnc is not None:
                stream.vnc.cancel_pointer(stream, self.press_id(doc))
            return {'done': True}
        if not control.owner_input() or control.mode != 'owner':
            raise Refused('owner_control', 'Take control of this phone before sending input.')
        generation = phone.generation()
        route = phone.route_name()
        bounds = phone.bounds.get(view)
        name, tab = frame_key

        def check_context():
            self.check(phone, epoch, generation, route)
            check_view()

        def check():
            check_context()
            identity = (epoch, generation, bounds, self.geometry.get(name, 0), scope)
            if generation is None:
                raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason='phone_offline')
            if bounds is None:
                reason = 'bounds_missing' if frame_key in self.frames else 'no_frame'
                raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason=reason)
            if name in self.rotations:
                raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason='phone_rotating')
            current = self.frames.get(frame_key)
            if current is None or current[1] != doc['epoch']:
                lifetime = self.selections[tab][0] if tab is not None and tab in self.selections else None
                retired = self.retirement_reason(tab, lifetime, name, session, scope, doc['epoch'])
                if retired is not None:
                    reason, cause = retired
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason=reason, cause=cause)
            if current is None:
                raise Refused('stale_view', 'Refresh the phone screen before sending input.', reason='no_frame')
            if current != (identity, doc['epoch']):
                if current[1] != doc['epoch']:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='epoch_mismatch')
                if current[0][0] != epoch:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='control_changed')
                if current[0][1] != generation:
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='source_changed')
                if current[0][2] != bounds or current[0][3] != self.geometry.get(name, 0):
                    raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                                  reason='geometry_changed')
                raise Refused('stale_view', 'Refresh the phone screen before sending input.',
                              reason='scope_mismatch')
            if stream is not None:
                if stream.session is not session:
                    raise Refused('stale_view', 'Wait for the current Phone picture.', reason='session_mismatch')
                if stream.acknowledged != doc['epoch']:
                    raise Refused('stale_view', 'Wait for the current Phone picture.', reason='paint_unacknowledged')
                self.check_stream(stream)
                if stream.display is not None and phone.picture_display(view) != stream.display:
                    raise Refused('stale_view', 'phone picture changed. Refresh the phone screen.',
                                  phase=action, reason='picture_changed')

        check()
        if action == 'pointer':
            state, x, y = doc['state'], doc['x'], doc['y']
            if stream is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='no_stream')
            if stream.vnc is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='pointer_unsupported')
            if stream.session is not session:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='session_mismatch')
            if stream.connection is None:
                raise Refused('stale_view', 'Open the current Phone stream.', reason='stream_disconnected')
            if (not isinstance(state, str) or state not in ('down', 'move', 'up')
                    or type(x) is not int or type(y) is not int
                    or not (0 <= x < bounds[0] and 0 <= y < bounds[1])):
                raise Refused('invalid', 'Use the pointer position in the current Phone stream.')
            self.check_stream(stream)
            release = await stream.vnc.pointer(stream, self.press_id(doc), state, x, y, check)
            return {'done': True, 'release': release} if state == 'up' else {'done': True}
        if action == 'rotate':
            if route != 'adb':
                raise Refused('phone_adb', 'Rotate needs a phone connected over ADB.', reason='adb_required')
            panel = None
            if isinstance(phone, FoldPhone):
                selected = phone.picture_display(view)
                if selected is None:
                    raise Refused('stale_view', 'Refresh the phone screen before rotating.', reason='no_display')
                panel = selected.panel
                current, current_bounds = selected.rotation, (selected.width, selected.height)
            else:
                current, current_bounds = await self.display(phone, check)
            if current_bounds != bounds:
                raise Refused('stale_view', 'Refresh the phone screen before rotating.', reason='geometry_changed')
            target = (current + 1) % 4

            def admit_rotation():
                check()
                # The turn may land after the connection changes. Retire every tab's token at the write.
                self.geometry[name] = self.geometry.get(name, 0) + 1
                self.committed_geometry.pop(name, None)
                self.rotations[name] = (target, control.clock() + ROTATION_SECONDS, panel)
                self.retire_phone_pictures(name, exclude=frame_key)
                self.retire_frame(frame_key)

            option = f' -d {panel[0]}' if panel and panel[0] else ''
            command = f'cmd window user-rotation{option} lock {target}'
            if isinstance(phone, FoldPhone):
                await phone.adb_operation(command, 'rotate', admit_rotation, timeout=10,
                                          before_write=lambda: phone.check_picture_display(view, 'rotate', check))
            else:
                await phone.adb.shell(command, timeout=5, before_dispatch=admit_rotation)
            check_context()
            return {'done': True}
        if action == 'type_draft':
            await self.type_draft(phone, view, doc, epoch, route, check)
            return {'done': True}
        if action == 'launch':
            if scope is None or route != 'adb':
                raise Refused('phone_adb', 'Select an app over ADB before opening it.', reason='adb_required')

            def admit_launch():
                check()
                self.geometry[name] = self.geometry.get(name, 0) + 1
                self.committed_geometry.pop(name, None)
                self.retire_phone_pictures(name, exclude=frame_key)
                self.retire_frame(frame_key)

            if isinstance(phone, FoldPhone):
                await phone.launch_app(scope[0], check, admit_launch)
            else:
                await phone.action(view, 'launch', {'package': scope[0]}, epoch, admit_launch)
            check_context()
            return {'done': True}

        if action == 'profile':
            profile = doc['profile']
            if phone.route_name() != 'vnc' or not isinstance(profile, str) or profile not in ('saver', 'standard', 'sharp'):
                raise Refused('invalid', 'Choose a phone VNC picture profile.', reason='invalid_profile')
            if profile == 'sharp':
                if phone.vnc.profile not in ('saver', 'lq', 'mq'):
                    raise Refused('invalid', 'Choose LQ or MQ before sharpening the picture.', reason='saver_required')
                if frame_key[1] is None:
                    raise Refused('stale_view', 'Open the current Phone view before sharpening.',
                                  reason='missing_view')
                return await self.sharp_picture(phone, view, epoch, frame_key, check_view)
            saved = self.saved_quality(phone)
            if saved is not None:
                if tab is not None:
                    self.check_quality_enrollment(phone, route, frame_key, self.selections[tab][0], scope, session)
                elif scope is not None:
                    raise Refused('stale_view', 'Open the current Phone view.', reason='missing_view')
                # A still-open viewer from the previous release uses the old two-state control.
                target = 'lq' if profile == 'saver' else 'hq'
                if target != saved:
                    self.ctl.phone_routes.save_vnc_quality(
                        name, target, expected_version=self.ctl.phone_routes.vnc_quality_version(name),
                    )
                    phone.vnc.timed_out_quality = None
            if tab is None or saved is None:
                phone.vnc.requested_profile = profile
                phone.vnc.stop()
            return {'done': True}

        args = doc
        if action == 'type':
            value = doc['text']
            if not isinstance(value, str) or len(value) != 1 or not ' ' <= value <= '~':
                raise Refused('invalid', 'Send one printable character from the keyboard.', reason='invalid_character')
        elif action == 'key':
            key = doc['key']
            if not isinstance(key, str) or (key not in KEYS and (tab is None or key not in ADB_KEYS)):
                raise Refused('invalid', 'Choose a supported Phone key.', reason='invalid_key')
            if key in ADB_KEYS and route != 'adb':
                raise Refused('phone_adb', 'Keys needs a phone connected over ADB.', reason='adb_required')
            args = {**doc, 'key': KEYS.get(key) or ADB_KEYS[key]}
        await phone.action(view, action, args, epoch, check)
        check()
        return {'done': True}

    @staticmethod
    def press_id(doc):
        value = doc['press_id']
        if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{16}', value):
            raise Refused('invalid', 'Use the current Phone gesture.')
        return value

    @staticmethod
    async def type_draft(phone, view, doc, epoch, route, check):
        if route != 'adb':
            raise Refused('phone_text_unsent', 'Typing from Keys needs a phone connected over ADB.', reason='adb_required')
        value = doc['text']
        if not isinstance(value, str) or not 1 <= len(value) <= 4000:
            raise Refused('invalid', 'Enter 1 to 4000 characters.', reason='invalid_text_length')
        if not value.isascii() or not value.isprintable():
            raise Refused('phone_text_unsupported', 'These characters need the phone’s own keyboard.')
        if '%s' in value:
            raise Refused('phone_text_percent_s', PERCENT_S_NOTE)

        dispatched = False

        def admit_text():
            nonlocal dispatched
            check()
            dispatched = True

        try:
            await phone.action(view, 'type', doc, epoch, admit_text)
            check()
        except Refused as error:
            if dispatched:
                raise Refused('phone_text_unknown', 'The phone may have received this text.') from None
            if error.code == 'phone_adb':
                raise Refused('phone_text_unsent', 'The ADB connection failed before sending text.',
                              reason='adb_before_send') from None
            raise

    async def sharp_picture(self, phone, view, epoch, frame_key, check_selection):
        vnc = phone.vnc
        task = asyncio.current_task()
        self.sharp_tasks[frame_key] = task

        def check_sharp():
            self.check_epoch(phone.control, epoch)
            check_selection()
            if phone.route_name() != 'vnc' or phone.vnc is not vnc:
                raise Refused('stale_view', 'Refresh the phone screen before sharpening.', reason='source_changed')

        try:
            if isinstance(phone, FoldPhone):
                connected = await phone.connect_route(view, {'route': 'vnc', 'profile': 'sharp'},
                                                      before_dispatch=check_sharp)
            else:
                connected = await phone.connect_route(view, {'route': 'vnc', 'profile': 'sharp'})
            if not connected:
                raise Refused('phone_display', 'The sharp phone picture could not start.')
            generation = phone.generation()
            check_sharp()
            data, width, height = await vnc.screenshot()
            self.check(phone, epoch, generation, 'vnc')
            check_sharp()
            return {'done': True, 'frame': {'data': base64.b64encode(data).decode(),
                                            'width': width, 'height': height, 'epoch': 0}}
        finally:
            if self.sharp_tasks.get(frame_key) is task:
                self.sharp_tasks.pop(frame_key, None)
            vnc.stop()


async def api_phone(app, request, writer, settings):
    if app.instance.name != 'main':
        raise web.HTTPError(404)
    doc = await request.json(limit=20 * 1024)
    controller = app.facade.ctl
    view = getattr(controller, 'owner_phone_view', None)
    if view is None:
        view = controller.owner_phone_view = PhoneView(controller)
    action = doc.get('action') if isinstance(doc, dict) else None
    session = getattr(request, 'ui_session', None)
    sessions = getattr(app, 'sessions', None)
    session_live = None
    if session is not None and sessions is not None:
        def session_live():
            return sessions.socket_end_reason(session) is None
    try:
        result = await view.request(doc, session=session, session_live=session_live)
    except Refused as error:
        if (action == 'frame' and doc.get('phone') == FOLD and error.code == 'phone_adb'
                and error.details.get('reason') == 'adb_timeout'):
            error = Refused('phone_frame_timeout', 'The phone picture timed out. Try again.', **error.details)
        view.journal_refusal(doc, error)
        status = 400 if error.code == 'invalid' else 409
        return await app.answer(writer, settings, {'ok': False, 'code': error.code, 'message': str(error)}, status)
    return await app.answer(writer, settings, {'ok': True, **result})
