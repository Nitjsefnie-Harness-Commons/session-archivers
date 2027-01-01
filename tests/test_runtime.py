"""Host-side scaffolding: the logger, the lock, retention, the local sweeps.

They are one implementation, so this suite tests them once — against
`runtime`, not through whichever archiver happened to import it.

Nothing here touches the network or the machine's own ~/.claude, ~/.kimi or
~/.codex tree: every path handed to the code under test is inside the temp
directory `tmp` supplies.
"""
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import _util

_RUNTIME = _util.load_package_module("runtime")


def _write(path, data="x", days_old=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    if days_old is not None:
        old = time.time() - days_old * 86400
        os.utime(path, (old, old))
    return path


def _age(path, days):
    old = time.time() - days * 86400
    os.utime(path, (old, old))


# --- the logger --------------------------------------------------------------

def test_a_log_line_reaches_both_stdout_and_the_file(tmp):
    """stdout is what cron mails; the file is what you read afterwards."""
    path = Path(tmp) / "archive.log"
    log = _RUNTIME.Logger(path)
    log("first")
    log("second")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].endswith(" first")
    assert lines[1].endswith(" second")


def test_each_log_line_carries_a_timestamp(tmp):
    """A log with no time on it cannot answer 'what did the 04:00 run do'."""
    path = Path(tmp) / "archive.log"
    _RUNTIME.Logger(path)("hello")
    line = path.read_text(encoding="utf-8").strip()
    stamp, _, message = line.partition(" ")
    assert message == "hello"
    time.strptime(stamp, "%Y-%m-%dT%H:%M:%S")


def test_a_log_is_appended_to_until_8_mib_then_replaces_its_dot_1(tmp):
    """Short of 8 MiB a log takes the line; at it, it replaces `<log>.1`."""
    path, cap = _write(Path(tmp) / "archive.log", ""), 8 * 1024 * 1024
    rotated = _write(Path(tmp) / "archive.log.1", "older generation\n")
    os.truncate(path, cap - 1)
    _RUNTIME.Logger(path)("under the cap")
    assert path.stat().st_size > cap, "the log was truncated, not appended to"
    assert rotated.read_text(encoding="utf-8") == "older generation\n"
    os.truncate(path, cap)
    _RUNTIME.Logger(path)("at the cap")
    assert rotated.stat().st_size == cap
    assert path.read_text(encoding="utf-8")[len(_RUNTIME.stamp()):] == " at the cap\n"


def test_an_unwritable_log_does_not_stop_the_run(tmp):
    """These run from cron; a bad log path must not cost the archive, and a
    full log that cannot rotate (its `.1` a directory) still takes the line."""
    log = _RUNTIME.Logger(Path(tmp) / "no-such-dir" / "archive.log")
    log("still archiving")  # must not raise
    full = _write(Path(tmp) / "archive.log", "")
    (Path(tmp) / "archive.log.1").mkdir()
    os.truncate(full, 8 * 1024 * 1024)
    _RUNTIME.Logger(full)("still logged")
    assert full.stat().st_size > 8 * 1024 * 1024


def test_two_archivers_get_two_separate_logs(tmp):
    """The path is per instance -- a module global holding it is the shape
    that let a test append to a production log."""
    first = _RUNTIME.Logger(Path(tmp) / "a.log")
    second = _RUNTIME.Logger(Path(tmp) / "b.log")
    first("only a")
    second("only b")
    assert "only a" in (Path(tmp) / "a.log").read_text(encoding="utf-8")
    assert "only b" not in (Path(tmp) / "a.log").read_text(encoding="utf-8")


# --- the single-instance lock ------------------------------------------------

def test_acquire_lock_is_exclusive(tmp):
    """Two archivers on one machine must not upload concurrently."""
    lock = Path(tmp) / "archiver.lock"
    first = _RUNTIME.acquire_lock(lock)
    if first is None:
        _util.skip("advisory locking unavailable on this platform")
    try:
        assert _RUNTIME.acquire_lock(lock) is None, \
            "a second holder acquired the same lock"
    finally:
        first.close()


def test_the_lock_is_released_when_the_handle_closes(tmp):
    """The next hourly run has to be able to take it."""
    lock = Path(tmp) / "archiver.lock"
    first = _RUNTIME.acquire_lock(lock)
    if first is None:
        _util.skip("advisory locking unavailable on this platform")
    first.close()
    second = _RUNTIME.acquire_lock(lock)
    assert second is not None, "the lock outlived its handle"
    second.close()


def test_acquire_lock_creates_the_directory_it_needs(tmp):
    """First run on a fresh machine: ~/.kimi-code does not exist yet."""
    lock = Path(tmp) / "brand" / "new" / "archiver.lock"
    handle = _RUNTIME.acquire_lock(lock)
    if handle is None:
        _util.skip("advisory locking unavailable on this platform")
    try:
        assert lock.is_file()
    finally:
        handle.close()


def test_the_lockfile_is_never_empty(tmp):
    """Windows cannot lock a byte range of a zero-length file."""
    lock = Path(tmp) / "archiver.lock"
    handle = _RUNTIME.acquire_lock(lock)
    if handle is None:
        _util.skip("advisory locking unavailable on this platform")
    try:
        assert lock.stat().st_size >= 1
    finally:
        handle.close()


# --- the retention predicate and the local-delete decision --------------------

def _holding(*held):
    """A store holding exactly the (file, key) and (dir, prefix) pairs given."""
    return SimpleNamespace(holds=lambda *pair: pair in held,
                           holds_dir=lambda *pair: pair in held)


def test_may_delete_needs_a_stale_age_reference_and_all_of_it_held(tmp):  # pylint: disable=too-many-locals
    """Each row differs from a deletable one in one limb. A stale path kept is
    logged with the walk's own reason, whatever is held, else as not verified
    when a store lacks any of it; a fresh or vanished age reference keeps a
    stale path silently."""
    root = Path(tmp)
    wire, fresh = _write(root / "wire.jsonl", days_old=10), _write(root / "new.jsonl")
    file, tree = (wire, "k/wire.jsonl"), (root / "blobs", "k/blobs")
    both, none = _holding(file, tree), _holding()
    twin, unheld = "its .zst twin is still on disk", "not verified in the bucket"
    for row, path, age, stores, why, deleted, logged in (
            ("deletable", root, wire, [both, both], None, True, None),
            ("its own age when it names none", wire, None, [both], None, True, None),
            ("fresh age reference", wire, fresh, [both], None, False, None),
            ("age reference gone", wire, root / "gone", [both], None, False, None),
            ("a file not held", root, wire, [_holding(tree)], None, False, unheld),
            ("a tree not held", root, wire, [_holding(file)], None, False, unheld),
            ("second store not held", root, wire, [both, none], None, False, unheld),
            ("the walk's reason", root, wire, [both], twin, False, twin),
            ("the walk's reason, none held", root, wire, [none], twin, False, twin)):
        said = []
        assert _RUNTIME.may_delete(
            path, time.time() - 3 * 86400, iter(stores), said.append, age=age,
            files=[file], trees=[tree], kept_because=why) is deleted, row
        assert said == ([] if logged is None else [f"  kept, {logged}: {path}"]), row


def test_process_runs_tells_a_reused_pid_from_the_process_recorded():
    """A crashed session's record outlives it, and its pid goes to another."""
    me = os.getpid()
    assert _RUNTIME.process_runs(me) and not _RUNTIME.process_runs(2**31 - 2)
    assert not any(_RUNTIME.process_runs(pid) for pid in (None, "1", 0, -1))
    if sys.platform == "linux":
        started = Path(f"/proc/{me}/stat").read_text(encoding="utf-8").rpartition(")")[2].split()[19]
        assert _RUNTIME.process_runs(me, started) and not _RUNTIME.process_runs(me, "1")


# --- the local sweeps ---------------------------------------------------------

def test_sweep_files_removes_only_the_stale_files_directly_under_it(tmp):
    """It sweeps files; a directory here is somebody else's business."""
    root = Path(tmp) / "debug"
    stale = _write(root / "old.log", days_old=10)
    fresh = _write(root / "new.log")
    nested = _write(root / "sub" / "keep.log", days_old=10)
    _RUNTIME.sweep_files(root, time.time() - 3 * 86400, False, print)
    assert not stale.exists()
    assert fresh.exists() and nested.exists()


def test_sweep_files_dry_run_only_reports(tmp):
    root = Path(tmp) / "debug"
    stale = _write(root / "old.log", days_old=10)
    said = []
    _RUNTIME.sweep_files(root, time.time() - 3 * 86400, True, said.append)
    assert stale.exists()
    assert said == [f"  DRY rm {stale}"]


def test_sweep_dirs_removes_stale_directories_whole_and_no_loose_file(tmp):
    root = Path(tmp) / "file-history"
    stale = root / "session-1"
    _write(stale / "a.txt")
    _age(stale, 10)
    fresh = root / "session-2"
    _write(fresh / "a.txt")
    loose = _write(root / "stray.txt", days_old=10)
    _RUNTIME.sweep_dirs(root, time.time() - 3 * 86400, False, print)
    assert not stale.exists()
    assert fresh.exists() and loose.exists()


def test_sweep_dirs_dry_run_only_reports(tmp):
    root = Path(tmp) / "file-history"
    stale = root / "session-1"
    _write(stale / "a.txt")
    _age(stale, 10)
    said = []
    _RUNTIME.sweep_dirs(root, time.time() - 3 * 86400, True, said.append)
    assert stale.exists()
    assert said == [f"  DRY rmtree {stale}"]


def test_sweeping_a_directory_that_does_not_exist_is_not_an_error(tmp):
    """A machine that never wrote telemetry has no telemetry directory."""
    absent = Path(tmp) / "absent"
    _RUNTIME.sweep_files(absent, time.time(), False, print)
    _RUNTIME.sweep_dirs(absent, time.time(), False, print)


# --- stream reconfiguration ---------------------------------------------------

def test_reconfigure_streams_tolerates_a_stream_without_it(tmp):
    """A redirected or piped stream may genuinely have no reconfigure()."""
    saved = sys.stdout
    try:
        sys.stdout = object()  # type: ignore[assignment]
        _RUNTIME.reconfigure_streams()  # must not raise
    finally:
        sys.stdout = saved
