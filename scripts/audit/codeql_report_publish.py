"""Publish a CodeQL conflict report crash-safely into a pinned output directory.

Called by codeql-conflict-scan.mjs as `python3 -I codeql_report_publish.py ...` with a JSON
object {"latest": <report text>, "history": <one history record without newline>} on stdin.

Every report write, create, rename and unlink, and the walk to the output directory, is relative
to a directory descriptor (dir_fd), so a redirect of the output path during publication cannot
move any of them into another directory. Only the identity checks of the installation scope and
of the scheduled directory stat a path.

Threat model: one writer per output directory (the launchd job runs one instance; the
installation canary uses a separate isolated directory); concurrent
history updates are still serialized by a kernel lock. The output directory is owned by this
user and not writable by others. Every ancestor, and the directory holding any symlink on the
path, is owned by this user or root and writable by others only when sticky.

Order: one history record is appended first, then latest.json is replaced atomically
(exclusive temporary file, fsync, rename, directory fsync). A reader sees the complete old or
the complete new latest.json. A final history line left incomplete by an interrupted run is
repaired before the next record: a complete record without its newline is terminated, an
incomplete fragment is cut off, so every line stays parseable.

Exit 0 when the report is durable; otherwise exit 1 with one error code on stderr.
"""

import argparse
import errno
import fcntl
import json
import os
import secrets
import stat
import sys
import time

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_SYMLINKS = 40


class PublishError(Exception):
    pass


def _shared(mode):
    return mode & (stat.S_IWGRP | stat.S_IWOTH)


def _check_ancestor(st):
    if st.st_uid not in (os.getuid(), 0):
        raise PublishError("output_path_not_private")
    if _shared(st.st_mode) and not st.st_mode & stat.S_ISVTX:
        raise PublishError("output_path_not_private")


def _check_output(st):
    if st.st_uid != os.getuid() or _shared(st.st_mode):
        raise PublishError("output_path_not_private")


def _fsync(fd):
    os.fsync(fd)


def _identity(st):
    return (st.st_dev, st.st_ino)


def open_output_directory(path, create=True, scheduled=None):
    """Walk the absolute path component by component and return a descriptor of the output.

    The walk keeps a stack of checked directory descriptors, so ".." in a symlink target steps
    back to an already checked directory. Missing components are created 0700 under their
    checked parent. A symlink component is followed only when it is owned by this user or root
    and lies in a checked directory. With `create=False` (the isolated canary) nothing is
    created, so no alias can create a directory anywhere. `scheduled` is the identity of the
    existing scheduled directory; the walk refuses to enter it.
    """
    if not os.path.isabs(path):
        raise PublishError("output_path_not_absolute")
    pending = [part for part in path.split("/") if part not in ("", ".")]
    if ".." in pending or not pending:
        raise PublishError("output_path_not_normalized")
    stack = [os.open("/", DIR_FLAGS)]
    hops = 0
    try:
        _check_ancestor(os.fstat(stack[-1]))
        while pending:
            name = pending.pop(0)
            fd = stack[-1]
            if name == "..":
                if len(stack) > 1:
                    os.close(stack.pop())
                continue
            try:
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise PublishError("output_directory_missing")
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                    _fsync(fd)
                except FileExistsError:
                    # Another run created it first; it is reopened and checked like any other.
                    pass
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
            except OSError as error:
                if error.errno not in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                    raise
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISLNK(entry.st_mode):
                    raise PublishError("output_path_not_directory")
                hops += 1
                if hops > MAX_SYMLINKS or entry.st_uid not in (os.getuid(), 0):
                    raise PublishError("output_path_symlink_denied")
                target = os.readlink(name, dir_fd=fd)
                if target.startswith("/"):
                    while len(stack) > 1:
                        os.close(stack.pop())
                pending = [part for part in target.split("/") if part not in ("", ".")] + pending
                continue
            stack.append(child)
            st = os.fstat(child)
            if scheduled is not None and _identity(st) == scheduled:
                raise PublishError("output_must_be_isolated")
            if pending:
                _check_ancestor(st)
            else:
                _check_output(st)
        fd = stack.pop()
        try:
            # A final symlink may end on a directory checked only as an ancestor (for example "/").
            _check_output(os.fstat(fd))
            if scheduled is not None and _identity(os.fstat(fd)) == scheduled:
                raise PublishError("output_must_be_isolated")
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        for fd in stack:
            os.close(fd)


def _entry(dir_fd, name):
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def check_report_names(dir_fd, scope):
    """Refuse symlinked report names and a scope that is one of the report files."""
    for name in ("latest.json", "history.jsonl"):
        entry = _entry(dir_fd, name)
        if entry is None:
            continue
        if stat.S_ISLNK(entry.st_mode):
            raise PublishError("output_file_symlink_denied")
        if scope is not None and (entry.st_dev, entry.st_ino) == (scope.st_dev, scope.st_ino):
            raise PublishError("output_aliases_installation_scope")


BLOCK = 1 << 16


def _pread_exact(fd, length, offset):
    """Read exactly `length` bytes; a short read fails rather than truncating history."""
    chunks = []
    while length:
        chunk = os.pread(fd, length, offset)
        if not chunk:
            raise PublishError("history_short_read")
        chunks.append(chunk)
        length -= len(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _repair_history_tail(fd, size):
    """Return the prefix this record needs after an interrupted earlier append.

    The start of the last line is searched backwards block by block, without a length limit.
    A complete record without its newline is kept and terminated; an incomplete fragment is
    cut off, so every line of the history parses.
    """
    if not size or _pread_exact(fd, 1, size - 1) == b"\n":
        return b""
    end = size
    start = size
    while start > 0:
        block_start = max(0, start - BLOCK)
        block = _pread_exact(fd, start - block_start, block_start)
        cut = block.rfind(b"\n")
        if cut >= 0:
            start = block_start + cut + 1
            break
        start = block_start
    fragment = _pread_exact(fd, end - start, start)
    try:
        json.loads(fragment)
        return b"\n"
    except ValueError:
        os.ftruncate(fd, start)
        return b""


def _lock(fd, timeout=5.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() > deadline:
                raise PublishError("history_locked")
            time.sleep(0.05)


def open_history(dir_fd):
    """Open and lock the history. The caller holds the lock until latest.json is replaced."""
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open("history.jsonl", flags, 0o600, dir_fd=dir_fd)
    try:
        history = os.fstat(fd)
        if not stat.S_ISREG(history.st_mode):
            raise PublishError("history_not_regular_file")
        # A second name (for example the scheduled history or latest.json) is never written.
        if history.st_nlink != 1:
            raise PublishError("history_has_other_links")
        # One exclusive kernel lock covers tail repair, the append and the replacement of
        # latest.json, so concurrent runs publish history and latest.json in the same order.
        _lock(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def append_history(dir_fd, fd, record):
    history = os.fstat(fd)
    # The publisher keeps the history private, also when an older scanner created it.
    os.fchmod(fd, 0o600)
    prefix = _repair_history_tail(fd, history.st_size)
    data = prefix + record.encode() + b"\n"
    # One append: a short write is a failed publication, never a continued write.
    if os.write(fd, data) != len(data):
        raise PublishError("short_write")
    _fsync(fd)
    _fsync(dir_fd)


def replace_latest(dir_fd, text):
    name = ".latest.json.%d.%s.tmp" % (os.getpid(), secrets.token_hex(8))
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    pending = True
    try:
        try:
            data = text.encode()
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise PublishError("short_write")
                view = view[written:]
            _fsync(fd)
        finally:
            os.close(fd)
        os.rename(name, "latest.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        pending = False
    finally:
        if pending:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass
    _fsync(dir_fd)


def publish(output_dir, latest, history, scope_file=None, scheduled_dir=None):
    scope = None
    if scope_file:
        # An unavailable scope already makes the scan an ERROR run. Publication is refused before
        # anything is created, so no path that the scope may later occupy is ever written.
        try:
            scope = os.stat(scope_file)
        except FileNotFoundError:
            raise PublishError("installation_scope_missing")
    isolated = scheduled_dir is not None
    dir_fd = open_isolated_output(output_dir, scheduled_dir) if isolated else open_output_directory(output_dir)
    try:
        check_report_names(dir_fd, scope)
        if latest is None:
            return
        history_fd = open_history(dir_fd)
        try:
            append_history(dir_fd, history_fd, history)
            replace_latest(dir_fd, latest)
        finally:
            os.close(history_fd)
    finally:
        os.close(dir_fd)


def open_isolated_output(output_dir, scheduled_dir):
    """Open an existing canary output that is not the scheduled directory or inside it.

    Nothing is created. When the scheduled directory does not exist, no existing directory
    can be it or lie inside it; when it exists, the walk refuses to enter it by identity.
    """
    try:
        scheduled = _identity(os.stat(scheduled_dir))
    except FileNotFoundError:
        scheduled = None
    return open_output_directory(output_dir, create=False, scheduled=scheduled)


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--installation-scope")
    parser.add_argument("--scheduled-dir", help="refuse publishing into this directory (isolated mode)")
    parser.add_argument("--check", action="store_true", help="only validate the output, read no stdin")
    args = parser.parse_args(argv)
    try:
        if args.check:
            publish(args.output_dir, None, None, args.installation_scope, args.scheduled_dir)
            return 0
        payload = json.load(stdin if stdin is not None else sys.stdin)
        if (not isinstance(payload, dict) or not isinstance(payload.get("latest"), str)
                or not isinstance(payload.get("history"), str) or "\n" in payload["history"]):
            raise PublishError("invalid_payload")
        # Both texts must be JSON objects, so no publication can store an unreadable report.
        if not (isinstance(json.loads(payload["latest"]), dict)
                and isinstance(json.loads(payload["history"]), dict)):
            raise PublishError("invalid_payload")
        publish(args.output_dir, payload["latest"], payload["history"],
                args.installation_scope, args.scheduled_dir)
    except (PublishError, OSError, ValueError) as error:
        code = str(error) if isinstance(error, PublishError) else type(error).__name__
        print(code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
