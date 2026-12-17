"""manage_invoker_iam input of the reusable Cloud Run deploy (merglbot-core/merglbot-admin#2004).

Both `--allow-unauthenticated` and `--no-allow-unauthenticated` make `gcloud run deploy`
write the service IAM policy. A caller that manages its invoker binding out of band sets
manage_invoker_iam=false, so legacy mode passes neither flag and needs no setIamPolicy.
"""
from pathlib import Path
import subprocess
import unittest

import yaml

from test_reusable_deploy_idempotent import BASH

WORKFLOW = Path(__file__).resolve().parents[1] / '.github' / 'workflows' / 'reusable-deploy-cloud-run.yml'
START = '# Staging must never change service-wide access before validation.'


def load():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    # PyYAML reads the bare key `on` as boolean True.
    trigger = workflow.get('on', workflow.get(True))
    step = next(s for s in workflow['jobs']['deploy']['steps'] if s.get('id') == 'deploy')
    return trigger['workflow_call']['inputs'], step


def auth_block(script):
    """Return the legacy auth-flag block: from its comment to the first blank line."""
    lines = script.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == START)
    end = next(i for i in range(start, len(lines)) if not lines[i].strip())
    return '\n'.join(lines[start:end])


class ManageInvokerIamContractTests(unittest.TestCase):
    def test_input_defaults_to_todays_behaviour(self):
        inputs, _ = load()
        spec = inputs['manage_invoker_iam']
        self.assertEqual(spec['type'], 'boolean')
        self.assertIs(spec['default'], True)
        self.assertFalse(spec.get('required', False))

    def test_input_reaches_the_shell_only_through_env(self):
        _, step = load()
        self.assertEqual(step['env']['MANAGE_INVOKER_IAM'], '${{ inputs.manage_invoker_iam }}')
        self.assertNotIn('inputs.manage_invoker_iam', step['run'])

    def test_auth_flags_appear_only_inside_the_guarded_block(self):
        _, step = load()
        block = auth_block(step['run'])
        outside = step['run'].replace(block, '')
        for flag in ('--allow-unauthenticated', '--no-allow-unauthenticated'):
            self.assertIn(flag, block)
            self.assertNotIn(flag, outside)


@unittest.skipUnless(BASH, 'Bash >=4 required')
class ManageInvokerIamBehaviourTests(unittest.TestCase):
    def flags(self, *, manage, public, staged=''):
        _, step = load()
        block = auth_block(step['run']).replace('${{ inputs.allow_unauthenticated }}', public)
        self.assertNotIn('${{', block)
        script = 'set -euo pipefail\ngcloud_cmd=(gcloud run deploy service)\n' + block + \
            '\nprintf "%s\\n" "${gcloud_cmd[@]:3}"\n'
        env = {'PATH': '/usr/bin:/bin', 'MANAGE_INVOKER_IAM': manage, 'STAGED_HEALTH_PATH': staged}
        result = subprocess.run([BASH, '-c', script], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line for line in result.stdout.splitlines() if line.startswith('--')]

    def test_default_keeps_the_explicit_flag(self):
        self.assertEqual(self.flags(manage='true', public='true'), ['--allow-unauthenticated'])
        self.assertEqual(self.flags(manage='true', public='false'), ['--no-allow-unauthenticated'])

    def test_opt_out_passes_no_iam_flag(self):
        for public in ('true', 'false'):
            with self.subTest(public=public):
                self.assertEqual(self.flags(manage='false', public=public), [])

    def test_staged_mode_never_passes_a_flag(self):
        for manage in ('true', 'false'):
            with self.subTest(manage=manage):
                self.assertEqual(self.flags(manage=manage, public='true', staged='/healthz'), [])


if __name__ == '__main__':
    unittest.main()
