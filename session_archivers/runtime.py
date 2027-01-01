"""Running as a scheduled job on a machine: logging, locking, retention.

Everything here is about the *host*, not the destination — where the log
line goes, how a second copy of the archiver is kept from starting, and what
counts as stale enough to delete: `may_delete` decides that for every walk,
asking the stores it is handed what they hold. `store.py` is the other half.

Split out of the three archivers, which each carried their own copy. That
duplication was load-bearing while they were standalone scripts copied onto a
machine one file at a time; they install as one package now, so the copies are
just three places for a fix to land in two of.

Stdlib only and OS-agnostic: these run from cron and Task Scheduler, where a
dependency is one more thing that can be missing at 3am, and the single-
instance lock has to work on both.
"""

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

from . import __version__

DAYS = 3
"""Default retention threshold, in days, for the delete gate."""

LOG_CAP = 8 * 1024 * 1024
"""Bytes at which a log moves to `<log>.1` before its next line."""


def stamp():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


class Logger:  # pylint: disable=too-few-public-methods
    """One archiver's log: every line to stdout AND to its own log file.

    stdout is what cron mails and what CI shows; the file is what you read
    afterwards to find out what the 04:00 run did. A callable rather than a
    module function because the path differs per archiver, and a module
    global holding it is exactly the shape that made a test append to a
    production log.
    """

    def __init__(self, path):
        self.path = Path(path)

    def __call__(self, msg):
        line = f'{stamp()} {msg}'
        print(line, flush=True)
        try:
            # Sized at the replace, narrowing the race in which a second
            # instance moves a fresh log over the full `.1`.
            if self.path.stat().st_size >= LOG_CAP:
                os.replace(self.path, f'{self.path}.1')
        except OSError:
            pass  # no log yet, or it will not move: append anyway
        try:
            with self.path.open('a', encoding='utf-8') as fh:
                fh.write(line + '\n')
        except OSError:
            # An unwritable log must not cost the archive run. There is
            # nowhere left to report this to except stdout, which already
            # has the line.
            pass


def _try_lock_handle(fh):
    if sys.platform == 'win32':
        import msvcrt  # pylint: disable=import-outside-toplevel
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl  # pylint: disable=import-outside-toplevel
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def acquire_lock(path):
    '''Open `path` and try a non-blocking exclusive lock.

    Returns the open handle on success — the caller keeps it alive until
    exit, and the OS drops the lock when the process ends or the handle
    closes — or None when another run already holds it.
    '''
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # NOT a `with`: the handle IS the lock. Closing it on the way out of this
    # function releases the lock immediately and the caller gets a handle to
    # nothing, which is the bug this comment exists to prevent.
    fh = path.open('a+b')  # pylint: disable=consider-using-with
    try:
        # Windows needs at least one byte in the file to lock a range of it.
        fh.seek(0)
        if not fh.read(1):
            fh.write(b'\0')
            fh.flush()
        if _try_lock_handle(fh):
            return fh
    except OSError:
        pass
    fh.close()
    return None


def is_old(path, cutoff):
    '''True when `path` was last modified before `cutoff`.

    A path that vanished between the walk and this call is NOT old: returning
    True there would send the caller on to unlink something it never saw.
    '''
    try:
        return path.stat().st_mtime < cutoff
    except FileNotFoundError:
        return False


def process_runs(pid, started=None):
    '''Whether process `pid` is alive; on Linux also, given `started`, whether
    it is the one /proc says started then, as a pid is reused.'''
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == 'win32':  # where os.kill(pid, 0) sends a Ctrl+C
        import ctypes  # pylint: disable=import-outside-toplevel
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: alive
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return False
    if sys.platform == 'linux' and started:
        try:
            stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8', errors='replace')
            return stat.rpartition(')')[2].split()[19] == str(started)
        except OSError:
            pass
    return True


UNVERIFIED = 'not verified in the bucket'
"""Why `may_delete` keeps a stale path a store does not hold."""


def may_delete(path, cutoff, stores, log, *, age=None, files=(), trees=(),
               kept_because=None):
    '''True when a walk may delete `path`: its age reference (`age`, else
    `path`) is older than `cutoff`, and every one of `stores` holds every
    `(file, key)` in `files` and `(dir, prefix)` in `trees` as they are now.

    A fresh or gone age reference keeps `path` silently; else a kept one is
    logged as `  kept, <why>: <path>`, `why` being `kept_because`, the walk's
    own reason, ahead of any store, else UNVERIFIED.
    '''
    if not is_old(path if age is None else age, cutoff):
        return False
    if not kept_because and all(
            all(store.holds(file, key) for file, key in files)
            and all(store.holds_dir(tree, prefix) for tree, prefix in trees)
            for store in stores):
        return True
    log(f'  kept, {kept_because or UNVERIFIED}: {path}')
    return False


def entries(directory):
    '''What `directory` holds; nothing once it is gone.'''
    try:
        return list(directory.iterdir())
    except FileNotFoundError:
        return []


def sweep_files(directory, cutoff, dry_run, log):
    '''Delete the files directly under `directory` that are older than
    `cutoff`. Missing directory: nothing to do.'''
    if not directory.is_dir():
        return
    for entry in directory.iterdir():
        if not entry.is_file() or not is_old(entry, cutoff):
            continue
        if dry_run:
            log(f'  DRY rm {entry}')
            continue
        try:
            entry.unlink()
        except OSError as e:
            log(f'  rm failed: {entry}: {e}')


def sweep_dirs(directory, cutoff, dry_run, log, keep=()):
    '''The same for the subdirectories of `directory`, removed whole, but for those named in `keep`.'''
    if not directory.is_dir():
        return
    for entry in directory.iterdir():
        if not entry.is_dir() or entry.name in keep or not is_old(entry, cutoff):
            continue
        if dry_run:
            log(f'  DRY rmtree {entry}')
        else:
            shutil.rmtree(entry, ignore_errors=True)


def parse_args(doc):
    '''The flags every archiver takes, under the first line of its `doc`.'''
    ap = argparse.ArgumentParser(description=(doc or '').split('\n', maxsplit=1)[0])
    ap.add_argument('--days', type=int, default=DAYS,
                    help=f'retention threshold for the delete gate (default {DAYS})')
    ap.add_argument('--dry-run', action='store_true',
                    help='upload and delete nothing, logging what it would')
    ap.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    return ap.parse_args()


def reconfigure_streams():
    '''Put stdout and stderr into UTF-8, replacing what will not encode.

    A session path can hold any character the filesystem allows, and the
    Windows console default encoding cannot print all of them — the archiver
    would die formatting its own log line. TextIO does not declare
    `reconfigure`, and a redirected or piped stream may genuinely not have
    it, so this is a lookup rather than a call inside a bare except: it says
    the same thing to a reader and to a type checker.
    '''
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding='utf-8', errors='replace')
        except (ValueError, OSError):
            pass  # not a reconfigurable stream (redirected/piped)
