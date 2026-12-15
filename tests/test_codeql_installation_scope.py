"""Offline contract for the CodeQL scanner's installation-only canary mode."""

import json
import os
import sys
import stat
from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit/codeql-conflict-scan.mjs"


class InstallationScopeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        self.proof = self.root / "environment-proof.json"
        self.output = self.root / "isolated-output"
        self.scope = self.root / "approved.json"
        self.scope.write_text(json.dumps({
            "version": 1,
            "organization": "merglbot-core",
            "repositories": [{"id": 17, "name": "example"}],
        }))
        gh = self.bin / "gh"
        gh.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ['GH_CALLS']).open('a') as log:
    log.write(json.dumps(args) + '\\n')
Path(os.environ['GH_PROOF']).write_text(json.dumps({
    'fallback_empty': os.environ.get('GITHUB_TOKEN') == '',
    'prompt_disabled': os.environ.get('GH_PROMPT_DISABLED') == '1',
    'isolated_config': Path(os.environ.get('GH_CONFIG_DIR', '')).name.startswith('merglbot-codeql-gh-'),
}))
path = args[1]
mode = os.environ.get('GH_FIXTURE_MODE')
if path.startswith('installation/repositories?'):
    repo_id = 18 if mode == 'mismatch' else 17
    repos = [{'id': repo_id, 'name': 'example', 'full_name': 'merglbot-core/example',
              'archived': False, 'disabled': False}]
    if mode in ('partial', 'partial_conflict', 'malformed_second'):
        repos.append({'id': 18, 'name': 'second', 'full_name': 'merglbot-core/second',
                      'archived': False, 'disabled': False})
    print(json.dumps([{'total_count': len(repos), 'repositories': repos}]))
elif path == 'repos/merglbot-core/example/code-scanning/default-setup':
    if mode == 'ambiguous_404':
        print('HTTP 404 Resource not found', file=sys.stderr)
        sys.exit(1)
    state = 'unknown' if mode == 'unknown_state' else 'configured' if mode in ('reusable', 'unrelated', 'real_conflict',
                                     'partial_conflict', 'malformed_second', 'invalid_languages', 'unreadable_candidate',
                                     'commented_action', 'dual_trigger', 'reusable_caller',
                                     'nested_reusable', 'directory_object', 'mixed_case_action',
                                     'local_composite', 'direct_and_local',
                                     'init_only', 'init_and_analyze',
                                     'unknown_before_conflict', 'disabled_step',
                                     'disabled_job', 'disabled_reusable',
                                     'malformed_then_conflict', 'malformed_only',
                                     'reusable_conflict_then_unreadable', 'reusable_only_with_caller',
                                     'conflict_then_unreadable') else 'not-configured'
    languages = 'invalid fixture type' if mode == 'invalid_languages' else ['javascript']
    if os.environ.get('LARGE_REPORT') == '1':
        languages += ['fixture-language-' + str(i) for i in range(7500)]
    print(json.dumps({'state': state, 'languages': languages}))
elif path == 'repos/merglbot-core/example/contents/.github/workflows':
    if mode == 'reusable_caller_setup_off':
        print(json.dumps([{'name': 'codeql.yml', 'type': 'file'}, {'name': 'support', 'type': 'dir'}]))
        sys.exit(0)
    if mode == 'directory_object':
        print(json.dumps({'unexpected': True}))
        sys.exit(0)
    if mode in ('malformed_then_conflict', 'malformed_only'):
        print(json.dumps([{}] + ([{'name': 'codeql.yml'}] if
                           mode == 'malformed_then_conflict' else [])))
        sys.exit(0)
    print(json.dumps([{'name': 'codeql.yml'}] +
                     ([{'name': 'later.yml'}] if mode in
                      ('conflict_then_unreadable', 'unknown_before_conflict') else [])) if mode in
          ('reusable', 'unrelated', 'real_conflict', 'partial_conflict', 'malformed_second', 'invalid_languages',
           'unreadable_candidate', 'commented_action', 'dual_trigger',
           'reusable_caller', 'nested_reusable', 'conflict_then_unreadable',
           'mixed_case_action', 'local_composite', 'direct_and_local',
           'init_only', 'init_and_analyze',
           'unknown_before_conflict', 'disabled_step', 'disabled_job',
           'disabled_reusable', 'malformed_then_conflict',
           'reusable_conflict_then_unreadable',
           'reusable_only_with_caller') else '[]')
elif path == 'repos/merglbot-core/example/contents/.github/workflows/codeql.yml':
    if mode == 'reusable_caller_setup_off':
        print('on: push')
        print('jobs:')
        print('  scan: &reusable')
        print('    uses: merglbot-core/github/.github/workflows/reusable-codeql-analysis.yml@0123456789abcdef0123456789abcdef01234567')
        print('  second: *reusable')
        sys.exit(0)
    if mode in ('unreadable_candidate', 'unknown_before_conflict'):
        print('HTTP 403 not authorized', file=sys.stderr)
        sys.exit(1)
    print('on:')
    print('  workflow_call:' if mode in ('reusable', 'reusable_only_with_caller') else '  push:')
    if mode == 'dual_trigger':
        print('  workflow_call:')
    print('jobs:')
    print('  scan:')
    if mode == 'disabled_job':
        print('    if: false')
    if mode == 'disabled_reusable':
        print('    if: ${{ false }}')
    if mode in ('reusable_caller', 'nested_reusable', 'reusable_conflict_then_unreadable',
                'disabled_reusable', 'reusable_only_with_caller'):
        print('    uses: merglbot-core/github/.github/workflows/reusable-codeql-analysis.yml@0123456789abcdef0123456789abcdef01234567')
        if mode == 'reusable_conflict_then_unreadable':
            print('  direct:')
            print('    steps:')
            print('      - uses: github/codeql-action/analyze@v4')
            print('  later:')
            print('    uses: merglbot-core/github/.github/workflows/missing.yml@0123456789abcdef0123456789abcdef01234567')
    else:
        print('    steps:')
        if mode == 'commented_action':
            print('      # - uses: github/codeql-action/analyze@v4')
            print('      - uses: actions/checkout@v4')
        elif mode == 'local_composite':
            print('      - uses: ./.github/actions/scan')
        elif mode == 'direct_and_local':
            print('      - uses: github/codeql-action/analyze@v4')
            print('      - uses: ./.github/actions/scan')
        elif mode == 'mixed_case_action':
            print('      - uses: GitHub/codeql-action/analyze@v4')
        elif mode in ('init_only', 'init_and_analyze'):
            print('      - uses: github/codeql-action/init@v4')
            if mode == 'init_and_analyze':
                print('      - uses: github/codeql-action/analyze@v4')
        elif mode == 'unrelated':
            print('      - uses: actions/checkout@v4')
        else:
            if mode == 'disabled_step':
                print('      - if: false')
                print('        uses: github/codeql-action/analyze@v4')
                sys.exit(0)
            print('      - uses: github/codeql-action/analyze@v4')
elif path == 'repos/merglbot-core/github/contents/.github/workflows/reusable-codeql-analysis.yml?ref=0123456789abcdef0123456789abcdef01234567':
    print('on: workflow_call')
    print('jobs:')
    print('  scan:')
    if mode == 'nested_reusable':
        print('    uses: ./.github/workflows/nested.yml')
        sys.exit(0)
    print('    steps:')
    print('      - uses: github/codeql-action/analyze@v4')
elif path == 'repos/merglbot-core/github/contents/.github/workflows/nested.yml?ref=0123456789abcdef0123456789abcdef01234567':
    print('on: workflow_call')
    print('jobs:')
    print('  scan:')
    print('    steps:')
    print('      - uses: github/codeql-action/analyze@v4')
elif path == 'repos/merglbot-core/github/contents/.github/workflows/missing.yml?ref=0123456789abcdef0123456789abcdef01234567':
    print('HTTP 403 not authorized', file=sys.stderr)
    sys.exit(1)
elif path == 'repos/merglbot-core/example/contents/.github/workflows/later.yml':
    if mode == 'unknown_before_conflict':
        print('on: push')
        print('jobs:')
        print('  scan:')
        print('    steps:')
        print('      - uses: github/codeql-action/analyze@v4')
        sys.exit(0)
    print('HTTP 403 not authorized', file=sys.stderr)
    sys.exit(1)
elif path == 'repos/merglbot-core/second/code-scanning/default-setup':
    if mode == 'malformed_second':
        print(json.dumps({'state': 'not-configured', 'languages': []}))
        sys.exit(0)
    print('HTTP 403 not authorized to read code scanning', file=sys.stderr)
    sys.exit(1)
elif path == 'repos/merglbot-core/second/contents/.github/workflows' and mode == 'malformed_second':
    print(json.dumps([None, {'name': 'codeql.yml'}]))
elif path == 'user/orgs':
    print(json.dumps([[{'login': 'merglbot-core'}] + ([{'login': 42}] if mode == 'invalid_login' else [])]))
elif path.startswith('orgs/merglbot-core/repos?'):
    repos = [{'id': 17, 'name': 'example',
              'full_name': 'merglbot-core/example',
              'archived': False, 'disabled': False}]
    if mode == 'legacy_partial':
        repos.append({'id': 18, 'name': 'second', 'full_name': 'merglbot-core/second',
                      'archived': False, 'disabled': False})
    if mode == 'legacy_unknown_names':
        repos += [None, {'full_name': 42}, {'full_name': 'Merglbot-Core/Example'}]
    print(json.dumps([repos]))
else:
    sys.exit(21)
""")
        gh.chmod(0o755)

    def run_scanner(self, *, token=True, fixture_mode=None, org="merglbot-core", large_report=False,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, quiet=True, json_report=True, preload=None,
                    installation=True):
        scope = json.loads(self.scope.read_text())
        scope["organization"] = org
        if fixture_mode in ("partial", "partial_conflict", "malformed_second"):
            scope["repositories"].append({"id": 18, "name": "second"})
        self.scope.write_text(json.dumps(scope))
        env = os.environ.copy()
        env.update({"HOME": str(self.root), "PATH": f"{self.bin}:{env['PATH']}",
                    "GH_CALLS": str(self.calls), "GH_PROOF": str(self.proof),
                    "GITHUB_TOKEN": "fixture-only"})
        env.pop("GH_HOST", None)
        if token:
            env["GH_TOKEN"] = "fixture-only"
        else:
            env.pop("GH_TOKEN", None)
        env["LARGE_REPORT"] = "1" if large_report else "0"
        if fixture_mode:
            env["GH_FIXTURE_MODE"] = fixture_mode
        args = ["node"]
        if preload is not None:
            args.extend(["--require", str(preload)])
        args.append(str(SCRIPT))
        if installation:
            args.extend(["--installation-scope", str(self.scope), "--output-dir", str(self.output)])
        else:
            args.extend(["--org", org])
        if json_report:
            args.append("--json")
        if quiet:
            args.append("--quiet")
        return subprocess.run(args, env=env, stdout=stdout, stderr=stderr, text=True, timeout=15, check=False)

    def test_piped_conflict_json_matches_durable_report(self):
        result = self.run_scanner(fixture_mode="real_conflict", large_report=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        expected = json.loads((self.output / "latest.json").read_text())
        self.assertGreater(len(json.dumps(expected)), 128 * 1024)
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 1)

    def test_latest_is_replaced_without_leftover_temporary_files(self):
        result = self.run_scanner()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.output / "latest.json").read_text())["status"], "OK")
        os.chmod(self.output / "latest.json", 0o640)
        # A reader holding the old report keeps reading it; the path shows the new one.
        with (self.output / "latest.json").open() as reader:
            result = self.run_scanner(fixture_mode="real_conflict")
            self.assertEqual(json.loads(reader.read())["status"], "OK")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads((self.output / "latest.json").read_text())["status"], "CONFLICT")
        # The new report has mode 0600, whatever mode the old one had.
        self.assertEqual(stat.S_IMODE((self.output / "latest.json").stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.output.iterdir()), ["history.jsonl", "latest.json"])
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 2)

    def test_failed_replacement_keeps_the_previous_latest(self):
        for failing in ("renameSync", "fsyncSync"):
            with self.subTest(failing=failing):
                self.output.mkdir(exist_ok=True)
                previous = '{"status": "PREVIOUS"}\n'
                (self.output / "latest.json").write_text(previous)
                preload = self.root / "fail-replace.cjs"
                preload.write_text("""
const fs = require('node:fs');
const real = fs.FAILING;
fs.FAILING = function(...args) {
  const target = typeof args[0] === 'number' ? '' : String(args[1] ?? args[0]);
  if (FAILING_IS_RENAME ? target.endsWith('latest.json') : typeof args[0] === 'number') {
    const error = new Error('injected-FAILING');
    error.code = 'EIO';
    throw error;
  }
  return real.apply(this, args);
};
require('node:module').syncBuiltinESMExports();
""".replace("FAILING_IS_RENAME", "true" if failing == "renameSync" else "false").replace("FAILING", failing))
                result = self.run_scanner(preload=preload)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("injected-" + failing, result.stderr)
                self.assertEqual((self.output / "latest.json").read_text(), previous)
                self.assertEqual([p.name for p in self.output.iterdir() if p.name.endswith(".tmp")], [])

    def test_unreadable_output_directory_still_gets_the_new_report(self):
        self.output.mkdir()
        (self.output / "latest.json").write_text('{"status": "PREVIOUS"}\n')
        os.chmod(self.output, 0o300)
        try:
            if os.access(self.output, os.R_OK):
                self.skipTest("this identity can read a 0300 directory")
            result = self.run_scanner()
        finally:
            os.chmod(self.output, 0o700)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("directory sync not confirmed", result.stderr)
        self.assertEqual(json.loads((self.output / "latest.json").read_text())["status"], "OK")
        self.assertEqual([p.name for p in self.output.iterdir() if p.name.endswith(".tmp")], [])

    def test_read_only_report_is_not_replaced(self):
        self.output.mkdir()
        previous = '{"status": "PREVIOUS"}\n'
        (self.output / "latest.json").write_text(previous)
        os.chmod(self.output / "latest.json", 0o444)
        if os.access(self.output / "latest.json", os.W_OK):
            self.skipTest("this identity can write a 0444 file")
        result = self.run_scanner()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.output / "latest.json").read_text(), previous)
        self.assertEqual([p.name for p in self.output.iterdir() if p.name.endswith(".tmp")], [])

    def test_report_mode_is_0600_under_any_umask(self):
        self.output.mkdir()
        # The temporary report is created under a umask that removes the owner's write bit
        # (applied around that one call, so the gh fixtures keep working).
        preload = self.root / "umask.cjs"
        preload.write_text("""
const fs = require('node:fs');
const open = fs.openSync;
fs.openSync = function(path, ...rest) {
  if (!String(path).endsWith('.tmp')) return open.call(this, path, ...rest);
  const previous = process.umask(0o277);
  try { return open.call(this, path, ...rest); } finally { process.umask(previous); }
};
require('node:module').syncBuiltinESMExports();
""")
        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE((self.output / "latest.json").stat().st_mode), 0o600)
        # The next run can replace it again.
        self.assertEqual(self.run_scanner(preload=preload).returncode, 0)

    def test_publication_runs_no_helper_process(self):
        # From the creation of the temporary report on, every process-starting API is refused.
        preload = self.root / "no-helper.cjs"
        preload.write_text("""
const fs = require('node:fs');
const cp = require('node:child_process');
let publishing = false;
const mkdir = fs.mkdirSync;
fs.mkdirSync = function(...args) {
  // Publication starts with creating the output directory.
  publishing = true;
  process.stderr.write('publication-started\\n');
  return mkdir.apply(this, args);
};
for (const name of ['execFileSync', 'execSync', 'spawnSync', 'execFile', 'exec', 'spawn', 'fork']) {
  const real = cp[name];
  cp[name] = function(...args) {
    if (publishing) throw new Error('helper-called:' + name);
    return real.apply(this, args);
  };
}
require('node:module').syncBuiltinESMExports();
""")
        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("publication-started", result.stderr)
        self.assertNotIn("helper-called", result.stderr)

    def test_non_regular_report_name_is_refused(self):
        self.output.mkdir()
        os.mkfifo(self.output / "latest.json")
        result = self.run_scanner()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(stat.S_ISFIFO((self.output / "latest.json").lstat().st_mode))

    def test_scheduled_symlinked_report_is_not_replaced(self):
        target = self.root / "elsewhere.json"
        target.write_text('{"status": "PREVIOUS"}\n')
        os.chmod(target, 0o600)
        report_dir = self.root / ".merglbot" / "codeql-conflict"
        report_dir.mkdir(parents=True)
        (report_dir / "latest.json").symlink_to(target)
        result = self.run_scanner(installation=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((report_dir / "latest.json").is_symlink())
        self.assertEqual(target.read_text(), '{"status": "PREVIOUS"}\n')
        self.assertEqual([p.name for p in report_dir.iterdir() if p.name.endswith(".tmp")], [])

    def test_existing_temporary_name_is_never_removed(self):
        preload = self.root / "foreign-temp.cjs"
        preload.write_text("""
const fs = require('node:fs');
const open = fs.openSync;
fs.openSync = function(path, flags, ...rest) {
  if (String(path).endsWith('.tmp') && flags === 'wx') {
    // Another process owns this name already.
    fs.writeFileSync(path, 'foreign');
  }
  return open.call(this, path, flags, ...rest);
};
require('node:module').syncBuiltinESMExports();
""")
        result = self.run_scanner(preload=preload)
        self.assertNotEqual(result.returncode, 0)
        foreign = [p for p in self.output.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(len(foreign), 1)
        self.assertEqual(foreign[0].read_text(), "foreign")

    def test_regular_stdout_file_retries_short_writes_and_fails_on_no_progress(self):
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                preload = self.root / "short-write.cjs"
                preload.write_text("""
const fs = require('node:fs');
const write = fs.writeSync;
let partial = false;
fs.writeSync = function(fd, bytes, offset, length, position) {
  if (fd !== 1) return write.apply(this, arguments);
  if (!partial) {
    partial = true;
    return write(fd, bytes, offset, Math.floor(length / 2), position);
  }
  return BLOCKED ? 0 : write.apply(this, arguments);
};
require('node:module').syncBuiltinESMExports();
""".replace("BLOCKED", str(blocked).lower()))
                redirected = self.root / "redirected.json"
                with redirected.open("wb") as output:
                    result = self.run_scanner(stdout=output, preload=preload)
                self.assertEqual(result.returncode, int(blocked), result.stderr)

                report = json.loads((self.output / "latest.json").read_bytes())
                history = self.output / "history.jsonl"
                self.assertEqual(report["status"], "OK")
                self.assertEqual(json.loads(history.read_text().splitlines()[-1])["status"], "OK")
                if blocked:
                    self.assertTrue(redirected.read_bytes().startswith(b'{"at":'))
                    with self.assertRaises(json.JSONDecodeError):
                        json.loads(redirected.read_bytes())
                else:
                    self.assertTrue(redirected.read_bytes().endswith(b"\n"), "truncated JSON")
                    self.assertEqual(json.loads(redirected.read_bytes()), report)

    def test_open_nonreading_pipes_have_a_bounded_drain(self):
        for destination in ("stdout", "stderr"):
            with self.subTest(destination=destination):
                read_fd, write_fd = os.pipe()
                try:
                    with os.fdopen(write_fd, "wb") as pipe:
                        os.set_blocking(pipe.fileno(), False)
                        with self.assertRaises(BlockingIOError):
                            for _ in range(1024):
                                os.write(pipe.fileno(), b"x" * 4096)
                        result = self.run_scanner(fixture_mode="real_conflict", large_report=True,
                                                  quiet=False, **{destination: pipe})
                    self.assertEqual(result.returncode, 1, result.stderr)
                    report = json.loads((self.output / "latest.json").read_text())
                    self.assertEqual(report["status"], "CONFLICT")
                    if destination == "stderr":
                        self.assertEqual(json.loads(result.stdout), report)
                finally:
                    os.close(read_fd)
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 2)

    def test_closed_output_reader_keeps_durable_conflict_status(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, "wb") as pipe:
            result = self.run_scanner(fixture_mode="real_conflict", stdout=pipe, quiet=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("CONFLICT", result.stderr)
        self.assertNotIn("EPIPE", result.stderr)
        self.assertEqual(json.loads((self.output / "latest.json").read_text())["status"], "CONFLICT")

    def test_closed_report_reader_preserves_clean_and_unavailable_status_in_quiet_mode(self):
        for has_access, name in ((False, "ERROR"), (True, "OK")):
            with self.subTest(report_status=name):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                with os.fdopen(write_fd, "wb") as pipe:
                    result = self.run_scanner(token=has_access, stdout=pipe)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads((self.output / "latest.json").read_text())["status"], name)
                if not has_access:
                    self.assertEqual(self.calls_made(), [])

    def test_closed_progress_reader_preserves_the_text_report_and_conflict_status(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, "wb") as pipe:
            result = self.run_scanner(fixture_mode="real_conflict", stderr=pipe, quiet=False, json_report=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("codeql-conflict-scan CONFLICT:", result.stdout)
        self.assertEqual(json.loads((self.output / "latest.json").read_text())["status"], "CONFLICT")
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 1)

    def calls_made(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_exact_installation_scope_scans_without_user_or_org_discovery(self):
        result = self.run_scanner()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["repos_swept"], report["repos_active"]),
                         ("OK", 1, 1))
        paths = [call[1] for call in self.calls_made()]
        self.assertEqual(paths, [
            "installation/repositories?per_page=100",
            "repos/merglbot-core/example/code-scanning/default-setup",
            "repos/merglbot-core/example/contents/.github/workflows",
        ])
        self.assertTrue((self.output / "latest.json").exists())
        self.assertFalse((self.root / ".merglbot/codeql-conflict/latest.json").exists())
        self.assertEqual(json.loads(self.proof.read_text()), {
            "fallback_empty": True, "prompt_disabled": True, "isolated_config": True,
        })

    def test_existing_scheduled_mode_still_uses_its_own_output_and_discovery(self):
        env = os.environ.copy()
        env.update({"HOME": str(self.root), "PATH": f"{self.bin}:{env['PATH']}",
                    "GH_CALLS": str(self.calls), "GH_PROOF": str(self.proof)})
        result = subprocess.run(["node", str(SCRIPT), "--json", "--quiet"],
                                env=env, capture_output=True, text=True,
                                timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[1] for call in self.calls_made()][:2],
                         ["user/orgs", "orgs/merglbot-core/repos?per_page=100&type=all"])
        self.assertTrue((self.root / ".merglbot/codeql-conflict/latest.json").exists())

    def test_existing_scheduled_mode_permission_gap_is_degraded(self):
        env = os.environ.copy()
        env.update({"HOME": str(self.root), "PATH": f"{self.bin}:{env['PATH']}",
                    "GH_CALLS": str(self.calls), "GH_PROOF": str(self.proof),
                    "GH_FIXTURE_MODE": "legacy_partial"})
        result = subprocess.run(["node", str(SCRIPT), "--json", "--quiet"],
                                env=env, capture_output=True, text=True,
                                timeout=15, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["repos_swept"], report["repos_active"]),
                         ("DEGRADED", 1, 2))
        self.assertEqual(report["unswept"], ["merglbot-core/second"])

    def test_scheduled_discovery_retains_each_unidentified_entry_and_scans_known_repos_once(self):
        env = dict(os.environ, HOME=str(self.root), PATH=f"{self.bin}:{os.environ['PATH']}",
                   GH_CALLS=str(self.calls), GH_PROOF=str(self.proof), GH_FIXTURE_MODE="legacy_unknown_names")
        result = subprocess.run(["node", str(SCRIPT), "--json", "--quiet"], env=env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["repos_swept"], report["repos_active"]), ("DEGRADED", 1, 3))
        self.assertEqual(report["unswept"], ["merglbot-core/[unidentified entry 2]",
                                             "merglbot-core/[unidentified entry 3]"])
        self.assertEqual(report["orgs"]["merglbot-core"]["unswept"], 2)
        reads = [call[1] for call in self.calls_made() if call[1].endswith("/code-scanning/default-setup")]
        self.assertEqual(reads, ["repos/merglbot-core/example/code-scanning/default-setup"])

    def test_mismatched_installation_stops_before_repository_reads(self):
        result = self.run_scanner(fixture_mode="mismatch")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["errors"], ["installation_scope_mismatch"])
        self.assertEqual(len(self.calls_made()), 1)

    def test_missing_explicit_token_never_uses_personal_keyring(self):
        result = self.run_scanner(token=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls_made(), [])
        self.assertEqual(json.loads(result.stdout)["errors"],
                         ["installation_scope_unavailable"])

    def test_partial_permission_coverage_is_degraded_and_nonzero(self):
        result = self.run_scanner(fixture_mode="partial")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual((report["status"], report["repos_swept"], report["repos_active"]),
                         ("DEGRADED", 1, 2))
        self.assertEqual(report["unswept"], ["merglbot-core/second"])
        self.assertEqual(report["unreadable"], ["merglbot-core/second"])

    def test_ambiguous_codeql_404_cannot_be_clean(self):
        result = self.run_scanner(fixture_mode="ambiguous_404")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "ERROR")
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(len(self.calls_made()), 2)

    def test_reusable_only_matching_filename_is_not_a_conflict(self):
        report = json.loads(self.run_scanner(fixture_mode="reusable").stdout)
        self.assertEqual((report["status"], report["conflicts"]), ("OK", []))
        self.assertIn('repos/merglbot-core/example/contents/.github/workflows/codeql.yml',
                      [call[1] for call in self.calls_made()])

    def test_unrelated_matching_filename_is_not_a_conflict(self):
        result = self.run_scanner(fixture_mode="unrelated")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["conflicts"], [])

    def test_executing_codeql_workflow_is_a_conflict(self):
        result = self.run_scanner(fixture_mode="real_conflict")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["status"], "CONFLICT")

    def test_commented_action_is_not_a_conflict(self):
        result = self.run_scanner(fixture_mode="commented_action")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["conflicts"], [])

    def test_workflow_call_plus_push_is_executable(self):
        result = self.run_scanner(fixture_mode="dual_trigger")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "CONFLICT")

    def test_scheduled_reusable_caller_follows_actual_workflow(self):
        result = self.run_scanner(fixture_mode="reusable_caller", installation=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "CONFLICT")
        self.assertIn('repos/merglbot-core/github/contents/.github/workflows/reusable-codeql-analysis.yml?ref=0123456789abcdef0123456789abcdef01234567',
                      [call[1] for call in self.calls_made()])

    def test_scheduled_nested_reusable_keeps_pinned_ref(self):
        result = self.run_scanner(fixture_mode="nested_reusable", installation=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('repos/merglbot-core/github/contents/.github/workflows/nested.yml?ref=0123456789abcdef0123456789abcdef01234567',
                      [call[1] for call in self.calls_made()])

    def test_installation_reusable_caller_is_unswept_without_reading_target(self):
        result = self.run_scanner(fixture_mode="reusable_caller")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(report["repos_swept"], 0)
        self.assertEqual(report["conflicts"], [])
        endpoints = [call[1] for call in self.calls_made()]
        self.assertIn("repos/merglbot-core/example/contents/.github/workflows/codeql.yml", endpoints)
        self.assertFalse(any(endpoint.startswith("repos/merglbot-core/github/") for endpoint in endpoints))

    def test_installation_with_default_setup_off_does_not_read_workflow_contents(self):
        result = self.run_scanner(fixture_mode="reusable_caller_setup_off")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "OK")
        self.assertEqual(report["default_setup_configured"], 0)
        self.assertEqual(report["repos_swept"], 1)
        self.assertEqual(report["advanced_workflow"], 1)
        self.assertEqual(report["unswept"], [])
        self.assertEqual(report["errors"], [])
        self.assertEqual([call[1] for call in self.calls_made()], [
            "installation/repositories?per_page=100",
            "repos/merglbot-core/example/code-scanning/default-setup",
            "repos/merglbot-core/example/contents/.github/workflows",
        ])

    def test_reusable_only_workflow_does_not_make_its_own_repo_unswept(self):
        result = self.run_scanner(fixture_mode="reusable_only_with_caller")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["unswept"], [])

    def test_direct_conflict_survives_unverified_reusable_calls(self):
        result = self.run_scanner(fixture_mode="reusable_conflict_then_unreadable")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["conflicts"][0]["advanced_workflows"], ["codeql.yml"])
        self.assertEqual(report["unswept"], ["merglbot-core/example"])

    def test_conflict_survives_later_unreadable_workflow(self):
        result = self.run_scanner(fixture_mode="conflict_then_unreadable")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(report["conflicts"][0]["advanced_workflows"], ["codeql.yml"])

    def test_earlier_unknown_does_not_hide_later_conflict(self):
        result = self.run_scanner(fixture_mode="unknown_before_conflict")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(report["conflicts"][0]["advanced_workflows"], ["later.yml"])

    def test_malformed_entry_does_not_hide_later_conflict(self):
        result = self.run_scanner(fixture_mode="malformed_then_conflict")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(report["conflicts"][0]["advanced_workflows"], ["codeql.yml"])

    def test_malformed_entry_alone_cannot_be_clean(self):
        result = self.run_scanner(fixture_mode="malformed_only")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["unswept"], ["merglbot-core/example"])

    def test_malformed_entry_with_default_setup_off_preserves_other_conflicts(self):
        result = self.run_scanner(fixture_mode="malformed_second")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads((self.output / "latest.json").read_text())
        self.assertEqual(json.loads(result.stdout), report)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/second"])
        self.assertEqual([c["repo"] for c in report["conflicts"]], ["merglbot-core/example"])
        self.assertEqual(report["advanced_workflow"], 2)
        history = (self.output / "history.jsonl").read_text().splitlines()
        self.assertEqual(len(history), 1)
        self.assertEqual(json.loads(history[0])["conflicts"], ["merglbot-core/example"])

    def test_invalid_language_list_preserves_the_proven_conflict_and_history(self):
        result = self.run_scanner(fixture_mode="invalid_languages", quiet=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report, json.loads((self.output / "latest.json").read_text()))
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(report["conflicts"][0]["repo"], "merglbot-core/example")
        self.assertEqual(report["conflicts"][0]["default_setup_languages"], [])
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 1)

    def test_unexpected_stop_after_a_conflict_publishes_an_incomplete_report_once(self):
        preload = self.root / "progress-write-failure.cjs"
        preload.write_text("""
const write = process.stderr.write.bind(process.stderr);
process.stderr.write = (chunk, ...args) => {
  if (String(chunk).startsWith('CONFLICT ')) throw new Error('fixture progress failure');
  return write(chunk, ...args);
};
""")
        result = self.run_scanner(fixture_mode="partial_conflict", org="Merglbot-Core",
                                  quiet=False, preload=preload)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report, json.loads((self.output / "latest.json").read_text()))
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/example", "merglbot-core/second"])
        self.assertEqual(report["orgs"]["Merglbot-Core"]["unswept"], 2)
        self.assertEqual(report["repos_swept"], 0)
        self.assertEqual([c["repo"] for c in report["conflicts"]], ["merglbot-core/example"])
        history, = (self.output / "history.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(history)["conflicts"], ["merglbot-core/example"])
        self.assertEqual(json.loads(history)["unswept"], 2)

    def test_failed_progress_summary_preserves_completed_coverage(self):
        preload = self.root / "org-summary-write-failure.cjs"
        preload.write_text("""
const write = process.stderr.write.bind(process.stderr);
process.stderr.write = (chunk, ...args) => {
  if (String(chunk).includes(': repos=')) throw new Error('fixture summary failure');
  return write(chunk, ...args);
};
""")
        for mode, status, code in [(None, "OK", 0), ("real_conflict", "CONFLICT", 2)]:
            with self.subTest(mode=mode):
                result = self.run_scanner(fixture_mode=mode, quiet=False, preload=preload)
                self.assertEqual(result.returncode, code, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report, json.loads((self.output / "latest.json").read_text()))
                self.assertEqual(report["status"], status)
                self.assertEqual(report["unswept"], [])
                self.assertEqual((report["repos_swept"], report["repos_active"]), (1, 1))
                self.assertEqual(len(report["conflicts"]), int(status == "CONFLICT"))
                self.assertIn("merglbot-core: progress summary unavailable", report["errors"])

    def test_invalid_org_login_preserves_coverage_of_known_organizations(self):
        env = dict(os.environ, HOME=str(self.root), PATH=f"{self.bin}:{os.environ['PATH']}",
                   GH_CALLS=str(self.calls), GH_PROOF=str(self.proof), GH_FIXTURE_MODE="invalid_login")
        result = subprocess.run(["node", str(SCRIPT), "--org", "merglbot-core", "--json", "--quiet"],
                                env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "DEGRADED")
        self.assertEqual(report["repos_swept"], 1)
        self.assertEqual(report["unswept"], ["unknown organization"])
        history = self.root / ".merglbot/codeql-conflict/history.jsonl"
        self.assertEqual(len(history.read_text().splitlines()), 1)

    def test_statically_disabled_step_does_not_conflict(self):
        result = self.run_scanner(fixture_mode="disabled_step")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["conflicts"], [])

    def test_statically_disabled_job_does_not_conflict(self):
        result = self.run_scanner(fixture_mode="disabled_job")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["conflicts"], [])

    def test_statically_disabled_reusable_job_is_not_resolved(self):
        result = self.run_scanner(fixture_mode="disabled_reusable")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["conflicts"], [])
        self.assertNotIn('repos/merglbot-core/github/contents/.github/workflows/reusable-codeql-analysis.yml?ref=0123456789abcdef0123456789abcdef01234567',
                         [call[1] for call in self.calls_made()])

    def test_symlinked_output_directory_cannot_replace_scheduled_report(self):
        scheduled = self.root / '.merglbot' / 'codeql-conflict'
        scheduled.mkdir(parents=True)
        (scheduled / 'latest.json').write_text('sentinel')
        self.output.symlink_to(scheduled, target_is_directory=True)
        result = self.run_scanner()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((scheduled / 'latest.json').read_text(), 'sentinel')
        self.assertEqual(self.calls_made(), [])

    def test_symlinked_output_file_cannot_replace_scheduled_report(self):
        scheduled = self.root / '.merglbot' / 'codeql-conflict'
        scheduled.mkdir(parents=True)
        (scheduled / 'latest.json').write_text('sentinel')
        self.output.mkdir()
        (self.output / 'latest.json').symlink_to(scheduled / 'latest.json')
        result = self.run_scanner()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((scheduled / 'latest.json').read_text(), 'sentinel')
        self.assertEqual(self.calls_made(), [])

    def test_broken_output_file_symlink_is_denied(self):
        self.output.mkdir()
        (self.output / 'latest.json').symlink_to(self.root / 'missing-report.json')
        result = self.run_scanner()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / 'missing-report.json').exists())
        self.assertEqual(self.calls_made(), [])

    def test_unknown_default_setup_state_is_unswept(self):
        result = self.run_scanner(fixture_mode="unknown_state")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["unswept"], ["merglbot-core/example"])

    def test_invalid_workflow_directory_is_unswept(self):
        result = self.run_scanner(fixture_mode="directory_object")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["unswept"], ["merglbot-core/example"])

    def test_mixed_case_codeql_action_is_conflict(self):
        result = self.run_scanner(fixture_mode="mixed_case_action")
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_init_only_is_unverified_not_a_conflict(self):
        result = self.run_scanner(fixture_mode="init_only")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["conflicts"], [])
        self.assertEqual(report["unswept"], ["merglbot-core/example"])

    def test_init_and_analyze_is_conflict(self):
        result = self.run_scanner(fixture_mode="init_and_analyze")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "CONFLICT")

    def test_local_composite_is_unverified(self):
        result = self.run_scanner(fixture_mode="local_composite")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["unswept"], ["merglbot-core/example"])

    def test_direct_conflict_survives_unverified_composite(self):
        result = self.run_scanner(fixture_mode="direct_and_local")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["conflicts"][0]["repo"], "merglbot-core/example")

    def test_conflict_with_unswept_repo_exits_as_incomplete(self):
        result = self.run_scanner(fixture_mode="partial_conflict")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "CONFLICT_PARTIAL")
        self.assertEqual(report["unswept"], ["merglbot-core/second"])
        self.assertEqual([c["repo"] for c in report["conflicts"]],
                         ["merglbot-core/example"])

    def test_unreadable_matching_workflow_is_unswept(self):
        result = self.run_scanner(fixture_mode="unreadable_candidate")
        self.assertEqual(result.returncode, 1)
        report = json.loads(result.stdout)
        self.assertEqual(report["unswept"], ["merglbot-core/example"])
        self.assertEqual(report["conflicts"], [])

    def test_excluded_org_fails_before_network(self):
        result = self.run_scanner(org="lrtch")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls_made(), [])


if __name__ == "__main__":
    unittest.main()
