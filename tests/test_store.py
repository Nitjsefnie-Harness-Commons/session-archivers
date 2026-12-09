"""The destination: compression policy, manifest, inventory, upload forms.

The three archivers once carried a copy each, and a suite that proved one
thing three times. One implementation, one suite.

It never reaches the network. `store.client()` is the only place a real boto3
client is built; one test reads its endpoint, which sends nothing, and every
`Store` here wraps the stub in `_util.FakeS3`.

What is asserted is the VALUE -- which key an object landed under, what bytes
come back out of it, what the manifest recorded. A stub can make "an upload
happened" true without the upload being right, so "a call was made" is never
the assertion on its own.
"""
# pylint: disable=protected-access
# The machine-id tests swap `_PUBLISH` and read `_DRY_RUN_ID`: through the API
# alone they would be guessing which leg ran.
# pylint: disable=too-few-public-methods
# `_Rival` below stands in for `secrets.token_hex`.
import hashlib
import io
import json
import lzma
import os
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import _util

_STORE = _util.load_package_module("store")
_UPLOADS = _util.load_package_module("uploads")
_SETTINGS = _util.load_package_module("settings")
_DEPLOYED_IDS = _STORE.MACHINE_ID_SOURCES, _STORE.MACHINE_ID_FILE

_BUCKET = "test-bucket"


def _store(client=None, dry_run=False, log=None):
    """A Store over the stub, logging to a list; a 100th line fails, never hangs."""
    client = client or _util.FakeS3(_BUCKET)
    said = [] if log is None else log

    def _log(line):
        assert len(said) < 99, f"logged without end: {line}"
        said.append(line)
    return _STORE.Store(client, _BUCKET, _log, dry_run), client, said


_write = _util.write


def _incompressible(n):
    """`n` bytes xz cannot shrink, reproducibly: high entropy reaches the
    binary leg without depending on one lzma version's ratio."""
    out = bytearray()
    seed = b"session-archivers"
    while len(out) < n:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return bytes(out[:n])


# --- content-type classification ---------------------------------------------

def test_is_text_accepts_the_suffixes_the_archivers_upload_and_no_other(tmp):
    """Suffix-anchored: `.jsonl` inside a name is not a `.jsonl` file."""
    for key in ("sessions/a/wire.jsonl", "x.txt", "y.json", "z.js"):
        assert _STORE.is_text(key), key
    for key in ("archive.tar.gz", "image.png", "wire.jsonl.xz", "noext",
                "a.jsonl.bak", "notes-about-json"):
        assert not _STORE.is_text(key), key


# --- machine identity ----------------------------------------------------------
# `_util.runner` hands every test a machine with no OS id and its own id file.

def _named(text):
    return f"manifests/{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}.json"


def test_the_id_is_the_os_one_else_one_kept_in_a_file_never_the_hostname(tmp):
    """Per machine, so N machines write N manifests; never a hostname's
    guessable hash. With no OS id (macOS, Windows) one is made once and kept."""
    kept = _write(Path(tmp) / "machine-id", " \n")  # torn by a crash: no id
    dry = _STORE.manifest_key(dry_run=True), kept.read_text(encoding="utf-8")
    assert dry == (_named(_STORE._DRY_RUN_ID), " \n"), "a dry run named another id or wrote"
    first = _STORE.manifest_key()
    assert first == _STORE.manifest_key(dry_run=True) == _named(kept.read_text(encoding="utf-8"))
    assert first != _named(socket.gethostname()) and len(kept.read_text(encoding="utf-8")) == 32
    _STORE.MACHINE_ID_SOURCES = (Path(tmp) / "absent", _write(Path(tmp) / "os", "os-id\n"))
    assert _STORE.manifest_key() == _named("os-id")
    assert _DEPLOYED_IDS == ((Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")),
                             Path.home() / ".session-archivers" / "machine-id")


def test_an_id_another_archiver_kept_first_is_the_id_with_or_without_links(tmp):
    """Two archivers starting at once, with or without hard links, name one manifest."""
    kept = Path(tmp) / "machine-id"

    class _Rival:  # keeps its id between this archiver's read and its write
        id = None

        @staticmethod
        def token_hex(_n):
            if _Rival.id:
                _write(kept, _Rival.id)
            return "mine"

    def _no_link(*args):
        refused.append(args)
        raise OSError("no hard links on this filesystem")
    saved, refused = (_STORE.secrets, _STORE._PUBLISH), []
    try:
        for link, rival, named in ((saved[1], "rival", "rival"), (_no_link, "rival", "rival"),
                                   (_no_link, None, "mine")):
            kept.unlink(missing_ok=True)
            _Rival.id, _STORE.secrets, _STORE._PUBLISH = rival, _Rival, link
            assert _STORE.manifest_key() == _named(named) == _named(kept.read_text(encoding="utf-8"))
            assert os.listdir(tmp) == ["machine-id"], "a temporary file was left"
    finally:
        _STORE.secrets, _STORE._PUBLISH = saved
    assert len(refused) == 2, "the no-link rows never reached the publish"


def test_an_id_file_read_error_is_retried_then_raised_never_replaced(tmp):
    """A read that fails is no torn file: the id stays, and a lasting error is raised."""
    class _Flaky(Path):
        errors = 2

        def read_text(self, *args, **kwargs):
            _Flaky.errors -= 1
            if _Flaky.errors >= 0:
                raise PermissionError("in use")
            return super().read_text(*args, **kwargs)
    _STORE.MACHINE_ID_FILE = _Flaky(_write(Path(tmp) / "machine-id", "a" * 32))
    assert _STORE.manifest_key() == _named("a" * 32)
    _Flaky.errors = 9
    try:
        _STORE.manifest_key()
    except PermissionError:
        assert (Path(tmp) / "machine-id").read_text(encoding="utf-8") == "a" * 32
    else:
        raise AssertionError("a read error that never cleared was not raised")


def test_archivers_starting_together_name_one_manifest(tmp):
    """Real threads: a check-then-write create splits about half the rounds."""
    def _key_after(barrier):
        barrier.wait()
        return _STORE.manifest_key()
    for _ in range(12):
        (Path(tmp) / "machine-id").unlink(missing_ok=True)
        with ThreadPoolExecutor(8) as pool:
            keys = set(pool.map(_key_after, [threading.Barrier(8)] * 8))
        assert keys == {_named((Path(tmp) / "machine-id").read_text(encoding="utf-8"))}, keys


# --- credential resolution -----------------------------------------------------

_R2_KEYS = ("R2_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID", "R2_ACCESS_KEY_ID",
            "R2_SECRET_ACCESS_KEY", "R2_JURISDICTION")
_TOKEN = {"R2_ACCESS_KEY_ID": "ak", "R2_SECRET_ACCESS_KEY": "sk"}


class _Deployment:
    """Present exactly these settings, and nothing else, for one test.

    The environment of whoever runs this suite may well carry real R2
    credentials -- this box does -- so they are cleared for the duration
    rather than merely overridden, or the "missing key" test would pass for
    the wrong reason.
    """

    def __init__(self, tmp, **values):
        self._tmp = tmp
        self._values = values
        self._env = {}
        self._dirs = ()

    def __enter__(self):
        self._env = {k: os.environ.pop(k, None) for k in _R2_KEYS}
        self._dirs = (_SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR)
        base = Path(self._tmp) / "settings"
        base.mkdir(parents=True, exist_ok=True)
        (base / "settings.json").write_text(
            json.dumps({"env": self._values}), encoding="utf-8")
        _SETTINGS.SETTINGS_DIR = base
        _SETTINGS.LEGACY_SETTINGS_DIR = Path(self._tmp) / "absent-legacy"
        _SETTINGS._file_env(force=True)
        return self

    def __exit__(self, *_exc):
        _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR = self._dirs
        for key, value in self._env.items():
            if value is not None:
                os.environ[key] = value
        _SETTINGS._file_env(force=True)
        return False


def test_r2_config_and_the_client_endpoint_built_from_it(tmp):
    """The Cloudflare account is the fallback: the bucket lives in it, so one
    value, not two that drift. An account id already carrying its
    jurisdiction keeps working."""
    for present, account, host in (
            ({"R2_ACCOUNT_ID": "acct-1"}, "acct-1", "acct-1"),
            ({"CLOUDFLARE_ACCOUNT_ID": "cf-acct"}, "cf-acct", "cf-acct"),
            ({"R2_ACCOUNT_ID": "acct-1", "R2_JURISDICTION": "fedramp"}, "acct-1", "acct-1.fedramp"),
            ({"R2_ACCOUNT_ID": "acct-1", "R2_JURISDICTION": ""}, "acct-1", "acct-1"),
            ({"R2_ACCOUNT_ID": "acct-1.eu"}, "acct-1.eu", "acct-1.eu")):
        with _Deployment(tmp, **present, **_TOKEN):
            assert _STORE.r2_config() == (account, "ak", "sk"), present
            assert _STORE.client().meta.endpoint_url == (
                f"https://{host}.r2.cloudflarestorage.com"), present


def test_r2_config_refuses_to_run_half_configured(tmp):
    """Uploading nowhere silently is worse than not starting."""
    full = {"R2_ACCOUNT_ID": "a", **_TOKEN}
    for missing, dropped in (("CLOUDFLARE_ACCOUNT_ID", "R2_ACCOUNT_ID"),
                             ("R2_ACCESS_KEY_ID",) * 2, ("R2_SECRET_ACCESS_KEY",) * 2):
        with _Deployment(tmp, **{k: v for k, v in full.items() if k != dropped}):
            try:
                _STORE.r2_config()
            except SystemExit as e:
                assert missing in str(e), f"{missing} not named in: {e}"
            else:
                raise AssertionError(f"ran without {missing}")


# --- the bucket a Store is pointed at ------------------------------------------

def test_a_store_only_ever_touches_the_bucket_it_was_given(tmp):
    """Three archivers, three buckets -- the Store must not be able to
    address another one. The stub raises on any other bucket name."""
    client = _util.FakeS3("kimi")
    dest = _STORE.Store(client, "kimi", [].append)
    dest.inventory()
    assert dest.upload_bytes(b"{}", "sessions/h/project.json")
    assert not dest.upload_bytes(b"{}", "sessions/h/project.json"), "recorded, so not stored twice"
    dest.save_manifest()
    assert (client.puts, client.objects["sessions/h/project.json"], dest.remote["sessions/h/project.json"],
            client.deletes) == (["sessions/h/project.json"], b"{}", 2, []), "and no manifest: none changed"
    # Nothing in Store is module-level, so two can coexist in one process.
    claude_client = _util.FakeS3("claude")
    _STORE.Store(claude_client, "claude", [].append).upload_bytes(b"a", "k")
    dest.upload_bytes(b"bb", "k")
    assert (claude_client.objects, client.objects["k"]) == ({"k": b"a"}, b"bb")


# --- manifest round-trip --------------------------------------------------------

def test_a_hostname_named_manifest_is_read_until_the_new_one_is_saved(tmp):
    """A machine with no OS id once named it by its hostname's hash. Its
    entries carry over, so nothing re-uploads; the old object goes once the
    new one is written, changed or not, a failed delete at the next save. A
    reader fetches the manifest with get_object and json.loads, nothing else."""
    legacy = _named(socket.gethostname())
    dest, client, said = _store()
    client.objects = {legacy: b'{"k": [1, 2]}', "a": b"", "b": b""}
    client.fail_deletes.add(legacy)
    for _ in range(3):
        dest.inventory()
        assert dest.load_manifest() == {"k": [1, 2]}
        dest.save_manifest()
        client.fail_deletes.clear()
    key = _STORE.manifest_key()
    assert (client.puts, client.deletes, sorted(client.objects)) == ([key, key], [legacy], ["a", "b", key]), "run 3 idle; a HEAD saw the legacy one past page 1"
    assert said == [f"manifest saved: {key} (1 entries)", f"  legacy manifest delete failed: "
                    f"{legacy}: delete refused: {legacy}", f"manifest saved: {key} (1 entries)"]


def test_a_machine_with_an_os_id_leaves_a_hostname_named_manifest_alone(tmp):
    """Its manifest name never changed: that object is another machine's."""
    _STORE.MACHINE_ID_SOURCES = (_write(Path(tmp) / "os", "os-id"),)
    dest, client, _ = _store()
    client.objects = {_named(socket.gethostname()): b'{"k": [1, 2]}'}
    for loaded in ({}, {"n": [3, 4]}):  # run 2's inventory lists its own
        dest.inventory()
        assert dest.load_manifest() == loaded
        dest.manifest["n"] = [3, 4]
        dest.save_manifest()
    assert (client.deletes, sorted(client.objects)) == ([], sorted([_named(socket.gethostname()), _named("os-id")]))


def test_only_a_manifest_the_run_changed_is_written(tmp):
    key = _STORE.manifest_key()
    for dry, grown, puts in ((False, False, []), (False, True, ["k/w.jsonl.xz", key]), (True, False, []), (True, True, [])):
        src = _write(Path(tmp) / f"{dry}{grown}.jsonl", "x\n" * 100)
        dest, client, said = _store(dry_run=dry)
        client.objects = {"k/w.jsonl.xz": b"", key: json.dumps({"k/w.jsonl.xz": _sig(src)}).encode("utf-8")}
        dest.inventory()
        dest.load_manifest()
        dest.upload_file(_write(src, "x\n" * 101) if grown else src, "k/w.jsonl")
        dest.save_manifest()
        assert (client.puts, json.loads(client.objects[key])) == (puts, dest.manifest), (dry, grown)
        assert ("DRY put manifest" in "".join(said)) == (dry and grown), (dry, grown)


def test_an_absent_corrupt_or_wrong_shape_manifest_reads_as_empty(tmp):
    """None yet on a new machine; a truncated object costs one re-upload, not
    the whole run; a JSON list parses and would break every .get()."""
    for body in (None, b"{not json", b'["a", "b"]'):
        dest, client, _ = _store()
        if body is not None:
            client.objects[_STORE.manifest_key()] = body
        assert dest.load_manifest() == {}, body


# --- inventory -------------------------------------------------------------------

def test_a_run_lists_one_page_and_the_whole_bucket_only_for_the_delete_gate(tmp):
    """A list page (1000 keys on R2) is billed: till the gate lists them all an
    upload trusts its signature and a key past those listed is a HEAD; a write
    past them lists the rest first, so it never adds a page to the base's."""
    dest, client, _ = _store(_util.FakeS3(_BUCKET, page_size=3))
    src = _write(Path(tmp) / "w.jsonl", "{}\n", days_old=1)
    client.objects, dest.manifest = {f"k{i:03d}": b"x" * (i + 1) for i in range(9)}, {"w.jsonl.xz": _sig(src), "k001.jsonl.xz": _sig(src)}
    assert dest.inventory() == {"k000": 1, "k001": 2, "k002": 3}
    assert not dest.upload_file(src, "w.jsonl") and dest.needs("k001.jsonl", _sig(src)), "skipped on its signature alone past page 1, never inside it"
    assert not dest.upload_bytes(b"xx", "k001") and dest.upload_bytes(b"q", "k0010") and not dest.upload_bytes(b"x" * 8, "k007")
    assert (client.heads, client.puts, client.pages) == (["k007"], ["k0010"], 1), "k0010 sorts inside page 1: absent, no HEAD"
    with mock.patch.object(client, "head_object", side_effect=RuntimeError("HEAD refused")):
        assert not dest.upload_bytes(b"x" * 9, "k008") and (client.puts, client.pages) == (["k0010"], 3), "a failed HEAD: the base's 3 pages hold k008, so no PUT"
    assert dest.upload_bytes(b"y", "k009") and (client.heads, client.pages) == (["k007"], 3), "listed whole: no HEAD, no page more"
    assert not dest.holds(src, "w.jsonl") and "w.jsonl.xz" not in dest.manifest, "signed, yet not in the whole list"
    assert dest.whole_inventory() == {**{f"k{i:03d}": i + 1 for i in range(9)}, "k0010": 1, "k009": 1}
    assert dest.upload_bytes(b"z", "k999") and client.heads == ["k007"], "listed whole, so no HEAD"
    dest.manifest = {"w.jsonl.xz": _sig(src)}
    assert dest.upload_file(src, "w.jsonl") and dest.holds(src, "w.jsonl") and client.pages == 3, "listed whole, a signature alone skips nothing"


def _sig(path):
    st = path.stat()
    return [st.st_mtime_ns, st.st_size]


def test_holds_recognises_every_storage_form_of_the_current_bytes(tmp):
    dest, client, _ = _store()
    text = _write(Path(tmp) / "text.jsonl", "x\n" * 100)
    plain = _write(Path(tmp) / "plain.bin", _incompressible(4096))
    packed = _write(Path(tmp) / "old.jsonl.xz", lzma.compress(b"squeezed"))

    class _Sip(io.FileIO):
        def read(self, size=-1):
            assert 0 <= size <= _UPLOADS.CHUNK, f"read({size}) of an uploaded file: past CHUNK, or all of it"
            return super().read(size)
        last = None
    for src, key in ((text, "a/text.jsonl"), (plain, "a/plain.bin"), (packed, "a/old.jsonl.xz")):
        assert not dest.holds(src, key), key
        with (mock.patch.object(Path, "read_bytes", side_effect=AssertionError("an upload read its file through read_bytes")),
              mock.patch.object(_UPLOADS, "open", lambda path, _mode: setattr(_Sip, "last", _Sip(path)) or _Sip.last, create=True),
              mock.patch.object(client, "put_object", wraps=client.put_object, side_effect=lambda **put: mock.DEFAULT if put["Body"] is _Sip.last or _Sip.last.closed else None)):
            assert dest.upload_file(src, key)
        assert dest.holds(src, key), key
    assert sorted(client.objects) == ["a/old.jsonl.xz", "a/plain.bin", "a/text.jsonl.xz"], "the stub drops an xz put made while its source was open"
    client.fail_puts.add("a/failed.bin")
    failed = _write(Path(tmp) / "failed.bin", b"NEW!")
    try:
        dest.upload_file(failed, "a/failed.bin")
    except RuntimeError as e:
        assert "put refused: a/failed.bin" in str(e)
    else:
        raise AssertionError("the injected put failure never fired")
    assert not dest.holds(failed, "a/failed.bin"), "a failed upload is never held"


def test_holds_needs_the_object_and_the_signature_of_the_current_bytes(tmp):
    """Same size is not same bytes; a manifest entry alone is no proof (the
    object may since have been deleted remotely); a vanished file has
    nothing to compare against."""
    dest, _, _ = _store()
    plain = _write(Path(tmp) / "plain.bin", b"NEW!", days_old=1)
    text = _write(Path(tmp) / "text.jsonl", "{}\n", days_old=1)
    dest.remote = {"a/plain.bin": 4, "a/text.jsonl.xz": 3}
    assert not dest.holds(plain, "a/plain.bin") and not dest.holds(text, "a/text.jsonl"), "same size, no signature"
    dest.manifest = {"a/plain.bin": [_sig(plain)[0] - 1, 4], "a/text.jsonl.xz": [_sig(text)[0] - 1, 3]}
    assert not dest.holds(plain, "a/plain.bin"), "signature of older bytes"
    assert not dest.holds(text, "a/text.jsonl"), "signature of older bytes"
    dest.remote, dest.manifest = {}, {"a/plain.bin": _sig(plain), "a/plain.bin.xz": _sig(plain)}
    assert not dest.holds(plain, "a/plain.bin") and dest.manifest == {}, "signature, no object"
    dest.remote, dest.manifest = {"a/plain.bin": 4}, {"a/plain.bin": _sig(plain)}
    assert dest.holds(plain, "a/plain.bin")
    dest.manifest = {"a/plain.bin": [_sig(plain)[0], 5]}
    assert not dest.holds(plain, "a/plain.bin"), "same mtime, another size: both fields count"
    dest, client, said = _store()
    client.objects, client.fail_page, dest.manifest = {"a": b"", "b": b"", "c": b""}, 2, {"a/plain.bin": _sig(plain)}
    dest.inventory()
    assert dest.upload_file(text, "a/t.jsonl") and not dest.holds(plain, "a/plain.bin") and dest.upload_file(text, "z.jsonl"), "page 2 refused: uploads count"
    assert (client.pages, client.puts, dest.manifest["a/plain.bin"], said) == (2, ["a/t.jsonl.xz", "z.jsonl.xz"], _sig(plain), [
        f"  bucket {_BUCKET!r} not listed whole: RuntimeError('list refused: page 2')",
        *(f"  stale-twin check skipped, bucket not listed whole: {twin}" for twin in ("a/t.jsonl", "z.jsonl"))]), "its cause logged once, a part never read as the whole, an unchecked twin named"
    plain.unlink()
    assert not dest.holds(plain, "a/plain.bin"), "vanished"


def test_upload_dir_keys_by_posix_relative_path_and_holds_dir_reads_them(tmp):
    """The keys must be identical whichever OS uploaded them, nested paths
    included; holds_dir is true only while every file is stored as it is."""
    dest, client, _ = _store()
    root = Path(tmp) / "data"
    _write(root / "top.json", '{"a": 1}', days_old=2)
    blob = _write(root / "nested" / "deep" / "blob.bin", _incompressible(4096), days_old=2)
    assert not dest.holds_dir(root, "p/u/data")
    assert dest.upload_dir(root, "p/u/data") == 2
    assert sorted(client.objects) == ["p/u/data/nested/deep/blob.bin", "p/u/data/top.json.xz"]
    assert dest.holds_dir(root, "p/u/data")
    assert not dest.holds_dir(root, "p/u/other")
    assert dest.upload_dir(root, "p/u/data") == 0  # objects uploaded, not visited
    (Path(tmp) / "empty").mkdir()
    assert dest.upload_dir(Path(tmp) / "empty", "p") == 0 and len(client.objects) == 2
    _write(blob, _incompressible(4096)[::-1], days_old=1)  # same size
    assert not dest.holds_dir(root, "p/u/data"), "one file changed since upload"
    dest.upload_dir(root, "p/u/data")
    _write(root / "late.json", "{}")
    assert not dest.holds_dir(root, "p/u/data"), "one file never uploaded"
    peer, peer_client, _ = _store()
    client.fail_puts.update({"q/top.json.xz", "q/nested/deep/blob.bin", "q/late.json.xz"})
    with mock.patch.object(client, "put_object", wraps=client.put_object) as put:
        done = _STORE.upload_dir_to([dest, peer], root, "q")
    assert (put.call_count, type(done[dest]), done[peer], len(peer_client.objects)) == (1, RuntimeError, 3, 3), "a store whose write raised gets no more of the directory, and its peer all of it"


# --- compression policy ------------------------------------------------------------

def test_text_is_stored_xz_signed_skipped_unchanged_and_redone_changed_unlike_the_manifest(tmp):
    """Readers lzma-decompress the object (stdlib, no dependency). Its size
    cannot be compared to the file's, so the signature makes the next run
    free. No twin, so no delete: one per upload would double the requests."""
    dest, client, _ = _store()
    src = _write(Path(tmp) / "wire.jsonl", '{"a": 1}\n' * 200)
    assert dest.upload_file(src, "k/wire.jsonl")
    assert (lzma.decompress(client.objects["k/wire.jsonl.xz"]), client.objects["k/wire.jsonl.xz"][14:17]) == (src.read_bytes(), b"\x21\x01\x16"), "the block header must name LZMA2 with an 8 MiB dictionary, preset 6's"
    assert "k/wire.jsonl" not in client.objects and client.deletes == []
    assert dest.manifest["k/wire.jsonl.xz"] == _sig(src)
    assert dest.remote["k/wire.jsonl.xz"] == len(client.objects["k/wire.jsonl.xz"])
    assert not dest.upload_file(src, "k/wire.jsonl")
    # A live session directory changes under the archiver mid-run.
    assert not dest.upload_file(Path(tmp) / "gone.jsonl", "k/gone.jsonl")
    assert client.puts == ["k/wire.jsonl.xz"]
    _write(src, "x\n" * 400)
    assert dest.upload_file(src, "k/wire.jsonl")
    assert lzma.decompress(client.objects["k/wire.jsonl.xz"]) == src.read_bytes()
    key, manifest = _STORE.manifest_key(), _write(Path(tmp) / "manifest.json", b'{"a": [1, 2]}')
    assert dest.upload_file(manifest, key) and dest.upload_file(manifest, key), "the manifest signs nothing for itself, so is always written"
    assert (json.loads(client.objects[key]), key in dest.manifest, client.puts[-2:]) == ({"a": [1, 2]}, False, [key, key]), "and never xz'd: json.loads reads it back"


def test_every_write_past_the_listed_page_lists_the_rest_first_never_a_page_more(tmp):
    """Put first, its key would land on a third page past the base's 2."""
    blob, zeros, old = (_write(Path(tmp) / n, b) for n, b in (("b.bin", _incompressible(64)), ("z.bin", b"\0" * 8192), ("o.jsonl.xz", b"xz")))
    for key, write in (("z/b.bin", lambda d: d.upload_file(blob, "z/b.bin")), ("z/z.bin.xz", lambda d: d.upload_file(zeros, "z/z.bin")),
                       ("z/o.jsonl.xz", lambda d: d.upload_file(old, "z/o.jsonl.xz")), ("z/p.json", lambda d: d.upload_bytes(b"{}", "z/p.json")),
                       (_STORE.manifest_key(), lambda d: d.manifest.update(k=[1, 2]) or d.save_manifest())):
        dest, client, _ = _store(_util.FakeS3(_BUCKET, page_size=10))
        client.objects = {f"k{i:02d}": b"" for i in range(20)}
        dest.inventory()
        write(dest)
        assert (client.puts, len(dest.whole_inventory()), client.pages) == ([key], 21, 2), key


def test_a_dry_run_puts_nothing_and_names_what_a_real_run_stores(tmp):
    """A text key always lands at `<key>.xz`; a binary's form is decided by
    compressing it, which a preview skips, so the size stated is the input's.
    What it would upload counts as held: it previews a real run's deletions."""
    dest, client, said = _store(dry_run=True)
    dest.remote = {_named(socket.gethostname()): 2}
    text = _write(Path(tmp) / "wire.jsonl", "x\n" * 1000)
    root = Path(tmp) / "data"
    _write(root / "blob.bin", _incompressible(4096))
    packed = _write(root / "old.jsonl.xz", lzma.compress(b"x"))
    with mock.patch.object(lzma, "LZMACompressor", side_effect=AssertionError("a dry run compressed its input")):
        assert dest.upload_file(text, "k/wire.jsonl") and dest.upload_dir(root, "p") == 2
    assert dest.upload_bytes(b"12345", "k")
    dest.save_manifest()
    assert (client.puts, client.deletes, dest.manifest) == ([], [], {})
    assert not (Path(tmp) / "machine-id").exists(), "a dry run kept an id"
    assert sorted(said) == sorted([
        "  DRY upload k/wire.jsonl.xz "
        "(2,000 B uncompressed; compressed size not computed)",
        "  DRY upload p/blob.bin or p/blob.bin.xz "
        "(4,096 B uncompressed; stored form undetermined until upload)",
        f"  DRY upload p/old.jsonl.xz ({packed.stat().st_size:,} B)",
        "  DRY upload k (5 B)", f"  DRY put manifest {_STORE.manifest_key(dry_run=True)} (0 entries)",
        f"  DRY delete legacy manifest {_named(socket.gethostname())}"])
    assert dest.holds(text, "k/wire.jsonl")
    assert dest.holds_dir(root, "p")
    other = _write(Path(tmp) / "other.jsonl", "y\n")
    assert not dest.holds(other, "k/other.jsonl")  # never planned


# --- stale twins --------------------------------------------------------------------

def test_flipping_form_deletes_the_twin_and_its_signature_or_logs_why_not(tmp):
    """Otherwise ingest sees one transcript under two keys. Losing the delete
    leaves a duplicate; losing the upload loses data, so the upload counts.
    A twin that outlives its delete loses its signature: its bytes are old."""
    plain, packed = _incompressible(4096), b"\0" * 8192
    for first, then, twin, kept, refused, page_1 in (
            (plain, packed, "k/blob.bin", "k/blob.bin.xz", False, "ab"),
            (packed, plain, "k/blob.bin.xz", "k/blob.bin", False, "ab"),
            (plain, packed, "k/blob.bin", "k/blob.bin.xz", True, "ab"),
            (packed, plain, "k/blob.bin.xz", "k/blob.bin", False, ("a", "k/blob.bin"))):
        dest, client, said = _store()
        src = _write(Path(tmp) / "blob.bin", first)
        dest.upload_file(src, "k/blob.bin")
        assert twin in dest.manifest and dest.remote[twin] == len(client.objects[twin])
        # The next run's first page ends before the twin; in the last row at
        # the key put, so only the twin's check lists page 2.
        client.objects.update(dict.fromkeys(page_1, b""))
        dest.inventory()
        if refused:
            client.fail_deletes.add(twin)
        assert dest.upload_file(_write(src, then), "k/blob.bin")
        stored = client.objects[kept]
        assert (lzma.decompress(stored) if kept.endswith(".xz") else stored) == then
        assert (client.deletes, twin in client.objects, twin in dest.remote) == (
            [] if refused else [twin], refused, refused)
        assert dest.manifest == {kept: _sig(src)}
        assert [line for line in said if "delete failed" in line] == (
            [f"  stale-twin delete failed: {twin}: delete refused: {twin}"] if refused else [])


if __name__ == "__main__":
    raise SystemExit(_util.runner(_util.collect(dict(globals()))))
