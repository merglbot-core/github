"""Offline contract for the CodeQL scanner's installation-only canary mode."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import select
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/audit/codeql-conflict-scan.mjs"
PROBE = SCRIPT.with_name("codeql_workflow_probe.rb")


class InstallationScopeTest(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls.jsonl"
        self.proof = self.root / "environment-proof.json"
        self.report_epoch = datetime.now(timezone.utc) - timedelta(hours=1)
        self.report_times = {}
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
    'absolute_config': os.path.isabs(os.environ.get('GH_CONFIG_DIR', '')),
}))
path = args[1]
mode = os.environ.get('GH_FIXTURE_MODE')
if path.startswith('installation/repositories?'):
    if mode in ('scope_edited', 'scope_refreshed'):
        scope = Path(os.environ['GH_SCOPE_FIXTURE'])
        if mode == 'scope_edited':
            scope.write_bytes(scope.read_bytes().replace(b'example', b'changed'))
        else:
            revision = scope.stat()
            os.utime(scope, ns=(revision.st_atime_ns, revision.st_mtime_ns + 1_000_000_000))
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
                                     'reusable_conflict_then_unreadable',
                                     'conflict_then_unreadable') else 'not-configured'
    languages = 'invalid fixture type' if mode == 'invalid_languages' else ['javascript']
    if os.environ.get('LARGE_REPORT') == '1':
        languages += ['fixture-language-' + str(i) for i in range(7500)]
    print(json.dumps({'state': state, 'languages': languages}))
elif path == 'repos/merglbot-core/example/contents/.github/workflows':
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
           'reusable_conflict_then_unreadable') else '[]')
elif path == 'repos/merglbot-core/example/contents/.github/workflows/codeql.yml':
    if mode in ('unreadable_candidate', 'unknown_before_conflict'):
        print('HTTP 403 not authorized', file=sys.stderr)
        sys.exit(1)
    print('on:')
    print('  workflow_call:' if mode == 'reusable' else '  push:')
    if mode == 'dual_trigger':
        print('  workflow_call:')
    print('jobs:')
    print('  scan:')
    if mode == 'disabled_job':
        print('    if: false')
    if mode == 'disabled_reusable':
        print('    if: ${{ false }}')
    if mode in ('reusable_caller', 'nested_reusable', 'reusable_conflict_then_unreadable',
                'disabled_reusable'):
        print('    uses: merglbot-core/github/.github/workflows/reusable-codeql-analysis.yml@0123456789abcdef0123456789abcdef01234567')
        if mode == 'reusable_conflict_then_unreadable':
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
    if mode == 'org_diagnostic':
        print('HTTP 403 synthetic-diagnostic-marker', file=sys.stderr)
        sys.exit(1)
    print(json.dumps([[{'login': 'merglbot-core'}] + ([{'login': 42}] if mode == 'invalid_login' else [])]))
elif path.startswith('orgs/merglbot-core/repos?'):
    if mode == 'repo_diagnostic':
        print('HTTP 403 synthetic-diagnostic-marker', file=sys.stderr)
        sys.exit(1)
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
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, quiet=True, json_report=True,
                    preload=None, leading_args=(), scope_argument=None):
        scope = json.loads(self.scope.read_text())
        scope["organization"] = org
        if fixture_mode in ("partial", "partial_conflict", "malformed_second"):
            scope["repositories"].append({"id": 18, "name": "second"})
        self.scope.write_text(json.dumps(scope))
        env = os.environ.copy()
        env.update({"HOME": str(self.root), "PATH": f"{self.bin}:{env['PATH']}",
                    "GH_CALLS": str(self.calls), "GH_PROOF": str(self.proof),
                    "GH_SCOPE_FIXTURE": str(self.scope), "GITHUB_TOKEN": "fixture-only"})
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
        args.extend([str(SCRIPT), *leading_args, "--installation-scope",
                     scope_argument or str(self.scope), "--output-dir", str(self.output)])
        if json_report:
            args.append("--json")
        if quiet:
            args.append("--quiet")
        return subprocess.run(args, env=env, stdout=stdout, stderr=stderr, text=True, timeout=15, check=False)

    def scheduled_command(self, fixture_mode=None, preload=None, organizations=()):
        env = dict(os.environ, HOME=str(self.root), PATH=f"{self.bin}:{os.environ['PATH']}",
                   GH_CALLS=str(self.calls), GH_PROOF=str(self.proof))
        env.pop("GH_FIXTURE_MODE", None)
        if fixture_mode:
            env["GH_FIXTURE_MODE"] = fixture_mode
        args = ["node"]
        if preload is not None:
            args.extend(["--require", str(preload)])
        args.extend([str(SCRIPT), "--json", "--quiet"])
        for name in organizations:
            args.extend(["--org", name])
        return args, env

    def run_scheduled(self, fixture_mode=None, preload=None, organizations=()):
        args, env = self.scheduled_command(fixture_mode, preload, organizations)
        return subprocess.run(args, env=env, capture_output=True, text=True, timeout=15, check=False)

    def test_output_directory_as_history_refused_before_reads(self):
        out = self.root / ".merglbot/codeql-conflict"
        (out / "history.jsonl").mkdir(parents=True)
        (out / "latest.json").write_text("previous")
        result = self.run_scheduled()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls_made(), [])
        self.assertEqual((out / "latest.json").read_text(), "previous")

    def test_report_fifo_on_stderr_receives_no_diagnostic(self):
        self.output.mkdir()
        history = self.output / "history.jsonl"
        os.mkfifo(history, 0o600)
        reader = os.open(history, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        writer = os.open(history, os.O_WRONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, writer)
        refused = self.run_scanner(stderr=writer)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertEqual(select.select([reader], [], [], 0)[0], [])
        self.assertEqual(self.calls_made(), [])
        self.assertFalse((self.output / "latest.json").exists())

    def test_scheduled_latest_symlink_refused_before_reads(self):
        out = self.root / ".merglbot/codeql-conflict"
        out.mkdir(parents=True)
        other = self.root / "existing.json"
        other.write_text("previous")
        (out / "latest.json").symlink_to(other)
        self.assertEqual(self.run_scheduled().returncode, 1)
        self.assertEqual(self.calls_made(), [])
        self.assertEqual(other.read_text(), "previous")

    def test_canary_hardlinked_report_files_refused_before_reads(self):
        self.output.mkdir()
        other = self.root / "existing.json"
        other.write_text("previous")
        for name in ("latest.json", "history.jsonl"):
            with self.subTest(name=name):
                out = self.output / name
                os.link(other, out)
                self.assertEqual(self.run_scanner().returncode, 1)
                self.assertEqual(self.calls_made(), [])
                self.assertEqual(other.read_text(), "previous")
                out.unlink()

    def publisher_command(self, out, preload=None):
        args = ["ruby"]
        if preload is not None:
            args.extend(["-r", str(preload)])
        stat = out.stat()
        return [*args, str(PROBE), "publish", str(out.resolve()), str(stat.st_dev), str(stat.st_ino)]

    def scope_arguments(self, scope, scheduled, digest=None):
        stat = scope.stat()
        revision = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
        snapshot = {"revision": list(map(str, revision)),
                    "digest": digest or hashlib.sha256(scope.read_bytes()).hexdigest()}
        return [str(scheduled), str(scope), json.dumps(snapshot)]

    def report_input(self, at, status="OK"):
        return json.dumps({"at": at, "status": status, "repos_swept": 1, "repos_active": 1,
                           "conflicts": [], "unswept": []})

    def report_time(self, label):
        if label not in self.report_times:
            self.report_times[label] = (self.report_epoch + timedelta(seconds=len(self.report_times))).isoformat()
        return self.report_times[label]

    def publish_fixture(self, out, label, preload=None):
        return self.publish_at(out, self.report_time(label), preload)

    def publish_at(self, out, at, preload=None):
        return subprocess.run(self.publisher_command(out, preload), cwd=out, input=self.report_input(at),
                              env={"PATH": os.environ["PATH"]}, capture_output=True, text=True,
                              timeout=10, check=False)

    def test_publisher_rejects_scope_with_mismatched_content_digest(self):
        self.output.mkdir()
        scheduled = self.root / "scheduled"
        args = [*self.publisher_command(self.output),
                *self.scope_arguments(self.scope, scheduled, digest="0" * 64)]
        result = subprocess.run(args, cwd=self.output, input=self.report_input(self.report_time("first")),
                                capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("invalid_installation_scope", result.stderr)
        for name in ("latest.json", "history.jsonl", ".report-journal"):
            self.assertFalse((self.output / name).exists())

    def test_promotion_verifies_journal_scope_and_configured_directory_in_order(self):
        self.output.mkdir()
        trace = self.output / "validation-order"
        preload = self.root / "validation-order.rb"
        preload.write_text("""
TracePoint.new(:call, :return) do |event|
  next unless defined?(ReportPublication) && ReportPublication.equal?(event.self)

  name = event.method_id
  if event.event == :return && %i[recovery_tail verify_report_payload assert_scope_snapshot assert_destination].include?(name)
    File.open('validation-order', 'a') { |log| log.puts(name) }
  elsif event.event == :return && name == :verify_journal_payload
    path = event.binding.local_variable_get(:path)
    File.open('validation-order', 'a') { |log| log.puts("verify_journal #{path}") }
  elsif event.event == :call && name == :rename_durably && event.binding.local_variable_get(:destination) == 'latest.json'
    File.open('validation-order', 'a') { |log| log.puts('promote_latest') }
  end
end.enable
""")
        args = [*self.publisher_command(self.output, preload),
                *self.scope_arguments(self.scope, self.root / "scheduled")]
        result = subprocess.run(args, cwd=self.output, input=self.report_input(self.report_time("first")),
                                capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        events = trace.read_text().splitlines()
        journal_checks = [event for event in events if event.startswith("verify_journal ")]
        self.assertEqual(journal_checks, ["verify_journal .report-journal.pending", "verify_journal .report-journal"])
        self.assertLess(events.index("verify_journal .report-journal"), events.index("recovery_tail"))
        self.assertEqual(events[-7:], ["recovery_tail", "verify_report_payload", "assert_scope_snapshot",
                                      "assert_destination", "promote_latest", "assert_destination",
                                      "assert_destination"])
        latest = json.loads((self.output / "latest.json").read_bytes())
        history, = (self.output / "history.jsonl").read_text().splitlines()
        self.assertEqual(latest["at"], json.loads(history)["at"])

    def test_invalid_report_timestamps_leave_committed_files_unchanged(self):
        out = self.root / "publisher"
        out.mkdir()
        initial = self.publish_fixture(out, "committed")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        reports = (out / "latest.json", out / "history.jsonl")
        before = [path.read_bytes() for path in reports]
        for timestamp in ("", None, 12, "invalid timestamp", "2025-01-01T00:00:00",
                          "2025-02-30T12:00:00Z", "2025-01-01T12:00:00+01:99",
                          "2025-01-01T12:00:00-24:00", "2025-01-01T24:00:00Z",
                          "2025-01-01T12:60:00Z", "2025-01-01T12:59:60Z"):
            with self.subTest(timestamp=timestamp):
                invalid = self.publish_at(out, timestamp)
                self.assertEqual(invalid.returncode, 1, invalid.stderr)
                self.assertIn("invalid_report_timestamp", invalid.stderr)
                self.assertEqual([path.read_bytes() for path in reports], before)
        following = self.publish_fixture(out, "following")
        self.assertEqual(following.returncode, 0, following.stderr)

    def test_future_scan_is_refused_before_creating_report_files(self):
        out = self.root / "publisher"
        out.mkdir()
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        refused = self.publish_at(out, future)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("future_report_timestamp", refused.stderr)
        self.assertEqual(list(out.iterdir()), [])
        following = self.publish_fixture(out, "following")
        self.assertEqual(following.returncode, 0, following.stderr)

    def test_clock_regression_while_taking_lock_refuses_future_scan(self):
        out = self.root / "publisher"
        out.mkdir()
        preload = self.root / "clock-regression.rb"
        preload.write_text("""
File.prepend(Module.new do
  def flock(flags)
    super.tap { |locked| $clock_regressed = true if locked && path == '.report.lock' }
  end
end)
Time.singleton_class.prepend(Module.new do
  def now
    instant = super
    $clock_regressed ? instant - 7200 : instant
  end
end)
""")
        refused = self.publish_fixture(out, "first", preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("future_report_timestamp", refused.stderr)
        self.assertEqual([path.name for path in out.iterdir()], [".report.lock"])

    def test_committed_future_timestamp_has_distinct_diagnostic_without_rewriting_files(self):
        out = self.root / "publisher"
        out.mkdir()
        initial = self.publish_fixture(out, "committed")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        reports = (out / "latest.json", out / "history.jsonl")
        for path in reports:
            original = self.report_time("committed")
            path.write_bytes(path.read_bytes().replace(original.encode(), ("2999" + original[4:]).encode()))
        before = [path.read_bytes() for path in reports]
        refused = self.publish_fixture(out, "following")
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("future_committed_report_timestamp", refused.stderr)
        self.assertEqual([path.read_bytes() for path in reports], before)

    def test_older_scan_cannot_replace_newer_committed_report(self):
        out = self.root / "publisher"
        out.mkdir()
        newer_start = self.report_time("newer").replace("+00:00", "Z")
        older_start = (self.report_epoch - timedelta(minutes=5)).astimezone(timezone(timedelta(hours=1))).isoformat()
        newest_start = self.report_time("newest").replace("+00:00", "Z")
        committed = self.publish_at(out, newer_start)
        self.assertEqual(committed.returncode, 0, committed.stderr)
        latest, history = out / "latest.json", out / "history.jsonl"
        before = (latest.read_bytes(), history.read_bytes())

        stale = self.publish_at(out, older_start)
        self.assertEqual(stale.returncode, 1, stale.stderr)
        self.assertIn("stale_report", stale.stderr)
        self.assertEqual((latest.read_bytes(), history.read_bytes()), before)
        self.assertFalse((out / ".report-journal").exists())

        next_report = self.publish_at(out, newest_start)
        self.assertEqual(next_report.returncode, 0, next_report.stderr)
        self.assertEqual(json.loads(latest.read_bytes())["at"], newest_start)
        self.assertEqual([json.loads(line)["at"] for line in history.read_bytes().splitlines()],
                         [newer_start, newest_start])

    def test_existing_non_object_latest_is_refused_with_empty_history(self):
        for value in (None, [], False):
            with self.subTest(latest=value):
                out = self.root / type(value).__name__
                out.mkdir()
                latest, history = out / "latest.json", out / "history.jsonl"
                previous = json.dumps(value).encode()
                latest.write_bytes(previous)
                history.write_bytes(b"")

                refused = self.publish_fixture(out, "next")
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn("report_history_mismatch", refused.stderr)
                self.assertEqual(latest.read_bytes(), previous)
                self.assertEqual(history.read_bytes(), b"")
                self.assertFalse((out / ".report-journal").exists())

    def test_malformed_projected_report_fields_are_refused_without_repair(self):
        crash = self.root / "interruption.rb"
        crash.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(source, destination)
    super
    Process.kill('KILL', Process.pid) if destination == '.report-journal'
  end
end)
""")
        for staged in (False, True):
            with self.subTest(staged=staged):
                out = self.root / f"report-{staged}"
                out.mkdir()
                self.assertEqual(self.publish_fixture(out, "previous").returncode, 0)
                if staged:
                    self.assertEqual(self.publish_fixture(out, "pending", crash).returncode, -9)
                report_file = out / (".report-latest.pending" if staged else "latest.json")
                report = json.loads(report_file.read_bytes())
                report["unswept"] = {}
                report_file.write_text(json.dumps(report))
                paths = [report_file, out / "latest.json", out / "history.jsonl"]
                if staged:
                    paths.append(out / ".report-journal")
                before = [path.read_bytes() for path in paths]

                refused = self.publish_fixture(out, "next")
                category = "report_transaction_unverified" if staged else "report_history_mismatch"
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(category, refused.stderr)
                self.assertEqual([path.read_bytes() for path in paths], before)

    def test_failed_history_append_never_publishes_latest(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "previous").returncode, 0)
        previous_latest = (out / "latest.json").read_bytes()
        previous_history = (out / "history.jsonl").read_bytes()
        preload = self.root / "append-failure.rb"
        preload.write_text("""
File.prepend(Module.new do
  def write(bytes)
    return super unless path == 'history.jsonl'

    super(bytes.byteslice(0, 8))
    raise 'fixture_append_failure'
  end
end)
""")
        result = self.publish_fixture(out, "failed", preload)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("fixture_append_failure", result.stderr)
        self.assertEqual((out / "latest.json").read_bytes(), previous_latest)
        self.assertEqual((out / "history.jsonl").read_bytes(), previous_history)
        self.assertFalse((out / ".report-journal").exists())

    def test_linked_output_ancestor_refused_in_both_modes_before_reads(self):
        real = self.root / "elsewhere"
        (real / "codeql-conflict").mkdir(parents=True)
        marker = real / "codeql-conflict" / "latest.json"
        marker.write_text("previous")
        link = self.root / ".merglbot"
        link.symlink_to(real, target_is_directory=True)
        self.assertEqual(self.run_scheduled().returncode, 1)
        self.output = link / "isolated"
        self.assertEqual(self.run_scanner().returncode, 1)
        self.assertEqual(self.calls_made(), [])
        self.assertEqual(marker.read_text(), "previous")
        self.assertFalse((real / "isolated").exists())

    def test_custom_tmpdir_symlink_is_rejected_before_collection(self):
        target = self.root / "target"
        target.mkdir()
        alias = self.root / "temporary-alias"
        alias.symlink_to(target, target_is_directory=True)
        args, env = self.scheduled_command()
        env["TMPDIR"] = str(alias)
        args.extend(["--installation-scope", str(self.scope), "--output-dir", str(alias / "reports")])

        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("unsafe_report_directory", result.stderr)
        self.assertEqual(self.calls_made(), [])
        self.assertEqual(list(target.iterdir()), [])

    def test_relative_tmpdir_config_is_absolute_and_removed_after_publication(self):
        temp = self.root / "relative-temp"
        temp.mkdir()
        args, env = self.scheduled_command()
        env.update({"TMPDIR": temp.name, "GH_TOKEN": "fixture-only"})
        args.extend(["--installation-scope", str(self.scope), "--output-dir", str(self.output)])

        result = subprocess.run(args, env=env, cwd=self.root, capture_output=True, text=True,
                                timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(self.proof.read_text())["absolute_config"])
        self.assertEqual(json.loads(result.stdout), json.loads((self.output / "latest.json").read_text()))
        self.assertEqual(list(temp.iterdir()), [])

    @unittest.skipUnless(sys.platform == "darwin", "macOS extended ACLs")
    def test_macos_acl_can_override_mode_bits_for_report_paths(self):
        parent = self.root / "protected"
        parent.mkdir(mode=0o700)
        self.output = parent / "report"

        def set_acl(path, rule):
            subprocess.run(["/bin/chmod", "+a", rule, str(path)], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["/bin/chmod", "-N", str(path)], check=True, capture_output=True)

        set_acl(parent, "everyone allow delete_child")
        result = self.run_scanner()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("unsafe_report_acl", result.stderr)
        self.assertEqual(self.calls_made(), [])
        self.assertFalse(self.output.exists())

        subprocess.run(["/bin/chmod", "-N", str(parent)], check=True, capture_output=True)
        set_acl(parent, "everyone deny delete_child")
        set_acl(parent, "everyone allow list")
        # The deny and read-only entries do not grant write access.
        self.output.mkdir(mode=0o700)
        clean = self.run_scanner()
        self.assertEqual(clean.returncode, 0, clean.stderr)
        latest = self.output / "latest.json"
        original = latest.read_bytes()
        calls = self.calls_made()
        set_acl(latest, "everyone allow write")
        refused = self.run_scanner()
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("unsafe_report_acl", refused.stderr)
        self.assertEqual(self.calls_made(), calls)
        self.assertEqual(latest.read_bytes(), original)

    @unittest.skipUnless(sys.platform == "darwin", "macOS extended ACLs")
    def test_scanner_checks_transient_report_acls_only_in_publisher(self):
        self.output.mkdir()
        (self.output / ".report-latest.pending").write_text("orphan stage")
        trace = self.root / "acl-paths.jsonl"
        preload = self.root / "acl-paths.cjs"
        preload.write_text("""
const fs = require('node:fs');
const child = require('node:child_process');
const exec = child.execFileSync;
child.execFileSync = (file, args, ...options) => {
  if (args[1] === 'check-acl') fs.appendFileSync(TRACE, JSON.stringify(args.slice(2)) + '\\n');
  return exec(file, args, ...options);
};
require('node:module').syncBuiltinESMExports();
""".replace("TRACE", json.dumps(str(trace))))
        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        names = {Path(path).name for line in trace.read_text().splitlines() for path in json.loads(line)}
        self.assertIn(self.output.name, names)
        self.assertTrue(names.isdisjoint({".report-journal", ".report-journal.pending", ".report-latest.pending"}))

    def test_each_new_output_name_is_synced_in_its_parent(self):
        self.output = self.root / "a" / "b" / "c"
        trace = self.root / "sync.txt"
        preload = self.root / "trace-sync.cjs"
        preload.write_text("""
const fs = require('node:fs');
const sync = fs.fsyncSync;
fs.fsyncSync = (fd) => {
  sync(fd);
  const stat = fs.fstatSync(fd, { bigint: true });
  fs.appendFileSync(TRACE, `${stat.dev}:${stat.ino}\\n`);
};
require('node:module').syncBuiltinESMExports();
""".replace("TRACE", json.dumps(str(trace))))

        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        parents = self.output.resolve().parents
        self.assertEqual(trace.read_text().splitlines(),
                         [f"{path.stat().st_dev}:{path.stat().st_ino}" for path in parents])

    def test_failed_parent_sync_stops_before_collection(self):
        self.output = self.root / "new" / "report"
        preload = self.root / "fail-sync.cjs"
        preload.write_text("""
require('node:fs').fsyncSync = () => { throw new Error('fixture_parent_fsync_failed'); };
require('node:module').syncBuiltinESMExports();
""")
        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("fixture_parent_fsync_failed", result.stderr)
        self.assertFalse((self.output / "latest.json").exists())
        self.assertFalse((self.output / "history.jsonl").exists())
        self.assertEqual(self.calls_made(), [])

    def test_retry_syncs_existing_output_parents_before_collection(self):
        parent = self.root / "pending-parent"
        self.output = parent / "report"
        preload = self.root / "unflushed-parent.cjs"
        preload.write_text("""
const fs = require('node:fs');
const parent = PARENT;
const sync = fs.fsyncSync;
fs.fsyncSync = (fd) => {
  const actual = fs.fstatSync(fd, { bigint: true });
  const target = fs.statSync(parent, { bigint: true });
  if (actual.ino === target.ino && actual.dev === target.dev) {
    throw new Error('fixture_output_parent_not_durable');
  }
  return sync(fd);
};
require('node:module').syncBuiltinESMExports();
""".replace("PARENT", json.dumps(str(parent))))
        for attempt in ("first use", "retry with existing directories"):
            with self.subTest(attempt=attempt):
                result = self.run_scanner(preload=preload)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("fixture_output_parent_not_durable", result.stderr)
                self.assertTrue(parent.is_dir())
                self.assertFalse((self.output / "latest.json").exists())
                self.assertEqual(self.calls_made(), [])

        result = self.run_scanner()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), json.loads((self.output / "latest.json").read_text()))

    def test_linux_search_only_existing_ancestor_does_not_require_directory_read(self):
        parent = (self.root / "search-only").resolve()
        self.output = parent / "report"
        self.output.mkdir(parents=True)
        preload = self.root / "search-only.cjs"
        preload.write_text("""
const fs = require('node:fs');
const open = fs.openSync;
const access = fs.accessSync;
const darwin = process.platform === 'darwin';
const denied = () => Object.assign(new Error('fixture_search_only'), { code: 'EACCES' });
Object.defineProperty(process, 'platform', { value: 'linux' });
fs.openSync = (path, flags, ...args) => {
  if (path === PARENT) throw denied();
  // Keep actual directory opens native outside the simulated ancestor.
  if (darwin && typeof flags === 'number' && (flags & fs.constants.O_DIRECTORY)) flags |= 0x40000000;
  return open(path, flags, ...args);
};
fs.accessSync = (path, mode) => {
  if (path === PARENT && mode === fs.constants.W_OK) throw denied();
  return access(path, mode);
};
require('node:module').syncBuiltinESMExports();
""".replace("PARENT", json.dumps(str(parent))))
        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), json.loads((self.output / "latest.json").read_text()))

    def test_ruby_publication_receives_exact_large_inode_argument(self):
        self.output = self.output.resolve()
        preload = self.root / "large-inode.cjs"
        preload.write_text("""
const fs = require('node:fs');
const cp = require('node:child_process');
const stat = fs.lstatSync;
const exec = cp.execFileSync;
const ino = 9007199254740993n;
fs.lstatSync = (path, ...args) => {
  const result = stat(path, ...args);
  if (result && (path === TARGET || path === '.')) {
    result.ino = typeof result.ino === 'bigint' ? ino : Number(ino);
  }
  return result;
};
cp.execFileSync = (file, args, ...options) => {
  if (args[1] === 'publish') {
    if (args[4] !== String(ino)) throw new Error('fixture_inode_rounded');
    fs.writeFileSync('verified-ruby-inode', args[4]);
    args = [...args.slice(0, 4), String(stat(TARGET, { bigint: true }).ino), ...args.slice(5)];
  }
  return exec(file, args, ...options);
};
require('node:module').syncBuiltinESMExports();
""".replace("TARGET", json.dumps(str(self.output))))
        result = self.run_scanner(preload=preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.output / "verified-ruby-inode").read_text(), str(2 ** 53 + 1))
        self.assertEqual(json.loads(result.stdout), json.loads((self.output / "latest.json").read_text()))

    def test_oversize_serialized_report_preserves_previous_files(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "previous").returncode, 0)
        published = [out / "latest.json", out / "history.jsonl"]
        before = [path.read_bytes() for path in published]
        preload = self.root / "lower-limit.rb"
        preload.write_text("""
TracePoint.new(:end) do |event|
  next unless event.self.name == 'ReportPublication'

  event.self.send(:remove_const, :MAX_BYTES)
  event.self.const_set(:MAX_BYTES, 384)
end.enable
""")
        report = json.loads(self.report_input(self.report_time("oversized")))
        report["errors"] = ["x"] * 40
        compact = json.dumps(report, separators=(",", ":"))
        self.assertLess(len(compact), 384)
        self.assertGreater(len(json.dumps(report, indent=2)), 384)

        result = subprocess.run(self.publisher_command(out, preload), cwd=out, input=compact,
                                env={"PATH": os.environ["PATH"]}, capture_output=True, text=True,
                                timeout=10, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("report_too_large", result.stderr)
        self.assertEqual([path.read_bytes() for path in published], before)
        self.assertFalse((out / ".report-journal").exists())
        self.assertFalse((out / ".report-latest.pending").exists())
        following = self.publish_fixture(out, "next", preload)
        self.assertEqual(following.returncode, 0, following.stderr)

    def test_scheduled_diagnostics_only_emit_bounded_categories(self):
        latest = self.root / ".merglbot/codeql-conflict/latest.json"
        for mode in ("org_diagnostic", "repo_diagnostic"):
            with self.subTest(mode=mode):
                result = self.run_scheduled(mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report, json.loads(latest.read_text()))
                self.assertNotIn("synthetic-diagnostic-marker", result.stdout + result.stderr + latest.read_text())
                diagnostics = [*report["errors"], report["orgs"].get("merglbot-core", {}).get("error", "")]
                self.assertTrue(any(message.endswith("auth_or_scope_denied") for message in diagnostics))

    def test_replaced_report_directory_is_denied_after_collection(self):
        preload = self.root / "replace-directory.cjs"
        preload.write_text("""
const fs = require('node:fs');
const path = require('node:path');
const cp = require('node:child_process');
const realExec = cp.execFileSync;
cp.execFileSync = (...args) => {
  const out = path.join(process.env.HOME, '.merglbot/codeql-conflict');
  if (args[0] === 'gh' && !fs.existsSync(out + '.prior')) {
    fs.renameSync(out, out + '.prior');
    fs.mkdirSync(out);
  }
  return realExec(...args);
};
require('node:module').syncBuiltinESMExports();
""")
        result = self.run_scheduled(preload=preload)
        out = self.root / ".merglbot/codeql-conflict"
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("report_directory_changed", result.stderr)
        self.assertEqual(list(out.iterdir()), [])
        self.assertEqual(list(out.with_name("codeql-conflict.prior").iterdir()), [])

    def test_failed_rename_rolls_history_back_and_allows_retry(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "previous").returncode, 0)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        before = latest.read_bytes(), history.read_bytes()
        preload = self.root / "rename-failure.rb"
        preload.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    raise 'fixture_rename_failure' if after == 'latest.json'

    super
  end
end)
""")
        result = self.publish_fixture(out, "failed", preload)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fixture_rename_failure", result.stderr)
        self.assertEqual((latest.read_bytes(), history.read_bytes()), before)
        self.assertFalse((out / ".report-journal").exists())
        self.assertEqual(self.publish_fixture(out, "retried").returncode, 0)
        self.assertEqual([json.loads(row)["at"] for row in history.read_text().splitlines()],
                         [self.report_time("previous"), self.report_time("retried")])

    def test_publish_rejects_replacement_of_verified_baseline_identity(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        latest, history = (out / name for name in ("latest.json", "history.jsonl"))
        before = latest.read_bytes(), history.read_bytes()
        preload = self.root / "replace-baseline.rb"
        preload.write_text("""
File.singleton_class.prepend(Module.new do
  def lstat(path)
    stat = super
    publishing = caller_locations(1, 4).any? { |frame| frame.base_label == 'publish_transaction' }
    if path == 'latest.json' && publishing && !@replaced
      @replaced = true
      rename(path, 'original-latest')
      File.binwrite(path, File.binread('original-latest'))
      File.chmod(0o600, path)
    end
    stat
  end
end)
""")
        refused = self.publish_fixture(out, "refused", preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("report_files_changed", refused.stderr)
        self.assertEqual((latest.read_bytes(), history.read_bytes()), before)
        self.assertNotEqual(latest.stat().st_ino, (out / "original-latest").stat().st_ino)
        for name in (".report-latest.pending", ".report-journal.pending", ".report-journal"):
            self.assertFalse((out / name).exists(), name)

    def test_publish_reports_success_when_commit_is_recovered_after_directory_sync_error(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        preload = self.root / "sync-error-after-commit.rb"
        preload.write_text("""
module CommitSyncFailure
  class << self
    attr_accessor :pending
  end
end

File.singleton_class.prepend(Module.new do
  def rename(before, after)
    super
    CommitSyncFailure.pending = true if after == 'latest.json'
  end
end)

File.prepend(Module.new do
  def fsync
    if path == '.' && CommitSyncFailure.pending
      CommitSyncFailure.pending = false
      File.write('injected-sync-error', '')
      raise Errno::EIO, 'fixture_sync_error_after_commit'
    end
    super
  end
end)
""")
        result = self.publish_fixture(out, "committed", preload)
        self.assertTrue((out / "injected-sync-error").is_file())
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        history = out / "history.jsonl"
        latest = json.loads((out / "latest.json").read_bytes())
        self.assertEqual(result.stdout.strip(), str(history.stat().st_size))
        self.assertEqual(latest["history_end_offset"], result.stdout.strip())
        self.assertEqual(latest["at"], self.report_time("committed"))
        self.assertEqual([json.loads(line)["at"] for line in history.read_bytes().splitlines()],
                         [self.report_time(label) for label in ("first", "committed")])
        self.assertFalse((out / ".report-journal").exists())

    def test_interrupted_stage_before_journal_is_reclaimed_on_retry(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        latest, history = (out / name for name in ("latest.json", "history.jsonl"))
        previous = latest.read_bytes(), history.read_bytes()
        preload = self.root / "stop-before-journal.rb"
        preload.write_text("""
File.prepend(Module.new do
  def fsync
    super.tap do
      Process.kill('KILL', Process.pid) if path == '.report-latest.pending'
    end
  end
end)
""")
        stopped = self.publish_fixture(out, "interrupted", preload)
        self.assertEqual(stopped.returncode, -9)
        self.assertTrue((out / ".report-latest.pending").is_file())
        self.assertFalse((out / ".report-journal").exists())
        self.assertEqual((latest.read_bytes(), history.read_bytes()), previous)

        retried = self.publish_fixture(out, "retried")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertFalse((out / ".report-latest.pending").exists())
        self.assertFalse((out / ".report-journal").exists())
        self.assertEqual(json.loads(latest.read_bytes())["at"], self.report_time("retried"))
        self.assertEqual([json.loads(line)["at"] for line in history.read_bytes().splitlines()],
                         [self.report_time(label) for label in ("first", "retried")])

    def test_interrupted_publish_recovers_on_either_side_of_rename(self):
        for point, expected in (("before", ["first", "last"]),
                                ("after", ["first", "interrupted", "last"])):
            with self.subTest(point=point):
                out = self.root / point
                out.mkdir()
                self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
                preload = self.root / f"crash-{point}.rb"
                before_rename = point == "before"
                preload.write_text(f"""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    return super unless after == 'latest.json'

    super unless {str(before_rename).lower()}
    Process.kill('KILL', Process.pid)
  end
end)
""")
                interrupted = self.publish_fixture(out, "interrupted", preload)
                self.assertEqual(interrupted.returncode, -9)
                self.assertTrue((out / ".report-journal").exists())
                result = self.publish_fixture(out, "last")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((out / ".report-journal").exists())
                self.assertEqual([json.loads(line)["at"]
                                  for line in (out / "history.jsonl").read_text().splitlines()],
                                 [self.report_time(label) for label in expected])
                self.assertEqual(json.loads((out / "latest.json").read_text())["at"], self.report_time("last"))

    def test_version_two_keeps_journal_when_committed_boundary_is_missing(self):
        out = self.root / "committed"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        preload = self.root / "stop-after-commit.rb"
        preload.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    super
    Process.kill('KILL', Process.pid) if after == 'latest.json'
  end
end)
""")
        interrupted = self.publish_fixture(out, "interrupted", preload)
        self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
        latest, history, journal = (out / name for name in ("latest.json", "history.jsonl", ".report-journal"))
        self.assertTrue(journal.is_file())
        committed = json.loads(latest.read_bytes())
        self.assertEqual(committed["at"], self.report_time("interrupted"))
        committed.pop("history_end_offset")
        latest.write_text(json.dumps(committed))
        files = [latest, history, journal]
        before = [path.read_bytes() for path in files]
        refused = self.publish_fixture(out, "retried")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("report_history_mismatch", refused.stderr)
        self.assertEqual([path.read_bytes() for path in files], before)

    def test_recovery_preserves_unverified_transactions(self):
        for case, committed, diagnostic in (
            ("extra_rows", False, "report_history_changed"),
            ("offset_before_zero", False, "invalid_report_journal"),
            ("wrong_history", False, "invalid_report_journal"),
            ("unterminated_row", False, "invalid_report_journal"),
            ("different_stage", False, "report_transaction_unverified"),
            ("wrong_stage_offset", False, "report_transaction_unverified"),
            ("wrong_stage_digest", False, "report_transaction_unverified"),
            ("wrong_committed_digest", True, "report_transaction_unverified"),
            ("different_latest", True, "report_transaction_unverified"),
            ("unexpected_committed_stage", True, "report_transaction_unverified"),
            ("different_append", True, "report_transaction_unverified"),
            ("different_rollback_append", False, "report_transaction_unverified"),
        ):
            with self.subTest(case=case):
                out = self.root / case
                out.mkdir()
                initial = self.publish_fixture(out, "first")
                self.assertEqual(initial.returncode, 0, initial.stderr)
                if case == "different_latest":
                    # Keep a distinct inode live while both journal identities are allocated.
                    replacement = out / "latest-replacement"
                    replacement.touch(mode=0o600)
                preload = self.root / f"stop-{case}.rb"
                preload.write_text(f"""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    return super unless after == 'latest.json'

    super if {str(committed).lower()}
    Process.kill('KILL', Process.pid)
  end
end)
""")
                interrupted = self.publish_fixture(out, "interrupted", preload)
                self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
                latest, history, journal, stage = (out / name for name in (
                    "latest.json", "history.jsonl", ".report-journal", ".report-latest.pending"))
                record = json.loads(journal.read_bytes())
                if case == "extra_rows":
                    with history.open("ab") as stream:
                        stream.write(record["row"].encode())
                elif case == "offset_before_zero":
                    record["offset"] = -1
                elif case == "wrong_history":
                    record["history"][1] += 1
                elif case == "unterminated_row":
                    record["row"] = record["row"].removesuffix("\n") + " "
                elif case == "different_stage":
                    # A replacement can contain the same report but has the wrong identity.
                    replacement = out / "stage-replacement"
                    replacement.write_bytes(stage.read_bytes())
                    replacement.replace(stage)
                elif case == "wrong_stage_offset":
                    report = json.loads(stage.read_bytes())
                    report["history_end_offset"] = "0"
                    stage.write_text(json.dumps(report))
                elif case in ("wrong_stage_digest", "wrong_committed_digest"):
                    report_file = latest if committed else stage
                    self.assertEqual(record["latest_sha256"], hashlib.sha256(report_file.read_bytes()).hexdigest())
                    self.assertEqual(record["latest_size"], report_file.stat().st_size)
                    record["latest_sha256"] = "0" * 64
                elif case == "different_latest":
                    stat = replacement.stat()
                    for key in ("old_latest", "new_latest"):
                        self.assertNotEqual([stat.st_dev, stat.st_ino], record[key])
                    replacement.write_bytes(latest.read_bytes())
                    replacement.replace(latest)
                elif case == "unexpected_committed_stage":
                    self.assertFalse(stage.exists())
                    stage.write_bytes(b"unrelated stage")
                elif case in ("different_append", "different_rollback_append"):
                    # The tail still parses to the same object at the same offset.
                    data = history.read_bytes()
                    offset = record["offset"]
                    reordered = dict(reversed(tuple(json.loads(record["row"]).items())))
                    history.write_bytes(data[:offset] + json.dumps(reordered, separators=(",", ":")).encode() + b"\n")
                    rewritten = history.read_bytes()[offset:]
                    self.assertEqual(len(rewritten), len(record["row"].encode()))
                    self.assertEqual(json.loads(rewritten), json.loads(record["row"]))
                journal.write_text(json.dumps(record))
                files = tuple(path for path in (latest, history, journal, stage) if path.exists())
                before = [path.read_bytes() for path in files]

                refused = self.publish_fixture(out, "retried")
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn(diagnostic, refused.stderr)
                self.assertEqual([path.read_bytes() for path in files], before)

    def test_rollback_preserves_history_changed_during_stage_validation(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        interrupted = self.root / "interrupt-append.rb"
        interrupted.write_text("""
File.prepend(Module.new do
  def write(bytes)
    return super unless path == 'history.jsonl'

    super(bytes.byteslice(0, 12))
    Process.kill('KILL', Process.pid)
  end
end)
""")
        self.assertEqual(self.publish_fixture(out, "interrupted", interrupted).returncode, -9)
        latest, history, journal, stage = (out / name for name in (
            "latest.json", "history.jsonl", ".report-journal", ".report-latest.pending"))
        originals = {path: path.read_bytes() for path in (latest, journal, stage)}
        partial = history.read_bytes()
        preload = self.root / "change-history-at-validation.rb"
        preload.write_text("""
File.prepend(Module.new do
  def read(*args)
    super.tap do
      File.open('history.jsonl', 'ab') { |file| file.write('new bytes') } if path == '.report-latest.pending'
    end
  end
end)
""")
        refused = self.publish_fixture(out, "refused", preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("report_history_changed", refused.stderr)
        self.assertEqual(history.read_bytes(), partial + b"new bytes")
        for path, data in originals.items():
            self.assertEqual(path.read_bytes(), data)

    def test_rollback_rechecks_file_bindings_before_truncate_and_journal_removal(self):
        for phase in ("truncate-history", "truncate-latest", "truncate-stage", "rehash-history", "unlink"):
            with self.subTest(phase=phase):
                out = self.root / phase
                out.mkdir()
                initial = self.publish_fixture(out, "first")
                self.assertEqual(initial.returncode, 0, initial.stderr)
                crash = self.root / "stop-before-latest.rb"
                crash.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    Process.kill('KILL', Process.pid) if after == 'latest.json'
    super
  end
end)
""")
                interrupted = self.publish_fixture(out, "interrupted", crash)
                self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
                latest = out / "latest.json"
                history = out / "history.jsonl"
                journal = out / ".report-journal"
                stage = out / ".report-latest.pending"
                original_latest = latest.read_bytes()
                original_history = history.read_bytes()
                original_stage = stage.read_bytes()
                swap = self.root / f"swap-{phase}.rb"
                swap.write_text("""
File.prepend(Module.new do
  def read(*args)
    check_tail = PHASE == 'rehash-history' && path == 'history.jsonl' &&
                 pos == JSON.parse(File.binread('.report-journal')).fetch('offset') &&
                 caller_locations(1, 4).any? { |frame| frame.base_label == 'recovery_tail' }
    super.tap do
      if check_tail
        @tail_reads = (@tail_reads || 0) + 1
        if @tail_reads == 2
          File.rename('history.jsonl', 'detached-history')
          File.write('history.jsonl', 'replacement')
        end
      elsif path == '.report-latest.pending'
        case PHASE
        when 'truncate-history'
          File.rename('history.jsonl', 'detached-history')
          File.write('history.jsonl', 'replacement')
        when 'truncate-latest'
          File.binwrite('separate-latest', File.binread('.report-latest.pending'))
          File.rename('separate-latest', 'latest.json')
        when 'truncate-stage'
          File.rename('.report-latest.pending', 'detached-stage')
          File.write('.report-latest.pending', 'replacement')
        end
      end
    end
  end

  def fsync
    super.tap do
      if PHASE == 'unlink' && path == '.'
        File.rename('.report-journal', 'detached-journal')
        File.write('.report-journal', 'replacement')
      end
    end
  end
end)
""".replace("PHASE", json.dumps(phase)))
                refused = self.publish_fixture(out, "retried", swap)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("report_transaction_unverified", refused.stderr)
                if phase in ("truncate-history", "rehash-history"):
                    self.assertEqual(history.read_text(), "replacement")
                    self.assertEqual((out / "detached-history").read_bytes(), original_history)
                    self.assertEqual(latest.read_bytes(), original_latest)
                elif phase == "truncate-latest":
                    self.assertEqual(history.read_bytes(), original_history)
                    self.assertEqual(latest.read_bytes(), original_stage)
                    self.assertEqual(stage.read_bytes(), original_stage)
                elif phase == "truncate-stage":
                    self.assertEqual(history.read_bytes(), original_history)
                    self.assertEqual(latest.read_bytes(), original_latest)
                    self.assertEqual(stage.read_text(), "replacement")
                    self.assertEqual((out / "detached-stage").read_bytes(), original_stage)
                else:
                    self.assertEqual(latest.read_bytes(), original_latest)
                    self.assertEqual(journal.read_text(), "replacement")
                    self.assertTrue((out / "detached-journal").exists())
                self.assertTrue(journal.exists())

    def test_publication_preserves_replaced_journal_at_each_write_boundary(self):
        for phase in ("stage", "promoted", "after-append", "cleanup"):
            with self.subTest(phase=phase):
                out = self.root / phase
                out.mkdir()
                initial = self.publish_fixture(out, "first")
                self.assertEqual(initial.returncode, 0, initial.stderr)
                latest = out / "latest.json"
                history = out / "history.jsonl"
                before = latest.read_bytes(), history.read_bytes()
                preload = self.root / f"replace-journal-{phase}.rb"
                preload.write_text("""
def replace_journal(path)
  File.rename(path, 'detached-journal')
  replacement = PHASE == 'after-append' ? File.read('detached-journal') : 'replacement'
  File.write(path, replacement)
end
File.prepend(Module.new do
  def fsync
    super.tap do
      replace_journal(path) if PHASE == 'stage' && path == '.report-journal.pending'
      replace_journal('.report-journal') if PHASE == 'after-append' && path == 'history.jsonl'
    end
  end
end)
File.singleton_class.prepend(Module.new do
  def rename(source, destination)
    super.tap do
      if (PHASE == 'promoted' && destination == '.report-journal') ||
         (PHASE == 'cleanup' && destination == 'latest.json')
        replace_journal('.report-journal')
      end
    end
  end
end)
""".replace("PHASE", json.dumps(phase)))
                refused = self.publish_fixture(out, "second", preload)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("report_transaction_unverified", refused.stderr)
                journal = out / (".report-journal.pending" if phase == "stage" else ".report-journal")
                detached = out / "detached-journal"
                self.assertTrue(journal.is_file(), f"journal missing at {phase}")
                self.assertEqual(journal.read_bytes(), detached.read_bytes() if phase == "after-append" else b"replacement")
                self.assertNotEqual(journal.stat().st_ino, detached.stat().st_ino)
                original_journal = json.loads(detached.read_bytes())
                self.assertEqual(original_journal["offset"], len(before[1]))
                expected_history = before[1]
                if phase in ("after-append", "cleanup"):
                    expected_history += original_journal["row"].encode()
                self.assertEqual(history.read_bytes(), expected_history)
                if phase == "cleanup":
                    self.assertEqual(json.loads(latest.read_bytes())["at"], self.report_time("second"))
                else:
                    self.assertEqual(latest.read_bytes(), before[0])

    def test_missing_history_is_preserved_when_a_report_or_journal_exists(self):
        for name in ("latest.json", ".report-journal"):
            with self.subTest(name=name):
                out = self.root / name
                out.mkdir()
                (out / name).write_text("untouched")
                refused = self.publish_fixture(out, "first")
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("report_history_missing", refused.stderr)
                self.assertFalse((out / "history.jsonl").exists())
                self.assertEqual((out / name).read_text(), "untouched")

    def test_duplicate_history_tail_cannot_bypass_committed_offset(self):
        out = self.root / "publisher"
        out.mkdir()
        initial = self.publish_fixture(out, "first")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        original_latest = latest.read_bytes()
        row = history.read_bytes()
        history.write_bytes(row + row)
        refused = self.publish_fixture(out, "second")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("report_history_mismatch", refused.stderr)
        self.assertEqual(latest.read_bytes(), original_latest)
        self.assertEqual(history.read_bytes(), row + row)
        self.assertFalse((out / ".report-journal").exists())

    def test_bounded_history_read_refuses_a_clipped_row(self):
        out = self.root / "publisher"
        out.mkdir()
        initial = self.publish_fixture(out, "first")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        maximum = 512
        padded = b" " * maximum + history.read_bytes()
        history.write_bytes(padded)
        report = json.loads(latest.read_bytes())
        report["history_end_offset"] = str(len(padded))
        latest.write_text(json.dumps(report))
        before = latest.read_bytes()
        preload = self.root / "bounded-history.rb"
        preload.write_text(f"""
TracePoint.new(:end) do |trace|
  next unless trace.self.name == 'ReportPublication'

  trace.self.send(:remove_const, :MAX_BYTES)
  trace.self.const_set(:MAX_BYTES, {maximum})
  trace.disable
end.enable
""")
        refused = self.publish_fixture(out, "second", preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("invalid_history_tail", refused.stderr)
        self.assertEqual(latest.read_bytes(), before)
        self.assertEqual(history.read_bytes(), padded)

    def test_publication_refuses_changed_handles_and_size(self):
        for case, diagnostic, hook in (
            ("open-lock", "report_lock_changed", """
File.singleton_class.prepend(Module.new do
  def open(path, *args, &block)
    super do |file|
      if path == '.report.lock'
        File.rename(path, 'detached-lock')
        File.write(path, '')
      end
      block.call(file)
    end
  end
end)
File.prepend(Module.new do
  def flock(flags)
    File.write('detached-lock-used', '') if path == '.report.lock'
    super
  end
end)
"""),
            ("locked", "report_lock_changed", """
File.prepend(Module.new do
  def flock(flags)
    super.tap do |locked|
      if locked && path == '.report.lock'
        File.rename(path, 'detached-lock')
        File.write(path, '')
      end
    end
  end
end)
"""),
            ("history", "report_history_changed", """
File.singleton_class.prepend(Module.new do
  def open(path, *args, &block)
    super do |file|
      if path == 'history.jsonl' && args.first & File::APPEND != 0
        File.rename(path, 'detached-history')
        File.write(path, '')
      end
      block.call(file)
    end
  end
end)
"""),
            ("detached-after-history-open", "report_lock_changed", """
File.singleton_class.prepend(Module.new do
  def open(path, *args, &block)
    super do |file|
      if path == 'history.jsonl'
        File.rename('.report.lock', 'detached-lock')
        File.write('.report.lock', '')
      end
      block.call(file)
    end
  end
end)
"""),
            ("size", "report_history_changed", """
File.prepend(Module.new do
  def write(bytes)
    return super unless path == 'history.jsonl'
    super(bytes + "\\n")
    bytes.bytesize
  end
end)
"""),
        ):
            with self.subTest(case=case):
                out = self.root / case
                out.mkdir()
                first = self.publish_fixture(out, "first")
                self.assertEqual(first.returncode, 0, first.stderr)
                latest = out / "latest.json"
                before_latest = latest.read_bytes()
                preload = self.root / f"{case}.rb"
                preload.write_text(hook)
                refused = self.publish_fixture(out, "second", preload)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn(diagnostic, refused.stderr)
                self.assertEqual(latest.read_bytes(), before_latest)
                self.assertEqual((out / ".report-journal").exists(), case == "size")
                if case == "open-lock":
                    self.assertFalse((out / "detached-lock-used").exists())
                if case == "detached-after-history-open":
                    self.assertTrue((out / "detached-lock").is_file())
                    self.assertFalse((out / ".report-latest.pending").exists())

    def test_publisher_refuses_unsafe_transaction_file_mode_and_links(self):
        out = self.root / "publisher"
        out.mkdir()
        path = out / ".report-journal.pending"
        path.write_text("retain")
        path.chmod(0o666)
        writable = self.publish_fixture(out, "first")
        self.assertEqual(writable.returncode, 1, writable.stderr)
        self.assertIn("unsafe_report_file", writable.stderr)
        self.assertEqual(path.read_text(), "retain")
        path.chmod(0o600)
        alias = self.root / "alias"
        os.link(path, alias)
        linked = self.publish_fixture(out, "second")
        self.assertEqual(linked.returncode, 1, linked.stderr)
        self.assertIn("unsafe_report_file", linked.stderr)
        self.assertEqual(path.read_text(), "retain")
        self.assertEqual(alias.read_text(), "retain")

    def test_failed_rollback_leaves_recoverable_journal(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        preload = self.root / "rollback-failure.rb"
        preload.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    raise 'fixture_rename_failure' if after == 'latest.json'

    super
  end
end)
File.prepend(Module.new do
  def truncate(size)
    raise 'fixture_truncate_failure' if path == 'history.jsonl'

    super
  end
end)
""")
        result = self.publish_fixture(out, "failed", preload)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fixture_truncate_failure", result.stderr)
        self.assertTrue((out / ".report-journal").exists())
        retry = self.publish_fixture(out, "retried")
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual([json.loads(line)["at"]
                          for line in (out / "history.jsonl").read_text().splitlines()],
                         [self.report_time("first"), self.report_time("retried")])

    def test_rollback_preserves_journal_when_open_history_is_detached(self):
        out = self.root / "detached-history"
        out.mkdir()
        initial = self.publish_fixture(out, "committed")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        latest = out / "latest.json"
        committed = latest.read_bytes()
        preload = self.root / "detach-history.rb"
        preload.write_text("""
File.prepend(Module.new do
  def fsync
    if path == 'history.jsonl' && !@history_detached
      @history_detached = true
      File.rename('history.jsonl', 'detached.jsonl')
      File.write('history.jsonl', "replacement\\n")
    end
    super
  end
end)
""")
        refused = self.publish_fixture(out, "interrupted", preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("report_transaction_unverified", refused.stderr)
        self.assertEqual(latest.read_bytes(), committed)
        self.assertEqual((out / "history.jsonl").read_bytes(), b"replacement\n")
        journal = json.loads((out / ".report-journal").read_bytes())
        detached = out / "detached.jsonl"
        stat = detached.stat()
        self.assertEqual(journal["history"], [stat.st_dev, stat.st_ino])
        self.assertEqual([json.loads(line)["at"] for line in detached.read_bytes().splitlines()],
                         [self.report_time("committed"), self.report_time("interrupted")])

    def test_recovers_torn_append_only_with_intact_committed_prefix(self):
        out = self.root / "publisher"
        out.mkdir()
        for sample in ("first", "latest"):
            written = self.publish_fixture(out, sample)
            self.assertEqual(written.returncode, 0, written.stderr)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        journal = out / ".report-journal"
        previous_latest, prefix = latest.read_bytes(), history.read_bytes()
        preload = self.root / "torn-append.rb"
        preload.write_text("""
File.prepend(Module.new do
  def write(bytes)
    return super unless path == 'history.jsonl'

    super(bytes.byteslice(0, 12))
    flush
    Process.kill('KILL', Process.pid)
  end
end)
""")
        interrupted = self.publish_fixture(out, "interrupted", preload)
        self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
        torn = history.read_bytes()
        self.assertEqual(torn[:len(prefix)], prefix)
        self.assertTrue(journal.is_file())
        self.assertEqual(torn[len(prefix):], json.loads(journal.read_bytes())["row"].encode()[:12])
        self.assertEqual(latest.read_bytes(), previous_latest)

        # Damage an older committed row while leaving the row matching latest intact.
        first_start = self.report_time("first").encode()
        year = int(first_start[:4])
        different_year = f"{year - 1 if year > 1 else year + 1:04d}".encode()
        changed = torn.replace(first_start, different_year + first_start[4:], 1)
        self.assertNotEqual(changed, torn)
        self.assertEqual(len(changed), len(torn))
        history.write_bytes(changed)
        refused = self.publish_fixture(out, "not-committed")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("report_history_changed", refused.stderr)
        self.assertEqual(history.read_bytes(), changed)
        self.assertEqual(latest.read_bytes(), previous_latest)
        self.assertTrue(journal.is_file())

        history.write_bytes(torn)
        retried = self.publish_fixture(out, "retried")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(history.read_bytes()[:len(prefix)], prefix)
        self.assertEqual([json.loads(line)["at"] for line in history.read_text().splitlines()],
                         [self.report_time(label) for label in ("first", "latest", "retried")])
        self.assertEqual(json.loads(latest.read_text())["at"], self.report_time("retried"))
        self.assertFalse(journal.exists())

    def test_legacy_report_gains_a_durable_boundary_before_the_next_append(self):
        out = self.root / "legacy-report"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "legacy").returncode, 0)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        legacy = json.loads(latest.read_bytes())
        legacy.pop("history_end_offset")
        latest.write_text(json.dumps(legacy))
        previous = history.read_bytes()
        preload = self.root / "interrupt-after-journal.rb"
        preload.write_text("""
File.prepend(Module.new do
  def fsync
    super.tap do
      File.write('legacy-history-synced', '') if path == 'history.jsonl'
      if path == '.' && File.file?('latest.json') && !File.exist?('.report-journal.pending')
        offset_synced = JSON.parse(File.read('latest.json')).key?('history_end_offset')
        File.write('legacy-synced', '') if offset_synced
      end
    end
  end
end)
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    if after == 'latest.json' && !File.file?('legacy-history-synced')
      raise 'fixture_legacy_history_not_synced'
    end
    raise 'fixture_legacy_not_synced' if after == '.report-journal' && !File.file?('legacy-synced')

    super
    Process.kill('KILL', Process.pid) if after == '.report-journal'
  end
end)
""")
        interrupted = self.publish_fixture(out, "interrupted", preload)
        self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
        self.assertEqual(history.read_bytes(), previous)
        self.assertEqual(json.loads(latest.read_bytes()), {**legacy, "history_end_offset": str(len(previous))})

        retried = self.publish_fixture(out, "retried")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual([json.loads(line)["at"] for line in history.read_text().splitlines()],
                         [self.report_time("legacy"), self.report_time("retried")])
        self.assertEqual(json.loads(latest.read_bytes())["history_end_offset"], str(history.stat().st_size))

    def test_legacy_adoption_requires_the_staged_identity(self):
        out = self.root / "legacy-report"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "legacy").returncode, 0)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        legacy = json.loads(latest.read_bytes())
        legacy.pop("history_end_offset")
        latest.write_text(json.dumps(legacy))
        before = latest.read_bytes(), history.read_bytes()
        preload = self.root / "replace-adoption-stage.rb"
        preload.write_text("""
File.prepend(Module.new do
  def fsync
    super.tap do
      if path == '.report-latest.pending'
        File.rename(path, 'detached-stage')
        File.write(path, 'replacement')
      end
    end
  end
end)
""")
        refused = self.publish_fixture(out, "second", preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("report_files_changed", refused.stderr)
        self.assertEqual((latest.read_bytes(), history.read_bytes()), before)
        self.assertFalse((out / ".report-journal").exists())

    def test_publication_refuses_a_changed_history_offset_at_each_phase(self):
        for phase, journal_present, journal_stage_present in (
            ("legacy_adoption", False, False),
            ("latest_stage", False, False),
            ("journal_stage", False, True),
            ("journal_promotion", True, False),
        ):
            with self.subTest(phase=phase):
                out = self.root / phase
                out.mkdir()
                self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
                latest, history = (out / name for name in ("latest.json", "history.jsonl"))
                if phase == "legacy_adoption":
                    legacy = json.loads(latest.read_bytes())
                    legacy.pop("history_end_offset")
                    latest.write_text(json.dumps(legacy))
                before_latest, before_history = latest.read_bytes(), history.read_bytes()
                preload = self.root / "change-history-offset.rb"
                preload.write_text("""
File.prepend(Module.new do
  def fsync
    super.tap do
      stage = { 'legacy_adoption' => 'history.jsonl', 'latest_stage' => '.report-latest.pending',
                'journal_stage' => '.report-journal.pending' }[PHASE]
      File.open('history.jsonl', 'ab') { |file| file.write("external row\\n") } if path == stage
    end
  end
end)
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    super.tap do
      if PHASE == 'journal_promotion' && after == '.report-journal'
        File.open('history.jsonl', 'ab') { |file| file.write("external row\\n") }
      end
    end
  end
end)
""".replace("PHASE", json.dumps(phase)))
                refused = self.publish_fixture(out, "refused", preload)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("report_history_changed", refused.stderr)
                self.assertEqual(latest.read_bytes(), before_latest)
                self.assertEqual(history.read_bytes(), before_history + b"external row\n")
                self.assertEqual((out / ".report-journal").exists(), journal_present)
                self.assertEqual((out / ".report-journal.pending").exists(), journal_stage_present)

    def test_recovery_accepts_only_version_two_integer_journals(self):
        preload = self.root / "stop-after-journal.rb"
        preload.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    super
    Process.kill('KILL', Process.pid) if after == '.report-journal'
  end
end)
""")
        for version in (1, 2.0, 3):
            with self.subTest(version=version):
                out = self.root / str(version)
                out.mkdir()
                latest, history, journal = (out / name for name in (
                    "latest.json", "history.jsonl", ".report-journal"))
                self.assertEqual(self.publish_fixture(out, "legacy").returncode, 0)
                interrupted = self.publish_fixture(out, "interrupted", preload)
                self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
                record = json.loads(journal.read_bytes())
                record["version"] = version
                journal.write_text(json.dumps(record))
                files = (latest, history, journal, out / ".report-latest.pending")
                before = [path.read_bytes() for path in files]

                retried = self.publish_fixture(out, "retried")
                self.assertEqual(retried.returncode, 1, retried.stderr)
                self.assertIn("invalid_report_journal", retried.stderr)
                self.assertEqual([path.read_bytes() for path in files], before)

    def test_recovery_can_discard_missing_stage_before_append(self):
        out = self.root / "publisher"
        out.mkdir()
        initial = self.publish_fixture(out, "committed")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        journal = out / ".report-journal"
        preload = self.root / "interrupt-before-append.rb"
        preload.write_text("""
File.prepend(Module.new do
  def write(bytes)
    Process.kill('KILL', Process.pid) if path == 'history.jsonl'
    super
  end
end)
""")
        interrupted = self.publish_fixture(out, "interrupted", preload)
        self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
        (out / ".report-latest.pending").unlink()
        before = latest.read_bytes(), history.read_bytes()
        self.assertTrue(journal.is_file())

        retried = self.publish_fixture(out, "retried")
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertFalse(journal.exists())
        self.assertTrue(history.read_bytes().startswith(before[1]))
        self.assertEqual([json.loads(line)["at"] for line in history.read_text().splitlines()],
                         [self.report_time("committed"), self.report_time("retried")])
        self.assertEqual(json.loads(latest.read_bytes())["at"], self.report_time("retried"))

    def test_publication_durability_order(self):
        out = self.root / "publisher"
        out.mkdir()
        preload = self.root / "directory-sync-order.rb"
        preload.write_text("""
$publication_events = []
at_exit { File.write('events.json', JSON.generate($publication_events)) }
File.prepend(Module.new do
  def write(bytes)
    $publication_events << ["write", path, sync] if path == 'history.jsonl'
    super
  end

  def fsync
    super.tap { $publication_events << ["sync", path] }
  end
end)
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    super.tap { $publication_events << ["rename", before, after] }
  end

  def unlink(path)
    super.tap { $publication_events << ["unlink", path] }
  end
end)
""")
        result = self.publish_fixture(out, "committed", preload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((out / "events.json").read_bytes()), [
            ["sync", ".report-latest.pending"],
            ["sync", ".report-journal.pending"],
            ["sync", "."],
            ["rename", ".report-journal.pending", ".report-journal"],
            ["sync", "."],
            ["write", "history.jsonl", True],
            ["sync", "history.jsonl"],
            ["rename", ".report-latest.pending", "latest.json"],
            ["sync", "."],
            ["unlink", ".report-journal"],
            ["sync", "."],
        ])

        crash = self.root / "interrupt-before-latest.rb"
        crash.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    Process.kill('KILL', Process.pid) if after == 'latest.json'
    super
  end
end)
""")
        interrupted = self.publish_fixture(out, "interrupted", crash)
        self.assertEqual(interrupted.returncode, -9, interrupted.stderr)
        retried = self.publish_fixture(out, "retried", preload)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(json.loads((out / "events.json").read_bytes())[:4], [
            ["sync", "history.jsonl"],
            ["sync", "."],
            ["unlink", ".report-journal"],
            ["sync", "."],
        ])

    def test_unverified_stage_at_commit_preserves_previous_report_pair(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "committed").returncode, 0)
        reports = (out / "latest.json", out / "history.jsonl")
        before = [path.read_bytes() for path in reports]
        preload = self.root / "stage-stat-fault.rb"
        preload.write_text("""
File.prepend(Module.new do
  def fsync
    result = super
    $appended_history_synced = true if path == 'history.jsonl'
    result
  end
end)
File.singleton_class.prepend(Module.new do
  def lstat(path)
    if path == '.report-latest.pending' && $appended_history_synced
      $staged_checks = ($staged_checks || 0) + 1
      raise Errno::ENOENT if $staged_checks == 1
    end
    super
  end
end)
""")
        refused = self.publish_fixture(out, "unverified", preload)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("report_files_changed", refused.stderr)
        self.assertEqual([path.read_bytes() for path in reports], before)

    def test_unjournaled_partial_history_is_refused_without_modifying_reports(self):
        out = self.root / "publisher"
        out.mkdir()
        self.assertEqual(self.publish_fixture(out, "first").returncode, 0)
        history = out / "history.jsonl"
        latest = out / "latest.json"
        for fragment in (b'{"at":"partial"', b'not-json\n', b'null\n'):
            with self.subTest(fragment=fragment):
                history.write_bytes(fragment)
                before = latest.read_bytes()
                result = self.publish_fixture(out, "second")
                self.assertEqual(result.returncode, 1)
                self.assertIn("invalid_history_tail", result.stderr)
                self.assertEqual(history.read_bytes(), fragment)
                self.assertEqual(latest.read_bytes(), before)

    def test_two_processes_publish_latest_in_history_order(self):
        out = self.root / "publisher"
        out.mkdir()
        preload = self.root / "publication-barrier.rb"
        preload.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    if after == 'latest.json'
      File.write('first-appended', '')
      deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + 8
      until File.exist?('release-first')
        raise 'publication_fixture_timeout' if Process.clock_gettime(Process::CLOCK_MONOTONIC) >= deadline

        sleep(0.01)
      end
    end
    super
  end
end)
""")
        second_preload = self.root / "second-barrier.rb"
        second_preload.write_text("""
File.singleton_class.prepend(Module.new do
  def lstat(path)
    if ['.report-journal', '.report-latest.pending'].include?(path) && !File.exist?('second-attempted-lock')
      raise 'fixture_transaction_file_read_before_lock'
    end
    super
  end
end)
File.prepend(Module.new do
  def flock(mode)
    File.write('second-attempted-lock', '') if path == '.report.lock'
    super
  end
end)
""")

        def start(at, barrier):
            return subprocess.Popen(self.publisher_command(out, barrier), cwd=out,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    env={"PATH": os.environ["PATH"]})

        def submit_and_wait(process, at, marker):
            process.stdin.write(self.report_input(self.report_time(at)))
            process.stdin.close()
            deadline = time.monotonic() + 4
            while not (out / marker).exists() and process.poll() is None:
                if time.monotonic() >= deadline:
                    self.fail(f"publication never reached {marker}")
                time.sleep(0.01)
            self.assertTrue((out / marker).exists(), marker)

        history = out / "history.jsonl"
        with start("first", preload) as first:
            try:
                submit_and_wait(first, "first", "first-appended")
                with start("second", second_preload) as second:
                    try:
                        submit_and_wait(second, "second", "second-attempted-lock")
                        self.assertEqual(len(history.read_text().splitlines()), 1)
                    finally:
                        (out / "release-first").touch()
                    self.assertEqual(second.wait(timeout=10), 0, second.stderr.read())
                    self.assertEqual(int(second.stdout.read()), history.stat().st_size)
            finally:
                (out / "release-first").touch()
            self.assertEqual(first.wait(timeout=10), 0, first.stderr.read())
            self.assertEqual(int(first.stdout.read()), len(history.read_bytes().splitlines(keepends=True)[0]))
        rows = [json.loads(row) for row in history.read_text().splitlines()]
        self.assertEqual([row["at"] for row in rows], [self.report_time("first"), self.report_time("second")])
        self.assertEqual(json.loads((out / "latest.json").read_text())["at"], self.report_time("second"))

    def test_world_writable_output_is_refused_before_api_reads(self):
        out = self.root / ".merglbot/codeql-conflict"
        for directory, run in ((out, self.run_scheduled), (self.output, self.run_scanner)):
            with self.subTest(directory=directory):
                directory.mkdir(parents=True)
                directory.chmod(0o777)
                result = run()
                self.assertEqual(result.returncode, 1)
                self.assertIn("unsafe_report_directory", result.stderr)
                self.assertEqual(self.calls_made(), [])

    def test_writable_ancestor_rejected_but_trusted_sticky_ancestor_allowed(self):
        ancestor = self.root / ".merglbot"
        ancestor.mkdir()
        output = ancestor / "codeql-conflict"
        output.mkdir(mode=0o700)
        ancestor.chmod(0o777)
        result = self.run_scheduled()
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsafe_report_ancestor", result.stderr)
        self.assertEqual(self.calls_made(), [])
        ancestor.chmod(0o1777)
        result = self.run_scheduled()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((output / "latest.json").is_file())

    def test_unjournaled_complete_orphan_row_refuses_to_publish(self):
        out = self.root / "publisher"
        out.mkdir()
        first = self.publish_fixture(out, "first")
        self.assertEqual(first.returncode, 0, first.stderr)
        latest = out / "latest.json"
        history = out / "history.jsonl"
        before = latest.read_bytes()
        with history.open("a") as stream:
            stream.write(json.dumps({"at": self.report_time("orphan"), "status": "OK", "swept": 1, "active": 1,
                                     "conflicts": [], "unswept": 0}) + "\n")
        retained = history.read_bytes()
        result = self.publish_fixture(out, "retry")
        self.assertEqual(result.returncode, 1)
        self.assertIn("report_history_mismatch", result.stderr)
        self.assertEqual(history.read_bytes(), retained)
        self.assertEqual(latest.read_bytes(), before)

    def test_recovery_syncs_rolled_back_history_even_if_the_size_already_matches(self):
        out = self.root / "publisher"
        out.mkdir()
        first = self.publish_fixture(out, "first")
        self.assertEqual(first.returncode, 0, first.stderr)
        initial = (out / "history.jsonl").read_bytes()
        crash = self.root / "crash.rb"
        crash.write_text("""
File.singleton_class.prepend(Module.new do
  def rename(before, after)
    Process.kill('KILL', Process.pid) if after == 'latest.json'
    super
  end
end)
""")
        self.assertEqual(self.publish_fixture(out, "failed", crash).returncode, -9)
        fsync_failure = self.root / "fsync-failure.rb"
        fsync_failure.write_text("""
File.prepend(Module.new do
  def fsync
    raise 'fixture_history_fsync_failure' if path == 'history.jsonl'
    super
  end
end)
""")
        for attempt in ("first-recovery", "second-recovery"):
            with self.subTest(attempt=attempt):
                result = self.publish_fixture(out, attempt, fsync_failure)
                self.assertEqual(result.returncode, 1)
                self.assertIn("fixture_history_fsync_failure", result.stderr)
                self.assertTrue((out / ".report-journal").exists())
                self.assertEqual((out / "history.jsonl").read_bytes(), initial)
        clean = self.publish_fixture(out, "complete")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertFalse((out / ".report-journal").exists())

    def test_relative_path_entry_cannot_replace_report_interpreter(self):
        out = self.root / ".merglbot/codeql-conflict"
        out.mkdir(parents=True)
        ruby = out / "ruby"
        ruby.write_text("#!/bin/sh\n: > intercepted\nexit 0\n")
        ruby.chmod(0o700)
        args, env = self.scheduled_command()
        env["PATH"] = "." + os.pathsep + env["PATH"]
        result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((out / "intercepted").exists())
        self.assertEqual(json.loads((out / "latest.json").read_text()), json.loads(result.stdout))

    def test_piped_conflict_json_matches_durable_report(self):
        result = self.run_scanner(fixture_mode="real_conflict", large_report=True)
        self.assertEqual(result.returncode, 2, result.stderr)
        expected = json.loads((self.output / "latest.json").read_text())
        self.assertGreater(len(json.dumps(expected)), 128 * 1024)
        self.assertEqual(json.loads(result.stdout), expected)
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 1)

    def test_output_stream_identities_must_differ_from_history(self):
        initial = self.run_scanner()
        self.assertEqual(initial.returncode, 0, initial.stderr)
        reports = (self.output / "latest.json", self.output / "history.jsonl")
        before = [path.read_bytes() for path in reports]
        calls_before = self.calls_made()
        preload = self.root / "stream-identity.cjs"
        for descriptors in ([1], [2], [1, 2]):
            with self.subTest(descriptors=descriptors):
                preload.write_text("""
const fs = require('node:fs');
const fstat = fs.fstatSync;
fs.fstatSync = (fd, options) => {
  return ALIASES.includes(fd) ? fs.statSync(HISTORY, options) : fstat(fd, options);
};
require('node:module').syncBuiltinESMExports();
""".replace("HISTORY", json.dumps(str(reports[1]))).replace("ALIASES", json.dumps(descriptors)))
                refused = self.run_scanner(preload=preload, quiet=False)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                if 2 in descriptors:
                    self.assertEqual(refused.stderr, "")
                else:
                    self.assertIn("report_stdout_alias", refused.stderr)
                self.assertEqual([path.read_bytes() for path in reports], before)
                self.assertEqual(self.calls_made(), calls_before)

    def test_malformed_arguments_do_not_write_diagnostics(self):
        preload = self.root / "stderr-is-file.cjs"
        preload.write_text("""
const fs = require('node:fs');
const fstat = fs.fstatSync;
fs.fstatSync = (fd, options) => {
  return fd === 2 ? { isFile: () => true } : fstat(fd, options);
};
require('node:module').syncBuiltinESMExports();
""")
        invalid = ("--unknown-option",)
        pipe = self.run_scanner(leading_args=invalid)
        self.assertEqual((pipe.returncode, pipe.stdout, pipe.stderr), (1, "", ""))
        regular_file = self.run_scanner(leading_args=invalid, preload=preload)
        self.assertEqual((regular_file.returncode, regular_file.stdout, regular_file.stderr), (1, "", ""))
        self.assertEqual(self.calls_made(), [])

    def test_scope_revision_must_match_before_publication(self):
        original = self.scope.read_bytes()
        for mode in ("scope_edited", "scope_refreshed"):
            with self.subTest(mode=mode):
                self.scope.write_bytes(original)
                calls_before = len(self.calls_made())
                refused = self.run_scanner(fixture_mode=mode)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("invalid_installation_scope", refused.stderr)
                self.assertGreater(len(self.calls_made()), calls_before)
                self.assertFalse((self.output / "latest.json").exists())
                self.assertFalse((self.output / "history.jsonl").exists())
                if mode == "scope_refreshed":
                    self.assertEqual(self.scope.read_bytes(), original)

    def test_scope_argument_components_are_resolved_by_the_filesystem(self):
        target = self.root / "target"
        (target / "child").mkdir(parents=True)
        approved = target / "latest.json"
        approved_bytes = self.scope.read_bytes()
        approved.write_bytes(approved_bytes)
        decoy = json.loads(approved_bytes)
        decoy["repositories"][0]["id"] += 1
        decoy_bytes = json.dumps(decoy).encode()
        self.scope.write_bytes(decoy_bytes)
        self.output.mkdir()
        alias = self.output / "scope-fixture"
        alias.symlink_to(target / "child", target_is_directory=True)
        result = self.run_scanner(scope_argument=str(alias / "../latest.json"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "OK")
        self.assertEqual(json.loads((self.output / "latest.json").read_bytes())["status"], "OK")
        self.assertEqual(approved.read_bytes(), approved_bytes)
        self.assertEqual(self.scope.read_bytes(), decoy_bytes)

    def test_missing_or_dangling_scope_cannot_create_reports(self):
        missing = self.output / "latest.json"
        symlink = self.root / "dangling.json"
        symlink.symlink_to(missing)
        for scope in (missing, symlink):
            with self.subTest(scope=scope):
                refused = self.run_scanner(scope_argument=str(scope))
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("invalid_installation_scope", refused.stderr)
                self.assertFalse(self.output.exists())
        self.assertEqual(self.calls_made(), [])

    def test_scope_descriptor_must_match_validated_identity(self):
        substitute = self.root / "substitute.json"
        substitute.write_bytes(self.scope.read_bytes())
        preload = self.root / "substitute-scope.cjs"
        preload.write_text("""
const fs = require('node:fs');
const open = fs.openSync;
fs.openSync = (path, ...args) => open(path === APPROVED ? SUBSTITUTE : path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("APPROVED", json.dumps(str(self.scope))).replace("SUBSTITUTE", json.dumps(str(substitute))))
        refused = self.run_scanner(preload=preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("invalid_installation_scope", refused.stderr)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.calls_made(), [])

    def test_handoff_rechecks_directory_stream_and_offset(self):
        for case, expected in (
            ("directory", "report_directory_changed"),
            ("stdout", "report_stdout_alias"),
            ("offset", "report_commit_offset_unverified"),
        ):
            with self.subTest(case=case):
                self.output = self.root.resolve() / case
                self.output.mkdir()
                (self.output / "history.jsonl").write_text("")
                preload = self.root / f"handoff-{case}.cjs"
                preload.write_text("""
const fs = require('node:fs');
const child = require('node:child_process');
const mode = MODE;
let publishing = false;
const chdir = process.chdir.bind(process);
process.chdir = path => { chdir(path); publishing = true; };
const lstat = fs.lstatSync;
fs.lstatSync = (path, ...args) => lstat(publishing && path === '.' && mode === 'directory' ? '..' : path, ...args);
const fstat = fs.fstatSync;
fs.fstatSync = (fd, ...args) => publishing && fd === 1 && mode === 'stdout'
  ? lstat('history.jsonl', ...args) : fstat(fd, ...args);
const exec = child.execFileSync;
child.execFileSync = (file, args, ...options) => mode === 'offset' && args[1] === 'publish'
  ? 'not-an-offset' : exec(file, args, ...options);
require('node:module').syncBuiltinESMExports();
""".replace("MODE", json.dumps(case)))
                refused = self.run_scanner(preload=preload)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn(expected, refused.stderr)
                self.assertEqual((self.output / "history.jsonl").read_bytes(), b"")
                self.assertFalse((self.output / "latest.json").exists())

    def test_output_argument_with_parent_component_is_refused_before_normalization(self):
        target = self.root / "target"
        (target / "child").mkdir(parents=True)
        alias = self.root / "output-alias"
        alias.symlink_to(target / "child", target_is_directory=True)
        self.output = alias / "../reports"
        refused = self.run_scanner()
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (1, "", ""))
        self.assertFalse((self.root / "reports").exists())
        self.assertFalse((target / "reports").exists())
        self.assertEqual(self.calls_made(), [])

    def test_pending_report_paths_must_be_disjoint_from_scope_identity(self):
        self.output = self.output.resolve()
        scope = self.scope.resolve()
        before = scope.read_bytes()
        preload = self.root / "scope-report-identity.cjs"
        scheduled = self.root / ".merglbot" / "codeql-conflict"
        for reserved in (directory / name for directory in (self.output, scheduled)
                         for name in (".report-latest.pending", ".report-journal.pending")):
            with self.subTest(reserved=reserved):
                preload.write_text("""
const fs = require('node:fs');
const stat = fs.statSync;
fs.statSync = (path, ...args) => stat(path === RESERVED ? SCOPE_FILE : path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("RESERVED", json.dumps(str(reserved))).replace("SCOPE_FILE", json.dumps(str(scope))))
                refused = self.run_scanner(preload=preload)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("installation_scope_report_alias", refused.stderr)
                self.assertEqual(scope.read_bytes(), before)
                self.assertFalse(self.output.exists())
        self.assertEqual(self.calls_made(), [])

    def test_output_streams_must_be_disjoint_from_scope_identity(self):
        scope = self.scope.resolve()
        before = scope.read_bytes()
        preload = self.root / "scope-stream-identity.cjs"
        for fd in (1, 2):
            with self.subTest(descriptor=fd):
                preload.write_text("""
const fs = require('node:fs');
const fstat = fs.fstatSync;
fs.fstatSync = (fd, options) => fd === DESCRIPTOR ? fs.statSync(SCOPE_FILE, options) : fstat(fd, options);
require('node:module').syncBuiltinESMExports();
""".replace("DESCRIPTOR", str(fd)).replace("SCOPE_FILE", json.dumps(str(scope))))
                refused = self.run_scanner(preload=preload, quiet=False)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                if fd == 1:
                    self.assertIn("installation_scope_stdout_alias", refused.stderr)
                else:
                    self.assertEqual(refused.stderr, "")
                self.assertEqual(scope.read_bytes(), before)
                self.assertFalse(self.output.exists())
        self.assertEqual(self.calls_made(), [])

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
                self.assertEqual(report["history_end_offset"], str(history.stat().st_size))

    def test_open_nonreading_pipes_have_a_bounded_drain(self):
        for destination in ("stdout", "stderr"):
            with self.subTest(destination=destination):
                preload = self.root / f"unread-{destination}.cjs"
                marker = self.root / f"pending-{destination}"
                preload.write_text("""
const fs = require('node:fs');
const stream = process[DESTINATION];
const write = stream.write.bind(stream);
stream.write = (...args) => {
  if (typeof args.at(-1) !== 'function') return write(...args);
  fs.writeFileSync(MARKER, 'write callback pending');
  return false;
};
const timer = global.setTimeout;
global.setTimeout = (callback, delay, ...args) => timer(callback, delay === 4000 ? 50 : delay, ...args);
""".replace("DESTINATION", json.dumps(destination)).replace("MARKER", json.dumps(str(marker))))
                result = self.run_scanner(fixture_mode="real_conflict", quiet=False, preload=preload)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(marker.read_text(), "write callback pending")
                report = json.loads((self.output / "latest.json").read_text())
                self.assertEqual(report["status"], "CONFLICT")
                if destination == "stderr":
                    self.assertEqual(json.loads(result.stdout), report)
        self.assertEqual(len((self.output / "history.jsonl").read_text().splitlines()), 2)

    def test_partial_json_delivery_returns_error_and_keeps_durable_ok_report(self):
        preload = self.root / "large-ok-report.cjs"
        preload.write_text("""
const stringify = JSON.stringify;
JSON.stringify = (value, ...args) => {
  if (value?.status === 'OK' && value.finished_at) {
    return stringify({ ...value, fixture_padding: 'x'.repeat(2 * 1024 * 1024) }, ...args);
  }
  return stringify(value, ...args);
};
""")
        args, env = self.scheduled_command(preload=preload)
        with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 12)[0])
                prefix = os.read(process.stdout.fileno(), 4096)
                self.assertTrue(prefix.startswith(b'{"at":'))
                process.stdout.close()
                self.assertEqual(process.wait(timeout=10), 1, process.stderr.read())
            finally:
                if process.poll() is None:
                    process.kill()
        out = self.root / ".merglbot/codeql-conflict"
        report = json.loads((out / "latest.json").read_text())
        self.assertEqual(report["status"], "OK")
        self.assertGreater(len(report["fixture_padding"]), len(prefix))
        self.assertEqual(json.loads((out / "history.jsonl").read_text())["status"], "OK")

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
            "fallback_empty": True, "prompt_disabled": True, "isolated_config": True, "absolute_config": True,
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

    def test_reusable_caller_follows_actual_workflow(self):
        result = self.run_scanner(fixture_mode="reusable_caller")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "CONFLICT")
        self.assertIn('repos/merglbot-core/github/contents/.github/workflows/reusable-codeql-analysis.yml?ref=0123456789abcdef0123456789abcdef01234567',
                      [call[1] for call in self.calls_made()])

    def test_nested_reusable_keeps_pinned_ref(self):
        result = self.run_scanner(fixture_mode="nested_reusable")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('repos/merglbot-core/github/contents/.github/workflows/nested.yml?ref=0123456789abcdef0123456789abcdef01234567',
                      [call[1] for call in self.calls_made()])

    def test_reusable_conflict_survives_later_unreadable_call(self):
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

    def test_canary_refuses_resolved_scheduled_destination(self):
        self.output.mkdir()
        target = self.output.resolve()
        scheduled = target.parent / ".merglbot" / "codeql-conflict"
        preload = self.root / "scheduled-reference.cjs"
        preload.write_text("""
const fs = require('node:fs');
const realpath = fs.realpathSync;
fs.realpathSync = (path, ...args) => path === SCHEDULED ? TARGET : realpath(path, ...args);
fs.realpathSync.native = realpath.native;
require('node:module').syncBuiltinESMExports();
""".replace("SCHEDULED", json.dumps(str(scheduled))).replace("TARGET", json.dumps(str(target))))
        refused = self.run_scanner(preload=preload)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("output_must_be_isolated", refused.stderr)
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(self.calls_made(), [])

    def test_canary_refuses_reserved_scheduled_paths_before_mkdir(self):
        scheduled = self.root / ".merglbot" / "codeql-conflict"
        for name in ("latest.json", "history.jsonl", ".report.lock", ".report-journal",
                     ".report-journal.pending", ".report-latest.pending"):
            for output in (scheduled / name, scheduled / name / "nested"):
                with self.subTest(output=output):
                    self.output = output
                    refused = self.run_scanner()
                    self.assertEqual(refused.returncode, 1, refused.stderr)
                    self.assertIn("output_must_be_isolated", refused.stderr)
                    self.assertFalse(scheduled.exists())
        self.assertEqual(self.calls_made(), [])

    def test_canary_refuses_reserved_child_of_scheduled_directory_identity(self):
        parent = self.root.resolve()
        scheduled = parent / ".merglbot" / "codeql-conflict"
        scheduled.mkdir(parents=True)
        alias = parent / "directory-identity-fixture"
        alias.mkdir()
        preload = self.root / "directory-identity.cjs"
        preload.write_text("""
const fs = require('node:fs');
const stat = fs.statSync;
fs.statSync = (path, ...args) => stat(path === SCHEDULED ? ALIAS_DIR : path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("SCHEDULED", json.dumps(str(scheduled))).replace("ALIAS_DIR", json.dumps(str(alias))))
        self.output = alias / "latest.json" / "nested"
        refused = self.run_scanner(preload=preload)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("output_must_be_isolated", refused.stderr)
        self.assertEqual(list(alias.iterdir()), [])
        self.assertEqual(self.calls_made(), [])

    def test_canary_refuses_unverifiable_reserved_schedule_entry(self):
        scheduled = self.root.resolve() / ".merglbot" / "codeql-conflict"
        scheduled.mkdir(parents=True)
        entry = scheduled / "latest.json"
        preload = self.root / "scheduled-entry.cjs"
        preload.write_text("""
const fs = require('node:fs');
const lstat = fs.lstatSync;
fs.lstatSync = (path, ...args) => path === ENTRY ? { isSymbolicLink: () => true } : lstat(path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("ENTRY", json.dumps(str(entry))))
        for exists in (False, True):
            with self.subTest(entry_exists=exists):
                if exists:
                    entry.write_text("previous")
                refused = self.run_scanner(preload=preload)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertIn("output_must_be_isolated", refused.stderr)
                self.assertFalse(self.output.exists())
        self.assertEqual(entry.read_text(), "previous")
        self.assertEqual(self.calls_made(), [])

    def test_canary_does_not_create_scheduled_directory_through_parent_identity(self):
        parent = self.root.resolve()
        scheduled_parent = parent / ".merglbot"
        alias = parent / "parent-identity-fixture"
        alias.mkdir()
        preload = self.root / "scheduled-parent.cjs"
        preload.write_text("""
const fs = require('node:fs');
const stat = fs.statSync;
fs.statSync = (path, ...args) => stat(path === SCHEDULED_PARENT ? ALIAS_DIR : path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("SCHEDULED_PARENT", json.dumps(str(scheduled_parent))).replace("ALIAS_DIR", json.dumps(str(alias))))
        self.output = alias / "codeql-conflict" / "latest.json" / "nested"
        refused = self.run_scanner(preload=preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("output_must_be_isolated", refused.stderr)
        self.assertEqual(list(alias.iterdir()), [])
        self.assertEqual(self.calls_made(), [])

    def test_canary_rechecks_scheduled_directory_identity_after_mkdir(self):
        parent = self.root.resolve()
        scheduled = parent / ".merglbot" / "codeql-conflict"
        created = parent / "created"
        preload = self.root / "scheduled-after-mkdir.cjs"
        preload.write_text("""
const fs = require('node:fs');
const stat = fs.statSync;
fs.statSync = (path, ...args) => stat(path === SCHEDULED ? CREATED : path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("SCHEDULED", json.dumps(str(scheduled))).replace("CREATED", json.dumps(str(created))))
        # This is the terminal directory, so a later pre-mkdir check cannot
        # mask removal of the post-mkdir identity check.
        self.output = created
        refused = self.run_scanner(preload=preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("output_must_be_isolated", refused.stderr)
        self.assertEqual(list(created.iterdir()), [])
        self.assertEqual(self.calls_made(), [])

    def test_parent_identity_is_stable_at_mkdir_and_directory_fsync(self):
        root = self.root.resolve()
        substitute = root / "substitute"
        substitute.mkdir()
        for phase in ("mkdir", "fsync"):
            with self.subTest(phase=phase):
                parent = root / phase
                parent.mkdir()
                self.output = parent / "output"
                preload = self.root / f"parent-{phase}.cjs"
                preload.write_text("""
const fs = require('node:fs');
const lstat = fs.lstatSync;
const open = fs.openSync;
const fstat = fs.fstatSync;
let creating = false;
let parentFd;
fs.lstatSync = (path, ...args) => {
  if (path === TARGET && new Error().stack.includes('at outputDirectory')) creating = true;
  return lstat(PHASE === 'mkdir' && creating && path === PARENT ? SUBSTITUTE : path, ...args);
};
fs.openSync = (path, ...args) => {
  const fd = open(path, ...args);
  if (path === PARENT) parentFd = fd;
  return fd;
};
fs.fstatSync = (fd, ...args) => PHASE === 'fsync' && fd === parentFd
  ? lstat(SUBSTITUTE, ...args) : fstat(fd, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("PHASE", json.dumps(phase)).replace("TARGET", json.dumps(str(self.output)))
                     .replace("PARENT", json.dumps(str(parent))).replace("SUBSTITUTE", json.dumps(str(substitute))))
                refused = self.run_scanner(preload=preload)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("report_directory_changed", refused.stderr)
                self.assertEqual(self.output.exists(), phase == "fsync")
                self.assertFalse((self.output / "latest.json").exists())
        self.assertEqual(self.calls_made(), [])

    def test_canary_rejects_equal_file_identities_across_report_directories(self):
        self.output = self.output.resolve()
        self.output.mkdir()
        reserved = self.output / "history.jsonl"
        reserved.write_text("previous")
        scheduled = self.root.resolve() / ".merglbot" / "codeql-conflict" / "history.jsonl"
        preload = self.root / "file-identity.cjs"
        preload.write_text("""
const fs = require('node:fs');
const stat = fs.statSync;
fs.statSync = (path, ...args) => stat(path === SCHEDULED ? LOCAL : path, ...args);
require('node:module').syncBuiltinESMExports();
""".replace("SCHEDULED", json.dumps(str(scheduled))).replace("LOCAL", json.dumps(str(reserved))))
        refused = self.run_scanner(preload=preload)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("output_must_be_isolated", refused.stderr)
        self.assertEqual(reserved.read_text(), "previous")
        self.assertEqual(self.calls_made(), [])

    def test_publisher_checks_open_history_identity_before_writing(self):
        self.output.mkdir()
        local = self.output / "history.jsonl"
        local.write_text("")
        scheduled = self.root.resolve() / ".merglbot" / "codeql-conflict"
        scheduled.mkdir(parents=True)
        scheduled_history = scheduled / "history.jsonl"
        scheduled_history.write_text("previous")
        preload = self.root / "history-descriptor.rb"
        preload.write_text("""
module HistoryDescriptorFixture
  def open(path, *args, &block)
    super(path == 'history.jsonl' && args.first & File::APPEND != 0 ? SCHEDULED : path, *args, &block)
  end
end
File.singleton_class.prepend(HistoryDescriptorFixture)
""".replace("SCHEDULED", json.dumps(str(scheduled_history))))
        args = [*self.publisher_command(self.output, preload),
                *self.scope_arguments(self.scope, scheduled)]
        refused = subprocess.run(args, cwd=self.output, input=self.report_input(self.report_time("first")),
                                 capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("output_must_be_isolated", refused.stderr)
        self.assertEqual(scheduled_history.read_text(), "previous")
        self.assertEqual(local.read_text(), "")
        self.assertFalse((self.output / ".report-journal").exists())

    def test_publisher_checks_scope_identity_against_report_files(self):
        for location in ("local", "scheduled"):
            with self.subTest(location=location):
                out = self.root / location
                scheduled = self.root / f"{location}-scheduled"
                out.mkdir()
                scheduled.mkdir()
                scope = (out if location == "local" else scheduled) / "history.jsonl"
                scope.write_bytes(b"untouched")
                args = [*self.publisher_command(out), *self.scope_arguments(scope, scheduled)]
                refused = subprocess.run(args, cwd=out, input=self.report_input(self.report_time("first")),
                                         capture_output=True, text=True, timeout=10, check=False)
                self.assertEqual((refused.returncode, refused.stdout), (1, ""))
                self.assertIn("installation_scope_report_alias", refused.stderr)
                self.assertEqual(scope.read_bytes(), b"untouched")
                self.assertFalse((out / ".report-journal").exists())

    def test_publisher_refuses_wrong_working_directory(self):
        self.output.mkdir()
        other = self.root / "other"
        other.mkdir()
        refused = subprocess.run(self.publisher_command(self.output), cwd=other,
                                 input=self.report_input(self.report_time("first")),
                                 capture_output=True, text=True, timeout=10, check=False)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""))
        self.assertIn("report_directory_changed", refused.stderr)
        self.assertEqual(list(other.iterdir()), [])
        self.assertEqual(list(self.output.iterdir()), [])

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
