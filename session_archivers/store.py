"""How an archiver talks to its bucket: one key layout, one manifest format.

Each archiver keeps its OWN bucket — R2_BUCKET_CLAUDE, R2_BUCKET_KIMI,
R2_BUCKET_CODEX, three separate destinations, and `Store` takes the bucket
name as an argument precisely so nothing here can quietly merge them. What is
shared is the WAY each one is written to, so a dashboard reads all three the
same way.

The three archivers walk three different trees — Claude by project directory,
Kimi by working directory, Codex in date buckets — but everything downstream
of "here is a file, here is the key it belongs under" was identical in all
three, down to the AST. It lives here now.

That duplication was deliberate while these were standalone scripts: each one
was copied onto a machine on its own and had to work with nothing else
present. They install as one package now, so the only thing three copies buy
is three places for a fix to land in two of.

What the destination guarantees, and why a dashboard can read all three the
same way:

  * KEY LAYOUT is the archiver's business, not this module's — it takes the
    key it is given.
  * COMPRESSION is uniform. Text types are always stored xz at `<key>.xz`;
    every other type only when xz genuinely shrinks it. Readers inflate `.xz`
    keys transparently, with no third-party dependency, because lzma is
    stdlib.
  * The MANIFEST is per machine, `manifests/<machine-hash>.json`, plain JSON,
    never compressed. It records `{store_key: [mtime_ns, size]}`, the local
    file's signature when it was stored, for every object an upload stores in
    any form (the manifest itself excepted). A remote size cannot decide
    "already uploaded, unchanged": a compressed object's size is not the
    file's, and a plain one of the same size can hold older bytes. So an
    object counts as current, for skipping an upload and for `holds`, only
    while its recorded signature matches the file. N machines write N
    manifests and never clobber each other.
"""

import contextlib
import hashlib
import json
import lzma
import os
import secrets
import socket
import sys
import tempfile
import time
from pathlib import Path

import boto3
from botocore.config import Config

from .settings import required, setting

XZ_PRESET = 9
"""Favours ratio over speed. The per-run volume is recently-active sessions
only, so the CPU cost is bounded."""

TEXT_SUFFIXES = ('.jsonl', '.txt', '.json', '.js')
"""Always stored compressed, even when tiny — uniformity is worth more to a
reader than the handful of bytes a small file loses."""

MANIFEST_PREFIX = 'manifests'

MACHINE_ID_SOURCES = (Path('/etc/machine-id'), Path('/var/lib/dbus/machine-id'))
"""Where an OS keeps its own random per-install id, if it keeps one."""

MACHINE_ID_FILE = Path.home() / '.session-archivers' / 'machine-id'
"""The random id a machine with neither generates once and keeps."""

_DRY_RUN_ID = secrets.token_hex(16)
"""A dry run's id while there is none to read: it may write no file."""

_PUBLISH = os.rename if sys.platform == 'win32' else os.link
"""Names a whole file MACHINE_ID_FILE only while that name is free. A POSIX
rename would replace it; a Windows link would leave a second name to delete,
which fails while another archiver reads the file."""


def is_text(key):
    return key.endswith(TEXT_SUFFIXES)


def _read_id(path):
    try:
        return path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def _os_machine_id():
    for path in MACHINE_ID_SOURCES:
        if mid := _read_id(path):
            return mid
    return ''


def _read_kept():
    '''The id MACHINE_ID_FILE holds; '' when it is absent or empty. A read
    error is retried, then raised: an id unreadable for a moment is still
    this machine's, and replacing it would orphan its manifest.'''
    for _ in range(3):
        try:
            return MACHINE_ID_FILE.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            return ''
        except OSError:
            time.sleep(0.1)
    return MACHINE_ID_FILE.read_text(encoding='utf-8').strip()


def _claimed(tmp, mid):
    '''Publish `mid` as MACHINE_ID_FILE; False when the name is taken.'''
    try:
        # An exclusive open could be read while still empty; this names a
        # file that is already whole.
        _PUBLISH(tmp, MACHINE_ID_FILE)
    except FileExistsError:
        return False
    except OSError:  # no hard links on this filesystem
        try:
            with open(MACHINE_ID_FILE, 'x', encoding='utf-8') as fh:
                fh.write(mid)
        except FileExistsError:
            return False
    return True


def _kept_id():
    '''A new random id, kept in MACHINE_ID_FILE; or the one another archiver
    kept there first, so two starting at once name one manifest.'''
    MACHINE_ID_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=MACHINE_ID_FILE.parent)
    mid = secrets.token_hex(16)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(mid)
            fh.flush()
            os.fsync(fh.fileno())  # against a torn id after a crash; no test sees it
        if not _claimed(tmp, mid):
            if theirs := _read_kept():
                return theirs
            os.replace(tmp, MACHINE_ID_FILE)  # read and empty: a torn write
        return mid
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _hashed(mid):
    return hashlib.sha256(mid.encode('utf-8')).hexdigest()[:16]


def machine_hash(dry_run=False):
    '''Stable opaque id for this machine: the truncated sha256 of the OS's
    own id, else of the one in MACHINE_ID_FILE, which the first real run makes.

    Hashed so the manifest object name does not leak the raw id; never of a
    hostname, which anyone can guess and hash.
    '''
    return _hashed(_os_machine_id() or _read_kept()
                   or (_DRY_RUN_ID if dry_run else _kept_id()))


def manifest_key(dry_run=False):
    return f'{MANIFEST_PREFIX}/{machine_hash(dry_run)}.json'


def _legacy_manifest_key(key):
    '''The name this machine's manifest `key` had while a machine with no OS
    id was named by its hostname; None where it is still the name.'''
    legacy = f'{MANIFEST_PREFIX}/{_hashed(_os_machine_id() or socket.gethostname())}.json'
    return None if legacy == key else legacy


def _signature(st):
    '''The manifest's record of a stored file: a list, as JSON reads it back.'''
    return [st.st_mtime_ns, st.st_size]


def _stored_forms(key):
    '''Every key `upload_file` can store `key` under.'''
    return (key,) if key.endswith('.xz') else (key + '.xz', key)


def _dir_keys(local_dir, prefix):
    for path in local_dir.rglob('*'):
        if path.is_file():
            yield path, f'{prefix}/{path.relative_to(local_dir).as_posix()}'


def r2_config():
    """(account_id, access_key, secret_key) — resolved at CALL time.

    Lazily, so importing an archiver — which tests, tooling and `--help` all
    do — never demands credentials; only an operation that actually talks to
    R2 does. The account falls back to CLOUDFLARE_ACCOUNT_ID because it IS
    that account: one value, not two that can drift apart.

    `required` raises naming the exact missing key, because a half-configured
    archiver that silently uploads nowhere is worse than one that refuses to
    start.
    """
    account = setting('R2_ACCOUNT_ID') or required(
        'CLOUDFLARE_ACCOUNT_ID', 'the Cloudflare account that owns the R2 bucket')
    return (account,
            required('R2_ACCESS_KEY_ID', 'R2 API token access key'),
            required('R2_SECRET_ACCESS_KEY', 'R2 API token secret'))


def client():
    '''The boto3 S3 client for this account's R2 endpoint.

    The one place a real client is constructed — which is what lets the suite
    exercise everything below against a stub and still never reach the
    network.
    '''
    account, access_key, secret_key = r2_config()
    jurisdiction = setting('R2_JURISDICTION')
    host = f'{account}.{jurisdiction}' if jurisdiction else account
    return boto3.client(
        's3',
        endpoint_url=f'https://{host}.r2.cloudflarestorage.com',
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(signature_version='s3v4'),
        region_name='auto',
    )


class Store:
    '''One archiver's view of the bucket for the length of one run.

    Holds the four things every upload needs — the client, the bucket, the
    inventory and the manifest — so they stop being four arguments threaded
    through every call. `dry_run` is in here for the same reason: it is fixed
    for the whole run.

    A list page is a Class A request: a run lists one, and the rest only for a
    delete gate, a stale twin or a write past the last key listed. Till then an
    upload trusts its signature and one key is a Class B HEAD; the lock keeps
    what a run listed true. R2 answers a missing key with a generic error, not
    S3's NoSuchKey, so a failed HEAD reads as absent and is not logged.
    '''

    def __init__(self, client, bucket, log, dry_run=False):
        # pylint: disable=redefined-outer-name
        self.client = client
        self.bucket = bucket
        self.log = log
        self.dry_run = dry_run
        self.remote = {}
        self._pages, self._truncated, self._last = iter(()), False, ''
        self.manifest = {}
        self._loaded = {}
        # Keys a dry run reported it would upload; never filled in a real run.
        self._planned = set()

    # --- inventory and manifest ---------------------------------------------

    def inventory(self):
        '''List the bucket's first page into {key: size}, and return it.'''
        self.remote, self._last = {}, ''
        paginator = self.client.get_paginator('list_objects_v2')
        self._pages = iter(paginator.paginate(Bucket=self.bucket))
        self._take(next(self._pages))
        return self.remote

    def whole_inventory(self):
        '''`inventory` with every page; None, logged once, if one fails.'''
        while self._truncated and self._pages is not None:
            try:
                self._take(next(self._pages))
            except Exception as e:  # pylint: disable=broad-except
                self.log(f'  bucket {self.bucket!r} not listed whole: {e!r}')
                self._pages = None
        return None if self._truncated else self.remote

    def _take(self, page):
        for obj in page.get('Contents', []):
            self.remote[obj['Key']] = obj['Size']
            self._last = obj['Key']
        self._truncated = page.get('IsTruncated', False)

    def _size(self, key):
        '''`key`'s size or None; a HEAD if an unlisted page may hold it.'''
        if key not in self.remote and self._truncated and key > self._last:
            with contextlib.suppress(Exception):
                head = self.client.head_object(Bucket=self.bucket, Key=key)
                self.remote[key] = head['ContentLength']
        return self.remote.get(key)

    def _put(self, key, body):
        # A key past the last listed would add a page the whole listing pays.
        if self._truncated and key > self._last:
            self.whole_inventory()
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body)
        self.remote[key] = len(body)

    def load_manifest(self):
        '''Fetch this machine's manifest. Absent (first run) or unreadable →
        the one under its legacy name, so its signatures carry over; that too
        → empty, which costs one re-upload and never a failed run.'''
        key = manifest_key(self.dry_run)
        self.manifest = {}
        for name in filter(None, (key, _legacy_manifest_key(key))):
            try:
                manifest = json.loads(self.client.get_object(
                    Bucket=self.bucket, Key=name)['Body'].read())
            except Exception:  # pylint: disable=broad-except
                continue
            if isinstance(manifest, dict):
                self.manifest = manifest
                break
        self._loaded = dict(self.manifest)
        return self.manifest

    def save_manifest(self):
        '''Write this machine's manifest if the run changed it (a dry run: if
        it planned an upload) or the bucket holds the legacy-named one, then
        delete that: after the write, so a failed write loses no entries.'''
        key = manifest_key(self.dry_run)
        legacy = _legacy_manifest_key(key)
        retire = legacy is not None and self._size(legacy) is not None
        if not retire and not self._planned and self.manifest == self._loaded:
            return
        if self.dry_run:
            self.log(f'  DRY put manifest {key} ({len(self.manifest):,} entries)')
            if retire:
                self.log(f'  DRY delete legacy manifest {legacy}')
            return
        body = json.dumps(self.manifest, separators=(',', ':')).encode('utf-8')
        self._put(key, body)
        self.log(f'manifest saved: {key} ({len(self.manifest):,} entries)')
        if retire:
            self._delete(legacy, 'legacy manifest')

    def holds(self, local_path, key):
        '''True when the bucket holds `key`, in either storage form, as
        stored from THIS file as it is now: its manifest signature is the
        file's present `[mtime_ns, size]` (see the module docstring).

        The check a retention gate makes before deleting a local file: a
        failed upload must never take the only copy with it, so it reads the
        whole listing; a signed form missing there loses its signature, and
        the next run stores it again. An unlistable bucket or a vanished file
        reads False. A dry run also counts a key it planned to upload, so the
        preview shows a real run's deletions.
        '''
        try:
            st = local_path.stat()
        except OSError:
            return False
        if key in self._planned:
            return True
        remote, sig = self.whole_inventory(), _signature(st)
        if remote is None:
            return False
        for form in _stored_forms(key):
            if self.manifest.get(form) == sig and form not in remote:
                del self.manifest[form]
        return self._held(key, sig)

    def holds_dir(self, local_dir, prefix):
        '''`holds` for every file `upload_dir(local_dir, prefix)` uploads.'''
        return all(self.holds(path, key)
                   for path, key in _dir_keys(local_dir, prefix))

    def _held(self, key, sig):
        '''A form carries `sig` and is listed or may be on an unlisted page.'''
        return any(self.manifest.get(form) == sig
                   and (form in self.remote or self._truncated)
                   for form in _stored_forms(key))

    # --- uploads -------------------------------------------------------------

    def upload_file(self, local_path, key, read=Path.read_bytes):
        '''Upload `local_path` under `key`. True when an upload happened.

        Skips while a stored form carries this file's signature, never on
        size alone. The stale twin is deleted whenever the chosen form flips.
        Where it chooses the form, it stores `read(local_path)`, so a file
        kept compressed on disk is stored as what it inflates to.
        '''
        try:
            st = local_path.stat()
        except OSError:
            # It vanished between the walk and here; a live session directory
            # changes under the archiver mid-run.
            return False

        if key.startswith(MANIFEST_PREFIX + '/'):
            return self._upload_verbatim(local_path, key, st, None)
        sig = _signature(st)
        if self._held(key, sig):
            return False
        if key.endswith('.xz'):
            return self._upload_verbatim(local_path, key, st, sig)
        if self.dry_run:
            self._preview(key, st.st_size)
            return True

        xz_key = key + '.xz'
        data = read(local_path)
        comp = lzma.compress(data, preset=XZ_PRESET)
        if is_text(key) or len(comp) < len(data):
            self._store_compressed(key, xz_key, comp, sig)
        else:
            self._store_plain(key, xz_key, data, sig)
        return True

    def _preview(self, key, size):
        '''Only text is always xz; any other form is decided by compressing,
        which a preview skips.'''
        self._planned.add(key)
        if is_text(key):
            self.log(f'  DRY upload {key}.xz ({size:,} B uncompressed; '
                     'compressed size not computed)')
        else:
            self.log(f'  DRY upload {key} or {key}.xz ({size:,} B '
                     'uncompressed; stored form undetermined until upload)')

    def upload_bytes(self, body, key):
        '''In-memory variant — for markers and other generated objects.'''
        if self._size(key) == len(body):
            return False
        if self.dry_run:
            self.log(f'  DRY upload {key} ({len(body):,} B)')
            return True
        self._put(key, body)
        return True

    def upload_dir(self, local_dir, prefix):
        '''Upload every file under `local_dir`, keyed by its POSIX-spelled
        relative path so the keys are identical whichever OS uploaded them.

        Returns the number of objects uploaded, not files visited.
        '''
        uploaded = 0
        for path, key in _dir_keys(local_dir, prefix):
            if self.upload_file(path, key):
                uploaded += 1
        return uploaded

    # --- storage forms -------------------------------------------------------

    def _upload_verbatim(self, local_path, key, st, sig):
        '''Store an object exactly as it sits on disk.

        For inputs that are already compressed — re-compressing would
        double-wrap them — and for the manifest, which is read back as plain
        JSON and must never be xz'd. The manifest passes no `sig`, so it is
        written every time.
        '''
        if self.dry_run:
            self.log(f'  DRY upload {key} ({st.st_size:,} B)')
            self._planned.add(key)
            return True
        self._put(key, local_path.read_bytes())
        if sig is not None:
            self.manifest[key] = sig
        return True

    def _store_compressed(self, key, xz_key, comp, sig):
        self._put(xz_key, comp)
        self.manifest[xz_key] = sig
        self._drop_stale_twin(key)

    def _store_plain(self, key, xz_key, data, sig):
        self._put(key, data)
        self.manifest[key] = sig
        self._drop_stale_twin(xz_key)

    def _drop_stale_twin(self, key):
        '''Delete the other storage form, if the bucket has one.

        The chosen form can flip between runs — a file grows past the point
        where xz helps — and leaving both behind makes ingest see the same
        transcript under two keys. Losing this delete costs a duplicate;
        losing the upload would cost data, so a failure here is logged and
        the upload still counts. The twin's signature goes either way: its
        bytes are no longer the file's.
        '''
        self.manifest.pop(key, None)
        if key in (self.whole_inventory() or ()):
            self._delete(key, 'stale-twin')

    def _delete(self, key, what):
        '''Delete `key`, logging a failure rather than raising it: every
        caller has already stored what supersedes the object.'''
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
            self.remote.pop(key, None)
        except Exception as e:  # pylint: disable=broad-except
            self.log(f'  {what} delete failed: {key}: {e}')
