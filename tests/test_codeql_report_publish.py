import importlib.util
import io
import json
import os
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
        # After "link" -> "." no component remains and the descriptor is the sticky parent,
        # which was checked only as an ancestor.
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

    def test_missing_scope_refuses_publication_before_anything_is_created(self):
        for scope in (self.root / "approved.json", self.out / "latest.json"):
            with self.subTest(scope=scope.name):
                with self.assertRaisesRegex(publisher.PublishError, "installation_scope_missing"):
                    self.publish(scope_file=str(scope))
                self.assertFalse(self.out.exists())

    def test_output_writable_by_others_is_refused(self):
        self.out.mkdir()
        os.chmod(self.out, 0o777)
        with self.assertRaisesRegex(publisher.PublishError, "output_path_not_private"):
            self.publish()
        self.assertEqual(self.names(), [])

    def test_shared_ancestor_is_refused_before_anything_is_created(self):
        shared = self.root / "shared"
        shared.mkdir()
        os.chmod(shared, 0o777)
        self.out = shared / "nested" / "out"
        with self.assertRaisesRegex(publisher.PublishError, "output_path_not_private"):
            self.publish()
        self.assertEqual(self.names(shared), [])

    def test_sticky_shared_ancestor_is_accepted(self):
        shared = self.root / "sticky"
        shared.mkdir()
        os.chmod(shared, 0o1777)
        self.out = shared / "out"
        self.publish()
        self.assertTrue((self.out / "latest.json").exists())

    def test_private_symlink_component_is_followed(self):
        real = self.root / "real"
        (self.root / "link").symlink_to(real)
        self.out = self.root / "link" / "out"
        self.publish()
        self.assertTrue((real / "out" / "latest.json").exists())

    def test_symlink_component_in_a_shared_directory_is_refused(self):
        shared = self.root / "shared"
        shared.mkdir()
        (shared / "link").symlink_to(self.root)
        os.chmod(shared, 0o777)
        self.out = shared / "link" / "out"
        with self.assertRaisesRegex(publisher.PublishError, "output_path_not_private"):
            self.publish()
        self.assertFalse((self.root / "out").exists())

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

    def test_isolated_output_cannot_be_the_scheduled_directory(self):
        self.out.mkdir(mode=0o700)
        alias = self.root / "alias"
        alias.symlink_to(self.out)
        with self.assertRaisesRegex(publisher.PublishError, "output_must_be_isolated"):
            publisher.publish(str(alias), "{}\n", "{}", scheduled_dir=str(self.out))
        self.assertEqual(self.names(), [])

    def test_canary_cannot_enter_or_create_inside_the_scheduled_directory(self):
        scheduled = self.root / "scheduled"
        scheduled.mkdir(mode=0o700)
        for target in (scheduled / "latest.json", scheduled / "HISTORY.JSONL", scheduled / "deep" / "x"):
            with self.subTest(target=target.relative_to(self.root)):
                with self.assertRaisesRegex(publisher.PublishError, "output_must_be_isolated"):
                    publisher.publish(str(target), "{}\n", "{}", scheduled_dir=str(scheduled))
                self.assertEqual(self.names(scheduled), [])

    def test_canary_creates_nothing_and_cannot_reach_a_missing_scheduled_directory(self):
        home = self.root / "home"
        home.mkdir(mode=0o700)
        scheduled = home / "scheduled"
        alias = self.root / "alias"
        alias.symlink_to(scheduled)
        for target in (scheduled, scheduled / "out", alias, alias / "nested", self.root / "fresh"):
            with self.subTest(target=str(target.relative_to(self.root))):
                with self.assertRaisesRegex(publisher.PublishError, "output_directory_missing"):
                    publisher.publish(str(target), "{}\n", "{}", scheduled_dir=str(scheduled))
                self.assertEqual(self.names(home), [])
                self.assertFalse((self.root / "fresh").exists())

    def test_check_mode_validates_without_publishing(self):
        self.out.mkdir(mode=0o700)
        scheduled = self.root / "scheduled"
        code = publisher.main(["--check", "--output-dir", str(self.out), "--scheduled-dir", str(scheduled)],
                              io.StringIO("not json"))
        self.assertEqual(code, 0)
        self.assertEqual(self.names(), [])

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

    def test_history_stays_locked_until_latest_is_replaced(self):
        import fcntl
        self.out.mkdir(mode=0o700)
        real_replace = publisher.replace_latest
        seen = []

        def replace(dir_fd, text):
            with (self.out / "history.jsonl").open("rb") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("unlocked")
                except BlockingIOError:
                    seen.append("locked")
            return real_replace(dir_fd, text)
        with mock.patch.object(publisher, "replace_latest", replace):
            self.publish()
        self.assertEqual(seen, ["locked"])

    def test_directory_created_concurrently_is_reopened(self):
        real_mkdir = os.mkdir

        def racing(name, mode=0o777, *, dir_fd=None):
            real_mkdir(name, mode, dir_fd=dir_fd)
            raise FileExistsError(name)
        with mock.patch.object(publisher.os, "mkdir", racing):
            self.publish()
        self.assertTrue((self.out / "latest.json").exists())

    def test_relative_symlink_with_parent_steps_is_followed(self):
        reports = self.root / "reports"
        sub = self.root / "sub"
        sub.mkdir(mode=0o700)
        (sub / "link").symlink_to("../reports")
        self.out = sub / "link" / "out"
        self.publish()
        self.assertTrue((reports / "out" / "latest.json").exists())

    def test_cli_requires_json_objects(self):
        for payload in ({"latest": "x", "history": "{}"}, {"latest": "{}\n", "history": ""},
                        {"latest": "[]", "history": "{}"}):
            with self.subTest(payload=payload):
                stderr = io.StringIO()
                with mock.patch.object(publisher.sys, "stderr", stderr):
                    code = publisher.main(["--output-dir", str(self.out)], io.StringIO(json.dumps(payload)))
                self.assertEqual(code, 1)
                self.assertFalse(self.out.exists())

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
