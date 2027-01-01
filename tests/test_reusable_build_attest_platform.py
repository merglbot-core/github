"""Bind the reusable build workflow's attestation and provenance wiring without the cloud.

The attestation script runs against a fake gcloud and the provenance action's
script against fixture values; no cloud API is called. git reads the action
files of the commit the workflow pins, which are only hashed, never run. The
only network access is git fetching objects that are missing: the pinned commit
from origin when the checkout lacks it, and in a partial clone the commit's
trees and blobs from its promisor remote.
"""
import functools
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
from unittest import mock
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/reusable-build-attest.yml"
INDEX = "sha256:" + "a" * 64
CHILD = "sha256:" + "b" * 64
REPOSITORY = WORKFLOW.parents[2]
# SHA-256 of action.yml and generate.py as landed in github#1012 (commit
# e6b0b8864f92b1453278250ae773d331c7a81165) and unchanged since. The local action
# and the commit the workflow pins must both carry these bytes, so a pin bump to
# a commit with the same action content needs no test change; a change of the
# action's content updates both witnesses in the same PR.
PROVENANCE_SOURCE_SHA256 = {
    'action.yml': '82e696ee27a248308a1927e838c2858b4389a4cd28f898f829e2f03ec2edbb15',
    'generate.py': '2e5364f9176ed2d642ce420a16f35f8ed9acfae5d87e3064fb8e71dbe3789a72',
}
PROVENANCE_REF = 'merglbot-core/github/actions/container-provenance'
PROVENANCE_DIR = 'actions/container-provenance'
LOCAL_ACTION = REPOSITORY / PROVENANCE_DIR
PROVENANCE_USES = re.compile(re.escape(PROVENANCE_REF) + r'@([0-9a-f]{40})')
PROVENANCE_FILES = frozenset({'README.md', 'action.yml', 'generate.py'})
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
ATTEST_REGISTRY = 'europe-west1-docker.pkg.dev/merglbot-artifacts/platform'
ATTEST_IMAGE = ATTEST_REGISTRY + '/test'
ATTESTOR = 'projects/merglbot-artifacts/attestors/merglbot-build-attestor'
ATTEST_KEY = ('projects/merglbot-artifacts/locations/europe-west1/keyRings/binary-auth-keyring/'
              'cryptoKeys/attestor-signing-key/cryptoKeyVersions/1')
ATTEST_ENV = {
    'IMAGE': '${{ inputs.registry }}/${{ inputs.image_name }}',
    'INDEX_DIGEST': '${{ needs.build.outputs.digest }}',
    'PLATFORM_DIGEST': '${{ needs.build.outputs.platform_digest }}',
}
# Applied to expressions only (see expressions()): `steps.provenance.outputs`
# in the dot or the bracket form, with optional spaces between the parts, in
# any letter case. Each occurrence must be followed by a literal output name.
PROVENANCE_PREFIX = re.compile(
    r"""\bsteps\s*(?:\.\s*provenance\b|\[\s*(['"])provenance\1\s*\])"""
    r"""\s*(?:\.\s*outputs\b|\[\s*(['"])outputs\2\s*\])""", re.IGNORECASE)
PROVENANCE_NAME = re.compile(r"""\s*(?:\.\s*([A-Za-z0-9_-]+)|\[\s*(['"])([^'"\]]*)\2\s*\])""")
STEP_INDEX = re.compile(r"""\bsteps\s*\[""", re.IGNORECASE)
STEP_LITERAL_INDEX = re.compile(r"""\s*(['"])[^'"\]]*\1\s*\]""")
# The fake gcloud logs its arguments as one JSON line per call, fails with 9 for
# FAIL_DIGEST and names each occurrence after the digest it signed.
FAKE_GCLOUD = """import json, os, sys
args = sys.argv[1:]
with open(os.environ['CALLS'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
fail = os.environ.get('FAIL_DIGEST')
if fail and any(fail in arg for arg in args):
    sys.exit(9)
url = [arg for arg in args if arg.startswith('--artifact-url=')]
print('projects/merglbot-artifacts/occurrences/' + url[0].rsplit(':', 1)[1] if url else '')
"""


class UniqueKeyLoader(yaml.SafeLoader):
    """yaml.SafeLoader that refuses a mapping key written twice and any merge key (``<<``).

    Refusing merge keys means every key of a mapping is written in that mapping.
    Only ``true`` and ``false`` (any of their three letter cases) are booleans, as
    in YAML 1.2; ``on``, ``yes``, ``no`` and ``off`` stay strings, so the workflow
    trigger key is the string ``'on'`` and ``on:`` next to ``'on':`` is a duplicate.
    """

    yaml_implicit_resolvers = {
        first: [(tag, regexp) for tag, regexp in resolvers if tag != 'tag:yaml.org,2002:bool']
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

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


UniqueKeyLoader.add_implicit_resolver(
    'tag:yaml.org,2002:bool', re.compile(r'\A(?:true|True|TRUE|false|False|FALSE)\Z'), list('tTfF'))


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
    """Return the output names that expression ``text`` references on ``steps.provenance``.

    A reference without a literal output name, or any ``steps[...]`` index that is
    not a literal step id (for example one computed by ``format()``), fails,
    because its target cannot be checked.
    """
    for index in STEP_INDEX.finditer(text):
        if STEP_LITERAL_INDEX.match(text, index.end()) is None:
            raise AssertionError('Step index without a literal id: ' + text[index.start():index.end() + 20])
    names = set()
    for prefix in PROVENANCE_PREFIX.finditer(text):
        name = PROVENANCE_NAME.match(text, prefix.end())
        if name is None:
            raise AssertionError('Reference without a literal output name: ' + text[prefix.start():prefix.end() + 20])
        names.add(name[1] or name[3])
    return names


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


def expressions(node, key=None):
    """Yield the expressions of a parsed workflow.

    These are the ``${{ }}`` parts of every string value and the whole value of an
    ``if`` key written without ``${{ }}``. Plain text outside them is not evaluated
    by GitHub and is not returned.
    """
    if isinstance(node, str):
        parts = re.findall(r'\$\{\{(.*?)\}\}', node, re.DOTALL)
        if key == 'if' and not parts:
            yield node
        yield from parts
    elif isinstance(node, dict):
        for name, value in node.items():
            yield from expressions(value, name)
    elif isinstance(node, list):
        for value in node:
            yield from expressions(value)


def output_values(text):
    """Parse single-line ``key=value`` runner outputs; each key at most once."""
    values = {}
    for line in text.splitlines():
        if '=' not in line:
            raise AssertionError('Unexpected output line: ' + line)
        name, value = line.split('=', 1)
        if name in values:
            raise AssertionError('Duplicate output ' + name)
        values[name] = value
    return values


@functools.lru_cache(maxsize=None)
def local_env_vars():
    """Names of the repository-local git variables (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE, ...)."""
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    try:
        result = subprocess.run(['git', 'rev-parse', '--local-env-vars'], capture_output=True, text=True,
                                timeout=30, env=env, cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AssertionError('git rev-parse --local-env-vars did not run: ' + type(error).__name__) from None
    if result.returncode != 0 or not result.stdout.split():
        raise AssertionError('git rev-parse --local-env-vars failed: ' + result.stderr.strip()[-300:])
    return frozenset(result.stdout.split())


# Repository-local variables that carry configuration (for example a proxy or CA
# setting needed to reach origin) rather than choose a repository; they are kept.
CONFIG_VARIABLES = frozenset({'GIT_CONFIG', 'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT'})


def git(root, *args, stdin=None):
    """Run git in ``root`` without the variables that choose a repository.

    The repository-local variables of ``git rev-parse --local-env-vars`` other
    than the configuration ones are removed, so git finds the repository from
    ``root``. Replacement refs are ignored, so git reads the objects a commit
    really names, and git does not prompt on the terminal. Standard input is
    ``stdin`` or empty; a missing git or a timeout fails as an assertion.
    """
    drop = local_env_vars() - CONFIG_VARIABLES
    env = {name: value for name, value in os.environ.items() if name not in drop}
    env.update(GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
    feed = {'input': stdin} if stdin is not None else {'stdin': subprocess.DEVNULL}
    try:
        return subprocess.run(['git', '-C', str(root), *args], capture_output=True, timeout=120, env=env, **feed)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AssertionError('git ' + ' '.join(args) + ' did not run: ' + type(error).__name__) from None


def git_failure(result, what):
    return AssertionError(what + ' failed: ' + result.stderr.decode(errors='replace').strip()[-300:])


@functools.lru_cache(maxsize=None)
def no_lazy_fetch():
    """``['--no-lazy-fetch']`` when this git has the option (2.44 and later), else ``[]``."""
    probe = git(tempfile.gettempdir(), '--no-lazy-fetch', 'version')
    return ['--no-lazy-fetch'] if probe.returncode == 0 else []


def object_type(root, pin):
    """Return ``'missing'`` or the type of object ``pin``; any other git failure fails.

    Where git has ``--no-lazy-fetch``, a partial clone reports a missing pin
    instead of fetching it lazily from its promisor remote; an older git may
    fetch it there lazily.
    """
    result = git(root, *no_lazy_fetch(), 'cat-file', '--batch-check', stdin=pin.encode() + b'\n')
    if result.returncode != 0:
        raise git_failure(result, 'git cat-file --batch-check')
    line = result.stdout.decode(errors='replace').strip()
    if line == pin + ' missing':
        return 'missing'
    fields = line.split()
    if len(fields) != 3 or fields[0] != pin:
        raise AssertionError('Unexpected git cat-file output: ' + line)
    return fields[1]


@functools.lru_cache(maxsize=None)
def pinned_action_files(root, pin):
    """Map every file of the action directory at commit ``pin`` to its SHA-256.

    ``root`` must be the top level of a git repository. Only when git reports
    the pin missing, the commit is fetched from origin without writing
    FETCH_HEAD: at depth 1 in a shallow repository (a CI checkout), which
    transfers that commit's snapshot without its history, and with history in a
    full clone, so the clone stays complete. The pin must name a commit whose
    action directory is a tree (not a submodule). Every entry of that tree,
    subdirectories included, must have an allow-listed name and be a blob with
    mode 100644 or 100755, all checked before any content is read, so a
    subdirectory (even an empty one), symlink or submodule fails. In a partial
    clone git may fetch the commit's missing trees and blobs while they are read.
    """
    top = git(root, 'rev-parse', '--show-cdup', '--is-shallow-repository')
    if top.returncode != 0:
        raise git_failure(top, 'git rev-parse')
    cdup, shallow = (top.stdout.split(b'\n') + [b'', b''])[:2]
    if cdup or shallow not in (b'true', b'false'):
        raise AssertionError(f'{root} is not the top level of a git repository')
    kind = object_type(root, pin)
    if kind == 'missing':
        depth = ['--depth=1'] if shallow == b'true' else []
        fetched = git(root, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head', *depth, 'origin', pin)
        if fetched.returncode != 0:
            raise git_failure(fetched, 'Fetching the pinned provenance commit ' + pin)
        kind = object_type(root, pin)
    if kind != 'commit':
        raise AssertionError(f'Provenance pin {pin} must name a commit, not {kind}')
    directory = tree_entries(root, ['ls-tree', '-z', pin, '--', PROVENANCE_DIR], f'Reading {PROVENANCE_DIR} at {pin}')
    if [(mode, kind, path) for mode, kind, _, path in directory] != [('040000', 'tree', PROVENANCE_DIR)]:
        raise AssertionError(f'{PROVENANCE_DIR} at {pin} must be a directory, found {directory}')
    entries = tree_entries(root, ['ls-tree', '-r', '-t', '-z', directory[0][2]], f'Listing {PROVENANCE_DIR} at {pin}')
    # Every name, type and mode is checked before any content is read.
    for mode, kind, _, name in entries:
        if name not in PROVENANCE_FILES:
            raise AssertionError(f'Pinned action holds {name} outside the allow-list')
        if kind != 'blob' or mode not in ('100644', '100755'):
            raise AssertionError(f'Pinned action entry {name} is a {kind} with mode {mode}')
    files = {}
    for _, _, object_id, name in entries:
        blob = git(root, 'cat-file', 'blob', object_id)
        if blob.returncode != 0:
            raise git_failure(blob, 'git cat-file blob')
        files[name] = hashlib.sha256(blob.stdout).hexdigest()
    return files


def tree_entries(root, args, what):
    """Run ``git ls-tree -z`` and return its ``(mode, type, object, path)`` entries."""
    listing = git(root, *args)
    if listing.returncode != 0:
        raise git_failure(listing, what)
    entries = []
    for entry in filter(None, listing.stdout.split(b'\0')):
        meta, path = entry.split(b'\t', 1)
        entries.append((*meta.decode().split(), path.decode(errors='replace')))
    return entries


def assert_pinned_witnesses(files):
    """Fail unless the pinned ``files`` carry both witnessed files."""
    for name, expected in PROVENANCE_SOURCE_SHA256.items():
        if files.get(name) != expected:
            raise AssertionError(f'Pinned commit {name} does not carry the witnessed bytes')


class PlatformAttestationTests(unittest.TestCase):
    def jobs(self):
        return mapping(mapping(load_yaml(WORKFLOW.read_text()), 'workflow').get('jobs'), 'jobs')

    def sign(self, digest):
        """Return the exact gcloud arguments that sign ``digest`` of the fixture image."""
        return ['beta', 'container', 'binauthz', 'attestations', 'sign-and-create',
                '--project=merglbot-artifacts', '--artifact-url=' + ATTEST_IMAGE + '@' + digest,
                '--attestor=' + ATTESTOR, '--keyversion=' + ATTEST_KEY, '--format=value(name)']

    def occurrence(self, digest):
        return 'projects/merglbot-artifacts/occurrences/' + digest[7:]

    def run_step(self, child=CHILD, fail=False):
        """Check the parsed attestation step, then run its parsed script.

        The step's ``env`` must bind IMAGE to the registry and image inputs and
        INDEX_DIGEST and PLATFORM_DIGEST to job build's ``digest`` and
        ``platform_digest`` outputs, which forward steps ``build`` and ``parity``.
        The script then runs in a temporary directory with fixture values for
        exactly those bindings and inherits only PATH, so a BASH_ENV file or an
        exported shell function of the caller cannot replace the fake gcloud.
        Returns the exit code, the runner outputs and the gcloud calls.
        """
        jobs = self.jobs()
        build_outputs = mapping(mapping(jobs.get('build'), 'jobs.build').get('outputs'), 'jobs.build.outputs')
        self.assertEqual(build_outputs.get('digest'), '${{ steps.build.outputs.digest }}')
        self.assertEqual(build_outputs.get('platform_digest'), '${{ steps.parity.outputs.platform_digest }}')
        attest = mapping(jobs.get('attest'), 'jobs.attest')
        self.assertIn(attest.get('needs'), ('build', ['build']))
        for key in ('env', 'defaults', 'continue-on-error'):
            self.assertNotIn(key, list(attest), 'jobs.attest ' + key)
        [step] = named_steps(attest.get('steps'), ['Create Binary Authorization Attestation'])
        self.assertEqual(set(step), {'name', 'id', 'shell', 'env', 'run'})
        self.assertEqual(step['id'], 'attest')
        self.assertEqual(step['shell'], 'bash')
        self.assertEqual(mapping(step['env'], 'attestation env'), ATTEST_ENV)
        script = step['run']
        self.assertIsInstance(script, str)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'fake_gcloud.py').write_text(FAKE_GCLOUD)
            stub = root / "gcloud"
            stub.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' -B '
                            + shlex.quote(str(root / 'fake_gcloud.py')) + ' "$@"\n')
            stub.chmod(0o755)
            output = root / "output"
            calls = root / "calls"
            # GitHub runs `shell: bash` as `bash --noprofile --norc -eo pipefail {0}`.
            result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                capture_output=True, text=True, cwd=root,
                env={"PATH": str(root) + os.pathsep + os.environ["PATH"], "HOME": str(root),
                     "IMAGE": ATTEST_IMAGE,
                     "INDEX_DIGEST": INDEX, "PLATFORM_DIGEST": child,
                     "FAIL_DIGEST": child if fail else "", "CALLS": str(calls),
                     "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(root / "summary")})
            values = output_values(output.read_text()) if output.exists() else {}
            logged = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
            return result.returncode, values, logged

    def test_signs_index_and_verified_child_and_exports_both(self):
        code, output, calls = self.run_step()
        self.assertEqual(code, 0)
        self.assertEqual(calls, [self.sign(INDEX), self.sign(CHILD)])
        self.assertEqual(output, {'attestation_id': self.occurrence(INDEX),
                                  'platform_attestation_id': self.occurrence(CHILD)})

    def test_child_failure_fails_job_without_list_fallback(self):
        code, output, calls = self.run_step(fail=True)
        self.assertEqual(code, 9)
        self.assertEqual(output, {'attestation_id': self.occurrence(INDEX)})
        self.assertEqual(calls, [self.sign(INDEX), self.sign(CHILD)])  # no `attestations list`

    def test_missing_child_refuses_before_any_signing(self):
        code, output, calls = self.run_step(child="")
        self.assertNotEqual(code, 0)
        self.assertEqual(output, {})
        self.assertEqual(calls, [])

    def test_single_manifest_is_signed_once_but_exports_both(self):
        code, output, calls = self.run_step(child=INDEX)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [self.sign(INDEX)])
        self.assertEqual(output, {'attestation_id': self.occurrence(INDEX),
                                  'platform_attestation_id': self.occurrence(INDEX)})

    def test_caller_shell_startup_cannot_replace_the_fake_gcloud(self):
        expected = self.run_step()
        self.assertEqual(expected[2], [self.sign(INDEX), self.sign(CHILD)])
        body = '() { echo hijacked; }'
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / 'gcloud'
            stub.write_text('#!/bin/sh\nexit 73\n')
            stub.chmod(0o755)
            startup = Path(directory) / 'startup.sh'
            startup.write_text('gcloud' + body + '\n')
            for name, value in (('BASH_ENV', str(startup)), ('BASH_FUNC_gcloud%%', body)):
                with self.subTest(variable=name), mock.patch.dict(os.environ, {name: value}):
                    # The variable does replace the stub in a shell that inherits it.
                    plain = subprocess.run(['bash', '--noprofile', '--norc', '-c', 'gcloud'],
                                           capture_output=True, text=True, timeout=10,
                                           env={name: value, 'PATH': directory + os.pathsep + os.environ['PATH']})
                    self.assertEqual((plain.returncode, plain.stdout), (0, 'hijacked\n'))
                    self.assertEqual(self.run_step(), expected)

    def test_attestation_ids_and_digests_are_exported(self):
        jobs = self.jobs()
        self.assertEqual(mapping(mapping(jobs.get('attest'), 'jobs.attest').get('outputs'), 'jobs.attest.outputs'),
                         {'attestation_id': '${{ steps.attest.outputs.attestation_id }}',
                          'platform_attestation_id': '${{ steps.attest.outputs.platform_attestation_id }}'})
        workflow = mapping(load_yaml(WORKFLOW.read_text()), 'workflow')
        call = mapping(mapping(workflow.get('on'), 'on').get('workflow_call'), 'on.workflow_call')
        outputs = mapping(call.get('outputs'), 'on.workflow_call.outputs')
        for name, value in (('attestation_id', '${{ jobs.attest.outputs.attestation_id }}'),
                            ('platform_attestation_id', '${{ jobs.attest.outputs.platform_attestation_id }}'),
                            ('image_digest', '${{ jobs.build.outputs.digest }}'),
                            ('platform_digest', '${{ jobs.build.outputs.platform_digest }}')):
            self.assertEqual(mapping(outputs.get(name), 'workflow_call output ' + name).get('value'), value, name)

    def test_child_is_exported_from_successful_scan_parity(self):
        build = mapping(self.jobs().get('build'), 'jobs.build')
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
        keys and the guard. The workflow adds no ``env`` or ``defaults``; job build
        adds no ``env``, ``defaults`` or ``continue-on-error``.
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

    def pin(self):
        """Return the commit the Generate step pins, parsed from its ``uses``."""
        step = self.workflow_steps()[3]
        uses = step.get('uses')
        self.assertIsInstance(uses, str)
        match = PROVENANCE_USES.fullmatch(uses)
        self.assertIsNotNone(match, 'Generate SLSA Provenance must use the action at a full commit SHA: ' + uses)
        return match[1]

    def test_pinned_commit_carries_the_witnessed_action(self):
        assert_pinned_witnesses(pinned_action_files(REPOSITORY, self.pin()))

    def action_step(self, inputs, action):
        """Copy the witnessed local action to the new directory ``action``; return its script and env bindings.

        Each witnessed file is read once and the copy holds exactly the checked
        bytes. The script runs from the copy, so any other file of the checkout's
        action directory, such as an untracked module, cannot change the result.
        """
        action.mkdir()
        for name, expected in PROVENANCE_SOURCE_SHA256.items():
            content = (LOCAL_ACTION / name).read_bytes()
            self.assertEqual(hashlib.sha256(content).hexdigest(), expected,
                             'Local action must match the immutable workflow pin')
            (action / name).write_bytes(content)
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
        return script, bindings

    def generate(self, candidate=INDEX, platform=CHILD):
        """Resolve parsed workflow bindings, then execute the composite action's shell."""
        workflow, build, _, step, _ = self.workflow_steps()
        self.assertEqual(step.get('id'), 'provenance')
        self.pin()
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
        call = self.mapping(self.mapping(workflow.get('on'), 'on').get('workflow_call'), 'on.workflow_call')
        declared = self.mapping(call.get('inputs'), 'on.workflow_call.inputs')
        for name, kind in (('push', 'boolean'), ('registry', 'string'), ('image_name', 'string'),
                           ('context', 'string'), ('dockerfile', 'string')):
            self.assertEqual(self.mapping(declared.get(name), 'workflow_call input ' + name).get('type'), kind, name)
        call_outputs = self.mapping(call.get('outputs'), 'on.workflow_call.outputs')
        for name, job_output in (('slsa_provenance', 'provenance'), ('platform_provenance', 'platform_provenance')):
            self.assertEqual(self.mapping(call_outputs.get(name), 'workflow_call output ' + name).get('value'),
                             '${{ jobs.build.outputs.' + job_output + ' }}')
        referenced = set()
        for text in expressions(workflow):
            referenced.update(provenance_references(text))
        self.assertEqual(referenced, PROVENANCE_OUTPUTS)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, bindings = self.action_step(inputs, root / 'action')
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

    def local_action(self, extra):
        """Make the tests read a local action that holds the real files and ``extra``."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        action = Path(directory.name)
        files = {name: (LOCAL_ACTION / name).read_bytes() for name in PROVENANCE_SOURCE_SHA256}
        for name, content in {**files, **extra}.items():
            (action / name).write_bytes(content)
        patch = mock.patch.object(sys.modules[__name__], 'LOCAL_ACTION', action)
        patch.start()
        self.addCleanup(patch.stop)
        return action

    def test_untracked_module_beside_the_generator_is_not_imported(self):
        action = self.local_action({'json.py': b'raise SystemExit(41)\n'})
        # Started from that directory, the generator does import the extra module.
        direct = subprocess.run([sys.executable, '-B', str(action / 'generate.py')], capture_output=True, timeout=10,
                                env={'PATH': os.environ['PATH']})
        self.assertEqual(direct.returncode, 41)
        code, documents = self.generate()
        self.assertEqual(code, 0)
        self.assertEqual(set(documents), {'provenance_path', 'platform_provenance_path'})

    def test_changed_local_generator_is_refused(self):
        content = (LOCAL_ACTION / 'generate.py').read_bytes()
        self.local_action({'generate.py': content + b'\n'})
        with self.assertRaisesRegex(AssertionError, 'Local action must match the immutable workflow pin'):
            self.generate()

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
    PIN = 'org/action@' + '0123456789' * 4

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

    def test_references_in_every_spelling(self):
        self.assertEqual(provenance_references(
            "steps.provenance.outputs.a || steps['provenance']['outputs']['b'] || "
            'steps[ "provenance" ].outputs[ "c" ] || STEPS.Provenance.Outputs.d || '
            "steps.provenance.outputs [ 'e' ] || steps . provenance . outputs . f || "
            'xsteps.provenance.outputs.g || steps.provenance_v2.outputs.h'), {'a', 'b', 'c', 'd', 'e', 'f'})
        with self.assertRaisesRegex(AssertionError, 'without a literal output name'):
            provenance_references("steps.provenance.outputs[format('{0}', 'x')]")
        with self.assertRaisesRegex(AssertionError, 'without a literal id'):
            provenance_references("steps[format('{0}', 'provenance')].outputs.bogus")
        self.assertEqual(provenance_references("steps['build'].outputs.digest"), set())

    def test_helpers_fail_with_assertions(self):
        with self.assertRaisesRegex(AssertionError, 'jobs must be a mapping'):
            mapping(['x'], 'jobs')
        with self.assertRaisesRegex(AssertionError, 'steps must be a list'):
            named_steps({'name': 'Setup'}, ['Setup'])
        with self.assertRaises(yaml.constructor.ConstructorError):
            load_yaml('? [a]\n: b\n')  # unhashable key: SafeLoader refuses it

    def test_expressions_are_braced_parts_and_bare_if_values(self):
        document = load_yaml(textwrap.dedent("""\
            description: plain steps.provenance.outputs.example text
            steps:
              - if: steps.a.outputs.b != ''
                run: echo "${{ steps.c.outputs.d }}" ${{ e }}
              - if: ${{ f }}
            """))
        self.assertEqual([part.strip() for part in expressions(document)],
                         ["steps.a.outputs.b != ''", 'steps.c.outputs.d', 'e', 'f'])

    def test_only_true_and_false_are_booleans(self):
        document = load_yaml('on: a\nyes: b\nOFF: c\ntrue: d\nflag: False\n')
        self.assertEqual(document, {'on': 'a', 'yes': 'b', 'OFF': 'c', True: 'd', 'flag': False})
        with self.assertRaisesRegex(AssertionError, "Duplicate YAML key 'on'"):
            load_yaml("on: a\n'on': b\n")
        self.assertEqual(yaml.safe_load('on: a\n'), {True: 'a'})  # the stock loader is unchanged

    def test_output_lines_are_exact_keys(self):
        self.assertEqual(output_values('a=1\nb=x=y\n'), {'a': '1', 'b': 'x=y'})
        with self.assertRaisesRegex(AssertionError, 'Duplicate output a'):
            output_values('a=1\na=2\n')
        with self.assertRaisesRegex(AssertionError, 'Unexpected output line'):
            output_values('a\n')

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


class PinnedCommitTests(unittest.TestCase):
    """Read pins of throwaway repositories with the helpers the binding test uses."""

    FILES = {'README.md': b'# fixture action\n', 'action.yml': b'name: fixture\n',
             'generate.py': b'print("fixture")\n'}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.addCleanup(pinned_action_files.cache_clear)
        # No inherited git variable and no user, system or XDG git configuration reaches the
        # fixtures; the fixture action files get their own witnesses.
        scrubbed = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
        scrubbed.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM='1',
                        HOME=home.name, XDG_CONFIG_HOME=home.name)
        witnesses = {name: hashlib.sha256(data).hexdigest() for name, data in self.FILES.items()
                     if name in PROVENANCE_SOURCE_SHA256}
        for patch in (mock.patch.dict(os.environ, scrubbed, clear=True),
                      mock.patch.dict(PROVENANCE_SOURCE_SHA256, witnesses)):
            patch.start()
            self.addCleanup(patch.stop)
        self.git('init', '--quiet', '--template=')

    def git(self, *args, root=None):
        result = git(root or self.root, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
                     *args)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        return result.stdout.decode().strip()

    def commit(self, files, links=()):
        """Make the action directory hold exactly ``files`` (and symlinks), commit, return the SHA."""
        self.git('rm', '-r', '-q', '--ignore-unmatch', PROVENANCE_DIR)
        action = self.root / PROVENANCE_DIR
        for name, data in files.items():
            (action / name).parent.mkdir(parents=True, exist_ok=True)
            (action / name).write_bytes(data)
        for name, target in links:
            action.mkdir(parents=True, exist_ok=True)
            os.symlink(target, action / name)
        self.git('add', '--all')
        self.git('commit', '--quiet', '--allow-empty', '-m', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def check(self, pin, root=None):
        assert_pinned_witnesses(pinned_action_files(root or self.root, pin))

    def test_bump_to_a_commit_with_the_same_action_passes(self):
        first = self.commit(self.FILES)
        (self.root / 'other.txt').write_text('unrelated change')
        second = self.commit(self.FILES)
        self.assertNotEqual(first, second)
        for pin in (first, second):
            self.check(pin)

    def test_other_content_or_another_entry_fails(self):
        files = self.FILES
        cases = [('changed generate.py', {**files, 'generate.py': files['generate.py'] + b'\n'},
                  'generate.py does not carry the witnessed bytes'),
                 ('missing action.yml', {name: data for name, data in files.items() if name != 'action.yml'},
                  'action.yml does not carry the witnessed bytes'),
                 ('extra file', {**files, 'helper.py': b''}, 'helper.py outside the allow-list'),
                 ('nested file', {**files, 'lib/helper.py': b''}, 'lib outside the allow-list'),
                 ('no action directory', {}, 'actions/container-provenance at [0-9a-f]{40} must be a directory')]
        for case, content, error in cases:
            with self.subTest(case=case):
                pin = self.commit(content)
                with self.assertRaisesRegex(AssertionError, error):
                    self.check(pin)

    def test_symlink_or_empty_subdirectory_fails(self):
        files = {name: data for name, data in self.FILES.items() if name != 'README.md'}
        linked = self.commit(files, links=[('README.md', 'action.yml')])
        with self.assertRaisesRegex(AssertionError, 'README.md is a blob with mode 120000'):
            self.check(linked)
        clean = self.commit(self.FILES)
        empty = self.git('hash-object', '-t', 'tree', '-w', '--stdin')
        action = self.git('ls-tree', clean + ':' + PROVENANCE_DIR) + '\n040000 tree ' + empty + '\tlib\n'
        tree = git(self.root, 'mktree', stdin=action.encode()).stdout.decode().strip()
        for name in ('container-provenance', 'actions'):
            tree = git(self.root, 'mktree', stdin=f'040000 tree {tree}\t{name}\n'.encode()).stdout.decode().strip()
        crafted = self.git('commit-tree', tree, '-m', 'empty subdirectory')
        with self.assertRaisesRegex(AssertionError, 'lib outside the allow-list'):
            self.check(crafted)

    def test_submodule_in_place_of_the_action_directory_fails(self):
        # A gitlink whose target commit exists locally must not be read as the directory.
        target = self.commit(self.FILES)
        actions = git(self.root, 'mktree', stdin=f'160000 commit {target}\tcontainer-provenance\n'.encode())
        top = git(self.root, 'mktree', stdin=f'040000 tree {actions.stdout.decode().strip()}\tactions\n'.encode())
        gitlink = self.git('commit-tree', top.stdout.decode().strip(), '-m', 'gitlink')
        with self.assertRaisesRegex(AssertionError, 'must be a directory'):
            self.check(gitlink)

    def test_entries_are_all_checked_before_any_content_is_read(self):
        pin = self.commit({**self.FILES, 'helper.py': b''})
        reads = []
        real = git
        def recording(root, *args, **kwargs):
            reads.append(args[:2])
            return real(root, *args, **kwargs)
        with mock.patch.object(sys.modules[__name__], 'git', recording):
            with self.assertRaisesRegex(AssertionError, 'helper.py outside the allow-list'):
                pinned_action_files(self.root, pin)
        self.assertNotIn(('cat-file', 'blob'), reads)

    def test_pin_must_name_a_commit(self):
        pin = self.commit(self.FILES)
        self.git('tag', '-a', '-m', 'fixture', 'v1', pin)
        for kind, name in (('tag', self.git('rev-parse', 'v1')), ('tree', self.git('rev-parse', pin + '^{tree}'))):
            with self.subTest(kind=kind):
                with self.assertRaisesRegex(AssertionError, 'must name a commit, not ' + kind):
                    self.check(name)

    def test_replacement_refs_are_ignored(self):
        pin = self.commit(self.FILES)
        original = self.git('rev-parse', pin + ':' + PROVENANCE_DIR + '/generate.py')
        other = git(self.root, 'hash-object', '-w', '--stdin', stdin=b'print("other")\n').stdout.decode().strip()
        self.git('replace', original, other)
        # Plain git in the same environment does see the replacement.
        replaced = subprocess.run(['git', '-C', str(self.root), 'cat-file', 'blob', original], capture_output=True,
                                  timeout=120, stdin=subprocess.DEVNULL, env=dict(os.environ))
        self.assertEqual((replaced.returncode, replaced.stdout), (0, b'print("other")\n'))
        self.check(pin)

    def clone(self, *options):
        """Return a clone of the fixture repository through file://, made with ``options``."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        target = Path(directory.name) / 'clone'
        self.git('clone', '--quiet', '--template=', *options, self.root.resolve().as_uri(), str(target),
                 root=directory.name)
        return target

    def test_missing_pin_is_fetched_from_origin(self):
        (self.root / 'first.txt').write_text('first commit')
        self.commit({})
        clones = {'true': self.clone('--depth=1'), 'false': self.clone()}
        # Two commits land in origin after both clones; the pin is the second.
        (self.root / 'between.txt').write_text('between')
        between = self.commit({})
        pin = self.commit(self.FILES)
        for shallow, clone in clones.items():
            with self.subTest(shallow=shallow):
                self.assertEqual(object_type(clone, pin), 'missing')
                (clone / '.git' / 'FETCH_HEAD').write_bytes(b'sentinel\n')
                self.check(pin, clone)
                self.assertEqual(self.git('rev-parse', '--is-shallow-repository', root=clone), shallow)
                # Depth 1 brings the pin without its parent; a full clone gets the history.
                self.assertEqual(object_type(clone, between), 'missing' if shallow == 'true' else 'commit')
                self.assertEqual((clone / '.git' / 'FETCH_HEAD').read_bytes(), b'sentinel\n')

    @unittest.skipUnless(no_lazy_fetch(), 'git before 2.44 has no --no-lazy-fetch')
    def test_partial_clone_reports_a_missing_pin(self):
        self.git('config', 'uploadpack.allowFilter', 'true')
        (self.root / 'first.txt').write_text('first commit')
        self.commit({})
        clone = self.clone('--filter=blob:none')
        pin = self.commit(self.FILES)
        self.assertEqual(object_type(clone, pin), 'missing')
        self.check(pin, clone)

    def test_missing_commit_without_origin_fails(self):
        self.commit(self.FILES)
        with self.assertRaisesRegex(AssertionError, 'Fetching the pinned provenance commit'):
            self.check('f' * 40)

    def test_root_must_be_the_top_level(self):
        pin = self.commit(self.FILES)
        (self.root / 'sub').mkdir()
        with self.assertRaisesRegex(AssertionError, 'is not the top level of a git repository'):
            self.check(pin, self.root / 'sub')

    def test_variables_that_choose_a_repository_are_removed(self):
        pin = self.commit(self.FILES)
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        self.git('init', '--quiet', '--template=', root=other.name)
        variables = {'GIT_DIR': str(Path(other.name) / '.git'), 'GIT_WORK_TREE': other.name,
                     'GIT_OBJECT_DIRECTORY': str(Path(other.name) / '.git' / 'objects')}
        with mock.patch.dict(os.environ, variables):
            self.check(pin)
        self.assertLessEqual(set(variables), local_env_vars())

    def test_command_line_configuration_is_kept(self):
        config = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'fixture.kept', 'GIT_CONFIG_VALUE_0': 'yes'}
        with mock.patch.dict(os.environ, config):
            self.assertEqual(self.git('config', 'fixture.kept'), 'yes')

    def test_uses_must_be_the_action_at_a_full_commit_sha(self):
        sha = 'abcdef0123' * 4
        self.assertEqual(PROVENANCE_USES.fullmatch(PROVENANCE_REF + '@' + sha)[1], sha)
        for uses in (PROVENANCE_REF + '@v1', PROVENANCE_REF + '@' + sha.upper(), PROVENANCE_REF + '@' + sha[:39],
                     'other/github/actions/container-provenance@' + sha, PROVENANCE_REF + '@' + sha + ' '):
            with self.subTest(uses=uses):
                self.assertIsNone(PROVENANCE_USES.fullmatch(uses))


if __name__ == "__main__":
    unittest.main()
