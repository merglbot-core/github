"""Publish a CodeQL conflict report crash-safely into a pinned output directory.

Called by codeql-conflict-scan.mjs as `python3 -I codeql_report_publish.py ...` with a JSON
object {"latest": <report text>, "history": <one history record without newline>} on stdin.

The output directory is created like `mkdir -p` on main and pinned with one kernel path
resolution. From then on every report write, create, rename and unlink is relative to that
directory descriptor (dir_fd), so a redirect of the output path during publication cannot move
any of them into another directory. Only the identity check of the installation scope stats a
path.

Threat model: one writer per output directory (the launchd job runs one instance; the
installation canary uses a separate output, whose isolation from the scheduled directory the
scanner checks as on main); concurrent publications are still serialized by a kernel lock. The
pinned output directory is owned by this user and not writable by others.

Order: one history record is appended first, then latest.json is replaced atomically
(exclusive temporary file, fsync, rename, directory fsync). A reader sees the complete old or
the complete new latest.json. A final history line left incomplete by an interrupted run is
repaired before the next record: a complete record without its newline is terminated, an
incomplete fragment is cut off, so every line stays parseable.

Exit 0 when the report is durable; otherwise exit 1 with one error code on stderr.
"""

import argparse
import fcntl
import json
import os
import secrets
import stat
import sys
import time



class PublishError(Exception):
    pass


def _reject_constant(name):
    # NaN and the infinities are not JSON; a JavaScript reader could not parse them.
    raise ValueError(name)


def _loads(text):
    return json.loads(text, parse_constant=_reject_constant)


def _check_output(st):
    """The pinned output belongs to this user and is not writable by group or others."""
    if st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise PublishError("output_path_not_private")


def _fsync(fd):
    os.fsync(fd)


def _sync_ancestors(path):
    """Sync every directory from the output's parent up to "/".

    Done on every run, so the names of directories created by an earlier interrupted run are
    made durable before this run reports success.
    """
    directory = os.path.dirname(os.path.realpath(path))
    while True:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _fsync(fd)
        finally:
            os.close(fd)
        parent = os.path.dirname(directory)
        if parent == directory:
            return
        directory = parent


def open_output_directory(path):
    """Create the output like `mkdir -p` on main and pin it with one kernel path resolution.

    Resolution, symlinks and path limits are the kernel's, as on main. The output must be
    readable as well as writable by its owner, because the directory itself is synced. From the
    pinned descriptor on, every report operation is relative to it, so a later redirect of the
    path cannot move any write.
    """
    path = os.path.abspath(path)
    os.makedirs(path, 0o700, exist_ok=True)
    _sync_ancestors(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _check_output(os.fstat(fd))
    except BaseException:
        os.close(fd)
        raise
    return fd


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
        # A FIFO, socket or directory under a report name is never replaced or appended to.
        if not stat.S_ISREG(entry.st_mode):
            raise PublishError("output_file_not_regular")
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
        _loads(fragment)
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


def publish(output_dir, latest, history, scope_file=None):
    scope = None
    if scope_file:
        try:
            scope = os.stat(scope_file)
        except FileNotFoundError:
            # The scan is an ERROR run, which is published as on main, unless the missing scope
            # path is the output, lies inside it or above it, so publication could create it.
            missing = os.path.realpath(scope_file)
            output = os.path.realpath(output_dir)
            if missing == output or missing.startswith(output + "/") or output.startswith(missing + "/"):
                raise PublishError("output_aliases_installation_scope")
    dir_fd = open_output_directory(output_dir)
    try:
        check_report_names(dir_fd, scope)
        history_fd = open_history(dir_fd)
        try:
            append_history(dir_fd, history_fd, history)
            replace_latest(dir_fd, latest)
        finally:
            os.close(history_fd)
    finally:
        os.close(dir_fd)


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--installation-scope")
    args = parser.parse_args(argv)
    try:
        payload = _loads((stdin if stdin is not None else sys.stdin).read())
        if (not isinstance(payload, dict) or not isinstance(payload.get("latest"), str)
                or not isinstance(payload.get("history"), str) or "\n" in payload["history"]):
            raise PublishError("invalid_payload")
        # Both texts must be JSON objects, so no publication can store an unreadable report.
        if not (isinstance(_loads(payload["latest"]), dict)
                and isinstance(_loads(payload["history"]), dict)):
            raise PublishError("invalid_payload")
        publish(args.output_dir, payload["latest"], payload["history"], args.installation_scope)
    except (PublishError, OSError, ValueError) as error:
        code = str(error) if isinstance(error, PublishError) else type(error).__name__
        print(code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
