"""os#2 Group B1 proofs: omctl help tables and capability catalogue render from settings."""
import support

import hashlib
import json
import unittest
from unittest.mock import patch

import om_admin_capabilities as caps
import om_settings as settings
from omctl import cli, registry

# Byte-for-byte reference digests computed on ed072fd0 under default settings.
ED072FD0_HELP_COUNT = 344
ED072FD0_HELP_ALL_SHA256 = 'c6058e78a30547fd5c3e5bf4fd1d300c827558bdcb8f95386d40fdbc74c1db58'
ED072FD0_CAPS_COUNT = 87
ED072FD0_CAPS_ALL_SHA256 = '3ff2d31e21289352edf052245ede2a19757702596e30a135cbab3966d5f846da'


class GroupB1HelpAndCapabilitiesTests(unittest.TestCase):
    """Proofs for omctl help rendering and om_admin_capabilities descriptions."""

    def test_b1_all_help_texts_and_capabilities_match_ed072fd0_and_follow_second_owner(self):
        groups = sorted({spec.path[0] for spec in registry.REGISTRY})
        alt = dict(
            settings.core_snapshot(),
            owner_name='Alex',
            linux_user='alex',
            github_user='alex-dev',
            home='/srv/alex',
            domain='north.test',
        )

        for label, snap in (('default', settings.core_snapshot()), ('second-owner', alt)):
            with self.subTest(profile=label), patch.object(settings, 'core_snapshot', return_value=snap):
                outputs = {}
                for role in registry.ROLES:
                    outputs[f'top:{role}'] = cli.top_help(role)
                    outputs[f'top-short:{role}'] = cli.top_help(role, short=True)
                    outputs[f'json-top:{role}'] = json.dumps(cli.help_data((), None, role), sort_keys=True)
                    for group in groups:
                        outputs[f'group:{role}:{group}'] = cli.group_help((group,), role)
                        outputs[f'json-group:{role}:{group}'] = json.dumps(
                            cli.help_data((group,), None, role), sort_keys=True
                        )
                    for spec in registry.REGISTRY:
                        outputs[f'leaf:{role}:{spec.name}'] = cli.leaf_help(spec, role=role)
                        outputs[f'leaf-short:{role}:{spec.name}'] = cli.leaf_help(spec, short=True, role=role)
                        outputs[f'json-leaf:{role}:{spec.name}'] = json.dumps(
                            cli.help_data(spec.path, spec, role), sort_keys=True
                        )

                for where, text in outputs.items():
                    for token in registry.HELP_PLACEHOLDERS:
                        self.assertNotIn(token, text, f'leftover {token} in {where}')
                    if label == 'second-owner':
                        self.assertNotIn('j3w1', text, f'j3w1 leaked into {where}')
                        self.assertNotIn('/home/j3w1', text, f'/home/j3w1 leaked into {where}')

                if label == 'default':
                    self.assertEqual(len(outputs), ED072FD0_HELP_COUNT)
                    help_digests = {
                        k: hashlib.sha256(v.encode('utf-8')).hexdigest() for k, v in outputs.items()
                    }
                    self.assertEqual(
                        hashlib.sha256(json.dumps(help_digests, sort_keys=True).encode('utf-8')).hexdigest(),
                        ED072FD0_HELP_ALL_SHA256,
                    )
                else:
                    joined = '\n'.join(outputs.values())
                    self.assertIn('Runs as alex, never as root.', joined)
                    self.assertIn('Only Alex starts it.', joined)
                    self.assertIn('GitHub account alex-dev', joined)
                    self.assertIn('/srv/alex/worktrees', joined)
                    self.assertIn('alex-dev/os', joined)

                    pub_data = json.dumps(
                        cli.help_data(
                            ('projects', 'orca-default'),
                            registry.by_path(('projects', 'orca-default')),
                            registry.DEV,
                            public_defaults=True,
                        )
                    )
                    self.assertIn('/home/j3w1/worktrees', pub_data)

                    # Untrusted user input and live values containing placeholder syntax must never be substituted.
                    untrusted_group = cli.group_help(('{owner}',), registry.DEV)
                    self.assertIn('{owner}', untrusted_group)
                    self.assertNotIn('Alex', untrusted_group)
                    untrusted_json = cli.help_data(('{owner}',), None, registry.DEV)
                    self.assertEqual(untrusted_json['path'], ['{owner}'])
                    untrusted_incomplete = cli.incomplete_guidance(('{owner}',), registry.DEV)
                    self.assertIn('{owner}', untrusted_incomplete)
                    live_desc = registry.PROJECT.describe(values=['{owner}'])
                    self.assertIn('{owner}', live_desc)
                    self.assertNotIn('Alex', live_desc)

                    # plan_only() renders ACTION_HELP effects with placeholders.
                    dir_spec = registry.by_path(('tasks', 'roles', 'director'))
                    dir_plan = cli.plan_only(dir_spec, ['start'], registry.operation(dir_spec, ['start']))
                    self.assertIn("Alex's SSH terminal", dir_plan)
                    self.assertNotIn('{owner}', dir_plan)
                    br_spec = registry.by_path(('host', 'browser'))
                    br_plan = cli.plan_only(br_spec, ['setup'], registry.operation(br_spec, ['setup']))
                    self.assertIn('seed the alex profile once', br_plan)
                    self.assertNotIn('{linux_user}', br_plan)

                    # om_admin_cli.show_lines() renders Capability.summary.
                    import om_admin_cli
                    shown = '\n'.join(om_admin_cli.show_lines({
                        'id': 'op-1', 'capability': 'dev.release.install', 'class': 'M', 'state': 'queued',
                        'created_at': '2026-11-10T01:00:00Z',
                    }))
                    self.assertIn("Alex's Ship it card", shown)
                    self.assertNotIn('{owner}', shown)

                cap_rows = caps.table()
                for row in cap_rows:
                    blob = json.dumps(row, sort_keys=True)
                    for token in registry.HELP_PLACEHOLDERS:
                        self.assertNotIn(token, blob, f'leftover {token} in capability {row["id"]}')
                    if label == 'second-owner':
                        if row['id'] == 'dev.update.pins':
                            self.assertEqual(row['targets'], 'j3w1/os tool versions')
                        else:
                            self.assertNotIn('j3w1', blob, f'j3w1 leaked into capability {row["id"]}')

                if label == 'default':
                    self.assertEqual(len(cap_rows), ED072FD0_CAPS_COUNT)
                    caps_digests = {
                        row['id']: hashlib.sha256(json.dumps(row, sort_keys=True).encode('utf-8')).hexdigest()
                        for row in cap_rows
                    }
                    self.assertEqual(
                        hashlib.sha256(json.dumps(caps_digests, sort_keys=True).encode('utf-8')).hexdigest(),
                        ED072FD0_CAPS_ALL_SHA256,
                    )
                else:
                    caps_blob = json.dumps(cap_rows)
                    self.assertIn('GET /user readback == alex-dev', caps_blob)
                    self.assertIn('login must equal alex-dev', caps_blob)
                    self.assertIn("Alex's Ship it card", caps_blob)
                    self.assertIn("Alex's DRAINED card", caps_blob)
                    self.assertIn('/personal/github/alex-dev/', caps_blob)


if __name__ == '__main__':
    unittest.main()
