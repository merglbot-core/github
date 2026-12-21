"""Execute the workflow signing step with a fake gcloud; no cloud calls."""
import os
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/reusable-build-attest.yml"
INDEX = "sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64
PROVENANCE_SOURCE = "5b04c8ec5aa54c1c00f4b1af7f193761294e5872"
# SHA-256 of action.yml and generate.py, read from the landed source commit
# PROVENANCE_SOURCE, not from the worktree under test. They cover only these
# two files, not the rest of the action directory. A pin bump must re-read the
# new commit and update PROVENANCE_SOURCE and both witnesses together.
PROVENANCE_SOURCE_SHA256 = {
    'action.yml': '82e696ee27a248308a1927e838c2858b4389a4cd28f898f829e2f03ec2edbb15',
    'generate.py': '2e5364f9176ed2d642ce420a16f35f8ed9acfae5d87e3064fb8e71dbe3789a72',
}
PROVENANCE_ACTION = 'merglbot-core/github/actions/container-provenance@' + PROVENANCE_SOURCE
PROVENANCE_GUARD = "inputs.push || steps.build.outputs.digest != ''"
PROVENANCE_STEPS = ('Set up Python for provenance', 'Generate SLSA Provenance', 'Upload SLSA Provenance')
PROVENANCE_INPUTS = {'candidate-digest', 'platform-digest', 'registry', 'image-name', 'context', 'dockerfile'}
PROVENANCE_OUTPUTS = {'provenance', 'platform_provenance', 'provenance_path', 'platform_provenance_path'}
PROVENANCE_ACTION_ENV = {
    'PROVENANCE_ACTION_PATH': '${{ github.action_path }}',
    'CANDIDATE_DIGEST': '${{ inputs.candidate-digest }}',
    'PLATFORM_DIGEST': '${{ inputs.platform-digest }}',
    'IMAGE_REGISTRY': '${{ inputs.registry }}',
    'IMAGE_NAME': '${{ inputs.image-name }}',
    'BUILD_CONTEXT': '${{ inputs.context }}',
    'BUILD_DOCKERFILE': '${{ inputs.dockerfile }}',
}
# Applied to parsed string values only: `steps.provenance.outputs.<name>` in the
# dot form or the bracket form (either quote, optional spaces inside the
# brackets), in any letter case.
PROVENANCE_REFERENCE = re.compile(
    r"""\bsteps(?:\.provenance|\[\s*(['"])provenance\1\s*\])"""
    r"""(?:\.outputs|\[\s*(['"])outputs\2\s*\])"""
    r"""(?:\.([A-Za-z0-9_-]+)|\[\s*(['"])(.*?)\4\s*\])""", re.IGNORECASE)


class UniqueKeyLoader(yaml.SafeLoader):
    """yaml.SafeLoader that refuses a mapping key written twice and any merge key (``<<``).

    Refusing merge keys means every key of a mapping is written in that mapping.
    """

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            seen = set()
            for key_node, _ in node.value:
                if key_node.tag == 'tag:yaml.org,2002:merge':
                    raise AssertionError(f'YAML merge key on line {key_node.start_mark.line + 1} is not allowed')
                key = self.construct_object(key_node, deep=True)
                try:
                    duplicate = key in seen
                except TypeError:
                    continue  # unhashable key: SafeLoader itself refuses it below
                if duplicate:
                    raise AssertionError(f'Duplicate YAML key {key!r} on line {key_node.start_mark.line + 1}')
                seen.add(key)
        return super().construct_mapping(node, deep=deep)


def mapping(value, where):
    """Return ``value`` when it is a mapping, else fail with an assertion naming ``where``."""
    if not isinstance(value, dict):
        raise AssertionError(where + ' must be a mapping')
    return value


def load_yaml(text):
    """Parse one YAML document with UniqueKeyLoader."""
    return yaml.load(text, Loader=UniqueKeyLoader)


def named_steps(steps, names):
    """Return the parsed steps called ``names``: each exactly once, consecutive, in that order."""
    if not isinstance(steps, list):
        raise AssertionError('steps must be a list')
    positions = []
    for name in names:
        found = [index for index, step in enumerate(steps) if isinstance(step, dict) and step.get('name') == name]
        if len(found) != 1:
            raise AssertionError(f'Step {name!r} must appear exactly once, found {len(found)}')
        positions.append(found[0])
    if positions != list(range(positions[0], positions[0] + len(positions))):
        raise AssertionError(f'Steps {list(names)!r} must be consecutive and in this order')
    return [steps[index] for index in positions]


def provenance_references(text):
    """Return the output names that ``text`` references on ``steps.provenance``."""
    return {match[3] or match[5] for match in PROVENANCE_REFERENCE.finditer(text)}


def expression(value):
    """Return an `if` expression without an optional ``${{ }}`` wrapper.

    Text outside the braces, even a space or a newline, is kept: GitHub would then
    treat the whole value as a non-empty string, which is always true.
    """
    if isinstance(value, str):
        wrapped = re.fullmatch(r'\$\{\{\s*(.*?)\s*\}\}', value, re.DOTALL)
        if wrapped:
            return wrapped[1]
    return value


def string_values(node):
    """Yield every string value (not mapping key) of a parsed YAML document."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from string_values(value)
    elif isinstance(node, list):
        for value in node:
            yield from string_values(value)


class PlatformAttestationTests(unittest.TestCase):
    def run_step(self, child=CHILD, fail=False):
        jobs = mapping(mapping(load_yaml(WORKFLOW.read_text()), 'workflow').get('jobs'), 'jobs')
        [step] = named_steps(mapping(jobs.get('attest'), 'jobs.attest').get('steps'),
                             ['Create Binary Authorization Attestation'])
        script = step['run']
        self.assertIsInstance(script, str)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stub = root / "gcloud"
            stub.write_text("""#!/bin/bash
printf '%s\\n' "$*" >> "$CALLS"
if [[ "$*" == *"$FAIL_DIGEST"* && -n "$FAIL_DIGEST" ]]; then exit 9; fi
printf 'projects/merglbot-artifacts/occurrences/test\\n'
""")
            stub.chmod(0o755)
            output = root / "output"
            calls = root / "calls"
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"],
                     "IMAGE": "europe-west1-docker.pkg.dev/merglbot-artifacts/platform/test",
                     "INDEX_DIGEST": INDEX, "PLATFORM_DIGEST": child,
                     "FAIL_DIGEST": child if fail else "", "CALLS": str(calls),
                     "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(root / "summary")})
            return result.returncode, output.read_text() if output.exists() else "", calls.read_text() if calls.exists() else ""

    def test_signs_index_and_verified_child_and_exports_both(self):
        code, output, calls = self.run_step()
        self.assertEqual(code, 0)
        self.assertEqual(calls.count("sign-and-create"), 2)
        self.assertIn(INDEX, calls)
        self.assertIn(CHILD, calls)
        self.assertIn("platform_attestation_id=projects/", output)
        self.assertIn("attestation_id=projects/", output)

    def test_child_failure_fails_job_without_list_fallback(self):
        code, output, calls = self.run_step(fail=True)
        self.assertEqual(code, 9)
        self.assertNotIn("platform_attestation_id=", output)
        self.assertNotIn("attestations list", calls)

    def test_missing_child_refuses_before_any_signing(self):
        code, _, calls = self.run_step(child="")
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, "")

    def test_single_manifest_is_signed_once_but_exports_both(self):
        code, output, calls = self.run_step(child=INDEX)
        self.assertEqual(code, 0)
        self.assertEqual(calls.count("sign-and-create"), 1)
        self.assertIn("platform_attestation_id=projects/", output)

    def test_child_is_exported_from_successful_scan_parity(self):
        jobs = mapping(mapping(load_yaml(WORKFLOW.read_text()), 'workflow').get('jobs'), 'jobs')
        build = mapping(jobs.get('build'), 'jobs.build')
        expected = "${{ steps.parity.outputs.platform_digest }}"
        self.assertEqual(mapping(build.get('outputs'), 'jobs.build.outputs').get('platform_digest'), expected)
        [step] = named_steps(build.get('steps'), ['Generate SLSA Provenance'])
        self.assertEqual(mapping(step.get('with'), 'Generate SLSA Provenance with').get('platform-digest'), expected)


class PlatformProvenanceTests(unittest.TestCase):
    def parse_outputs(self, text):
        lines = text.splitlines()
        values = {}
        index = 0
        while index < len(lines):
            line = lines[index]
            index += 1
            multiline = re.fullmatch(r'([a-z_]+)<<(.+)', line)
            if multiline:
                name, delimiter = multiline.groups()
                body = []
                while index < len(lines) and lines[index] != delimiter:
                    body.append(lines[index])
                    index += 1
                self.assertLess(index, len(lines), 'Unterminated action output')
                index += 1
                value = '\n'.join(body)
            else:
                self.assertIn('=', line, 'Unexpected output entry')
                name, value = line.split('=', 1)
                self.assertRegex(name, r'\A[a-z_]+\Z')
            self.assertNotIn(name, values, 'Duplicate public output')
            values[name] = value
        return values

    def mapping(self, value, where):
        return mapping(value, where)

    def workflow_steps(self):
        """Return the parsed workflow, job build and its three provenance steps.

        The three steps are the last steps of job build, after the steps with id
        ``build`` and ``parity`` that feed them. Each has exactly the expected
        keys and the guard; neither the workflow nor the job adds ``env``,
        ``defaults`` or ``continue-on-error``.
        """
        workflow = self.mapping(load_yaml(WORKFLOW.read_text()), 'workflow')
        build = self.mapping(self.mapping(workflow.get('jobs'), 'jobs').get('build'), 'jobs.build')
        for key in ('env', 'defaults'):
            self.assertNotIn(key, list(workflow), 'workflow ' + key)
        for key in ('env', 'defaults', 'continue-on-error'):
            self.assertNotIn(key, list(build), 'jobs.build ' + key)
        build_steps = build.get('steps')
        steps = named_steps(build_steps, PROVENANCE_STEPS)
        self.assertIs(build_steps[-1], steps[-1], 'The provenance steps must end job build')
        start = build_steps.index(steps[0])
        for step_id in ('build', 'parity'):
            found = [index for index, step in enumerate(build_steps) if isinstance(step, dict) and step.get('id') == step_id]
            self.assertEqual(len(found), 1, 'step id ' + step_id)
            self.assertLess(found[0], start, 'step id ' + step_id + ' must run before the provenance steps')
        for step, keys in zip(steps, ({'name', 'if', 'uses', 'with'}, {'name', 'if', 'id', 'uses', 'with'},
                                      {'name', 'if', 'uses', 'with'})):
            self.assertEqual(set(step), keys, step['name'])
            self.assertEqual(expression(step['if']), PROVENANCE_GUARD, step['name'])
        return (workflow, build, *steps)

    def action_step(self, inputs):
        """Check the witnessed local action; return its directory, script and env bindings."""
        action = WORKFLOW.parents[2] / 'actions/container-provenance'
        for name, expected in PROVENANCE_SOURCE_SHA256.items():
            self.assertEqual(hashlib.sha256((action / name).read_bytes()).hexdigest(), expected,
                             'Local action must match the immutable workflow pin')
        manifest = self.mapping(load_yaml((action / 'action.yml').read_text()), 'action.yml')
        self.assertEqual(set(self.mapping(manifest.get('inputs'), 'action inputs')), PROVENANCE_INPUTS)
        outputs = self.mapping(manifest.get('outputs'), 'action outputs')
        self.assertEqual(set(outputs), PROVENANCE_OUTPUTS)
        for name, output in outputs.items():
            self.assertEqual(self.mapping(output, 'action output ' + name).get('value'),
                             '${{ steps.generate.outputs.' + name + ' }}')
        runs = self.mapping(manifest.get('runs'), 'action runs')
        self.assertEqual(runs.get('using'), 'composite')
        steps = runs.get('steps')
        self.assertIsInstance(steps, list)
        # The test executes one step, so the composite must consist of exactly that step.
        self.assertEqual([step.get('id') if isinstance(step, dict) else None for step in steps], ['generate'])
        step = steps[0]
        self.assertEqual(set(step), {'name', 'id', 'shell', 'env', 'run'})
        # GitHub runs `shell: bash` as `bash --noprofile --norc -eo pipefail {0}`;
        # generate() runs the script with the same options.
        self.assertEqual(step['shell'], 'bash')
        script = step['run']
        self.assertIsInstance(script, str)
        self.assertEqual(self.mapping(step['env'], 'generate env'), PROVENANCE_ACTION_ENV)
        bindings = {}
        for name, value in PROVENANCE_ACTION_ENV.items():
            if value == '${{ github.action_path }}':
                bindings[name] = str(action)
            else:
                bindings[name] = inputs[re.fullmatch(r'\$\{\{ inputs\.([a-z-]+) \}\}', value)[1]]
        return action, script, bindings

    def generate(self, candidate=INDEX, platform=CHILD):
        """Resolve parsed workflow bindings, then execute the composite action's shell."""
        workflow, build, _, step, _ = self.workflow_steps()
        self.assertEqual(step.get('id'), 'provenance')
        self.assertEqual(step.get('uses'), PROVENANCE_ACTION)
        self.assertNotIn('run', step)
        values = {
            '${{ steps.build.outputs.digest }}': candidate,
            '${{ steps.parity.outputs.platform_digest }}': platform,
            '${{ inputs.registry }}': 'registry.example.invalid/fixtures',
            '${{ inputs.image_name }}': 'image',
            '${{ inputs.context }}': './services',
            '${{ inputs.dockerfile }}': './services/Dockerfile',
        }
        arguments = self.mapping(step.get('with'), 'Generate SLSA Provenance with')
        self.assertEqual(set(arguments), PROVENANCE_INPUTS)
        inputs = {}
        for name, value in arguments.items():
            self.assertIsInstance(value, str, name)
            self.assertIn(value, values, name)
            inputs[name] = values[value]
        job_outputs = self.mapping(build.get('outputs'), 'jobs.build.outputs')
        for name in ('provenance', 'platform_provenance'):
            self.assertEqual(job_outputs.get(name), '${{ steps.provenance.outputs.' + name + ' }}')
        # PyYAML reads a bare `on:` key as the boolean True; a quoted "on" stays a string.
        call = self.mapping(self.mapping(workflow.get(True, workflow.get('on')), 'on').get('workflow_call'),
                            'on.workflow_call')
        declared = self.mapping(call.get('inputs'), 'on.workflow_call.inputs')
        for name in ('push', 'registry', 'image_name', 'context', 'dockerfile'):
            self.assertIn(name, declared, 'workflow_call input ' + name)
        call_outputs = self.mapping(call.get('outputs'), 'on.workflow_call.outputs')
        for name, job_output in (('slsa_provenance', 'provenance'), ('platform_provenance', 'platform_provenance')):
            self.assertEqual(self.mapping(call_outputs.get(name), 'workflow_call output ' + name).get('value'),
                             '${{ jobs.build.outputs.' + job_output + ' }}')
        referenced = set()
        for text in string_values(workflow):
            referenced.update(provenance_references(text))
        self.assertEqual(referenced, PROVENANCE_OUTPUTS)
        action, script, bindings = self.action_step(inputs)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            tools = root / 'bin'
            tools.mkdir()
            python = tools / 'python3'
            python.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' -B "$@"\n')
            python.chmod(0o755)
            env = {'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                   'HOME': str(root), 'RUNNER_TEMP': str(root), 'GITHUB_OUTPUT': str(output),
                   'GITHUB_REPOSITORY': 'fixture/image', 'GITHUB_SHA': 'c' * 40,
                   'GITHUB_RUN_ID': '1234', 'GITHUB_RUN_ATTEMPT': '1',
                   'GITHUB_ACTOR': 'fixture-actor', 'GITHUB_REF': 'refs/heads/main',
                   'GITHUB_WORKFLOW': 'Offline workflow binding contract', **bindings}
            result = subprocess.run(['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', script],
                                    cwd=root, env=env, capture_output=True, text=True, timeout=10)
            text = output.read_text() if output.exists() else ''
            values = self.parse_outputs(text)
            documents = {}
            for name in ('provenance', 'platform_provenance'):
                if name + '_path' not in values:
                    self.assertNotIn(name, values)
                    continue
                artifact = Path(values[name + '_path'])
                self.assertEqual(artifact.parent.parent, root)
                documents[name + '_path'] = json.loads(artifact.read_text())
                self.assertIn(name, values, 'Reusable workflow JSON output must exist')
                self.assertEqual(json.loads(values[name]), documents[name + '_path'])
            if result.returncode == 0:
                self.assertEqual(set(values), {'provenance', 'provenance_path'} |
                                 ({'platform_provenance', 'platform_provenance_path'} if platform else set()))
                full = documents['provenance_path']
                self.assertEqual(full['_type'], 'https://in-toto.io/Statement/v0.1')
                self.assertEqual(full['predicateType'], 'https://slsa.dev/provenance/v0.2')
                for subject in full['subject']:
                    self.assertRegex(subject['digest']['sha256'], r'\A[0-9a-f]{64}\Z')
            return result.returncode, documents

    def test_projection_preserves_claims_and_selects_only_runtime(self):
        code, documents = self.generate()
        self.assertEqual(code, 0)
        full = documents['provenance_path']
        projected = documents['platform_provenance_path']
        self.assertEqual(projected['subject'], [{'name': 'registry.example.invalid/fixtures/image', 'digest': {'sha256': CHILD[7:]}}])
        self.assertEqual(projected['predicate'], full['predicate'])
        self.assertEqual(full['predicate']['buildConfig'], {'context': './services', 'dockerfile': './services/Dockerfile'})
        self.assertEqual(len(full['subject']), 2)

    def test_malformed_platform_fails_before_upload_outputs(self):
        code, documents = self.generate(platform='bad')
        self.assertNotEqual(code, 0)
        self.assertEqual(documents, {})

    def test_nonpush_has_no_platform_provenance(self):
        code, documents = self.generate(platform='')
        self.assertEqual(code, 0)
        self.assertEqual(set(documents), {'provenance_path'})

    def test_duplicate_plain_manifest_projects_one_subject(self):
        code, documents = self.generate(candidate=CHILD)
        self.assertEqual(code, 0)
        self.assertEqual(documents['platform_provenance_path']['subject'], [{'name': 'registry.example.invalid/fixtures/image', 'digest': {'sha256': CHILD[7:]}}])

    def test_pushing_build_without_candidate_fails_closed(self):
        code, documents = self.generate(candidate='')
        self.assertNotEqual(code, 0)
        self.assertEqual(documents, {})

    def test_nonpush_guard_and_upload_paths_stay_bound(self):
        _, _, setup, _, upload = self.workflow_steps()
        # Bind the full-SHA pin invariant, not one release: Dependabot bumps the
        # SHA (github#1080), and a literal digest here turned every bump red.
        self.assertIsInstance(setup.get('uses'), str)
        self.assertRegex(setup['uses'], r'\Aactions/setup-python@[0-9a-f]{40}\Z')
        self.assertEqual(self.mapping(setup.get('with'), 'setup with'), {'python-version': '3.11'})
        self.assertIsInstance(upload.get('uses'), str)
        self.assertRegex(upload['uses'], r'\Aactions/upload-artifact@[0-9a-f]{40}\Z')
        upload_with = self.mapping(upload.get('with'), 'upload with')
        self.assertEqual(set(upload_with), {'name', 'path', 'retention-days'})
        self.assertEqual(upload_with['name'], 'slsa-provenance')
        path = upload_with['path']
        self.assertIsInstance(path, str)
        self.assertEqual(sorted(line.strip() for line in path.splitlines() if line.strip()),
                         ['${{ steps.provenance.outputs.platform_provenance_path }}',
                          '${{ steps.provenance.outputs.provenance_path }}'])


class WorkflowYamlReaderTests(unittest.TestCase):
    PIN = 'org/action@' + PROVENANCE_SOURCE

    def steps(self, body):
        return load_yaml('steps:\n' + textwrap.dedent(body))['steps']

    def test_duplicate_key_is_refused_with_its_name(self):
        with self.assertRaisesRegex(AssertionError, "Duplicate YAML key 'uses'"):
            self.steps(f"""\
                - name: Generate
                  uses: {self.PIN}
                  uses: org/action@v1
                """)

    def test_commented_step_header_is_not_a_step(self):
        steps = self.steps("""\
            # - name: Generate
            - name: Other
            """)
        with self.assertRaisesRegex(AssertionError, "'Generate' must appear exactly once, found 0"):
            named_steps(steps, ['Generate'])

    def test_plain_scalar_continuation_changes_the_value(self):
        [step] = named_steps(self.steps(f"""\
            - name: Generate
              uses: {self.PIN}
                @v1
              with: {{}}
            """), ['Generate'])
        self.assertEqual(step['uses'], self.PIN + ' @v1')

    def test_quoted_and_commented_values_equal_the_plain_one(self):
        for spelling in (self.PIN, f"'{self.PIN}'", f'"{self.PIN}"', self.PIN + '  # v1'):
            with self.subTest(spelling=spelling):
                [step] = self.steps(f'- name: Generate\n  uses: {spelling}\n')
                self.assertEqual(step['uses'], self.PIN)

    def test_missing_or_duplicated_step_name_is_refused(self):
        steps = self.steps("""\
            - name: Setup
            - name: Generate
            - name: Generate
            """)
        with self.assertRaisesRegex(AssertionError, "'Upload' must appear exactly once, found 0"):
            named_steps(steps, ['Setup', 'Upload'])
        with self.assertRaisesRegex(AssertionError, "'Generate' must appear exactly once, found 2"):
            named_steps(steps, ['Setup', 'Generate'])

    def test_merge_key_is_refused(self):
        with self.assertRaisesRegex(AssertionError, 'merge key on line 3'):
            load_yaml('base: &base {env: {A: b}}\nstep:\n  <<: *base\n  uses: org/action@v1\n')

    def test_references_in_every_spelling_and_only_in_values(self):
        self.assertEqual(provenance_references(
            "${{ steps.provenance.outputs.a }} ${{ steps['provenance']['outputs']['b'] }} "
            '${{ steps[ "provenance" ].outputs[ "c" ] }} ${{ STEPS.Provenance.Outputs.d }} '
            '${{ xsteps.provenance.outputs.e }}'), {'a', 'b', 'c', 'd'})
        document = load_yaml('steps.provenance.outputs.key: [x, "steps.provenance.outputs.value"]\n')
        self.assertEqual(list(string_values(document)), ['x', 'steps.provenance.outputs.value'])

    def test_if_expression_wrapper_is_optional(self):
        for spelling in ("a || b != ''", "${{ a || b != '' }}", "${{a || b != ''}}"):
            with self.subTest(spelling=spelling):
                self.assertEqual(expression(spelling), "a || b != ''")
        for spelling in (" ${{ a || b != '' }}", "${{ a || b != '' }}\n", "${{ a || b != '' }} "):
            with self.subTest(spelling=spelling):
                self.assertNotEqual(expression(spelling), "a || b != ''")
        self.assertIsNone(expression(None))

    def test_steps_must_be_consecutive_and_in_order(self):
        steps = self.steps("""\
            - name: Setup
            - name: Other
            - name: Generate
            """)
        self.assertEqual(named_steps(steps, ['Other', 'Generate']), steps[1:])
        for names in (['Setup', 'Generate'], ['Generate', 'Other']):
            with self.subTest(names=names), self.assertRaisesRegex(AssertionError, 'consecutive and in this order'):
                named_steps(steps, names)


if __name__ == "__main__":
    unittest.main()
