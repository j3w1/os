"""C2-01 lost-final-reply regressions: real family/settle, synthetic API, no units or network.

Installed-root family fixtures name changes with a client_ref, one per intended action in the
requester's scope. A retried, redelivered or resumed request with the same name finds its first operation while it is
open, unknown or done, and gets what it returned; one that ended with no effect may run again. A new
name is a new action: it runs again once the first finished (tests again, CI again), but open or
unknown work is never doubled, whatever the name. The same name with other inputs is a conflict."""
import contextlib
import copy
import io
import json
import os
import unittest
from concurrent import futures
import threading
from unittest.mock import patch

import support  # noqa: F401
from test_admin import AdminCase, FakeResponse, OS_REPO
import om_admin as adm
import om_admin_exec as ex
import om_admin_fam_github as github
import om_admin_store as st


class DurableRequestTests(AdminCase):
    def request(self, ref='stable-comment', source=None):
        req = {'v': 3, 'capability': 'github.issue.comment', 'source': source or {'kind': 'telegram'},
               'args': {'repo': OS_REPO, 'number': 62, 'body': 'Synthetic single comment'}}
        if ref is not None:
            req['client_ref'] = ref
        return req

    def another_instruction(self, update_id=905):
        """The owner writes again: a second message the relay received in their DM."""
        self.relay.messages.append({'update_id': update_id, 'message_id': update_id - 850, 'date': 1790000500,
                                    'kind': 'message', 'reply_to': None, 'text_sha256': 'c' * 64})
        return {'kind': 'telegram', 'update_id': update_id}

    def post_and_settle(self, reply, request, posts):
        ident = reply['op']['id']

        def api(req, timeout=None):
            if req.get_method() == 'GET':
                return FakeResponse(200, {'login': adm.c.GITHUB_USER, 'visibility': 'private'})
            posts.append(json.loads(req.data)['body'])
            return FakeResponse(201, {'id': len(posts), 'html_url': 'https://github.com/synthetic/comment/' + str(len(posts))})
        step = {'op': ident, 'n': 1, 'capability': request['capability'], 'owner': adm.c.GITHUB_USER, 'args': request['args']}
        folder = self.tmp / 'unit-state' / (ident[3:] + '-1')
        folder.mkdir(parents=True)
        with patch.object(ex, 'trusted_path'), patch.object(ex, 'credential', return_value=json.dumps(step).encode()), \
             patch.object(ex, 'run_step', side_effect=lambda s: github.github_issue_comment(s, b'synthetic', open_=api)), \
             patch.dict(os.environ, STATE_DIRECTORY=str(folder)), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ex.main([ident, '1']), 0)
        op = self.admin.settle(ident, 1, service_result='success', state_root=folder.parent)
        self.assertEqual(op['state'], 'succeeded')
        return op

    def fail_before_dispatch(self, reply):
        """The executor's own answer that nothing was sent: a definite failure, no effect."""
        ident = reply['op']['id']
        folder = self.tmp / 'unit-state' / (ident[3:] + '-1')
        folder.mkdir(parents=True)
        (folder / 'result.json').write_text(json.dumps({'ok': False, 'outcome': 'not-dispatched', 'verdict': 'refused'}))
        op = self.admin.settle(ident, 1, service_result='exit-code', state_root=folder.parent)
        self.assertEqual(op['state'], 'failed')
        return op

    def restarted(self):
        return adm.Admin(st.Store(self.store.root, self.store.anchor), registered=self.admin.registered,
                         relay=self.relay, runner=self.runner, now_ns=self.clock, wall=self.admin.wall)

    def test_lost_final_reply_before_and_after_settle_and_gateway_restart(self):
        self.set_up()
        req, posts = self.request(), []
        first = self.admin.request(req, self.integration())
        before = self.restarted().request(req, self.integration())
        self.assertTrue(before['duplicate'])
        self.assertEqual(before['op']['id'], first['op']['id'])
        self.post_and_settle(first, req, posts)
        after = self.restarted().request(req, self.integration())
        self.assertTrue(after['duplicate'])
        self.assertEqual(after['op']['id'], first['op']['id'])
        self.assertEqual(after['op']['state'], 'succeeded')
        # The reply that was lost carries what the first run returned: the comment GitHub made.
        self.assertEqual(after['result']['ok'], True)
        self.assertEqual(after['result']['native']['comment_id'], 1)
        self.assertEqual(after['result']['native']['html_url'], 'https://github.com/synthetic/comment/1')
        self.assertEqual(self.restarted().request(req, self.integration())['result'], after['result'])
        # An explicit empty name is refused; the native endpoint also requires the field below.
        with self.assertRaises(adm.Refusal) as caught:
            self.restarted().request(self.request(ref=''), self.integration())
        self.assertEqual(caught.exception.code, 'client_ref')
        self.assertEqual(len(posts), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_a_comment_happens_once_per_instruction_and_open_or_unknown_work_is_never_doubled(self):
        self.set_up()
        posts = []
        first = self.admin.request(self.request('intent-one'), self.integration())
        while_open = self.admin.request(self.request('intent-two'), self.integration())
        self.assertEqual((while_open['op']['id'], while_open['duplicate']), (first['op']['id'], True))
        self.post_and_settle(first, self.request('intent-one'), posts)
        # A regenerated turn that picks a new name under the same instruction gets the posted comment back.
        regenerated = self.admin.request(self.request('intent-two'), self.integration())
        self.assertEqual((regenerated['op']['id'], regenerated['duplicate']), (first['op']['id'], True))
        self.assertEqual(regenerated['result']['native']['comment_id'], 1)
        # Q4324-02: its note says what a deliberate repeat takes: a new instruction, not only a new reference.
        self.assertIn('needs a new instruction from the owner and a new client_ref', regenerated['note'])
        # "Post it again": a new owner message is a new instruction, so it posts.
        again = self.admin.request(self.request('intent-three', source=self.another_instruction(905)), self.integration())
        self.assertFalse(again.get('duplicate', False))
        self.post_and_settle(again, self.request('intent-three'), posts)
        self.assertEqual((len(posts), len(self.launches())), (2, 2))
        # A run that left no answer is unknown: inspected, never run again, whatever name or instruction.
        third = self.admin.request(self.request('intent-four', source=self.another_instruction(906)), self.integration())
        self.admin.settle(third['op']['id'], 1, service_result='signal', state_root=self.tmp / 'none')
        self.assertEqual(self.store.read(third['op']['id'])['state'], 'unknown')
        for ref in ('intent-four', 'intent-five'):
            reply = self.admin.request(self.request(ref, source={'kind': 'telegram', 'update_id': 906}), self.integration())
            self.assertEqual((reply['op']['id'], reply['duplicate'], reply['op']['state']),
                             (third['op']['id'], True, 'unknown'))
        self.assertEqual((len(posts), len(self.launches())), (2, 3))

    def test_a_deliberate_identical_action_is_a_new_owner_instruction_and_executes_again(self):
        self.set_up()
        posts, ids = [], []
        for ref, update_id in (('intent-one', 900), ('intent-two', None)):
            source = {'kind': 'telegram', 'update_id': update_id} if update_id else self.another_instruction()
            req = self.request(ref, source)
            reply = self.admin.request(req, self.integration())
            self.assertFalse(reply.get('duplicate', False))
            ids.append(reply['op']['id'])
            self.post_and_settle(reply, req, posts)
        self.assertNotEqual(*ids)
        self.assertEqual(len(posts), 2)
        self.assertEqual([self.store.read(i)['source']['update_id'] for i in ids], [900, 905])

    def test_an_operation_that_ended_with_no_effect_may_run_again_under_the_same_name(self):
        self.set_up()
        first = self.admin.request(self.request(), self.integration())
        self.fail_before_dispatch(first)
        again = self.admin.request(self.request(), self.integration())
        self.assertNotEqual(again['op']['id'], first['op']['id'])
        self.assertFalse(again.get('duplicate', False))
        self.assertEqual(len(self.launches()), 2)

    def test_same_key_changed_inputs_or_capability_refuses_before_and_after_terminal_state(self):
        self.set_up()
        req = self.request(source={'kind': 'telegram', 'update_id': 900})
        first = self.admin.request(req, self.integration())
        for terminal in (False, True):
            if terminal:
                self.fail_before_dispatch(first)
            # (A newer Telegram message under the same name, row and inputs is the same action:
            # test_a_retry_after_the_owner_wrote_again_finds_the_first_action.)
            for change in ('body', 'number', 'capability'):
                changed = copy.deepcopy(req)
                if change == 'capability':
                    changed['capability'] = 'github.issue.edit'
                else:
                    changed['args'][change] = 'Changed' if change == 'body' else 63
                with self.subTest(terminal=terminal, change=change), self.assertRaises(adm.Refusal) as caught:
                    self.admin.request(changed, self.integration())
                self.assertEqual(caught.exception.code, 'client_ref_conflict')
        self.assertEqual(len(self.store.list()), 1)
        # The same reference with the same inputs after a failure that had no effect may run again.
        retry = self.admin.request(req, self.integration())
        self.assertFalse(retry.get('duplicate', False))
        self.assertNotEqual(retry['op']['id'], first['op']['id'])
        self.assertEqual(len(self.launches()), 2)
        again = self.admin.request(req, self.integration())   # and that one, still open, is never doubled
        self.assertEqual((again['op']['id'], again['duplicate']), (retry['op']['id'], True))
        self.assertEqual(len(self.launches()), 2)

    def test_concurrent_completed_retries_return_the_original_receipt(self):
        self.set_up()
        req = self.request()
        first = self.admin.request(req, self.integration())
        self.post_and_settle(first, req, [])
        admins = [self.restarted(), self.restarted()]
        barrier = threading.Barrier(2)

        def retry(admin):
            barrier.wait(timeout=5)
            return admin.request(req, self.integration())
        with futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(retry, admins))
        self.assertTrue(all(r['duplicate'] for r in replies))
        self.assertEqual({r['op']['id'] for r in replies}, {first['op']['id']})
        self.assertEqual(len(self.launches()), 1)

    def concurrently(self, requests):
        admins = [self.restarted(), self.restarted()]
        barrier = threading.Barrier(2)
        original = adm.Admin.plan
        waited = set()

        def plan(admin, *args, **kw):
            result = original(admin, *args, **kw)
            if id(admin) not in waited:         # admission plans once; the start re-plans unblocked
                waited.add(id(admin))
                barrier.wait(timeout=5)
            return result

        def ask(i):
            try:
                return admins[i].request(requests[i], self.integration())
            except adm.Refusal as error:
                return {'error': error.code}
        with patch.object(adm.Admin, 'plan', plan), futures.ThreadPoolExecutor(2) as pool:
            return list(pool.map(ask, range(2)))

    def test_concurrent_identical_new_references_create_one_operation_and_one_launch(self):
        self.set_up()
        replies = self.concurrently([self.request(), self.request()])
        self.assertEqual(len({r['op']['id'] for r in replies}), 1)
        self.assertEqual(sum(bool(r.get('duplicate')) for r in replies), 1)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_concurrent_same_key_with_changed_inputs_creates_only_one_operation(self):
        self.set_up()
        requests = [self.request(), self.request()]
        requests[1]['args']['body'] = 'Another intent must use another key'
        replies = self.concurrently(requests)
        self.assertEqual(sum(r.get('error') == 'client_ref_conflict' for r in replies), 1)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_a_retry_after_the_owner_wrote_again_finds_the_first_action(self):
        self.set_up()
        first = self.admin.request(self.request(), self.integration())
        self.assertEqual(first['op']['source'], {'kind': 'telegram', 'update_id': 900})
        self.another_instruction()                          # "did it work?"
        # "The latest message" is now another one; same name, row and inputs: the same action.
        for source in (None, first['op']['source']):
            retry = self.admin.request(self.request(source=source) if source else self.request(), self.integration())
            self.assertEqual((retry['op']['id'], retry['duplicate']), (first['op']['id'], True))
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(len(self.launches()), 1)

    def test_reference_is_scoped_to_the_initiator_and_bound_to_its_inputs(self):
        self.set_up()
        first = self.admin.request(self.request(), self.integration())
        owner = {'kind': 'owner', 'peer': 'owner', 'session': '7'}
        second = self.admin.request(self.request(), owner)
        self.assertNotEqual(first['op']['id'], second['op']['id'])      # another requester, its own reference
        self.assertEqual(second['op']['source'], {'kind': 'owner-cli'})
        self.assertNotEqual(self.store.read(first['op']['id'])['initiator'],
                            self.store.read(second['op']['id'])['initiator'])
        # The same requester reusing the reference for other inputs is another intent: refused, never
        # silently answered with the first operation.
        changed = self.request()
        changed['args']['body'] = 'Something else entirely.'
        with self.assertRaises(adm.Refusal) as caught:
            self.admin.request(changed, self.integration())
        self.assertEqual(caught.exception.code, 'client_ref_conflict')
        self.assertEqual(len(self.store.list()), 2)

    def test_invalid_references_are_refused_without_a_record(self):
        self.set_up()
        for ref in ('', 1, True, [], 'x' * 65, 'space key', 'line\nbreak', '-leading'):
            with self.subTest(ref=ref), self.assertRaises(adm.Refusal) as caught:
                self.admin.request(self.request(ref), self.integration())
            self.assertEqual(caught.exception.code, 'client_ref')
        req = self.request()
        req['client_ref'] = None
        with self.assertRaises(adm.Refusal) as caught:
            self.admin.request(req, self.integration())
        self.assertEqual(caught.exception.code, 'client_ref')
        self.assertEqual(self.store.list(), [])
        self.assertEqual(self.relay.calls, [])            # refused before the source is even looked up
        # The public typed front requires a name even though installed-root admission can omit one.
        # Reuse its real protected role fixture; only native observations and effects are fake.
        from test_admin_callers import CallerSecurityTests
        caller = CallerSecurityTests('runTest')
        self.addCleanup(caller.doCleanups)
        caller.setUp()
        native = {'v': 1, 'op': 'operation.request', 'sender': caller.sender('director'),
                  'capability': 'dev.host.check', 'args': {},
                  'authority': {'duty': 'director-status-sweep'}}
        before = len(caller.store.list())
        launches = len(caller.launches())
        with self.assertRaises(adm.Refusal) as caught:
            caller.send(native)
        self.assertEqual(caught.exception.code, 'caller_binding')
        self.assertEqual(len(caller.store.list()), before)
        self.assertEqual(len(caller.launches()), launches)
        accepted = caller.op(caller.send(dict(native, client_ref='stable-check')))
        self.assertEqual((accepted['capability'], accepted['state']), ('dev.host.check', 'starting'))
        self.assertEqual(accepted['verified_caller']['authority'], {'duty': 'director-status-sweep'})
        self.assertEqual(len(caller.store.list()), before + 1)
        self.assertEqual(len(caller.launches()), launches + 1)


if __name__ == '__main__':
    unittest.main()
