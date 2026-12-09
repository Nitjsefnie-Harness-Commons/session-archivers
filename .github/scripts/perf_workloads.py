"""The workloads perf_gate.py counts under callgrind.

--list names them; NAME --repeat K builds NAME's seeded fixtures once, then
runs it K times, each in a fresh directory, so --repeat 0 is what the gate
subtracts. Each run raises when it did not do its work. The bucket stub is
this file's own: a test-helper change never moves a count.
"""
import argparse
import gc
import importlib
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGE = 1000  # the most keys one R2 list page returns
OLD, CUTOFF = 1_000_000_000, 2_000_000_000  # file mtime, and a cutoff past it
WORDS = ('archive', 'bucket', 'session', 'transcript', 'manifest', 'upload', 'walk', 'model', 'project', 'reply',
         'tool', 'result', 'file', 'line', 'read', 'write', 'store', 'key', 'size', 'page', 'list', 'hold', 'delete')


class _Listing:  # pylint: disable=too-few-public-methods
    def __init__(self, bucket):
        self._bucket = bucket

    def paginate(self, Bucket):
        if Bucket != self._bucket.name:
            raise AssertionError(f'listed {Bucket!r}, not {self._bucket.name!r}')
        yield from self._bucket.pages()


class _Bucket:
    """The two client operations these workloads reach; any other is an AttributeError."""

    def __init__(self, name):
        self.name, self.objects, self._pages = name, {}, None

    def pages(self):
        """The listing, built once per bucket state, so a measured run counts the store's work, not the stub's."""
        if self._pages is None:
            keys = sorted(self.objects)
            self._pages = [{'IsTruncated': start + PAGE < len(keys)} for start in range(0, max(len(keys), 1), PAGE)]
            for start, page in zip(range(0, len(keys), PAGE), self._pages):
                page['Contents'] = [{'Key': key, 'Size': len(self.objects[key])} for key in keys[start:start + PAGE]]
        return self._pages

    def get_paginator(self, operation):
        if operation != 'list_objects_v2':
            raise AssertionError(f'unexpected paginator {operation!r}')
        return _Listing(self)

    def put_object(self, Bucket, Key, Body):
        if Bucket != self.name:
            raise AssertionError(f'put into {Bucket!r}, not {self.name!r}')
        self.objects[Key] = Body.read() if hasattr(Body, 'read') else Body
        self._pages = None


def _package(name):
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    return importlib.import_module(f'session_archivers.{name}')


def _transcript(rng, size, models):
    """JSONL of alternating user and assistant entries, at least `size` bytes."""
    lines, total = [], 0
    while total < size:
        text = ' '.join(rng.choice(WORDS) for _ in range(rng.randint(8, 40)))
        if len(lines) % 2:
            message = {'id': f'msg_{rng.getrandbits(64):016x}', 'model': models[len(lines) // 2 % len(models)],
                       'content': [{'type': 'text', 'text': text}]}
            entry = {'type': 'assistant', 'message': message}
        else:
            entry = {'type': 'user', 'message': {'role': 'user', 'content': text}}
        lines.append(json.dumps(entry))
        total += len(lines[-1]) + 1
    return ('\n'.join(lines) + '\n').encode('utf-8')


def claude_walk(shared):
    """The Claude walk when the store already holds every transcript."""
    claude, store = _package('claude'), _package('store')
    rng = random.Random(1)
    claude.PROJECTS_DIR, claude.PROVIDER_CACHE = shared / 'projects', shared / 'providers.json'
    for project in range(4):
        for session in range(25):
            jsonl = claude.PROJECTS_DIR / f'-perf-project-{project}' / f'session-{session:02d}.jsonl'
            jsonl.parent.mkdir(parents=True, exist_ok=True)
            jsonl.write_bytes(_transcript(rng, 2048, ['claude-opus-4-1']))
            if session % 5 == 0:
                (jsonl.with_suffix('') / 'tool-results').mkdir(parents=True)
                (jsonl.with_suffix('') / 'tool-results' / 'out.txt').write_bytes(_transcript(rng, 512, ['claude-opus-4-1']))
            os.utime(jsonl, ns=(OLD * 10**9, OLD * 10**9))
    client, spare = _Bucket('claude'), _Bucket('zai')
    seeding = store.Store(client, client.name, [].append)
    if claude.archive_projects(seeding, store.Store(spare, spare.name, [].append), 0) != (120, 0, 0, 0):
        raise RuntimeError('the seeding walk did not upload every transcript and data file')
    client.pages()

    def run(_tmp):
        # A dry run, so the hold checks pass every session without deleting the tree the next run walks.
        dest, zai = store.Store(client, client.name, [].append, True), store.Store(spare, spare.name, [].append, True)
        dest.inventory()
        dest.manifest = dict(seeding.manifest)
        if claude.archive_projects(dest, zai, CUTOFF) != (0, 100, 0, 0):
            raise RuntimeError('the walk did not find every session held')
    return run


def store_upload(shared):
    store = _package('store')
    source = shared / 'session.jsonl'
    source.write_bytes(_transcript(random.Random(2), 256 * 1024, ['claude-opus-4-1']))
    size = source.stat().st_size

    def run(_tmp):
        client = _Bucket('claude')
        dest = store.Store(client, client.name, [].append)
        if not dest.upload_file(source, 'project/session/session.jsonl'):
            raise RuntimeError('upload_file stored nothing')
        body = client.objects.get('project/session/session.jsonl.xz', b'')
        if not body.startswith(b'\xfd7zXZ\x00') or not len(body) < size:
            raise RuntimeError('the transcript was not stored xz-compressed')
    return run


def store_inventory(_shared):
    store = _package('store')
    client = _Bucket('claude')
    client.objects = {f'-perf-project-{i // 100:02d}/session-{i:04d}/session-{i:04d}.jsonl.xz': b'x' * (i % 97) for i in range(3000)}
    client.pages()

    def run(_tmp):
        dest = store.Store(client, client.name, [].append)
        first = len(dest.inventory())
        whole = dest.whole_inventory()
        if first != PAGE or whole is None or len(whole) != len(client.objects):
            raise RuntimeError('the inventory did not list every page')
    return run


def claude_read(shared):
    """_classify's read of a transcript whose size changed since its cached scan."""
    claude = _package('claude')
    source = shared / 'session.jsonl'
    models = ['claude-opus-4-1', 'claude-opus-4-1', 'glm-4.6', 'z-ai/glm-4.6', 'mystery-model-1', '<synthetic>']
    source.write_bytes(_transcript(random.Random(3), 256 * 1024, models))
    size = source.stat().st_size

    def run(tmp):
        cache = claude._ProviderCache(tmp / 'providers.json')  # pylint: disable=protected-access
        cache.entries['project/session'] = [size - 1, ['claude'], []]
        found = claude._classify(cache, 'project/session', source)  # pylint: disable=protected-access
        if found != ({'claude', 'zai', 'openrouter'}, {'mystery-model-1'}) or cache.entries['project/session'][0] != size:
            raise RuntimeError(f'the changed transcript was classified {found}')
    return run


WORKLOADS = {'claude-walk': claude_walk, 'store-upload': store_upload, 'store-inventory': store_inventory, 'claude-read': claude_read}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name', nargs='?', choices=sorted(WORKLOADS))
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--list', action='store_true')
    args = parser.parse_args(argv)
    if args.list:
        print('\n'.join(WORKLOADS))
        return 0
    if args.name is None or args.repeat < 0:
        parser.error('name a workload and a --repeat of 0 or more')
    root = Path(tempfile.mkdtemp(prefix='perf-'))
    try:
        (root / 'shared').mkdir()
        run = WORKLOADS[args.name](root / 'shared')
        gc.collect()  # so a collection the set-up owes never lands in a measured run
        for index in range(args.repeat):
            tmp = root / f'run-{index}'
            tmp.mkdir()
            run(tmp)
            shutil.rmtree(tmp)
    finally:
        shutil.rmtree(root)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
