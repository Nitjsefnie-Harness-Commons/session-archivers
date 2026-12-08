#!/usr/bin/env python3
'''Archive Codex CLI rollouts to R2. Third sibling of the Claude and Kimi
archivers: the key layout, the compression policy, the per-machine manifest,
the single-instance lock and the retention gate are all shared, and live in
store.py and runtime.py.

Designed to run hourly via cron. Behaviour per run:
1. Acquire single-instance lock. If a previous run still holds it, exit
   silently.
2. For every rollout under ~/.codex/sessions/YYYY/MM/DD/ or
   ~/.codex/archived_sessions/, .jsonl or the .jsonl.zst Codex compresses
   an old one to, read its session_meta head and derive its key. A .zst
   beside its own .jsonl is left out. Upload the JSONL of each key's newest
   remaining rollout, the sessions/ one on an mtime tie (skipped while its
   manifest signature matches).
3. Publish one sessions/<hash>/project.json marker per project so the
   dashboard can show a path instead of a hash.
4. Delete a sessions/ rollout once the bucket verifiably holds it AND it
   is older than DAYS, unless a live Codex writer still holds its
   thread-writer lock or another rollout of its key is on disk. Never one
   in archived_sessions/: Codex unarchives a thread by moving its rollout
   back, and fails once it is gone. A thread goes whole: a revert reads its
   source rollout, so one rollout kept for any reason keeps every rollout
   of its thread.
5. Log a one-liner summary to ~/.codex/archive-codex-sessions.log.
6. Prune ~/.codex/thread_history_1.sqlite: drop the rows of every thread
   whose rollout is no longer on disk (see prune_thread_history).

WHY THE KEY LAYOUT IS THE KIMI ONE, NOT A CODEX-SHAPED ONE
----------------------------------------------------------
On disk Codex is date-bucketed (YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl) and
carries no project in the path. That layout cannot be uploaded as-is:
backend/ingest.py reads project_id and session_id OUT OF THE KEY, before it
fetches anything. So the archiver does the translation, as the Kimi one does
for kimi-code:

  sessions/<md5(cwd)[:12]>/<thread_id>/wire.jsonl[.xz]
  sessions/<md5(cwd)[:12]>/<thread_id>/rollouts/<rollout_id>/wire.jsonl[.xz]
  sessions/<md5(cwd)[:12]>/<thread_id>/subagents/<rollout_uuid>/wire.jsonl[.xz]
  sessions/<md5(cwd)[:12]>/project.json                       {"path": cwd}

  * The ROOT rollout, rollout-<ts>-<id>.jsonl, is named by the thread id,
    which Codex makes its session_id: <thread_id> keys it.
  * Any other MAIN rollout, like a revert's (<thread-id>_<rollout-id>
    in its name), shares that session_id: it is keyed under rollouts/.
  * A SUBAGENT thread REUSES its parent's session_id (42 files on this box
    share 2 thread ids), so it is keyed per file by the uuid in its name,
    under subagents/, which gives ingest is_main.

<thread_id> groups a thread's reverts and subagents: one logical session,
as usage_rollup is keyed by session_id, and ingest reads any wire.jsonl
below it without subagents/ as its main file.

Flags:
  --days N    retention threshold for the delete gate (default 3)
  --dry-run   preview every action; no R2 puts, no local removals

Exit code: 1 if a .zst would not inflate, an upload (not the manifest) failed
or the run raised, else 0.
'''

# Cross-platform: must work on Linux AND Windows. No POSIX-only calls without
# a Windows fallback.

import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

from . import __version__, runtime, store
from .settings import setting

BUCKET = setting('R2_BUCKET_CODEX', 'codex')

CODEX_DIR = Path.home() / '.codex'
SESSIONS_DIR = CODEX_DIR / 'sessions'
LOCK_FILE = CODEX_DIR / 'archive-codex-sessions.lock'
LOG_FILE = CODEX_DIR / 'archive-codex-sessions.log'
ARCHIVED_SESSIONS_DIR = CODEX_DIR / 'archived_sessions'
WRITER_LOCKS_DIR = CODEX_DIR / 'thread-writer-locks'
THREAD_HISTORY_DB = CODEX_DIR / 'thread_history_1.sqlite'
DB_TIMEOUT = 30
"""Seconds to wait for a Codex writer to release the thread-history DB."""

# Codex's own per-thread delete, in its order.
THREAD_HISTORY_TABLES = ('thread_items', 'thread_realtime_items',
                         'thread_turns', 'thread_history_projection_state')

DAYS = runtime.DAYS


def project_hash(cwd):
    '''md5(project path), truncated to 12 hex — the shape ingest expects in
    the <hash> position, and the same digest the Kimi side buckets by.

    Not a security boundary: it exists to give a filesystem path a short,
    stable, path-safe name.
    '''
    return hashlib.md5(
        (cwd or '').encode('utf-8'), usedforsecurity=False
    ).hexdigest()[:12]


def rollout_uuid(path):
    '''The uuid in rollout-<timestamp>-<uuid>.jsonl[.zst]; for a revert's name,
    neither id, yet frozen: a SUBAGENT rollout, whose session_id is its
    parent's and so not unique per file, is keyed by it.
    '''
    stem = Path(path).name
    for suffix in ('.zst', '.jsonl'):  # Codex compresses old rollouts to .jsonl.zst
        stem = stem.removesuffix(suffix)
    parts = stem.split('-')
    # rollout-YYYY-MM-DDTHH-MM-SS-<5 uuid groups>
    return '-'.join(parts[-5:]) if len(parts) >= 5 else stem


def rollout_thread_id(path):
    '''The thread id in a rollout's name: the rollout_uuid of the part before
    the _<rollout-id> a revert adds (rollout-<ts>-<thread-id>_<rollout-id>),
    or of the whole name when that part does not parse.'''
    head = Path(path).name.partition('_')[0]
    return rollout_uuid(head if len(head.split('-')) >= 5 else path)


def rollout_id(path):
    '''A revert's <rollout-id>, else rollout_uuid.'''
    tail = Path(path).name.partition('_')[2]
    return rollout_uuid(tail if len(tail.split('-')) >= 5 else path)


def _zstd():
    '''Imported only for a .zst rollout, so a Python built without
    compression.zstd still archives every .jsonl one.'''
    import compression.zstd  # pylint: disable=import-outside-toplevel
    return compression.zstd


def _rollout_bytes(path):
    '''The JSONL a rollout holds: a .zst one inflated.'''
    data = path.read_bytes()
    return _zstd().decompress(data) if path.name.endswith('.zst') else data


def read_session_meta(path):
    '''First session_meta payload in a rollout, or None.

    Only the head of the file is read, a .zst one inflated as it streams:
    session_meta is the opening record, and a rollout can be 20MB. A .zst
    one that will not inflate raises rather than reading as None.
    '''
    zst = Path(path).name.endswith('.zst')
    try:
        with (_zstd().open(path, 'rt', encoding='utf-8', errors='replace') if zst
              else open(path, 'r', encoding='utf-8', errors='replace')) as fh:
            for _ in range(64):
                line = fh.readline()
                if not line:
                    break
                line = line.strip()
                if not line or '"session_meta"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get('type') == 'session_meta':
                    payload = rec.get('payload')
                    return payload if isinstance(payload, dict) else None
    except OSError:
        return None
    return None


def rollout_key(path, meta):
    '''R2 key for one rollout, or None when it cannot be placed.

    A rollout with no session_meta has no thread identity and no project, so
    it is skipped rather than filed under a guess — ingest would read both
    straight out of the key and be wrong for the life of the object.
    '''
    if not meta:
        return None
    thread_id = meta.get('session_id')
    cwd = meta.get('cwd')
    if not thread_id or not cwd:
        return None
    prefix = f'sessions/{project_hash(cwd)}/{thread_id}'
    if meta.get('agent_path') or meta.get('parent_thread_id'):
        # A subagent thread shares its parent's session_id, so it is keyed
        # per file. This is also what gives ingest is_main=False.
        return f'{prefix}/subagents/{rollout_uuid(path)}/wire.jsonl'
    own = rollout_id(path)
    return f'{prefix}/wire.jsonl' if own == thread_id else f'{prefix}/rollouts/{own}/wire.jsonl'


def _rollouts(root, pattern):
    return sorted(p for tail in ('', '.zst') for p in root.glob(pattern + tail)
                  if not (tail and p.with_suffix('').exists()))


def find_rollouts():
    '''Every rollout on this machine, .jsonl or .jsonl.zst: sessions/ then
    the flat archived_sessions/, each oldest first. A .zst beside its .jsonl
    is left out: Codex reads the .jsonl, and it holds the newer bytes.'''
    return (_rollouts(SESSIONS_DIR, '**/rollout-*.jsonl')
            + _rollouts(ARCHIVED_SESSIONS_DIR, 'rollout-*.jsonl'))


def writer_lock_held(thread_id):
    '''True when a live Codex writer holds thread-writer-locks/<id>.lock.

    Codex holds an exclusive flock there while it writes the thread, so a
    non-blocking shared flock fails exactly then; it is released at once. No
    lock file means no writer. A lock file that cannot be opened or probed
    counts as held: keeping a thread is the safe error.

    Always False on Windows, where Codex locks with LockFileEx and nothing is
    probed here.
    '''
    if sys.platform == 'win32':
        return False
    import fcntl  # pylint: disable=import-outside-toplevel
    try:
        fh = open(WRITER_LOCKS_DIR / f'{thread_id}.lock', 'rb')  # pylint: disable=consider-using-with
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False


def _raise(error):
    raise error


def _threads_on_disk():
    '''Thread ids that still have a rollout file or a live writer.

    Raises OSError when any part of the sessions tree, an existing
    archived_sessions tree or an existing writer-locks directory cannot be
    listed: a rollout hidden that way would look gone, and its thread's rows
    would be pruned. A missing sessions directory raises too. An empty one
    does not: no rollout on disk means no thread Codex can read.
    '''
    roots = [SESSIONS_DIR]
    if os.path.lexists(ARCHIVED_SESSIONS_DIR):
        roots.append(ARCHIVED_SESSIONS_DIR)  # Codex creates it on first archive
    keep = set()
    for root in roots:
        for _, _, files in os.walk(root, onerror=_raise):
            keep.update(rollout_thread_id(f) for f in files
                        if f.startswith('rollout-')
                        and f.endswith(('.jsonl', '.jsonl.zst')))
    if os.path.lexists(WRITER_LOCKS_DIR):
        for name in os.listdir(WRITER_LOCKS_DIR):
            thread_id = name.removesuffix('.lock')
            if name.endswith('.lock') and writer_lock_held(thread_id):
                keep.add(thread_id)
    return keep


def prune_thread_history(log, dry_run=False):
    '''Drop the thread-history rows of every thread whose rollout is gone.

    thread_history_1.sqlite is Codex's rebuildable projection of the rollout
    files, and Codex cannot read a thread's rows once its rollout is gone
    ("missing source rollout"); nothing else ever deletes them, so without
    this the DB grows for as long as the archiver retires rollouts.

    Kept: every thread with a rollout under sessions/ or archived_sessions/,
    and every thread whose writer lock is held. The keep set is read after
    BEGIN IMMEDIATE takes the write lock, right before the DELETEs: Codex
    writes a rollout before projecting it, and no projection row can land
    while the lock is held. Then PRAGMA incremental_vacuum hands the freed
    pages back to the filesystem (Codex creates the DB auto_vacuum =
    INCREMENTAL; on any other DB it frees nothing) and the WAL is truncated.

    A Codex writer holding the DB past DB_TIMEOUT, or any other SQLite
    error, is logged and skips this run. A sessions directory that is
    missing or cannot be fully listed, or an archived_sessions or
    writer-locks directory that exists but cannot be listed, refuses the
    prune. Neither touches the archive run's exit code.
    A table an older Codex schema lacks is skipped. dry_run counts the rows
    and deletes nothing.
    '''
    db = THREAD_HISTORY_DB
    if not db.is_file():
        log(f'thread history: no {db.name}, nothing to prune')
        return
    try:
        with contextlib.closing(sqlite3.connect(
                db, timeout=DB_TIMEOUT, isolation_level=None)) as conn:
            # Debian's SQLite builds with SECURE_DELETE: every freed page
            # would be zero-written through the WAL, 3x slower.
            conn.execute('PRAGMA secure_delete = off')
            conn.execute('BEGIN IMMEDIATE')
            try:
                keep = _threads_on_disk()
            except OSError as e:
                log(f'thread history: not pruned, cannot list {e.filename}: {e}')
                return  # closing rolls the transaction back
            present = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            conn.execute('CREATE TEMP TABLE keep (id TEXT PRIMARY KEY)')
            conn.executemany('INSERT INTO temp.keep VALUES (?)',
                             [(k,) for k in keep])
            counts = {}
            for table in THREAD_HISTORY_TABLES:
                if table not in present:
                    continue
                rows = (f'FROM {table} WHERE thread_id NOT IN'
                        ' (SELECT id FROM temp.keep)')
                if dry_run:
                    counts[table] = conn.execute(
                        'SELECT count(*) ' + rows).fetchone()[0]
                else:
                    counts[table] = conn.execute('DELETE ' + rows).rowcount
            conn.execute('ROLLBACK' if dry_run else 'COMMIT')
            if not dry_run:
                # executescript steps it to the end; a bare execute frees one page.
                conn.executescript('PRAGMA incremental_vacuum;')
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
    except sqlite3.Error as e:
        log(f'thread history: not pruned this run: {e}')
        return
    tally = ' '.join(f'{t}={n}' for t, n in counts.items())
    log(f'thread history: {"DRY prune" if dry_run else "pruned"} {tally}'
        f' (kept {len(keep)} threads)')


def _upload_markers(dest, projects):
    '''One sessions/<hash>/project.json per project seen this run.

    ingest reads it for the project's display name; without it the
    dashboard shows a 12-hex hash.
    '''
    uploaded = failed = 0
    for phash, cwd in sorted(projects.items()):
        key = f'sessions/{phash}/project.json'
        body = json.dumps({'path': cwd}, ensure_ascii=False).encode('utf-8')
        try:
            if dest.upload_bytes(body, key):
                uploaded += 1
        except Exception as e:  # pylint: disable=broad-except
            dest.log(f'marker upload failed: hash={phash} err={e}')
            failed += 1
    return uploaded, failed


def _retirable(path, key, dest, cutoff):
    '''True for a stale rollout the bucket holds, never the only copy. A .zst
    twin keeps it: gone, the twin would be stored over its newer bytes.'''
    twin = path.with_name(path.name + '.zst').exists()
    if not runtime.may_delete(
            path, cutoff, (dest,), dest.log, files=[(path, key)],
            kept_because='its .zst twin is still on disk' if twin else None):
        return False
    if writer_lock_held(rollout_thread_id(path)):
        dest.log(f'  kept, a live writer still holds it: {path}')
        return False
    return True


def _retire_threads(dest, ready, found):
    '''Delete each retirable rollout whose thread's every rollout on disk is
    retirable too: a revert reads its source rollout, so a thread goes whole.'''
    threads, retirable, deleted = {}, set(ready), 0
    for path in found:
        threads.setdefault(rollout_thread_id(path), []).append(path)
    for path in sorted(ready, reverse=True):  # newest name first; one whose rm fails keeps the older it reads
        other = next((p for p in threads.get(rollout_thread_id(path), ()) if p not in retirable), None)
        if other is not None:
            dest.log(f'  kept, another rollout of its thread is on disk ({other}): {path}')
        elif dest.dry_run:
            dest.log(f'  DRY rm {path}')
        else:
            try:
                path.unlink()
                deleted += 1
            except OSError as e:
                dest.log(f'  rm failed: {path}: {e}')
                retirable.discard(path)
    return deleted


def _log_kept_shared(dest, paths, cutoff):
    '''Log each stale sessions/ rollout kept because its key has another
    one, which is a rollout of its thread; a fresh one is kept silently.

    Deleting the newest would leave an older one to be stored over it next
    run; deleting an older one would lose bytes the bucket never held.
    '''
    for path in paths:
        if path.parent != ARCHIVED_SESSIONS_DIR and runtime.is_old(path, cutoff):
            other = next(p for p in paths if p != path)
            dest.log(f'  kept, another rollout of its thread is on disk ({other}): {path}')


def archive_rollouts(dest, cutoff):
    '''Upload the newest rollout of every key, then delete each sessions/ one
    past the retention gate that is its key's only rollout, a thread whole.'''
    tally = Counter()
    projects = {}
    by_key = {}

    for path in find_rollouts():
        try:
            meta = read_session_meta(path)
            key = rollout_key(path, meta)
            mtime = path.stat().st_mtime_ns if key else 0
        except Exception as e:  # pylint: disable=broad-except
            # A head that cannot be read, such as a .zst that will not
            # inflate: kept, and the run fails.
            dest.log(f'unreadable: {path} err={e}')
            tally['failed'] += 1
            continue
        if key is None or meta is None:
            # No session_meta: a truncated or still-opening rollout. Left in
            # place; the next run picks it up once the head is written.
            tally['skipped'] += 1
            continue
        projects[project_hash(meta.get('cwd'))] = meta.get('cwd')
        # Ranked by mtime, a tie to sessions/: Codex writes only there.
        by_key.setdefault(key, []).append(
            (mtime, path.parent != ARCHIVED_SESSIONS_DIR, path))

    candidates = []
    for key, ranked in by_key.items():
        path = max(ranked)[2]
        try:
            if dest.upload_file(path, key, read=_rollout_bytes):
                tally['uploaded'] += 1
        except Exception as e:  # pylint: disable=broad-except
            dest.log(f'upload failed: {path} err={e}')
            tally['failed'] += 1
            continue
        if len(ranked) > 1:
            _log_kept_shared(dest, [p for *_, p in ranked], cutoff)
        elif path.parent != ARCHIVED_SESSIONS_DIR:
            candidates.append((path, key))

    # Gate and thread members read after every upload: a rollout resumed meanwhile stays.
    ready = [path for path, key in candidates if _retirable(path, key, dest, cutoff)]
    deleted = _retire_threads(dest, ready, find_rollouts())
    m_up, m_failed = _upload_markers(dest, projects)
    return (tally['uploaded'] + m_up, deleted,
            tally['failed'] + m_failed, tally['skipped'])


def main():
    runtime.reconfigure_streams()
    ap = argparse.ArgumentParser(
        description=(__doc__ or '').split('\n', maxsplit=1)[0])
    ap.add_argument('--days', type=int, default=DAYS,
                    help='retention threshold for the delete gate')
    ap.add_argument('--dry-run', action='store_true',
                    help='preview every action; no R2 puts, no local removals')
    args = ap.parse_args()

    log = runtime.Logger(LOG_FILE)

    lock = runtime.acquire_lock(LOCK_FILE)
    if lock is None:
        return 0  # a previous run still holds it

    try:
        cutoff = time.time() - args.days * 86400
        dest = store.Store(store.client(), BUCKET, log, args.dry_run)
        dest.inventory()
        dest.load_manifest()
        log(f'remote inventory: {len(dest.remote):,} objects in bucket {BUCKET!r}')

        uploaded, deleted, failed, skipped = archive_rollouts(dest, cutoff)
        if uploaded or dest.holds_legacy_manifest():
            try:
                dest.save_manifest()  # a dry run's only logs what it would do
            except Exception as e:  # pylint: disable=broad-except
                log(f'manifest save failed: {type(e).__name__}: {e}')
        log(f'done: uploaded={uploaded} deleted={deleted} '
            f'failed={failed} skipped={skipped}')
        prune_thread_history(log, args.dry_run)
        return 1 if failed else 0
    finally:
        lock.close()


if __name__ == '__main__':
    raise SystemExit(main())
