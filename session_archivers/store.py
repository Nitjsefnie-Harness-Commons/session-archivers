"""How an archiver talks to its bucket: one manifest format.

Each archiver keeps its OWN bucket — R2_BUCKET_CLAUDE, R2_BUCKET_KIMI,
R2_BUCKET_CODEX, three separate destinations, and `Store` takes the bucket
name as an argument precisely so nothing here can quietly merge them. What is
shared is the WAY each one is written to, so a dashboard reads all three the
same way.

The three archivers walk three different trees — Claude by project directory,
Kimi by working directory, Codex in date buckets — but everything downstream
of "here is a file, here is the key it belongs under" is the same for all
three, and lives here and in uploads.py. What the destination guarantees:

  * KEY LAYOUT is the archiver's business, not this module's — it takes the
    key it is given.
  * COMPRESSION is uniform. Text types are always stored xz at `<key>.xz`,
    even when tiny (uniformity is worth more to a reader than the bytes a
    small file loses); every other type only when xz genuinely shrinks it.
    Readers inflate `.xz` keys transparently, with no third-party
    dependency, because lzma is stdlib.
  * The MANIFEST is per machine, `manifests/<machine-hash>.json`, plain JSON,
    never compressed. It records `{store_key: [mtime_ns, size]}`, the local
    file's signature when it was stored, for every object `upload_file` or
    `upload_dir` stores in any form (the manifest itself excepted);
    `upload_bytes`, which stores markers and kept prompt history, signs
    nothing. A remote size cannot decide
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
from .uploads import (MANIFEST_PREFIX, _dir_keys, _signature, is_text,
                      open_binary, upload_dir_to, upload_file_to)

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


def _stored_forms(key):
    '''Every key `upload_file` can store `key` under.'''
    return (key,) if key.endswith('.xz') else (key + '.xz', key)


def _settled(outcome):
    '''One store's result, or its exception raised.'''
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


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

    A list page is a Class A request: a run lists one, the rest only for a
    delete gate, a stale twin, `stored` or a write past the last key listed.
    Till then a signature alone counts only past it, where `_size` is a Class
    B HEAD; the lock keeps what a run listed true. R2 answers a missing key
    with a generic error, not NoSuchKey, so a failed HEAD reads as absent,
    unlogged.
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
        # The put condition holding each form `stored` read to what it read.
        self._unchanged = {}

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
            except Exception as e:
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

    def _put(self, key, body, size=None):
        '''One PutObject: a multipart upload bills three requests or more.'''
        # A key past the last listed would add a page the whole listing pays.
        if self._truncated and key > self._last:
            self.whole_inventory()
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body, **self._unchanged.get(key, {}))
        self.remote[key] = len(body) if size is None else size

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
            except Exception:
                continue
            if isinstance(manifest, dict):
                self.manifest = manifest
                break
        self._loaded = dict(self.manifest)
        return self.manifest

    def stored(self, key):
        '''The content of each form of `key` the bucket holds, `.xz` inflated;
        a later put over a form fails unless it still holds what was read
        (R2 checks as the write commits). Raises when it cannot list the
        bucket whole or read a listed form.'''
        remote = self.whole_inventory()
        if remote is None:
            raise RuntimeError(f'bucket {self.bucket!r} not listed whole')
        contents = []
        # shortcut: each form is held whole in memory; stream it if history files can grow large.
        for form in _stored_forms(key):
            self._unchanged[form] = {'IfNoneMatch': '*'}
            if form in remote:
                got = self.client.get_object(Bucket=self.bucket, Key=form)
                self._unchanged[form] = {'IfMatch': got['ETag']}
                body = got['Body'].read()
                contents.append(lzma.decompress(body) if form.endswith('.xz') else body)
        return contents

    def save_manifest(self):
        '''Write this machine's manifest if the run changed it, a dry run
        also if it planned an upload, or the bucket holds the legacy-named
        one, then delete that: after the write, so a failed write loses no
        entries. A dry run only logs the write.'''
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
                   and (form in self.remote or (self._truncated and form > self._last))
                   for form in _stored_forms(key))

    def signed_newer(self, key, mtime_ns):
        '''A form of `key` is signed with a later mtime than `mtime_ns`.'''
        return any(self.manifest.get(form, [mtime_ns])[0] > mtime_ns
                   for form in _stored_forms(key))

    # --- uploads -------------------------------------------------------------

    def upload_file(self, local_path, key, opener=open_binary):
        '''Upload `local_path` under `key`. True when an upload happened.

        Skips while a stored form carries this file's signature, never on
        size alone, and a file gone since the walk. The stale twin is deleted
        whenever the chosen form flips. Where it chooses the form, it streams
        the binary file `opener(local_path)` through xz, so memory stays
        bounded and a file kept compressed on disk is stored inflated.
        '''
        return _settled(upload_file_to([self], local_path, key, opener)[self])

    def needs(self, key, sig):
        '''Whether `upload_file_to` stores `key`: an unsigned one always.'''
        return sig is None or not self._held(key, sig)

    def preview(self, key, size, sig):
        '''Only text is always xz; any other form is decided by compressing,
        which a preview skips. An `.xz` or unsigned key is stored as it is.'''
        self._planned.add(key)
        if sig is None or key.endswith('.xz'):
            self.log(f'  DRY upload {key} ({size:,} B)')
        elif is_text(key):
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
        if self._truncated and key > self._last:
            self.whole_inventory()  # the listing the put pays for anyway
            if self.remote.get(key) == len(body):
                return False
        self._put(key, body)
        return True

    def upload_dir(self, local_dir, prefix):
        '''Upload every file under `local_dir`, keyed by its POSIX-spelled
        relative path so the keys are identical whichever OS uploaded them.

        Returns the number of objects uploaded, not files visited.
        '''
        return _settled(upload_dir_to([self], local_dir, prefix)[self])

    # --- storage forms -------------------------------------------------------

    def put_form(self, key, body, size, sig, twin=None):
        '''Put the binary file `body`, from its start, as `key`; sign it with
        `sig` unless None, and drop `twin`, the other form, if given. Called
        by uploads.upload_file_to, which chooses the form.'''
        body.seek(0)
        self._put(key, body, size)
        if sig is not None:
            self.manifest[key] = sig
        if twin is not None:
            self._drop_stale_twin(twin)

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
        remote = self.whole_inventory()
        if remote is None:
            self.log(f'  stale-twin check skipped, bucket not listed whole: {key}')
        elif key in remote:
            self._delete(key, 'stale-twin')

    def _delete(self, key, what):
        '''Delete `key`, logging a failure rather than raising it: every
        caller has already stored what supersedes the object.'''
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key)
            self.remote.pop(key, None)
        except Exception as e:
            self.log(f'  {what} delete failed: {key}: {e}')
