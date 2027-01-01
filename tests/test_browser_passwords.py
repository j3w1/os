"""The real Passwords page in node with synthetic DOM and API fixtures.

Reuse the page harness without changing the other worker's files. No owner browser or live service is used.
"""
import support  # noqa: F401
import shutil
import unittest
from unittest.mock import patch

import test_browser_ui_layout as layout


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class BackupStatusTests(unittest.TestCase):
    def test_restore_count_and_warning_until_verified_backup(self):
        scenario = """
import { $, click, done, sleep, text } from './dom.mjs';
const warning = 'Changes counted from restore. No verified backup at this destination.';
let backup = { pending_changes: 0, backup_warning: warning };
globalThis.__answer = async (call) => call.path === '/api/pm/tree'
  ? { ok: true, tree: { ...TREE, backup } } : { ok: true };
await import('./static/om-passwords.js'); await sleep(30);
const restored = text($('notices'));
backup = { pending_changes: 1, backup_warning: warning };
await click($('refresh'));
const changed = text($('notices'));
backup = { pending_changes: 0 };
await click($('refresh'));
done({ restored, changed, verified: text($('notices')), warning });
"""
        with patch.dict(layout.SCENARIOS, {'restore-count': scenario}):
            out = layout.PageScriptTests.run_page(self, 'restore-count')
        self.assertIn('0 changes', out['restored'])
        self.assertIn('1 change', out['changed'])
        self.assertIn(out['warning'], out['restored'])
        self.assertIn(out['warning'], out['changed'])
        self.assertIn('Local store', out['verified'])
        self.assertNotIn(out['warning'], out['verified'])


LEGACY_PROPOSALS = """
import { $, calls, click, done, sleep, text } from './dom.mjs';
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
let clock = Date.now();
Date.now = () => clock;
const poll = () => {
  clock += 30000;
  return intervals.find((i) => i.ms === 30000).fn();
};
const pending = Array.from({ length: 30 }, (_, i) => ({ ...PROPOSAL,
  id: 'p' + i.toString(16).padStart(16, '0'), account: { ...PROPOSAL.account, label: 'Legacy ' + i } }));
let listed = pending.slice();
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: { ...TREE, proposals: listed } };
  if (call.path === '/api/pm/pending') return { ok: true, proposals: listed.length };
  if (call.path === '/api/pm/proposal') {
    const proposal = pending.find((p) => p.id === call.body.proposal);
    return { ok: true, proposal, old: { entry: proposal.old_entry, value: OLD }, new: { entry: proposal.new_entry, value: VALUE } };
  }
  return { ok: true };
};
await import('./static/om-passwords.js'); await sleep(30);
const snapshot = () => ({ cards: $('proposal-cards').querySelectorAll('article').length,
  note: text($('proposal-remaining')), reads: calls.filter((c) => c.path === '/api/pm/proposal').length,
  notes: $('proposal-cards').querySelectorAll('#proposal-remaining').length });
const initial = snapshot();
await poll(); await sleep(30);
const repeated = snapshot();
const oldCards = $('proposal-cards').querySelectorAll('article');
const oldValues = oldCards.flatMap((c) => c.querySelectorAll('code'));
listed = pending.slice(10);
await poll(); await sleep(30);
const next = snapshot();
const cleared = oldValues.every((n) => n.textContent === '');
const removed = oldCards.every((c) => !$('proposal-cards').contains(c));
listed = pending.slice(25);
await poll(); await sleep(30);
const last = snapshot();
listed = [];
await poll(); await sleep(30);
done({ initial, repeated, next, last, cleared, removed, empty: snapshot(),
  writes: calls.filter((c) => c.path === '/api/pm/confirm' || c.path === '/api/pm/write').length });
"""


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class ProposalCardsTests(unittest.TestCase):
    def test_thirty_legacy_proposals_show_ten_cards_and_the_remaining_count_without_deletion(self):
        with patch.dict(layout.SCENARIOS, {'proposal-bounds': LEGACY_PROPOSALS}):
            out = layout.PageScriptTests.run_page(self, 'proposal-bounds')
        self.assertEqual(out['initial']['cards'], 10)
        self.assertEqual(out['initial']['reads'], 10, 'only visible cards fetch values')
        self.assertIn('Showing 10 of 30 pending Default changes. 20 more waiting', out['initial']['note'])
        self.assertEqual(out['repeated'], out['initial'], 'a poll neither repeats reads nor duplicates the count')
        self.assertEqual(out['initial']['notes'], 1)
        self.assertEqual(out['next']['cards'], 10)
        self.assertEqual(out['next']['reads'], 20)
        self.assertIn('Showing 10 of 20 pending Default changes. 10 more waiting', out['next']['note'])
        self.assertTrue(out['cleared'] and out['removed'], 'replaced cards clear their values')
        self.assertEqual(out['last'], {'cards': 5, 'note': '', 'reads': 25, 'notes': 0})
        self.assertEqual(out['empty'], {'cards': 0, 'note': '', 'reads': 25, 'notes': 0})
        self.assertEqual(out['writes'], 0, 'rendering never decides or deletes stored proposals')


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class PasswordSelectTests(unittest.TestCase):
    def test_edit_uses_kit_selects_and_submits_the_selected_values(self):
        scenario = """
import { $, click, done, find, sleep } from './dom.mjs';
const provider = TREE.accounts[1];
globalThis.__answer = async (call) => {
  if (call.path === '/api/pm/tree') return { ok: true, tree: TREE };
  return { ok: true, result: { changed: true } };
};
await import('./static/om-passwords.js'); await sleep(30);
await click(find('Example 1')); await click(find('Edit details'));
const form = $('account-form').querySelector('form');
const selects = form.querySelectorAll('[data-t-select]');
if (selects.length === 2) {
  await click(find('Sign-in', selects[0]));
  await click(find('sso', selects[0]));
  await click(find('Signs in through (SSO)', selects[1]));
  await click(find(provider.label + ' — ' + provider.path, selects[1]));
  await form.fire('submit');
}
done({ kit: selects.length, native: form.querySelectorAll('select').length });
"""
        with patch.dict(layout.SCENARIOS, {'kit-select': scenario}):
            out = layout.PageScriptTests.run_page(self, 'kit-select')
        self.assertEqual(out['native'], 0)
        self.assertEqual(out['kit'], 2)
        writes = [call['body'] for call in out['calls'] if call['path'] == '/api/pm/write']
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]['changes'], {'auth': 'sso', 'idp_account': layout.account(2)['id']})


if __name__ == '__main__':
    unittest.main()
