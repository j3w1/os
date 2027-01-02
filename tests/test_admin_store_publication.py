"""Synthetic public-status publication: privacy, inventory semantics and bounded allocation.

The fresh-process RSS check catches retaining historical payloads while counting states.
It is a source regression, not acceptance of the credential service's native cgroup budget.
No live admin store, credential, systemd unit or provider is accessed.
"""
import contextlib
import datetime
import errno
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import support
import om_admin_cli as acli
import om_admin_store as st


def entries(cache):
    """The kept operation views, without the cache's prune generation."""
    return {name: kept for name, kept in cache.items() if name != st.GENERATION}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = pathlib.Path(temp.name)
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()

    def operation(self, number, state='succeeded', **extra):
        ident = 'op-' + format(number, '012x')
        row = {'id': ident, 'state': state, 'capability': 'github.attribution', **extra}
        st.write_atomic(self.store.path_of(ident), st.canonical(row))
        return row

    def public(self):
        return st.read_json(self.store.pub / 'status.json')

    def test_update_state_noop_keeps_its_existing_trim_bytes_and_publication_contract(self):
        # Activation on/off, monitoring, set_mode and bump_epoch still use this unconditional writer.
        state = self.store.default_state()
        state['history'] = [{'number': number} for number in range(201)]
        self.store.state_path.write_text(json.dumps(state, indent=2) + '\n')
        before = self.store.state_path.stat().st_ino
        at = datetime.datetime(2026, 11, 13, tzinfo=datetime.timezone.utc)
        with patch.object(st.c, 'iso_now', return_value=at), \
                patch.object(st, 'write_atomic', wraps=st.write_atomic) as write, \
                patch.object(self.store, 'publish', wraps=self.store.publish) as publish:
            result = self.store.update_state(lambda value: None)
        state['history'] = state['history'][-200:]
        self.assertEqual(result, state)
        self.assertEqual(self.store.state_path.read_bytes(), st.canonical(state))
        self.assertNotEqual(self.store.state_path.stat().st_ino, before)
        self.assertEqual([call.args[0] for call in write.call_args_list],
                         [self.store.state_path, self.store.pub / 'status.json'])
        publish.assert_called_once_with()
        self.assertEqual(self.public()['updated_at'], at.isoformat())
        # An already canonical no-op also replaces state.json and republishes the timestamp.
        before = self.store.state_path.stat().st_ino
        later = at + datetime.timedelta(seconds=1)
        with patch.object(st.c, 'iso_now', return_value=later), \
                patch.object(self.store, 'publish', wraps=self.store.publish) as publish:
            self.assertEqual(self.store.update_state(lambda value: None), state)
        self.assertEqual(self.store.state_path.read_bytes(), st.canonical(state))
        self.assertNotEqual(self.store.state_path.stat().st_ino, before)
        publish.assert_called_once_with()
        self.assertEqual(self.public()['updated_at'], later.isoformat())

    def test_update_state_if_changed_noop_preserves_bytes_mtimes_and_publication(self):
        paths = (self.store.state_path, self.store.pub / 'status.json')
        before = [(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in paths]
        with patch.object(st, 'write_atomic', wraps=st.write_atomic) as write, \
                patch.object(self.store, 'publish', wraps=self.store.publish) as publish:
            self.assertIs(self.store.update_state_if_changed(lambda value: None), False)
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in paths], before)
        write.assert_not_called()
        publish.assert_not_called()

    def test_update_state_if_changed_writes_and_publishes_a_change(self):
        paths = (self.store.state_path, self.store.pub / 'status.json')
        before = [p.read_bytes() for p in paths]
        at = datetime.datetime(2026, 11, 13, tzinfo=datetime.timezone.utc)
        with patch.object(st.c, 'iso_now', return_value=at), \
                patch.object(st, 'write_atomic', wraps=st.write_atomic) as write, \
                patch.object(self.store, 'publish', wraps=self.store.publish) as publish:
            self.assertIs(self.store.update_state_if_changed(lambda value: value.update(mode='stopped')), True)
        self.assertEqual([call.args[0] for call in write.call_args_list], list(paths))
        publish.assert_called_once_with()
        self.assertNotEqual([p.read_bytes() for p in paths], before)
        self.assertEqual(self.store.state()['mode'], 'stopped')
        self.assertEqual((self.public()['mode'], self.public()['updated_at']), ('stopped', at.isoformat()))

    def test_public_fields_counts_privacy_and_mode_remain_exact(self):
        at = datetime.datetime(2026, 10, 19, tzinfo=datetime.timezone.utc)
        state = {'schema': st.SCHEMA, 'setup': {'at': at.isoformat(), 'private': 'PRIVATE-FIXTURE-ONLY'},
                 'mode': 'stopped', 'epoch': 7, 'monitoring': {'state': 'active', 'private': 'PRIVATE-FIXTURE-ONLY'}}
        st.write_atomic(self.store.state_path, st.canonical(state))
        for number, status in enumerate(('succeeded', 'running', 'failed', 'running'), 1):
            self.operation(number, status, args={'fixture': 'PRIVATE-FIXTURE-ONLY'},
                           plan={'facts': 'PRIVATE-FIXTURE-ONLY'}, history=['PRIVATE-FIXTURE-ONLY'])
        row = self.operation(5)
        del row['state']
        st.write_atomic(self.store.path_of(row['id']), st.canonical(row))
        with patch.object(st.c, 'iso_now', return_value=at):
            self.store.publish()
        self.assertEqual(self.public(), {
            'schema': st.SCHEMA, 'mode': 'stopped', 'epoch': 7, 'ready': True, 'setup_at': at.isoformat(),
            'monitoring': 'active', 'installs': 'off',
            'operations': {'succeeded': 1, 'running': 2, 'failed': 1, '?': 1},
            'updated_at': at.isoformat()})
        path = self.store.pub / 'status.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertNotIn(b'PRIVATE-FIXTURE-ONLY', path.read_bytes())

    def test_list_remains_eager_sorted_and_filtered(self):
        third = self.operation(3, 'running')
        first = self.operation(1, 'failed')
        second = self.operation(2, 'unknown')
        rows = self.store.list(strict=True)
        self.assertIsInstance(rows, list)
        self.assertEqual(rows, [first, second, third])
        self.assertEqual(self.store.list({'running', 'failed'}, strict=True), [first, third])
        self.operation(2, 'succeeded')
        self.assertEqual(rows[1]['state'], 'unknown')
        self.assertEqual(self.store.list({'unknown'}), [])

    def test_publication_counts_unreadable_operations_without_disclosing_their_contents(self):
        self.operation(1, 'running')
        unreadable = self.operation(2, 'failed', args={'fixture': 'PRIVATE-FIXTURE-ONLY'})
        self.store.path_of('op-000000000003').write_text('{PRIVATE-FIXTURE-ONLY')
        self.operation(4, 'succeeded')
        read = st.read_json
        def denied(path):
            if path == self.store.path_of(unreadable['id']):
                raise PermissionError('PRIVATE-FIXTURE-ONLY')
            return read(path)
        with patch.object(st, 'read_json', side_effect=denied):
            self.store.publish()
        self.assertEqual(self.public()['operations'], {'running': 1, 'unreadable': 2, 'succeeded': 1})
        self.assertNotIn('PRIVATE-FIXTURE-ONLY', json.dumps(self.public()))
        self.assertNotIn(unreadable['id'], json.dumps(self.public()))
        self.store.path_of('op-000000000003').unlink()
        self.store.publish()
        self.assertEqual(self.public()['operations'], {'running': 1, 'failed': 1, 'succeeded': 1})

    def test_cached_listing_reads_only_changed_files_and_keeps_only_finished_views(self):
        view = lambda op: {'state': op['state'], 'capability': op['capability']}
        cache, reads, read = {}, [], st.read_json
        def counted(path):
            reads.append(path.name)
            return read(path)
        for number in (1, 2, 3):
            self.operation(number, 'succeeded', plan={'private': 'PRIVATE-FIXTURE-ONLY'})
        real_ns = time.time_ns
        later = lambda: real_ns() + st.RACY_NS  # Every file is past its racy window.
        with patch.object(st, 'read_json', side_effect=counted), \
             patch.object(st.time, 'time_ns', side_effect=later):
            rows = self.store.list(strict=True, cache=cache, view=view)
            self.assertEqual(len(reads), 3)
            self.assertEqual(rows, [{'state': 'succeeded', 'capability': 'github.attribution'}] * 3)
            self.assertNotIn('PRIVATE-FIXTURE-ONLY', repr(cache))
            reads.clear()
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), rows)
            self.assertEqual(reads, [])  # Unchanged finished files are not read again.
            self.operation(2, 'failed')  # Every write replaces the file.
            self.store.path_of('op-000000000003').unlink()
            self.operation(4, 'starting')
            self.assertEqual([r['state'] for r in self.store.list(strict=True, cache=cache, view=view)],
                             ['succeeded', 'failed', 'starting'])
            self.assertEqual(reads, ['op-000000000002.json', 'op-000000000004.json'])
            self.assertEqual(sorted(entries(cache)), ['op-000000000001.json', 'op-000000000002.json'])
            reads.clear()
            self.assertEqual(self.store.list({'failed'}, strict=True, cache=cache, view=view),
                             [{'state': 'failed', 'capability': 'github.attribution'}])
            self.assertEqual(reads, ['op-000000000004.json'])  # Unfinished: read every time.

    def coarse_lstat(self, tick):
        """One coarse timestamp and a reused inode for op 1: only its size can change the key."""
        lstat = st.os.lstat
        def coarse(path):
            real = lstat(path)
            if pathlib.Path(path).name != 'op-000000000001.json':
                return real
            return types.SimpleNamespace(st_ino=7, st_size=real.st_size, st_mtime_ns=tick, st_ctime_ns=tick)
        return coarse

    def key(self, ident):
        info = st.os.lstat(self.store.path_of(ident))
        return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def test_unfinished_operation_is_read_fresh_after_a_backward_clock_step(self):
        # GRD-01: a view kept at T+10 s, the clock steps back into tick T, two same-size rewrites
        # restore the complete stat key, and the next listing comes after the racy window.
        view = lambda op: {'state': op['state']}
        cache, tick = {}, 5_000_000_000_000
        now = [tick + 10 * st.RACY_NS]
        with patch.object(st.os, 'lstat', side_effect=self.coarse_lstat(tick)), \
             patch.object(st.time, 'time_ns', side_effect=lambda: now[0]):
            self.operation(1, 'planned', capability='dev.orca.maintain')
            before = self.key('op-000000000001')
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'planned'}])
            now[0] = tick + st.RACY_NS // 4  # Unobserved backward step.
            self.operation(1, 'starting', capability='dev.orca.maintain')
            self.operation(1, 'running', capability='dev.orca.maintain')  # 'planned' and 'running': same size.
            self.assertEqual(self.key('op-000000000001'), before)
            now[0] = tick + st.RACY_NS + st.RACY_NS // 4
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'running'}])
        self.assertEqual(entries(cache), {})  # An unfinished operation never keeps a view.

    def test_finished_view_is_not_kept_while_racily_clean_under_a_coarse_clock(self):
        # GRD-02: an equal complete key; only the racy-entry guard forces the second read.
        view = lambda op: {'state': op['state'], 'note': op.get('note')}
        cache, tick = {}, 5_000_000_000_000
        now = [tick]
        with patch.object(st.os, 'lstat', side_effect=self.coarse_lstat(tick)), \
             patch.object(st.time, 'time_ns', side_effect=lambda: now[0]):
            self.operation(1, 'failed', note='aaaa')
            before = self.key('op-000000000001')
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'failed', 'note': 'aaaa'}])
            self.operation(1, 'failed', note='bbbb')
            self.assertEqual(self.key('op-000000000001'), before)
            now[0] = tick + st.RACY_NS - 1
            # Without the guard the first listing kept 'aaaa' under this same key and returns it here.
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'failed', 'note': 'bbbb'}])
            self.assertEqual(entries(cache), {})  # Changed within RACY_NS of the read: not kept.
            now[0] = tick + st.RACY_NS
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'failed', 'note': 'bbbb'}])
            self.assertEqual(list(entries(cache)), ['op-000000000001.json'])
        # A clock behind the file's change time never keeps a view either.
        cache.clear()
        with patch.object(st.time, 'time_ns', return_value=0):
            self.store.list(strict=True, cache=cache, view=view)
        self.assertEqual(entries(cache), {})

    def test_retained_view_is_invalidated_strictly_by_a_malformed_or_replaced_file(self):
        # GRD-03: start from a retained finished view, then break the file.
        view = lambda op: {'state': op['state']}
        real_ns = time.time_ns
        for change in ('malformed', 'symlink', 'unreadable'):
            with self.subTest(change=change):
                cache = {}
                row = self.operation(1, 'succeeded')
                path = self.store.path_of(row['id'])
                with patch.object(st.time, 'time_ns', side_effect=lambda: real_ns() + st.RACY_NS):
                    self.store.list(strict=True, cache=cache, view=view)
                    self.assertEqual(list(entries(cache)), [path.name])
                    if change == 'malformed':
                        path.write_text('{')
                    elif change == 'symlink':
                        path.unlink()
                        self.operation(9, 'succeeded')
                        path.symlink_to(self.store.path_of('op-000000000009'))
                    read = st.read_json
                    def refuse(p):
                        if p == path:
                            raise PermissionError('synthetic unreadable inventory entry')
                        return read(p)
                    with patch.object(st, 'read_json', side_effect=refuse if change == 'unreadable' else read), \
                         patch.object(st.os, 'lstat', side_effect=OSError) if change == 'unreadable' else contextlib.nullcontext():
                        with self.assertRaisesRegex(st.StoreError, 'inventory unreadable'):
                            self.store.list(strict=True, cache=cache, view=view)
                for name in ('op-000000000001', 'op-000000000009'):
                    self.store.path_of(name).unlink(missing_ok=True)
        for kwargs in ({'cache': {}}, {'cache': {}, 'view': view, 'strict': False}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'strict and keeps a view'):
                self.store.list(**{'strict': True, **kwargs})

    def test_retired_id_reused_after_prune_is_read_as_new(self):
        # FIN-01: a kept finished view, prune retires its id, a new reserving operation takes the
        # same id and the same complete stat key (coarse clock, reused inode). It is read as new.
        view = lambda op: {'state': op['state'], 'capability': op['capability']}
        cache, tick = {}, 5_000_000_000_000
        reads, read = [], st.read_json
        def counted(path):
            reads.append(path.name)
            return read(path)
        old, new = '2026-01-01T00:00:00+00:00', '2026-11-12T00:00:00+00:00'  # same length
        real_ns = time.time_ns
        with patch.object(st.os, 'lstat', side_effect=self.coarse_lstat(tick)), \
             patch.object(st.time, 'time_ns', side_effect=lambda: real_ns() + 10 * st.RACY_NS), \
             patch.object(st, 'read_json', side_effect=counted):
            self.operation(1, 'expired', capability='dev.orca.maintain', updated_at=old)
            self.operation(2, 'succeeded', updated_at=new)
            before = self.key('op-000000000001')
            self.assertEqual([r['state'] for r in self.store.list(strict=True, cache=cache, view=view)],
                             ['expired', 'succeeded'])
            reads.clear()
            self.store.list(strict=True, cache=cache, view=view)
            self.assertEqual(reads, [])  # No prune: both finished views are kept.
            now = datetime.datetime.fromisoformat(new)
            self.assertEqual(self.store.prune(now=now), ['op-000000000001'])
            self.operation(1, 'running', capability='dev.orca.maintain', updated_at=new)  # 'expired', 'running': same size
            self.assertEqual(self.key('op-000000000001'), before)
            reads.clear()
            # Without the generation the kept 'expired' view masks the running maintenance here.
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view),
                             [{'state': 'running', 'capability': 'dev.orca.maintain'},
                              {'state': 'succeeded', 'capability': 'github.attribution'}])
            self.assertEqual(reads, ['op-000000000001.json', 'op-000000000002.json'])  # emptied by prune
            reads.clear()
            self.store.list(strict=True, cache=cache, view=view)
            self.assertEqual(reads, ['op-000000000001.json'])  # kept again until the next prune

    def test_listing_overlapped_by_a_prune_is_read_again_with_nothing_kept(self):
        view = lambda op: {'state': op['state']}
        cache, tick = {}, 5_000_000_000_000
        with patch.object(st.os, 'lstat', side_effect=self.coarse_lstat(tick)), \
             patch.object(st.time, 'time_ns', return_value=tick + 10 * st.RACY_NS):
            self.operation(1, 'expired')
            self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'expired'}])
            self.operation(1, 'running')  # the retired id, recreated while the listing ran
            with patch.object(self.store, 'prune_generation', side_effect=['', 'g1', 'g1']):
                self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'running'}])
            self.assertEqual(cache, {})  # no generation kept, so the next listing starts empty
        self.store.prune_path.write_text('{')  # an unreadable generation keeps nothing
        reads, read = [], st.read_json
        def counted(path):
            reads.append(path.name)
            return read(path)
        self.operation(1, 'succeeded')
        with patch.object(st, 'read_json', side_effect=counted), \
             patch.object(st.time, 'time_ns', return_value=time.time_ns() + 10 * st.RACY_NS):
            for _ in range(2):
                self.assertEqual(self.store.list(strict=True, cache=cache, view=view), [{'state': 'succeeded'}])
                self.assertEqual(cache, {})
            self.assertEqual(reads, ['op-000000000001.json'] * 2)  # read once per listing, never kept

    def test_warmed_publication_ignores_a_fifo_prune_marker_and_counts_fresh_rows(self):
        self.operation(1)
        reader = st.PublicationReader(self.store)
        read_bytes, open_fd = pathlib.Path.read_bytes, os.open
        required_flags = os.O_NONBLOCK | os.O_NOFOLLOW

        def read(path):
            if path == self.store.prune_path:
                self.fail('a prune marker must never use a blocking path read')
            return read_bytes(path)

        def open_file(path, flags, *args, **kwargs):
            if path == self.store.prune_path:
                self.assertEqual(flags & required_flags, required_flags)
            return open_fd(path, flags, *args, **kwargs)

        with reader.bound(), patch.object(st.time, 'time_ns', return_value=time.time_ns() + 10 * st.RACY_NS):
            self.store.publish()
            self.assertTrue(entries(reader.memo))
            os.mkfifo(self.store.prune_path)
            with patch.object(pathlib.Path, 'read_bytes', read), patch.object(os, 'open', side_effect=open_file):
                self.store.create({'capability': 'edge.health', 'state': 'running'})
            self.assertEqual(reader.memo, {})
        self.assertEqual(self.public()['operations'], {'succeeded': 1, 'running': 1})

    def test_directory_prune_marker_closes_the_descriptor_and_publishes_fresh_counts(self):
        row = self.operation(1)
        reader = st.PublicationReader(self.store)
        open_fd = os.open
        marker_fds = []

        def open_file(path, flags, *args, **kwargs):
            fd = open_fd(path, flags, *args, **kwargs)
            if path == self.store.prune_path:
                marker_fds.append(fd)
            return fd

        try:
            with reader.bound(), patch.object(st.time, 'time_ns', return_value=time.time_ns() + 10 * st.RACY_NS):
                self.store.publish()
                self.assertTrue(entries(reader.memo))
                self.store.prune_path.mkdir()
                with patch.object(os, 'open', side_effect=open_file), patch.object(st, 'read_json', wraps=st.read_json) as read:
                    self.store.create({'capability': 'edge.health', 'state': 'running'})
                    self.store.publish()
                self.assertEqual(self.public()['operations'], {'succeeded': 1, 'running': 1})
                self.assertEqual(sum(call.args[0] == self.store.path_of(row['id']) for call in read.call_args_list), 2)
                self.assertEqual(reader.memo, {})
            self.assertEqual(len(marker_fds), 2)
            for fd in set(marker_fds):
                with self.assertRaises(OSError) as error:
                    os.fstat(fd)
                self.assertEqual(error.exception.errno, errno.EBADF)
        finally:
            for fd in set(marker_fds):
                with contextlib.suppress(OSError):
                    os.close(fd)  # Also clean up the descriptors if this fails on the old code.

    def test_prune_generation_rejects_symlinks_and_oversized_markers(self):
        target = self.tmp / 'other-marker.json'
        target.write_text('{"generation":"linked"}')
        self.store.prune_path.symlink_to(target)
        self.assertIsNone(self.store.prune_generation())
        self.store.prune_path.unlink()
        self.store.prune_path.write_bytes(b' ' * 4096 + b'{"generation":"oversized"}')
        self.assertIsNone(self.store.prune_generation())

    def test_prune_writes_a_new_generation_before_it_deletes_and_none_when_nothing_is_due(self):
        self.operation(1, 'succeeded', updated_at='2026-01-01T00:00:00+00:00')
        now = datetime.datetime.fromisoformat('2026-11-12T00:00:00+00:00')
        self.assertEqual(self.store.prune_generation(), '')
        self.assertEqual(self.store.prune(now=now, keep=lambda op: True), [])
        self.assertEqual(self.store.prune_generation(), '')  # nothing removed, nothing changed
        order, unlink = [], pathlib.Path.unlink
        def tracked(path, *args, **kwargs):
            order.append(('unlink', path.name, self.store.prune_generation()))
            return unlink(path, *args, **kwargs)
        with patch.object(pathlib.Path, 'unlink', tracked):
            self.assertEqual(self.store.prune(now=now), ['op-000000000001'])
        first = self.store.prune_generation()
        self.assertRegex(first, r'\A[0-9a-f]{32}\Z')
        self.assertEqual(order, [('unlink', 'op-000000000001.json', first)])
        self.operation(2, 'failed', updated_at='2026-01-01T00:00:00+00:00')
        self.store.prune(now=now)
        self.assertNotEqual(self.store.prune_generation(), first)  # never reused

    def test_unreadable_rows_are_counted_for_public_status_and_refused_when_strict(self):
        first = self.operation(1, 'running')
        second = self.operation(2, 'failed')
        third = self.operation(3, 'succeeded')
        read = st.read_json
        def unreadable(path):
            if path == self.store.path_of(second['id']):
                raise PermissionError('synthetic unreadable inventory entry')
            return read(path)
        with patch.object(st, 'read_json', side_effect=unreadable):
            self.assertEqual(self.store.list(), [first, third])
            with self.assertRaisesRegex(st.StoreError, 'inventory unreadable'):
                self.store.list(strict=True)
            self.store.publish()
        self.assertEqual(self.public()['operations'], {'running': 1, 'succeeded': 1, 'unreadable': 1})

    def test_invalid_json_links_and_step_result_names_keep_inventory_semantics(self):
        row = self.operation(1, 'starting')
        self.store.path_of('op-000000000002').write_text('{')
        self.store.path_of('op-000000000003').symlink_to(self.store.path_of(row['id']))
        (self.store.ops / (row['id'] + '.result.1.json')).write_text('[]')
        self.assertEqual(self.store.list(), [row])
        with self.assertRaisesRegex(st.StoreError, 'inventory unreadable'):
            self.store.list(strict=True)
        self.store.publish()
        self.assertEqual(self.public()['operations'], {'starting': 1, 'unreadable': 2})

    def test_strict_validation_preserves_id_state_and_capability_checks(self):
        original = self.operation(1)
        for changes in ({'id': 'op-000000000002'}, {'state': 'not-a-state'}, {'capability': 42}):
            with self.subTest(changes=changes):
                changed = {**original, **changes}
                st.write_atomic(self.store.path_of(original['id']), st.canonical(changed))
                self.assertEqual(self.store.list(), [changed])
                with self.assertRaisesRegex(st.StoreError, 'inventory malformed'):
                    self.store.list(strict=True)

    def test_malformed_row_after_readable_rows_never_publishes_partial_counts(self):
        self.operation(1, 'running')
        self.store.publish()
        path = self.store.pub / 'status.json'
        before = path.read_bytes()
        self.operation(2, 'failed')
        st.write_atomic(self.store.path_of('op-000000000003'), b'[]')
        with self.assertRaisesRegex(st.StoreError, 'inventory malformed'):
            self.store.list()
        self.store.publish()
        self.assertEqual(path.read_bytes(), before)

    def test_unreadable_state_or_failed_public_write_keeps_previous_view(self):
        self.operation(1, 'running')
        self.store.publish()
        path = self.store.pub / 'status.json'
        before = path.read_bytes()
        self.operation(2, 'failed')
        real_open = os.open

        def unreadable(path, flags, *args, **kwargs):
            if pathlib.Path(path) == self.store.state_path:
                raise OSError(errno.EIO, 'synthetic unreadable state')
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, 'open', side_effect=unreadable):
            self.assertIsNone(self.store.publish())
            error = self.store.publish(report_control_error=True)
        self.assertIsInstance(error, st.ControlStateError)
        self.assertEqual(error.reason, 'unreadable')
        self.assertEqual(path.read_bytes(), before)
        with patch.object(st, 'write_atomic', side_effect=OSError('synthetic failed public write')):
            self.store.publish()
        self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux /proc RSS measurement')
    def test_publication_allocation_does_not_grow_with_historical_payload_total(self):
        # 64 MiB of synthetic history in 128 records, all below the existing per-record bound.
        # Preparation runs outside the measured child. No fixture represents a retention cap.
        for number in range(1, 129):
            self.operation(number, args={'nonsecret_history': 'F' * (512 * 1024)})
        code = '''
import json
import pathlib
import sys
sys.path.insert(0, sys.argv[1])
import om_admin_store as st
def peak_kib():
    for line in pathlib.Path('/proc/self/status').read_text().splitlines():
        if line.startswith('VmHWM:'):
            return int(line.split()[1])
    raise RuntimeError('Linux process high-water RSS unavailable')
store = st.Store(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]))
before = peak_kib()
store.publish()
peak = peak_kib()
view = st.read_json(store.pub / 'status.json')
print(json.dumps({'baseline_kib': before, 'peak_kib': peak,
    'growth_kib': peak - before, 'operations': view['operations']}))
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(support.ROOT / 'kit/lib'),
                                 str(self.store.root), str(self.store.anchor)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        measured = json.loads(result.stdout)
        self.assertEqual(measured['operations'], {'succeeded': 128})
        self.assertLess(measured['growth_kib'], 16 * 1024,
                        'Publication retained historical payloads: ' + json.dumps(measured, sort_keys=True))


class InstallsSwitchReaderTests(unittest.TestCase):
    def test_only_a_valid_on_switch_in_normal_mode_is_on(self):
        on = {'mode': 'normal', 'installs': {'state': 'on'}}
        self.assertTrue(st.installs_on(on))
        self.assertEqual(st.installs_display(on), 'on')
        self.assertTrue(st.installs_on({'mode': 'normal', 'installs': {'state': 'on', 'since': 1_700_000_000.0, 'by': 'owner-ssh'}}))

        for bad_state in (None, 'on', True, [], {}, {'mode': 'normal'}):
            with self.subTest(state=bad_state):
                self.assertFalse(st.installs_on(bad_state))
                self.assertEqual(st.installs_display(bad_state), 'off')

        for value in (None, 'on', True, [], {}, {'state': 'off'}, {'state': True}, {'state': 'On'},
                      {'state': 'on', 'off': True}, {'state': 'on', 'since': []}, {'state': 'on', 'since': True},
                      {'state': 'on', 'by': {}}, {'state': 'on', 'since': None}, {'state': 'on', 'since': -1},
                      {'state': 'on', 'since': float('nan')}, {'state': 'on', 'since': float('inf')}):
            with self.subTest(value=value):
                state = dict(on, installs=value)
                self.assertFalse(st.installs_on(state))
                self.assertEqual(st.installs_display(state), 'off')

        for mode in ('stopped', None, True, 'Normal', [], {}):
            with self.subTest(mode=mode):
                state = dict(on, mode=mode)
                self.assertFalse(st.installs_on(state))
                expected_display = 'on, paused by Stop' if mode == 'stopped' else 'off'
                self.assertEqual(st.installs_display(state), expected_display)

        for off_installs in (None, {'state': 'off'}, {'state': 'on', 'since': -1}):
            with self.subTest(stopped_with=off_installs):
                state = {'mode': 'stopped'} if off_installs is None else {'mode': 'stopped', 'installs': off_installs}
                self.assertFalse(st.installs_on(state))
                self.assertEqual(st.installs_display(state), 'off')

    def test_fresh_store_defaults_to_installs_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            self.assertFalse(st.installs_on(store.state()))
            self.assertEqual(st.installs_display(store.state()), 'off')


class SingleSeatRestartSwitchReaderTests(unittest.TestCase):
    def test_only_a_valid_on_switch_in_normal_mode_is_on(self):
        on = {'mode': 'normal', 'single_seat_restart': {'state': 'on'}}
        self.assertTrue(st.single_seat_restart_on(on))
        self.assertEqual(st.single_seat_restart_display(on), 'on')
        self.assertTrue(st.single_seat_restart_on(
            {'mode': 'normal', 'single_seat_restart': {'state': 'on', 'since': 1_700_000_000.0, 'by': 'owner-card'}}))

        for bad_state in (None, 'on', True, [], {}, {'mode': 'normal'}):
            with self.subTest(state=bad_state):
                self.assertFalse(st.single_seat_restart_on(bad_state))
                self.assertEqual(st.single_seat_restart_display(bad_state), 'off')

        for value in (None, 'on', True, [], {}, {'state': 'off'}, {'state': True}, {'state': 'On'},
                      {'state': 'on', 'off': True}, {'state': 'on', 'since': []}, {'state': 'on', 'since': True},
                      {'state': 'on', 'by': {}}, {'state': 'on', 'since': None}, {'state': 'on', 'since': -1},
                      {'state': 'on', 'since': float('nan')}, {'state': 'on', 'since': float('inf')}):
            with self.subTest(value=value):
                state = dict(on, single_seat_restart=value)
                self.assertFalse(st.single_seat_restart_on(state))
                self.assertEqual(st.single_seat_restart_display(state), 'off')

        for mode in ('stopped', None, True, 'Normal', [], {}):
            with self.subTest(mode=mode):
                state = dict(on, mode=mode)
                self.assertFalse(st.single_seat_restart_on(state))
                expected_display = 'on, paused by Stop' if mode == 'stopped' else 'off'
                self.assertEqual(st.single_seat_restart_display(state), expected_display)

        for off_val in (None, {'state': 'off'}, {'state': 'on', 'since': -1}):
            with self.subTest(stopped_with=off_val):
                state = {'mode': 'stopped'} if off_val is None else {'mode': 'stopped', 'single_seat_restart': off_val}
                self.assertFalse(st.single_seat_restart_on(state))
                self.assertEqual(st.single_seat_restart_display(state), 'off')

    def test_fresh_store_defaults_to_single_seat_restart_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = st.Store(root / 'admin', root / 'anchor/instance')
            store.init()
            self.assertFalse(st.single_seat_restart_on(store.state()))
            self.assertEqual(st.single_seat_restart_display(store.state()), 'off')


class InstallsSwitchWriterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = pathlib.Path(temp.name)
        self.store = st.Store(self.tmp / 'admin', self.tmp / 'anchor/instance')
        self.store.init()
        self.after_jan11 = st.INSTALLS_ON_EARLIEST
        self.before_jan11 = st.INSTALLS_ON_EARLIEST - 1

    def test_on_requires_owner_card_normal_non_foreign_and_jan11_china_time(self):
        with self.assertRaises(st.StoreError):
            self.store.set_installs('on', by='owner-card', now=self.before_jan11)
        for bad_by in ('owner-ssh', 'root', '', None, 'agent'):
            with self.subTest(bad_by=bad_by), self.assertRaises(st.StoreError):
                self.store.set_installs('on', by=bad_by, now=self.after_jan11)
        for bad_val in ('ON', True, None, 'auto'):
            with self.subTest(bad_val=bad_val), self.assertRaises(st.StoreError):
                self.store.set_installs(bad_val, by='owner-card', now=self.after_jan11)
        for bad_now in (-1, float('nan'), float('inf'), True, '2027-01-11'):
            with self.subTest(bad_now=bad_now), self.assertRaises(st.StoreError):
                self.store.set_installs('on', by='owner-card', now=bad_now)

        # At exact Jan 11 00:00 +08:00 with owner-card in normal mode, turning ON succeeds and publishes no secret.
        self.store.set_installs('on', by='owner-card', reason='PRIVATE-CARD-REASON', now=self.after_jan11)
        self.assertTrue(st.installs_on(self.store.state()))
        pub_text = (self.store.pub / 'status.json').read_text(encoding='utf-8')
        self.assertEqual(json.loads(pub_text)['installs'], 'on')
        self.assertNotIn('PRIVATE-CARD-REASON', pub_text)
        self.assertNotIn('owner-card', pub_text)

        # Unrelated epoch bump preserves installs.
        self.store.bump_epoch(by='root', reason='other-update')
        self.assertTrue(st.installs_on(self.store.state()))

        # Stopped mode refuses turning ON and shows paused in status; OFF always works at once even before Jan 11.
        self.store.set_mode('stopped', by='root', reason='pause')
        self.assertFalse(st.installs_on(self.store.state()))
        self.assertEqual(json.loads((self.store.pub / 'status.json').read_text(encoding='utf-8'))['installs'],
                         'on, paused by Stop')
        with self.assertRaises(st.StoreError):
            self.store.set_installs('on', by='owner-card', now=self.after_jan11 + 10)
        self.store.set_installs('off', by='root', reason='immediate off', now=self.before_jan11)
        self.assertEqual(self.store.state()['installs']['state'], 'off')
        self.assertEqual(json.loads((self.store.pub / 'status.json').read_text(encoding='utf-8'))['installs'], 'off')

    def test_foreign_store_refuses_on_and_reports_off(self):
        self.store.set_installs('on', by='owner-card', now=self.after_jan11)
        self.store.anchor.write_text('other-instance\n', encoding='utf-8')
        self.assertTrue(self.store.foreign())
        self.store.publish()
        self.assertEqual(json.loads((self.store.pub / 'status.json').read_text(encoding='utf-8'))['installs'], 'off')
        with patch.object(acli, '_store', return_value=self.store), \
                patch.object(acli.os, 'geteuid', return_value=0):
            self.assertEqual(acli.status_model()['installs'], 'off')
        with self.assertRaises(st.StoreError):
            self.store.set_installs('on', by='owner-card', now=self.after_jan11 + 1)
        with self.assertRaises(st.ControlStateError):
            self.store.set_installs('off', by='root', now=self.before_jan11)

    def test_repair_witness_resets_installs_to_off(self):
        self.store.set_installs('on', by='owner-card', now=self.after_jan11)
        self.assertTrue(st.installs_on(self.store.state()))
        self.store.witness_path.write_text('{corrupt', encoding='utf-8')
        repaired = self.store.control_repair(by='owner-ssh')
        self.assertIsNotNone(repaired)
        state = self.store.state()
        self.assertNotIn('installs', state)
        self.assertFalse(st.installs_on(state))
        self.assertEqual(st.installs_display(state), 'off')

    def test_public_status_hides_private_installs_fields_in_normal_and_stopped_modes(self):
        pub_path = self.store.pub / 'status.json'
        for mode, expected in (('normal', 'on'), ('stopped', 'on, paused by Stop')):
            with self.subTest(mode=mode):
                state = self.store.default_state()
                state['mode'] = mode
                state['installs'] = {'state': 'on', 'since': self.after_jan11, 'by': 'PRIVATE-FIXTURE-ONLY'}
                state['history'] = [{'at': '2027-01-11T00:00:00+00:00', 'field': 'installs',
                                     'from': 'off', 'to': 'on', 'by': 'PRIVATE-FIXTURE-ONLY',
                                     'reason': 'PRIVATE-FIXTURE-ONLY', 'epoch': state['epoch']}]
                st.write_atomic(self.store.state_path, st.canonical(state))
                self.store.publish()
                raw = pub_path.read_bytes()
                self.assertEqual(json.loads(raw.decode('utf-8'))['installs'], expected)
                self.assertNotIn(b'PRIVATE-FIXTURE-ONLY', raw)

    def test_missing_or_unreadable_installs_counts_as_off_everywhere(self):
        pub_path = self.store.pub / 'status.json'
        for payload in (
            {'schema': st.SCHEMA, 'mode': 'normal', 'epoch': 1, 'ready': True},
            {'schema': st.SCHEMA, 'mode': 'normal', 'epoch': 1, 'ready': True, 'installs': 'bogus'},
            {'schema': st.SCHEMA, 'mode': 'normal', 'epoch': 1, 'ready': True, 'installs': None},
        ):
            st.write_atomic(pub_path, st.canonical(payload), mode=0o644)
            with patch.object(acli, '_store', return_value=self.store), \
                    patch.object(acli.os, 'geteuid', return_value=os.getuid() or 1):
                model = acli.status_model()
            self.assertEqual(model['installs'], 'off')
            self.assertIn('  Installs             off', acli.render_status(model))

        # Unreadable public status file never reports installs on.
        pub_path.write_text('{not-json', encoding='utf-8')
        with patch.object(acli, '_store', return_value=self.store), \
                patch.object(acli.os, 'geteuid', return_value=os.getuid() or 1):
            bad_model = acli.status_model()
        self.assertFalse(bad_model['readable'])
        self.assertNotEqual(bad_model.get('installs'), 'on')

        # Store view with missing 'installs' field reports 'off'.
        raw = json.loads(self.store.state_path.read_text(encoding='utf-8'))
        raw.pop('installs', None)
        st.write_atomic(self.store.state_path, st.canonical(raw))
        with patch.object(acli, '_store', return_value=self.store), \
                patch.object(acli.os, 'geteuid', return_value=0):
            store_model = acli.status_model()
        self.assertEqual(store_model['installs'], 'off')

    def test_cli_refuses_installs_on_and_allows_immediate_off_without_card(self):
        with self.assertRaises(acli.Refused):
            acli.installs('on', True)
        with self.assertRaises(acli.Refused):
            acli.installs('on', False)
        with self.assertRaises(ValueError):
            acli.installs('maybe', False)

        self.store.set_installs('on', by='owner-card', now=self.after_jan11)
        self.store.set_mode('stopped', by='root', reason='stop')
        with patch.object(acli, '_store', return_value=self.store), \
                patch.object(acli, 'need_root'), \
                patch.object(acli, 'echo'):
            self.assertEqual(acli.installs('off', False), 0)
            self.assertEqual(self.store.state()['installs']['state'], 'on')
            self.assertEqual(acli.installs('off', True), 0)
        self.assertEqual(self.store.state()['installs']['state'], 'off')


if __name__ == '__main__':
    unittest.main()
