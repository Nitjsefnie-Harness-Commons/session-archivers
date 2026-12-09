"""How store.py stores a file: which keys go xz, at what preset, and the
signature its manifest records for the file."""

import lzma

MANIFEST_PREFIX = 'manifests'

XZ_PRESET = 6
"""Bounded memory over the last ~1% of ratio. Presets 6-9 differ only in
dictionary: 6 holds the encoder near 94 MiB at any input size; a file up to
8 MiB compresses the same as at 9, larger ones about 0.3-1.3% bigger."""

TEXT_SUFFIXES = ('.jsonl', '.txt', '.json', '.js')
"""Always stored compressed, even when tiny — uniformity is worth more to a
reader than the handful of bytes a small file loses."""

CHUNK = SPOOL = 1 << 20


def is_text(key):
    return key.endswith(TEXT_SUFFIXES)


def _signature(st):
    '''The manifest's record of a stored file: a list, as JSON reads it back.'''
    return [st.st_mtime_ns, st.st_size]


def _dir_keys(local_dir, prefix):
    for path in local_dir.rglob('*'):
        if path.is_file():
            yield path, f'{prefix}/{path.relative_to(local_dir).as_posix()}'


def open_binary(path):
    return open(path, 'rb')


def compress(src, out):
    '''xz the binary file `src` into `out` a CHUNK at a time; the bytes read.'''
    packer, size = lzma.LZMACompressor(preset=XZ_PRESET), 0
    while chunk := src.read(CHUNK):
        size += len(chunk)
        out.write(packer.compress(chunk))
    out.write(packer.flush())
    return size
