"""Compression, once per file for all its stores."""

import lzma
import tempfile

MANIFEST_PREFIX = 'manifests'

XZ_PRESET = 6
"""Bounded memory over the last ~1% of ratio. Presets 6-9 differ only in
dictionary: 6 holds the encoder near 94 MiB at any input size; a file up to
8 MiB compresses the same as at 9, larger ones about 0.3-1.3% bigger."""

TEXT_SUFFIXES = ('.jsonl', '.txt', '.json', '.js')

CHUNK = SPOOL = 1 << 20


def is_text(key):
    return key.endswith(TEXT_SUFFIXES)


def _signature(st):
    return [st.st_mtime_ns, st.st_size]


def _dir_keys(local_dir, prefix):
    for path in local_dir.rglob('*'):
        if path.is_file():
            yield path, f'{prefix}/{path.relative_to(local_dir).as_posix()}'


def open_binary(path):
    return open(path, 'rb')


def compress(src, out):
    packer, size = lzma.LZMACompressor(preset=XZ_PRESET), 0
    while chunk := src.read(CHUNK):
        size += len(chunk)
        out.write(packer.compress(chunk))
    out.write(packer.flush())
    return size


def _put_in_each(stores, outcome, key, body, size, sig, twin=None):
    for each in stores:
        try:
            each.put_form(key, body, size, sig, twin)
            outcome[each] = True
        except Exception as e:
            outcome[each] = e


def _store_in(stores, outcome, local_path, key, st, sig, opener):
    if sig is None or key.endswith('.xz'):
        with open_binary(local_path) as body:
            _put_in_each(stores, outcome, key, body, st.st_size, sig)
        return
    with tempfile.SpooledTemporaryFile(SPOOL) as comp:
        with opener(local_path) as src:
            size = compress(src, comp)
            if not is_text(key) and comp.tell() >= size:
                _put_in_each(stores, outcome, key, src, size, sig, key + '.xz')
                return
        _put_in_each(stores, outcome, key + '.xz', comp, comp.tell(), sig, key)


def upload_file_to(stores, local_path, key, opener=open_binary):
    '''`Store.upload_file` into each store, compressing once: {store:
    result or the exception raised}.'''
    outcome: dict = dict.fromkeys(stores, False)
    try:
        st = local_path.stat()
    except OSError:
        return outcome
    sig = None if key.startswith(MANIFEST_PREFIX + '/') else _signature(st)
    needy = [each for each in outcome if each.needs(key, sig)]
    for each in needy:
        if each.dry_run:
            each.preview(key, st.st_size, sig)
            outcome[each] = True
    real = [each for each in needy if not each.dry_run]
    try:
        if real:
            _store_in(real, outcome, local_path, key, st, sig, opener)
    except Exception as e:
        outcome.update((each, e) for each in real if outcome[each] is False)
    return outcome


def upload_dir_to(stores, local_dir, prefix):
    '''`Store.upload_dir` into each store, file by file.'''
    outcome: dict = dict.fromkeys(stores, 0)
    for path, key in _dir_keys(local_dir, prefix):
        live = [each for each, so_far in outcome.items() if not isinstance(so_far, Exception)]
        if not live:
            break
        for each, done in upload_file_to(live, path, key).items():
            outcome[each] = done if isinstance(done, Exception) else outcome[each] + done
    return outcome
