"""Which stale Codex rollouts a run deletes: none a rollout on disk reads."""


def retire(dest, ready, found):
    '''`found` maps each rollout to its (thread, rollout id, history base).'''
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
    for path in sorted(ready, reverse=True):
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
