import importlib.util
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE = Path(__file__).resolve().parents[1] / "scripts/audit/codeql_report_publish.py"
spec = importlib.util.spec_from_file_location("codeql_report_publish", MODULE)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)


class ReportPublishTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.temp.name))
        self.out = self.root / "out"

    def tearDown(self):
        for path in self.root.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                os.chmod(path, 0o700)
        self.temp.cleanup()

    def publish(self, latest="{}\n", history='{"at":"x"}', **kwargs):
        publisher.publish(str(self.out), latest, history, **kwargs)

    def names(self, directory=None):
        return sorted(p.name for p in (directory or self.out).iterdir())

    def test_publishes_history_then_latest_with_private_modes(self):
        previous = os.umask(0o002)
        try:
            self.publish('{"n": 1}\n', '{"n":1}')
            self.publish('{"n": 2}\n', '{"n":2}')
        finally:
            os.umask(previous)
        self.assertEqual(self.names(), ["history.jsonl", "latest.json"])
        self.assertEqual((self.out / "latest.json").read_text(), '{"n": 2}\n')
        self.assertEqual((self.out / "history.jsonl").read_text(), '{"n":1}\n{"n":2}\n')
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.out / "latest.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.out / "history.jsonl").stat().st_mode), 0o600)

    def test_history_from_an_older_scanner_becomes_private(self):
        self.out.mkdir(mode=0o700)
        (self.out / "history.jsonl").write_text('{"n":0}\n')
        os.chmod(self.out / "history.jsonl", 0o644)
        self.publish()
        self.assertEqual(stat.S_IMODE((self.out / "history.jsonl").stat().st_mode), 0o600)

    def test_incomplete_history_fragment_is_cut_off(self):
        self.out.mkdir(mode=0o700)
        (self.out / "history.jsonl").write_bytes(b'{"at":"old"}\n{"at":"torn')
        self.publish(history='{"at":"next"}')
        self.assertEqual((self.out / "history.jsonl").read_bytes(), b'{"at":"old"}\n{"at":"next"}\n')

    def test_complete_record_without_newline_is_kept(self):
        self.out.mkdir(mode=0o700)
        (self.out / "history.jsonl").write_bytes(b'{"at":"old"}')
        self.publish(history='{"at":"next"}')
        lines = (self.out / "history.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["at"] for line in lines], ["old", "next"])

    def test_long_last_line_is_repaired_without_a_length_limit(self):
        self.out.mkdir(mode=0o700)
        long_record = json.dumps({"conflicts": ["org/repo-%d" % i for i in range(60000)]}).encode()
        self.assertGreater(len(long_record), 3 * publisher.BLOCK)
        for tail, expected in ((long_record, 3), (long_record[:-5], 2)):
            with self.subTest(complete=tail == long_record):
                (self.out / "history.jsonl").write_bytes(b'{"n":1}\n' + long_record + b"\n" + tail)
                self.publish(history='{"n":2}')
                lines = (self.out / "history.jsonl").read_bytes().split(b"\n")
                self.assertEqual(lines[-1], b"")
                self.assertEqual(len(lines) - 1, expected + 1)
                for line in lines[:-1]:
                    json.loads(line)

    def test_short_reads_during_tail_repair_keep_intact_history(self):
        self.out.mkdir(mode=0o700)
        record = json.dumps({"conflicts": ["org/repo-%d" % i for i in range(20000)]}).encode()
        # No prefix of a short read may itself be valid JSON.
        original = b'{"n": 1, "padding": "xxxxxxxxxxxxxxxx"}\n' + record
        (self.out / "history.jsonl").write_bytes(original)
        real_pread = os.pread

        def short(fd, length, offset):
            # Return at most 7 bytes per call, as a short read may.
            return real_pread(fd, min(length, 7), offset)
        with mock.patch.object(publisher.os, "pread", short):
            self.publish(history='{"n":2}')
        self.assertEqual((self.out / "history.jsonl").read_bytes(), original + b'\n{"n":2}\n')

    def test_final_symlink_to_dot_in_a_shared_sticky_directory_is_refused(self):
        # "link" -> "." resolves to the shared sticky directory itself, which is not private.
        sticky = self.root / "sticky"
        sticky.mkdir()
        (sticky / "link").symlink_to(".")
        os.chmod(sticky, 0o1777)
        self.out = sticky / "link"
        with self.assertRaisesRegex(publisher.PublishError, "output_path_not_private"):
            self.publish()
        self.assertEqual(self.names(sticky), ["link"])

    def assert_failure_keeps_previous(self, code=None, **patches):
        self.publish("old\n", '{"n":1}')
        history = (self.out / "history.jsonl").read_bytes()
        with mock.patch.multiple(publisher.os, **patches):
            with self.assertRaises((publisher.PublishError, OSError)) as raised:
                self.publish("new\n", '{"n":2}')
        if code:
            self.assertEqual(str(raised.exception), code)
        self.assertEqual((self.out / "latest.json").read_text(), "old\n")
        self.assertEqual(self.names(), ["history.jsonl", "latest.json"])
        return history

    def test_failed_rename_keeps_previous_latest_and_removes_temporary(self):
        self.assert_failure_keeps_previous(rename=mock.Mock(side_effect=OSError(5, "EIO")))
        self.assertEqual(len((self.out / "history.jsonl").read_text().splitlines()), 2)

    def test_failed_temporary_write_removes_temporary(self):
        real_write, real_open, real_close = os.write, os.open, os.close
        temporary = set()

        def opener(name, flags, *args, **kwargs):
            fd = real_open(name, flags, *args, **kwargs)
            if str(name).endswith(".tmp"):
                temporary.add(fd)
            return fd

        def closer(fd):
            temporary.discard(fd)
            return real_close(fd)

        def writer(fd, data):
            return 0 if fd in temporary else real_write(fd, data)
        self.assert_failure_keeps_previous("short_write", open=opener, write=writer, close=closer)

    def test_short_history_write_fails_before_latest(self):
        real_write, real_open, real_close = os.write, os.open, os.close
        history = set()

        def opener(name, flags, *args, **kwargs):
            fd = real_open(name, flags, *args, **kwargs)
            if name == "history.jsonl":
                history.add(fd)
            return fd

        def closer(fd):
            # Descriptor numbers are reused; only the open history descriptor is short.
            history.discard(fd)
            return real_close(fd)

        def writer(fd, data):
            return real_write(fd, bytes(data)[: len(data) // 2]) if fd in history else real_write(fd, data)
        self.assert_failure_keeps_previous("short_write", open=opener, write=writer, close=closer)
        self.assertFalse((self.out / "history.jsonl").read_bytes().endswith(b"\n"))
        # The next run cuts the fragment off, so every line parses again.
        self.publish("newer\n", '{"n":3}')
        lines = (self.out / "history.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["n"] for line in lines], [1, 3])

    def test_failed_history_open_leaves_both_files(self):
        real_open = os.open

        def opener(name, flags, *args, **kwargs):
            if name == "history.jsonl":
                raise OSError(28, "ENOSPC")
            return real_open(name, flags, *args, **kwargs)
        history = self.assert_failure_keeps_previous(open=opener)
        self.assertEqual((self.out / "history.jsonl").read_bytes(), history)

    def test_symlinked_report_names_are_refused_in_every_mode(self):
        for name in ("latest.json", "history.jsonl"):
            with self.subTest(name=name):
                for entry in self.out.iterdir() if self.out.exists() else []:
                    entry.unlink()
                self.out.mkdir(mode=0o700, exist_ok=True)
                target = self.root / "target"
                target.write_text("sentinel")
                (self.out / name).symlink_to(target)
                with self.assertRaisesRegex(publisher.PublishError, "output_file_symlink_denied"):
                    self.publish()
                self.assertEqual(target.read_text(), "sentinel")

    def test_history_with_another_link_or_special_file_is_refused(self):
        other = self.root / "scheduled-history.jsonl"
        other.write_text("sentinel\n")
        self.out.mkdir(mode=0o700)
        os.link(other, self.out / "history.jsonl")
        with self.assertRaisesRegex(publisher.PublishError, "history_has_other_links"):
            self.publish()
        self.assertEqual(other.read_text(), "sentinel\n")
        (self.out / "history.jsonl").unlink()
        os.mkfifo(self.out / "history.jsonl")
        # The name check refuses it first; the open check still holds when the name is swapped
        # after that check.
        with mock.patch.object(publisher, "check_report_names", lambda dir_fd, scope: None):
            with self.assertRaisesRegex(publisher.PublishError, "history_not_regular_file"):
                self.publish()
        self.assertFalse((self.out / "latest.json").exists())

    def test_scope_aliasing_a_report_file_is_refused(self):
        self.out.mkdir(mode=0o700)
        scope = self.out / "history.jsonl"
        scope.write_text('{"version":1}')
        with self.assertRaisesRegex(publisher.PublishError, "output_aliases_installation_scope"):
            self.publish(scope_file=str(scope))
        self.assertEqual(scope.read_text(), '{"version":1}')

    def test_missing_scope_outside_the_output_still_publishes(self):
        self.publish(scope_file=str(self.root / "approved.json"))
        self.assertEqual(self.names(), ["history.jsonl", "latest.json"])

    def test_missing_scope_that_publication_could_create_is_refused(self):
        for scope in (self.out, self.out / "latest.json", self.out / "history.jsonl", self.out / "x" / "y"):
            with self.subTest(scope=str(scope.relative_to(self.root))):
                with self.assertRaisesRegex(publisher.PublishError, "output_aliases_installation_scope"):
                    self.publish(scope_file=str(scope))
                self.assertFalse(self.out.exists())
        self.out = self.root / "a" / "b"
        with self.assertRaisesRegex(publisher.PublishError, "output_aliases_installation_scope"):
            self.publish(scope_file=str(self.root / "a"))
        self.assertFalse((self.root / "a").exists())

    def test_output_writable_by_others_is_refused(self):
        self.out.mkdir()
        os.chmod(self.out, 0o777)
        with self.assertRaisesRegex(publisher.PublishError, "output_path_not_private"):
            self.publish()
        self.assertEqual(self.names(), [])

    def test_sticky_shared_ancestor_is_accepted(self):
        shared = self.root / "sticky"
        shared.mkdir()
        os.chmod(shared, 0o1777)
        self.out = shared / "out"
        self.publish()
        self.assertTrue((self.out / "latest.json").exists())

    def test_private_symlink_component_is_followed(self):
        real = self.root / "real"
        real.mkdir(mode=0o700)
        (self.root / "link").symlink_to(real)
        self.out = self.root / "link" / "out"
        self.publish()
        self.assertTrue((real / "out" / "latest.json").exists())

    def test_redirect_after_pinning_cannot_move_any_write(self):
        scheduled = self.root / "scheduled"
        scheduled.mkdir(mode=0o700)
        (scheduled / "latest.json").write_text("sentinel")
        (scheduled / "history.jsonl").write_text("sentinel\n")
        before = {p.name: p.read_bytes() for p in scheduled.iterdir()}
        moved = self.root / "moved"
        original = publisher.check_report_names

        def redirect(dir_fd, scope):
            # Runs after the directory is pinned and before any report write.
            os.rename(self.out, moved)
            os.symlink(scheduled, self.out)
            return original(dir_fd, scope)
        with mock.patch.object(publisher, "check_report_names", redirect):
            self.publish("new\n", '{"n":1}')
        self.assertEqual({p.name: p.read_bytes() for p in scheduled.iterdir()}, before)
        self.assertEqual((moved / "latest.json").read_text(), "new\n")

    def test_concurrent_tail_repair_waits_for_the_history_lock(self):
        import fcntl
        self.out.mkdir(mode=0o700)
        history = self.out / "history.jsonl"
        history.write_bytes(b'{"n":1}\n{"n":')
        with history.open("rb") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with mock.patch.object(publisher.time, "monotonic", side_effect=[0.0, 10.0]):
                with self.assertRaisesRegex(publisher.PublishError, "history_locked"):
                    self.publish()
            self.assertEqual(history.read_bytes(), b'{"n":1}\n{"n":')
        self.publish(history='{"n":2}')
        self.assertEqual(history.read_bytes(), b'{"n":1}\n{"n":2}\n')

    def test_history_stays_locked_until_latest_is_renamed(self):
        import fcntl
        self.out.mkdir(mode=0o700)
        real_rename = publisher.os.rename
        seen = []

        def rename(src, dst, **kwargs):
            with (self.out / "history.jsonl").open("rb") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("unlocked")
                except BlockingIOError:
                    seen.append("locked")
            return real_rename(src, dst, **kwargs)
        with mock.patch.object(publisher.os, "rename", rename):
            self.publish()
        self.assertEqual(seen, ["locked"])

    def test_dangling_symlink_target_is_never_created(self):
        home = self.root / "home"
        home.mkdir(mode=0o700)
        scheduled = home / "scheduled"
        alias = self.root / "alias"
        alias.symlink_to(scheduled)
        for target in (alias, alias / "nested"):
            with self.subTest(target=target.name):
                self.out = target
                # As `mkdir -p` on main: a dangling link is an existing name, never created through.
                with self.assertRaises(OSError):
                    self.publish()
                self.assertEqual(self.names(home), [])

    def test_literal_components_after_a_symlink_are_created(self):
        real = self.root / "real"
        real.mkdir(mode=0o700)
        (self.root / "link").symlink_to(real)
        self.out = self.root / "link" / "new" / "out"
        self.publish()
        self.assertTrue((real / "new" / "out" / "latest.json").exists())

    def test_relative_symlink_with_parent_steps_is_followed(self):
        reports = self.root / "reports"
        reports.mkdir(mode=0o700)
        sub = self.root / "sub"
        sub.mkdir(mode=0o700)
        (sub / "link").symlink_to("../reports")
        self.out = sub / "link" / "out"
        self.publish()
        self.assertTrue((reports / "out" / "latest.json").exists())

    def test_non_regular_report_names_are_refused(self):
        for name in ("latest.json", "history.jsonl"):
            with self.subTest(name=name):
                shutil.rmtree(self.out, ignore_errors=True)
                self.out.mkdir(mode=0o700)
                os.mkfifo(self.out / name)
                with self.assertRaisesRegex(publisher.PublishError, "output_file_not_regular"):
                    self.publish()
                self.assertEqual(self.names(), [name])

    def test_ancestors_are_synced_also_after_an_interrupted_run(self):
        self.out = self.root / "a" / "b"
        with mock.patch.object(publisher, "_sync_ancestors", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.publish()
        self.assertTrue(self.out.is_dir())
        synced = []
        with mock.patch.object(publisher, "_fsync", side_effect=lambda fd: synced.append(os.fstat(fd).st_ino)):
            self.publish()
        for directory in (self.root, self.root / "a"):
            self.assertIn(directory.stat().st_ino, synced)

    def test_relative_output_is_resolved_from_the_working_directory(self):
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            publisher.publish("rel-out", "{}\n", "{}")
        finally:
            os.chdir(cwd)
        self.assertTrue((self.root / "rel-out" / "latest.json").exists())

    def test_cli_requires_json_objects(self):
        for payload in ({"latest": "x", "history": "{}"}, {"latest": "{}\n", "history": ""},
                        {"latest": "[]", "history": "{}"}):
            with self.subTest(payload=payload):
                stderr = io.StringIO()
                with mock.patch.object(publisher.sys, "stderr", stderr):
                    code = publisher.main(["--output-dir", str(self.out)], io.StringIO(json.dumps(payload)))
                self.assertEqual(code, 1)
                self.assertFalse(self.out.exists())

    def test_non_json_constants_are_refused(self):
        for payload in ('{"latest": "{\\"n\\": NaN}", "history": "{}"}',
                        '{"latest": "{}", "history": "{\\"n\\": Infinity}"}'):
            with self.subTest(payload=payload):
                stderr = io.StringIO()
                with mock.patch.object(publisher.sys, "stderr", stderr):
                    code = publisher.main(["--output-dir", str(self.out)], io.StringIO(payload))
                self.assertEqual(code, 1)
                self.assertFalse(self.out.exists())

    def test_tail_with_a_non_json_constant_is_cut_off(self):
        self.out.mkdir(mode=0o700)
        (self.out / "history.jsonl").write_bytes(b'{"n":1}\n{"n":NaN}')
        self.publish(history='{"n":2}')
        self.assertEqual((self.out / "history.jsonl").read_bytes(), b'{"n":1}\n{"n":2}\n')

    def test_cli_reports_one_error_code(self):
        self.out.mkdir()
        os.chmod(self.out, 0o777)
        stderr = io.StringIO()
        with mock.patch.object(publisher.sys, "stderr", stderr):
            code = publisher.main(["--output-dir", str(self.out)],
                                  io.StringIO(json.dumps({"latest": "{}\n", "history": "{}"})))
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue().strip(), "output_path_not_private")


if __name__ == "__main__":
    unittest.main()
