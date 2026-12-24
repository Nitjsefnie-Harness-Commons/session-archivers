"""The rollout walk both listings share, and stale-rollout deletion."""

import fnmatch
import os
from pathlib import Path


def walk_files(root, onerror, flat=False):
    '''(path, typed): os.walk's files and, via `onerror` too, untyped entries.'''
    todo = [os.fspath(root)]
    while todo:
        files, dirs, errors = [], [], []
        try:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    try:
                        is_dir = entry.is_dir()
                    except OSError as e:
                        if not os.path.islink(entry.path):
                            errors.append(e)
                            files.append((entry.path, False))
                            continue
                        is_dir = False  # links hide nothing
                    if is_dir:
                        dirs.append(entry.path)
                    else:
                        files.append((entry.path, True))
        except OSError as e:
            files, dirs, errors = [], [], [e]
        if onerror is not None:
            for error in errors:
                onerror(error)
        yield from files
        if not flat:  # flat: a nested file would be deleted as a sessions/ one
            todo += [path for path in dirs if not os.path.islink(path)]


def list_rollouts(root, onerror, flat=False):
    '''Rollouts and untyped entries; no .zst beside its .jsonl.'''
    found = dict(walk_files(root, onerror, flat))
    return sorted(Path(path) for path, typed in found.items()
                  if (not typed or any(fnmatch.fnmatch(os.path.basename(path), 'rollout-*.jsonl' + tail) for tail in ('', '.zst')))
                  and not (path.endswith('.jsonl.zst') and Path(path).with_suffix('').exists()))


def retire(dest, ready, listing, facts):
    '''`facts(path)`: (thread, rollout id, history base).'''
    if not ready:
        return 0
    try:
        paths = listing()
    except OSError as e:
        dest.log(f'  kept every stale rollout this run, as a rollout in {e.filename} may name one as its history base: {e}')
        return 0
    found = {}
    for path in dict.fromkeys([*paths, *ready]):
        try:
            found[path] = facts(path)
        except (ImportError, OSError) as e:  # Codex may read it; we cannot
            dest.log(f'  kept every stale rollout this run, as {path} may name one as its history base: {e}')
            return 0
    threads, rollouts, kept, deleted = {}, {}, {}, 0
    for path, (thread, rollout, _) in found.items():
        threads.setdefault(thread, []).append(path)
        rollouts.setdefault(rollout, []).append(path)

    def stay(path):
        todo = [path]
        while todo:
            here = todo.pop()
            thread, _, base = found[here]
            for why, near in (('another rollout of its thread is on disk', threads[thread]),
                              ('a rollout on disk reads it as its history base', rollouts.get(base, ()))):
                for other in near:
                    if other in ready and other not in kept:
                        kept[other] = f'{why} ({here})'
                        todo.append(other)

    for path in found:
        if path not in ready:
            stay(path)
    for path in sorted(ready, reverse=True):  # a failed rm keeps what it reads
        if path in kept:
            dest.log(f'  kept, {kept[path]}: {path}')
        elif dest.dry_run:
            dest.log(f'  DRY rm {path}')
        else:
            try:
                path.unlink()
                deleted += 1
            except OSError as e:
                dest.log(f'  rm failed: {path}: {e}')
                stay(path)
    return deleted
