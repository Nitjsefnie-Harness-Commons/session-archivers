"""What each archiver does with its own tree, and what its main() drives.

The destination is tested once in test_store.py and the host scaffolding once
in test_runtime.py. What is left, and what genuinely differs between the
three, is the WALK: which files an archiver finds, which key it files each one
under, what it counts, and what it is willing to delete afterwards.

Off the network throughout. Every test builds a Store around `_util.FakeS3`;
the two-per-archiver main() tests replace `store.client` so the real one is
never called.

Each test rebinds the module-level directory constants it needs onto the
temp dir and restores them -- see `sandbox`. A test that forgot would archive,
and then delete, the session history of whoever ran the suite.
"""
# pylint: disable=too-many-lines,protected-access
# The archivers are scripts: `_retirable` and `_workdir_from_state` are
# private because nothing imports them, not because there is an API in front.
import builtins
import contextlib
import hashlib
import json
import lzma
import os
import shutil
import socket
import sqlite3
import sys
import time
from compression import zstd
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import _util
from botocore.exceptions import ClientError

_CLAUDE = _util.load_package_module("claude")
_CODEX = _util.load_package_module("codex")
_KIMI = _util.load_package_module("kimi")
_STORE = _util.load_package_module("store")

_BUCKET = "test-bucket"
_ZAI_BUCKET = "zai-bucket"
_LOCAL_BUCKET = "local-bucket"
_OPENROUTER_BUCKET = "openrouter-bucket"
_LEGACY = f"manifests/{hashlib.sha256(socket.gethostname().encode()).hexdigest()[:16]}.json"


class RoutingS3:  # pylint: disable=too-few-public-methods
    """Dispatch every call to the FakeS3 that owns the bucket it names.

    The claude archiver talks to several buckets — one client, one Store per
    bucket — so its main() tests hand the stub a routing table instead of a
    single bucket. A call naming a bucket no stub owns fails here rather
    than passing quietly, which is what lets a test catch a misrouted
    upload. Listing a bucket in `refused` raises R2's missing-bucket error.
    """

    def __init__(self, *fakes, refused=()):
        self.by_bucket = {fake.bucket: fake for fake in fakes}
        self.refused = refused

    def _pick(self, bucket):
        fake = self.by_bucket.get(bucket)
        if fake is None:
            raise AssertionError(f"no stub owns bucket {bucket!r}")
        return fake

    def __getattr__(self, name):  # every other operation names its bucket
        return lambda **kwargs: getattr(self._pick(kwargs["Bucket"]), name)(**kwargs)

    def get_paginator(self, name):
        outer, real = self, name

        class _Page:
            def paginate(self, **kwargs):
                fake = outer._pick(kwargs["Bucket"])
                if fake.bucket in outer.refused:
                    raise ClientError({"Error": {"Code": "NoSuchBucket"}}, "ListObjectsV2")
                yield from fake.get_paginator(real).paginate(**kwargs)

        return _Page()


@contextlib.contextmanager
def sandbox(mod, **attrs):
    """Point one archiver's module-level constants at a temp tree."""
    saved = {k: getattr(mod, k) for k in attrs}
    for key, value in attrs.items():
        setattr(mod, key, value)
    try:
        yield
    finally:
        for key, value in saved.items():
            setattr(mod, key, value)


def _dest(dry_run=False):
    """A Store over the stub, plus the client and the lines it logged."""
    client = _util.FakeS3(_BUCKET)
    said = []
    return _STORE.Store(client, _BUCKET, said.append, dry_run), client, said


def _dests(dry_run=False):
    """One Store per bucket over two stubs, plus the stubs and the log."""
    claude_client = _util.FakeS3(_BUCKET)
    zai_client = _util.FakeS3(_ZAI_BUCKET)
    said = []
    return (_STORE.Store(claude_client, _BUCKET, said.append, dry_run),
            _STORE.Store(zai_client, _ZAI_BUCKET, said.append, dry_run),
            claude_client, zai_client, said)


def _route(bucket, said):
    """One more bucket's Store, logging into `said`, and its stub."""
    client = _util.FakeS3(bucket)
    return _STORE.Store(client, bucket, said.append), client


class _SkippingStore(_STORE.Store):  # pylint: disable=too-few-public-methods
    """A Store whose upload of any key containing a fragment is a silent
    no-op: no exception, no failure counted, nothing stored. It stands for
    an upload that reported nothing wrong and left nothing verifiable in the
    bucket, so a test through it controls the delete gate itself, apart from
    the walks' exception handling."""

    def __init__(self, *args, skip=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.skip = tuple(skip)
        self.skipped = []

    def needs(self, key, sig):
        if any(fragment in key for fragment in self.skip):
            self.skipped.append(key)
            return False
        return super().needs(key, sig)


def _skipping_dest(*fragments):
    """`_dest()` with a store that silently skips keys naming a fragment."""
    client = _util.FakeS3(_BUCKET)
    said = []
    return (_SkippingStore(client, _BUCKET, said.append, skip=fragments), client, said)


_KEPT = "kept, not verified in the bucket"
"""The line a walk logs for a session it left in place for that reason."""


_write, _age = _util.write, _util.age


def _cutoff(days=3):
    return time.time() - days * 86400


def _claude_walk(tmp, dest, zai, cutoff, **routes):
    """`archive_projects` over `<tmp>/projects`, caching to providers.json."""
    with sandbox(_CLAUDE, PROJECTS_DIR=Path(tmp) / "projects", PROVIDER_CACHE=Path(tmp) / "providers.json"):
        return _CLAUDE.archive_projects(dest, zai, cutoff, **routes)


def _kc_walk(kc, dest, cutoff):
    with sandbox(_KIMI, KIMI_CODE_DIR=kc, KC_SESSIONS_DIR=kc / "sessions"):
        return _KIMI.archive_kimi_code_sessions(dest, cutoff)


def _legacy_walk(tmp, dest, cutoff):
    """Kimi's `archive_sessions` over `<tmp>/kimi`."""
    kimi_dir = Path(tmp) / "kimi"
    with sandbox(_KIMI, KIMI_DIR=kimi_dir, SESSIONS_DIR=kimi_dir / "sessions"):
        return _KIMI.archive_sessions(dest, cutoff)


def _run_main(mod, tmp, argv, client, zai_client=None, local_client=None, openrouter_client=None, refused=(), **attrs):
    """Drive an archiver's main() with the stub client and a sandboxed tree.

    `zai_client` / `local_client` / `openrouter_client` are for the claude
    archiver, which talks to four buckets — one client, one Store per bucket.
    The stub becomes a router and ZAI_BUCKET / LOCAL_BUCKET / OPENROUTER_BUCKET
    are sandboxed to the stubs' own bucket names; a local and an openrouter
    stub are made when only a zai one is given, so the router owns every
    bucket main() opens; the router refuses to list the buckets `refused` names.
    """
    saved_argv = sys.argv
    saved_client = _STORE.client
    attrs.setdefault("BUCKET", _BUCKET)
    if zai_client is not None:
        attrs.setdefault("ZAI_BUCKET", zai_client.bucket)
        if local_client is None:
            local_client = _util.FakeS3(_LOCAL_BUCKET)
        attrs.setdefault("LOCAL_BUCKET", local_client.bucket)
        if openrouter_client is None:
            openrouter_client = _util.FakeS3(_OPENROUTER_BUCKET)
        attrs.setdefault("OPENROUTER_BUCKET", openrouter_client.bucket)
    attrs.setdefault("LOG_FILE", Path(tmp) / "archive.log")
    attrs.setdefault("LOCK_FILE", Path(tmp) / "run.lock")
    if mod is _CLAUDE:
        attrs.setdefault("PROVIDER_CACHE", Path(tmp) / "providers.json")
    if mod is _CODEX:
        # main() prunes the thread-history DB; never the real one.
        attrs.setdefault("ARCHIVED_SESSIONS_DIR", Path(tmp) / "archived_sessions")
        attrs.setdefault("WRITER_LOCKS_DIR", Path(tmp) / "thread-writer-locks")
        attrs.setdefault("THREAD_HISTORY_DB", Path(tmp) / "thread_history_1.sqlite")
    try:
        sys.argv = argv
        if zai_client is not None:
            router = RoutingS3(client, zai_client, local_client, openrouter_client, refused=refused)
            _STORE.client = lambda: router
        else:
            _STORE.client = lambda: client
        with sandbox(mod, **attrs):
            code = mod.main()
        log_path = attrs["LOG_FILE"]
        written = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
        return code, written
    finally:
        sys.argv = saved_argv
        _STORE.client = saved_client


# --- claude: archive_projects --------------------------------------------------

def test_claude_archives_a_transcript_and_its_data_dir(tmp):
    """And keeps both: the transcript is fresh."""
    projects = Path(tmp) / "projects"
    uuid = "1111-2222"
    jsonl = _write(projects / "-root-proj" / f"{uuid}.jsonl", _session_body(_claude_entries()))
    _write(projects / "-root-proj" / uuid / "tasks.json", "{}")
    dest, zai, client, zai_client, _ = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (2, 0, 0, 0)
    assert sorted(client.objects) == [
        f"-root-proj/{uuid}/{uuid}.jsonl.xz",
        f"-root-proj/{uuid}/data/tasks.json.xz",
    ]
    assert zai_client.objects == {}
    assert jsonl.exists() and (jsonl.parent / uuid / "tasks.json").exists()


def test_claude_deletes_a_stale_transcript_and_its_data_dir(tmp):
    projects = Path(tmp) / "projects"
    uuid = "aaaa-bbbb"
    jsonl = _write(projects / "p" / f"{uuid}.jsonl", _session_body(_claude_entries()), days_old=10)
    data = _write(projects / "p" / uuid / "blob.json", "{}")
    dest, zai, client, _, said = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (2, 1, 0, 0)
    assert not jsonl.exists()
    assert not data.parent.exists()
    assert f"p/{uuid}/{uuid}.jsonl.xz" in client.objects
    assert not any(_KEPT in line for line in said), said


def test_claude_dry_run_uploads_nothing_and_deletes_nothing(tmp):
    """A stale transcript with its data dir, and a stale orphan dir."""
    projects = Path(tmp) / "projects"
    uuid = "iiii-jjjj"
    jsonl = _write(projects / "p" / f"{uuid}.jsonl", _session_body(_claude_entries()), days_old=10)
    data = _write(projects / "p" / uuid / "blob.json", "{}")
    orphan = projects / "p" / "mmmm-nnnn"
    _write(orphan / "wire.jsonl", _session_body(_claude_entries()))
    _age(orphan, 10)
    dest, zai, client, zai_client, said = _dests(dry_run=True)
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (3, 2, 0, 0)
    assert client.puts == [] and zai_client.puts == []
    assert jsonl.exists() and data.exists() and orphan.exists()
    for line in (f"  DRY rm {jsonl}", f"  DRY rmtree {data.parent}", f"  DRY rmtree {orphan}"):
        assert line in said, (line, said)


def test_claude_archives_an_orphan_uuid_dir(tmp):
    """A data dir whose transcript is already gone still holds artifacts,
    routed by the transcript inside it."""
    projects = Path(tmp) / "projects"
    orphan = projects / "p" / "cccc-dddd"
    _write(orphan / "wire.jsonl", _session_body(_claude_entries()))
    _write(orphan / "out.txt", "left behind")
    _write(projects / "p" / "zz04-orphan" / "wire.jsonl", _session_body(_glm_entries()))
    dest, zai, client, zai_client, _ = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (3, 0, 0, 0)
    assert sorted(client.objects) == ["p/cccc-dddd/data/out.txt.xz",
                                      "p/cccc-dddd/data/wire.jsonl.xz"]
    assert list(zai_client.objects) == ["p/zz04-orphan/data/wire.jsonl.xz"]


def test_claude_deletes_a_stale_orphan_dir(tmp):
    projects = Path(tmp) / "projects"
    orphan = projects / "p" / "eeee-ffff"
    _write(orphan / "wire.jsonl", _session_body(_claude_entries()))
    _write(orphan / "out.txt", "left behind")
    _age(orphan, 10)
    dest, zai, _, _, said = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (2, 1, 0, 0)
    assert not orphan.exists()
    assert not any(_KEPT in line for line in said), said


def test_claude_never_archives_memory_tasks_or_a_loose_file_in_projects(tmp):
    """memory/ and tasks/ are working state, not session history, and memory/
    is private; a loose file where a project should be is no project."""
    projects = Path(tmp) / "projects"
    _write(projects / "p" / "memory" / "note.md", "private")
    _write(projects / "p" / "tasks" / "t.output", "scratch")
    _write(projects / "stray.txt", "not a project")
    dest, zai, client, zai_client, _ = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (0, 0, 0, 0)
    assert client.objects == {} and zai_client.objects == {}


def test_claude_does_not_delete_a_transcript_whose_upload_failed(tmp):
    """A failed upload must never take the only copy with it, and its data
    dir is not uploaded either."""
    projects = Path(tmp) / "projects"
    jsonl = _write(projects / "p" / "doomed.jsonl", _session_body(_claude_entries()), days_old=10)
    _write(projects / "p" / "doomed" / "blob.json", "{}")
    dest, zai, client, _, said = _dests()
    client.fail_puts.add("p/doomed/doomed.jsonl.xz")
    assert (_claude_walk(tmp, dest, zai, _cutoff()), client.puts) == ((0, 0, 1, 0), [])
    assert jsonl.exists()
    assert any("upload failed" in line for line in said)


def test_claude_does_not_delete_when_the_data_dir_upload_failed(tmp):
    projects = Path(tmp) / "projects"
    uuid = "gggg-hhhh"
    jsonl = _write(projects / "p" / f"{uuid}.jsonl", _session_body(_claude_entries()), days_old=10)
    _write(projects / "p" / uuid / "blob.json", "{}")
    dest, zai, client, _, said = _dests()
    client.fail_puts.add(f"p/{uuid}/data/blob.json.xz")
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (1, 0, 1, 0)
    assert jsonl.exists()
    assert any("not deleting either" in line for line in said)


def _same_size_stale_blob(tmp):
    """An old session whose data-dir blob changed to bytes of the same
    length as the copy already in the bucket."""
    projects = Path(tmp) / "projects"
    uuid = "oooo-pppp"
    jsonl = _write(projects / "p" / f"{uuid}.jsonl", _session_body(_claude_entries()), days_old=10)
    blob = _write(projects / "p" / uuid / "blob.bin", b"NEW!")
    dest, zai, client, _, said = _dests()
    client.objects = {f"p/{uuid}/data/blob.bin": b"OLD!"}
    dest.inventory()
    return jsonl, blob, dest, zai, client, said


def test_claude_reuploads_a_same_size_changed_blob_before_deleting(tmp):
    """The bucket's `OLD!` is the same length as the local `NEW!`; deleting
    the session on that evidence would lose the update."""
    jsonl, blob, dest, zai, client, _ = _same_size_stale_blob(tmp)
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (2, 1, 0, 0)
    assert client.objects["p/oooo-pppp/data/blob.bin"] == b"NEW!"
    assert "p/oooo-pppp/data/blob.bin" in client.puts
    assert not jsonl.exists() and not blob.exists()


def test_claude_keeps_the_session_when_the_blob_reupload_fails(tmp):
    jsonl, blob, dest, zai, client, said = _same_size_stale_blob(tmp)
    client.fail_puts.add("p/oooo-pppp/data/blob.bin")
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (1, 0, 1, 0)
    assert any("put refused: p/oooo-pppp/data/blob.bin" in line
               for line in said), said
    assert client.objects["p/oooo-pppp/data/blob.bin"] == b"OLD!"
    assert jsonl.exists() and blob.read_bytes() == b"NEW!"


def test_claude_counts_a_failed_orphan_upload_and_keeps_the_dir(tmp):
    projects = Path(tmp) / "projects"
    orphan = projects / "p" / "kkkk-llll"
    _write(orphan / "wire.jsonl", _session_body(_claude_entries()))
    _write(orphan / "out.txt", "left behind")
    _age(orphan, 10)
    dest, zai, client, _, said = _dests()
    client.fail_puts.add("p/kkkk-llll/data/out.txt.xz")
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (0, 0, 1, 0)
    assert orphan.exists()
    assert any("orphan uuid_dir" in line for line in said)


def test_claude_keeps_a_session_a_route_left_unverified(tmp):  # pylint: disable=too-many-locals
    """One route's upload of one key silently does nothing: no exception, no
    failure counted, so only the gate can keep the session, and every route
    the session went to must hold it all: zai, the last in route order, and
    claude, the first, when multi-family."""
    glm, multi = ("glm-5.3-flash",), ("claude-opus-5", "glm-5.3-flash")
    for label, models, skipper, skip in (
            ("transcript", glm, _ZAI_BUCKET, "p/u/u.jsonl"),
            ("data", glm, _ZAI_BUCKET, "p/u/data/out.txt"),
            ("multi transcript", multi, _ZAI_BUCKET, "p/u/u.jsonl"),
            ("multi data", multi, _ZAI_BUCKET, "p/u/data/out.txt"),
            ("multi, first route", multi, _BUCKET, "p/u/u.jsonl"),
            ("orphan", glm, _ZAI_BUCKET, "p/u/data/out.txt"),
            ("multi orphan", multi, _ZAI_BUCKET, "p/u/data/out.txt"),
            ("multi orphan, first route", multi, _BUCKET, "p/u/data/out.txt")):
        home = Path(tmp) / label
        session = home / "projects" / "p" / "u"
        if "orphan" in label:
            local = [_write(session / "wire.jsonl", _session_for(*models))]
            keys, kept = ["p/u/data/wire.jsonl", "p/u/data/out.txt"], session
        else:
            local = [_write(session.parent / "u.jsonl", _session_for(*models),
                            days_old=10)]
            keys, kept = ["p/u/u.jsonl", "p/u/data/out.txt"], local[0]
        local.append(_write(session / "out.txt", "{}"))
        if "orphan" in label:
            _age(session, 10)
        said, fakes = [], (_util.FakeS3(_BUCKET), _util.FakeS3(_ZAI_BUCKET))
        dest, zai = (_SkippingStore(fake, fake.bucket, said.append,
                                    skip=[skip] * (fake.bucket == skipper))
                     for fake in fakes)
        assert _claude_walk(home, dest, zai, _cutoff()) == (len(models) * 2 - 1, 0, 0, 0), label
        assert dest.skipped + zai.skipped == [skip], label
        for fake, routed in zip(fakes, (len(models) > 1, True)):
            held = {k + ".xz" for k in keys if (fake.bucket, k) != (skipper, skip)}
            assert set(fake.objects) == (held if routed else set()), label
        assert all(path.exists() for path in local), label
        assert any(_KEPT in line and str(kept) in line for line in said), label


def test_claude_on_a_machine_with_no_projects_dir(tmp):
    dest, zai, _, _, _ = _dests()
    assert _claude_walk(Path(tmp) / "absent", dest, zai, 0) == (0, 0, 0, 0)


def test_claude_cleanup_sweeps_all_three_scratch_dirs(tmp):
    root = Path(tmp) / "claude-home"
    stale_debug = _write(root / "debug" / "old.log", "x", days_old=10)
    fresh_debug = _write(root / "debug" / "new.log", "x")
    stale_tel = _write(root / "telemetry" / "old.jsonl", "x", days_old=10)
    hist, rewind = (_write(root / "file-history" / uuid / "a.txt", "x").parent for uuid in ("ended", "running"))
    _age(hist, 10)
    _age(rewind, 10)
    _write(root / "sessions" / "1.json", json.dumps({"pid": os.getpid(), "sessionId": "running"}))
    with sandbox(_CLAUDE, PROJECTS_DIR=root / "projects", DEBUG_DIR=root / "debug",
                 FILE_HISTORY_DIR=root / "file-history", TELEMETRY_DIR=root / "telemetry"):
        _CLAUDE.cleanup_local(_cutoff(), False, print)
    assert not stale_debug.exists()
    assert fresh_debug.exists()
    assert not stale_tel.exists()
    assert not hist.exists() and rewind.exists()


# --- claude: main ----------------------------------------------------------------

def _claude_main(tmp, args, client, **attrs):
    """`_run_main` for claude over `<tmp>/projects`, scratch dirs absent and a
    zai stub unless the test names its own."""
    attrs.setdefault("zai_client", _util.FakeS3(_ZAI_BUCKET))
    attrs.setdefault("PROJECTS_DIR", Path(tmp) / "projects")
    for name in ("DEBUG_DIR", "FILE_HISTORY_DIR", "TELEMETRY_DIR"):
        attrs.setdefault(name, Path(tmp) / "absent")
    return _run_main(_CLAUDE, tmp, ["archive-claude-sessions", *args], client, **attrs)


def test_claude_main_archives_uploads_and_saves_only_the_manifests_it_changed(tmp):
    """Each archiver has its own R2_BUCKET_*; the stub refuses any other. A
    PUT and a list page are billed: a bucket's manifest is written only by a
    run that changed it, and only the upload lists past a first page, never
    more than the base, so the idle second run lists one a bucket at any size."""
    body, key = _session_body(_claude_entries()), _STORE.manifest_key()
    for n in (11, 250):
        home = _write(Path(tmp) / str(n) / "projects" / "p" / "s1.jsonl", body).parents[2]
        fakes = [_util.FakeS3(bucket, page_size=10) for bucket in ("claude-only", "zai-only", _LOCAL_BUCKET, _OPENROUTER_BUCKET)]
        for fake in fakes:
            fake.objects = {f"a/{i:03d}": b"" for i in range(n)}  # each upload sorts past page 1
        for run, known, uploaded, pages in ((1, 4, 1, [-(-n // 10), 1, 1, 1]), (2, 3, 0, [-(-n // 10) + 1, 2, 2, 2])):
            code, out = _claude_main(home, ["--days", "3"], fakes[0], zai_client=fakes[1], local_client=fakes[2],
                                     openrouter_client=fakes[3], BUCKET="claude-only", LOG_FILE=home / f"{run}.log")
            assert (code, [fake.puts for fake in fakes], fakes[0].conditioned) == (0, [["p/s1/s1.jsonl.xz", key], [], [], []], []), run
            assert [fake.pages for fake in fakes] == pages, (n, run, "pages listed so far")
            assert out.count(f"manifest {key}: 0 known stored objects") == known, "one per bucket"
            assert f"done — uploaded={uploaded} deleted=0 failures=0 skipped_unknown=0" in out
        assert json.loads(fakes[0].objects[key])["p/s1/s1.jsonl.xz"][1] == len(body)


def test_claude_main_fails_the_run_on_a_failed_upload_not_a_manifest_save(tmp):
    """The exit code is what cron reports; a silent 0 hides data loss. A
    failed manifest save loses nothing (the transcripts are already in the
    bucket; only the next run pays), so it is logged and the run exits 0."""
    for refused, code, said in (("p/s/s.jsonl.xz", 1, "failures=1"), (_STORE.manifest_key(), 0, "manifest save failed")):
        home = Path(tmp) / str(code)
        _write(home / "projects" / "p" / "s.jsonl", _session_body(_claude_entries()))
        client = _util.FakeS3(_BUCKET)
        client.fail_puts.add(refused)
        run = _claude_main(home, [], client)
        assert run[0] == code and said in run[1], (refused, run)
        assert ("p/s/s.jsonl.xz" in client.objects) == (code == 0), refused


def _removing(client, directory_of):
    """Make `client`'s first PUT delete the directory `directory_of(key)`."""
    real = client.put_object

    def put_object(Key, **kwargs):
        client.put_object = real
        shutil.rmtree(directory_of(Key))
        real(Key=Key, **kwargs)
    client.put_object = put_object


def test_claude_main_goes_on_past_a_project_directory_removed_during_the_run(tmp):
    """A scratch checkout's project is deleted with it, also mid-run."""
    projects, client = Path(tmp) / "projects", _util.FakeS3(_BUCKET)
    for name in "abc":
        _write(projects / name / "s.jsonl", _session_body(_claude_entries()))
    _removing(client, lambda key: projects / key[0])
    assert _claude_main(tmp, [], client)[0] == 0 and len(list(projects.iterdir())) == 2
    assert set(client.objects) == {"a/s/s.jsonl.xz", "b/s/s.jsonl.xz", "c/s/s.jsonl.xz", _STORE.manifest_key()}


def test_claude_main_dry_run_writes_nothing_to_the_bucket(tmp):
    projects = Path(tmp) / "projects"
    _write(projects / "p" / "s3.jsonl", _session_body(_claude_entries()))
    client = _util.FakeS3(_BUCKET)
    code, out = _claude_main(tmp, ["--dry-run"], client)
    assert code == 0
    assert client.puts == [] and not (Path(tmp) / "machine-id").exists()
    assert "DRY put manifest" in out and "DRY delete" not in out, "no legacy one to preview"


def _glm_entries():
    """A GLM session whose user text quotes a claude model id — exactly the
    shape a naive substring scan misclassifies, so the suite pins it."""
    user_text = 'which is better, "model":"claude-opus-5" or GLM?'
    return [{"type": "user", "message": {"role": "user", "content": user_text}},
            {"type": "assistant", "message": {"role": "assistant", "model": "glm-5.3-flash", "content": [{"type": "text", "text": "GLM."}]}}]


def _claude_entries():
    user_text = 'my other sessions run on "model":"glm-5.3-flash"'
    return [{"type": "user", "message": {"role": "user", "content": user_text}},
            {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5", "content": [{"type": "text", "text": "Claude."}]}}]


def _session_body(entries):
    return "\n".join(json.dumps(e) for e in entries) + "\n"


def _entries(*models):
    """A session naming each `model` in one assistant entry each."""
    entries = [{"type": "user", "message": {"role": "user", "content": "hi"}}]
    for model in models:
        entries.append({"type": "assistant",
                        "message": {"role": "assistant", "model": model,
                                    "content": [{"type": "text", "text": "hello"}]}})
    return entries


def _session_for(*models):
    return _session_body(_entries(*models))


def test_claude_files_a_multi_family_session_into_every_bucket_compressed_once_then_deletes_it(tmp):
    """A session both Claude Code and GLM wrote belongs in both buckets; a
    stale one goes only once BOTH hold it."""
    projects = Path(tmp) / "projects"
    uuid = "mm02-multi"
    body = _session_for("claude-opus-5", "glm-5.3-flash")
    jsonl = _write(projects / "p" / f"{uuid}.jsonl", body, days_old=10)
    _write(projects / "p" / uuid / "tasks.json", "{}")
    dest, zai, client, zai_client, _ = _dests()
    with mock.patch.object(lzma, "LZMACompressor", wraps=lzma.LZMACompressor) as packer:
        assert _claude_walk(tmp, dest, zai, _cutoff()) == (4, 1, 0, 0)
    assert packer.call_count == 2, f"compressed {packer.call_count} times: once per file, not per file per bucket"
    assert not jsonl.exists()
    assert not (projects / "p" / uuid).exists()
    assert client.objects == zai_client.objects and sorted(client.objects) == [f"p/{uuid}/data/tasks.json.xz", f"p/{uuid}/{uuid}.jsonl.xz"]
    assert lzma.decompress(client.objects[f"p/{uuid}/{uuid}.jsonl.xz"]) == body.encode("utf-8"), "both buckets must hold the transcript's bytes"


def test_claude_keeps_a_multi_family_session_when_one_upload_failed(tmp):
    """One bucket's upload failing keeps the only local copy in place."""
    projects = Path(tmp) / "projects"
    uuid = "mm03-multi"
    jsonl = _write(projects / "p" / f"{uuid}.jsonl", _session_for("claude-opus-5", "glm-5.3-flash"), days_old=10)
    dest, zai, client, zai_client, said = _dests()
    zai_client.fail_puts.add(f"p/{uuid}/{uuid}.jsonl.xz")
    assert _claude_walk(tmp, dest, zai, _cutoff()) == (1, 0, 1, 0)
    assert jsonl.exists()
    assert f"p/{uuid}/{uuid}.jsonl.xz" in client.objects
    assert f"p/{uuid}/{uuid}.jsonl.xz" not in zai_client.objects
    assert any("upload failed" in line for line in said)


def test_claude_archives_a_known_session_and_logs_its_unknown_ids(tmp):
    """Unknown ids ride along: the known bucket gets the session, the log
    names what else was in it."""
    projects = Path(tmp) / "projects"
    uuid = "mm04-known-unknown"
    _write(projects / "p" / f"{uuid}.jsonl", _session_for("claude-opus-5", "mystery-model-7b"))
    dest, zai, client, zai_client, said = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (1, 0, 0, 0)
    assert f"p/{uuid}/{uuid}.jsonl.xz" in client.objects
    assert zai_client.objects == {}
    assert any("mystery-model-7b" in line for line in said)


def test_claude_files_a_session_naming_no_known_family_under_claude_then_deletes_it(tmp):
    """Unknown models only, no model recorded at all, or only `<synthetic>`, the
    line Claude Code writes when the first request fails. Left in place it would
    be lost: Claude Code deletes a transcript 30 days after its last write."""
    for uuid, body, why in (
            ("mm05-unknown", _session_for("mystery-model-7b"), "unknown model ids in {}: mystery-model-7b"),
            ("mm06-quiet", '{"type": "user"}\n', "no model recorded in {}"),
            ("mm07-synthetic", _session_for("<synthetic>", "<synthetic>"), "no model recorded in {}")):
        home = Path(tmp) / uuid
        jsonl = _write(home / "projects" / "p" / f"{uuid}.jsonl", body, days_old=10)
        data = _write(home / "projects" / "p" / uuid / "blob.json", "{}")
        dest, zai, client, zai_client, said = _dests()
        assert _claude_walk(home, dest, zai, _cutoff()) == (2, 1, 0, 0), uuid
        assert not jsonl.exists() and not data.exists(), uuid
        assert sorted(client.objects) == [f"p/{uuid}/data/blob.json.xz", f"p/{uuid}/{uuid}.jsonl.xz"] and zai_client.objects == {}, uuid
        assert why.format(jsonl) in said, (uuid, said)


def test_claude_keeps_what_a_running_session_needs_to_resume(tmp):
    """Claude Code names each open session in sessions/<pid>.json, which a
    crash leaves behind: a dead process, or none named, keeps nothing."""
    for label, record, kept in (("live", {"pid": os.getpid()}, True), ("dead", {"pid": 2**31 - 2}, False), ("no pid", {}, False)):
        project = Path(tmp) / label / "projects" / "p"
        _write(Path(tmp) / label / "sessions" / "1.json", json.dumps({**record, "sessionId": "u"}))
        _write(Path(tmp) / label / "sessions" / "2.json", "[]" if kept else "{")
        orphan = _write(project.with_name("q") / "u" / "wire.jsonl", _session_for("claude-opus-5")).parent
        _age(orphan, 10)
        jsonl = _write(project / "u.jsonl", _session_for("claude-opus-5"), days_old=10)
        data = _write(project / "u" / "blob.json", "{}")
        dest, zai, _, _, said = _dests()
        assert _claude_walk(Path(tmp) / label, dest, zai, _cutoff()) == (3, 0 if kept else 2, 0, 0), label
        assert jsonl.exists() == data.exists() == orphan.exists() == kept, label
        assert [f"  kept, its session is running: {path}" in said for path in (jsonl, orphan)] == [kept, kept], (label, said)


def test_claude_skips_an_orphan_dir_with_no_transcript(tmp):
    """A dir with no jsonl in it is no session: it is left alone, and logged."""
    projects = Path(tmp) / "projects"
    orphan = _write(projects / "p" / "mm08-orphan" / "out.txt", "left behind")
    dest, zai, client, zai_client, said = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (0, 0, 0, 1)
    assert orphan.exists()
    assert client.objects == {} and zai_client.objects == {}
    assert said == [f"skipped a directory with no transcript: {orphan.parent}"]


def test_claude_files_glm_local_and_openrouter_transcripts_into_their_buckets(tmp):
    projects = Path(tmp) / "projects"
    for uuid, entries in (("zz01-glm", _glm_entries()), ("zz05-local", _entries("bonsai-2-27b")), ("oo00-openrouter", _openrouter_entries())):
        _write(projects / "p" / f"{uuid}.jsonl", _session_body(entries))
        _write(projects / "p" / uuid / "tasks.json", "{}")
    dest, zai, client, zai_client, said = _dests()
    local, local_client = _route(_LOCAL_BUCKET, said)
    openrouter, openrouter_client = _route(_OPENROUTER_BUCKET, said)
    assert _claude_walk(tmp, dest, zai, _cutoff(1), local_dest=local, openrouter_dest=openrouter) == (6, 0, 0, 0)
    for uuid, bucket in (("zz01-glm", zai_client), ("zz05-local", local_client),
                         ("oo00-openrouter", openrouter_client)):
        assert sorted(bucket.objects) == [f"p/{uuid}/data/tasks.json.xz",
                                          f"p/{uuid}/{uuid}.jsonl.xz"], uuid
    assert client.objects == {}


def _openrouter_entries():
    """A session served through OpenRouter's Anthropic-compatible endpoint:
    every assistant entry carries a `gen-` message id, and the model id names
    OpenRouter's catalog rather than the serving provider."""
    return [{"type": "user", "message": {"role": "user", "content": "hi"}},
            {"type": "assistant", "message": {"role": "assistant", "model": "stealth/space-bunny-alpha", "id": "gen-1758000000-abc123",
                                              "content": [{"type": "text", "text": "hello"}]}}]


def test_claude_files_an_openrouter_and_claude_session_into_both_buckets(tmp):
    """A session both Anthropic and OpenRouter served files under both
    buckets — the gen- entry earns openrouter without demoting the claude
    entries around it."""
    projects = Path(tmp) / "projects"
    uuid = "oo01-mixed"
    entries = [{"type": "user", "message": {"role": "user", "content": "hi"}},
               {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5", "id": "msg_01abc",
                                                 "content": [{"type": "text", "text": "hello"}]}},
               {"type": "assistant", "message": {"role": "assistant", "model": "stealth/space-bunny-alpha", "id": "gen-1758000000-abc123",
                                                 "content": [{"type": "text", "text": "hello"}]}}]
    _write(projects / "p" / f"{uuid}.jsonl", _session_body(entries))
    dest, zai, client, zai_client, said = _dests()
    openrouter, openrouter_client = _route(_OPENROUTER_BUCKET, said)
    assert _claude_walk(tmp, dest, zai, _cutoff(1), openrouter_dest=openrouter) == (2, 0, 0, 0)
    assert f"p/{uuid}/{uuid}.jsonl.xz" in client.objects
    assert f"p/{uuid}/{uuid}.jsonl.xz" in openrouter_client.objects
    assert zai_client.objects == {}


def test_claude_rescans_an_openrouter_session_an_older_cache_format_skipped(tmp):  # pylint: disable=too-many-locals
    """1.4 knew no openrouter family and 1.5 no `msg_` id with a catalog slug:
    both cached such a session as an unknown-skip, [size, [], [ids]], and an
    unchanged-size hit on it would keep the session skipped forever."""
    slug = "deepseek/deepseek-v4.1-flash"
    msg_id = _entries(slug)
    msg_id[1]["message"]["id"] = "msg_zqqRuytZUGqNTA9ftW5V"
    for uuid, entries, model, envelope in (
            ("oo02-cache", _openrouter_entries(), "stealth/space-bunny-alpha", lambda old: old),
            ("oo04-msgid", msg_id, slug, lambda old: {"format": 2, "entries": old})):
        home, body = Path(tmp) / uuid, _session_body(entries)
        jsonl = _write(home / "projects" / "p" / f"{uuid}.jsonl", body, days_old=10)
        cache = _write(home / "providers.json", json.dumps(envelope({f"p/{uuid}": [len(body), [], [model]]})))
        dest, zai, client, zai_client, said = _dests()
        openrouter, openrouter_client = _route(_OPENROUTER_BUCKET, said)
        assert _claude_walk(home, dest, zai, _cutoff(), openrouter_dest=openrouter) == (1, 1, 0, 0), uuid
        assert not jsonl.exists() and f"p/{uuid}/{uuid}.jsonl.xz" in openrouter_client.objects, uuid
        assert client.objects == {} and zai_client.objects == {}, uuid
        saved = json.loads(cache.read_text(encoding="utf-8"))
        assert saved["format"] == 4 and saved["entries"][f"p/{uuid}"][1:] == [["openrouter"], []], uuid


def test_claude_files_an_openrouter_transcript_under_claude_without_a_store(tmp):
    """The pre-1.5 call shape keeps the pre-1.5 destination — the fallback
    every family's store shares, written once for both families."""
    projects = Path(tmp) / "projects"
    uuid = "oo03-fallback"
    _write(projects / "p" / f"{uuid}.jsonl", _session_body(_openrouter_entries() + _claude_entries()))
    _write(projects / "p" / uuid / "tasks.json", "{}")
    dest, zai, client, zai_client, _ = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (2, 0, 0, 0)
    assert client.puts == [f"p/{uuid}/{uuid}.jsonl.xz", f"p/{uuid}/data/tasks.json.xz"], "one PutObject per object, however many routes share the store"
    assert zai_client.objects == {}


def test_claude_rescans_a_session_its_cache_entry_no_longer_describes(tmp):  # pylint: disable=too-many-locals
    """A transcript that grew can have gained a family, one that shrank was
    rewritten, and a pre-1.4 entry, [size, provider], names no family set."""
    claude, glm = _session_for("claude-opus-5"), _session_for("glm-5.3-flash")
    for uuid, body, cached, families in (
            ("grown", claude + glm, {"format": 4, "entries": {"p/grown": [len(claude), ["claude"], []]}}, ["claude", "zai"]),
            ("shrunk", claude, {"format": 4, "entries": {"p/shrunk": [len(claude) + 5, ["zai"], []]}}, ["claude"]),
            ("old", glm, {"p/old": [len(glm), "zai"]}, ["zai"])):
        home = Path(tmp) / uuid
        _write(home / "projects" / "p" / f"{uuid}.jsonl", body)
        cache = _write(home / "providers.json", json.dumps(cached))
        dest, zai, client, zai_client, _ = _dests()
        assert _claude_walk(home, dest, zai, _cutoff(1)) == (len(families), 0, 0, 0), uuid
        assert [f"p/{uuid}/{uuid}.jsonl.xz" in each.objects for each in (client, zai_client)] == ["claude" in families, "zai" in families], uuid
        assert json.loads(cache.read_text(encoding="utf-8")) == {"format": 4, "entries": {f"p/{uuid}": [len(body), families, []]}}, uuid


def test_claude_reuses_the_cache_and_saves_only_the_sessions_it_saw(tmp):
    """Same size as last scan: the cache answers, one naming no family included,
    where a rescan would route both elsewhere. The save keeps both entries and drops
    one for a session gone from disk, though nothing was rescanned."""
    projects = Path(tmp) / "projects"
    body, quiet = _session_for("claude-opus-5"), _session_for("glm-5.3-flash")
    _write(projects / "p" / "zz08-cache.jsonl", body)
    _write(projects / "p" / "zz09-quiet.jsonl", quiet)
    kept = {"p/zz08-cache": [len(body), ["zai"], []],
            "p/zz09-quiet": [len(quiet), [], ["mystery-model-7b"]]}
    cache = _write(Path(tmp) / "providers.json", json.dumps(
        {"format": 4, "entries": {**kept, "p/gone": [9, ["claude"], []]}}))
    dest, zai, client, zai_client, said = _dests()
    assert _claude_walk(tmp, dest, zai, _cutoff(1)) == (2, 0, 0, 0)
    assert list(zai_client.objects) == ["p/zz08-cache/zz08-cache.jsonl.xz"]
    assert list(client.objects) == ["p/zz09-quiet/zz09-quiet.jsonl.xz"]
    assert any(line.endswith("zz09-quiet.jsonl: mystery-model-7b") for line in said), said
    assert json.loads(cache.read_text(encoding="utf-8"))["entries"] == kept


def test_claude_persists_the_provider_cache_on_a_real_run_only(tmp):
    stale = json.dumps({"format": 4, "entries": {"p/gone": [9, [], []]}})
    for dry_run in (True, False):
        home = Path(tmp) / str(dry_run)
        _write(home / "projects" / "p" / "zz10.jsonl", _session_body(_glm_entries()))
        cache = home / "providers.json"
        if dry_run:  # with a prune pending, which a dry run must not write
            _write(cache, stale)
        dest, zai, _, _, _ = _dests(dry_run=dry_run)
        assert _claude_walk(home, dest, zai, _cutoff(1)) == (1, 0, 0, 0)
        if dry_run:
            assert cache.read_text(encoding="utf-8") == stale, "a dry run wrote"
            continue
        saved = json.loads(cache.read_text(encoding="utf-8"))
        assert saved["format"] == 4
        assert saved["entries"]["p/zz10"][1:] == [["zai"], []]


def test_claude_main_files_each_provider_into_its_own_bucket(tmp):
    projects = Path(tmp) / "projects"
    _write(projects / "p" / "glm-session.jsonl", _session_body(_glm_entries()))
    _write(projects / "p" / "cc-session.jsonl", _session_body(_claude_entries()))
    _write(projects / "p" / "gguf-session.jsonl", _session_for("bonsai-2-27b"))
    _write(projects / "p" / "or-session.jsonl", _session_body(_openrouter_entries()))
    client, zai_client, local_client, openrouter_client = (
        _util.FakeS3(bucket) for bucket in (_BUCKET, _ZAI_BUCKET, _LOCAL_BUCKET,
                                            _OPENROUTER_BUCKET))
    code, out = _claude_main(tmp, ["--days", "3"], client, zai_client=zai_client,
                             local_client=local_client,
                             openrouter_client=openrouter_client)
    assert code == 0
    assert "p/glm-session/glm-session.jsonl.xz" in zai_client.objects
    assert "p/cc-session/cc-session.jsonl.xz" in client.objects
    for uuid, bucket in (("gguf-session", local_client), ("or-session", openrouter_client)):
        assert f"p/{uuid}/{uuid}.jsonl.xz" in bucket.objects
        assert f"p/{uuid}/{uuid}.jsonl.xz" not in client.objects
    for each in (client, zai_client, local_client, openrouter_client):
        assert _STORE.manifest_key() in each.objects
    assert "done — uploaded=4 deleted=0 failures=0 skipped_unknown=0\n" in out


def test_claude_main_survives_a_bucket_it_cannot_list(tmp):
    """A missing bucket is logged by name, sent nothing (manifest included),
    counts one failure and is named on the done line, in store order. Each
    session (a transcript, an orphan dir) still reaches every bucket it can;
    one routed to missing buckets counts ONE failure and stays on disk."""
    models = ("claude-opus-5", "bonsai-2-27b", "deepseek/deepseek-v4.1-flash")
    buckets = (_BUCKET, _ZAI_BUCKET, _LOCAL_BUCKET, _OPENROUTER_BUCKET)
    for routed, refused, uploaded, deleted, failures in (
            (models[:1], buckets[3:], 3, 2, 1), (models, buckets[2:], 3, 0, 4),
            (models, buckets, 0, 0, 6)):
        home = Path(tmp) / str(len(refused))
        jsonl = _write(home / "projects" / "p" / "u.jsonl", _session_for(*routed), days_old=10)
        _write(home / "projects" / "p" / "u" / "blob.json", "{}")
        orphan = home / "projects" / "p" / "o"
        _write(orphan / "wire.jsonl", _session_for(*routed))
        _age(orphan, 10)
        fakes = [_util.FakeS3(bucket) for bucket in buckets]
        code, out = _claude_main(home, [], fakes[0], refused=refused, zai_client=fakes[1], local_client=fakes[2], openrouter_client=fakes[3])
        assert code == 1, refused
        assert not uploaded or set(fakes[0].objects) == {
            _STORE.manifest_key(), "p/u/u.jsonl.xz", "p/u/data/blob.json.xz",
            "p/o/data/wire.jsonl.xz"}, refused
        assert not any(fake.puts for fake in fakes if fake.bucket in refused), refused
        assert jsonl.exists() == orphan.exists() == (not deleted), refused
        assert all(f"bucket {b!r} unreachable: ClientError" in out for b in refused)
        assert out.count("known stored objects") == 4 - len(refused), refused
        assert (f"done — uploaded={uploaded} deleted={deleted} failures={failures} "
                f"skipped_unknown=0 unreachable={','.join(refused)}\n") in out, refused


# --- codex ---------------------------------------------------------------------------

def _rollout(sessions, day, uuid, meta, days_old=None, zst=False, turns=0):
    """A rollout; with `zst`, the .jsonl.zst Codex compresses an old one to."""
    name = f"rollout-2026-08-{day}T10-00-00-{uuid}.jsonl" + ".zst" * zst
    body = (json.dumps({"type": "session_meta", "payload": meta}) + "\n" '{"type": "event_msg"}\n' + '{"type": "turn"}\n' * turns).encode()
    return _write(sessions / "2026" / "08" / day / name, zstd.compress(body) if zst else body, days_old=days_old)


def _codex_walk(sessions, dest, cutoff):
    """`archive_rollouts` over `sessions` and its archived_sessions sibling."""
    with sandbox(_CODEX, SESSIONS_DIR=sessions, ARCHIVED_SESSIONS_DIR=sessions.parent / "archived_sessions"):
        return _CODEX.archive_rollouts(dest, cutoff)


def test_codex_reads_the_delete_gate_after_every_upload_and_counts_a_failed_marker_upload(tmp):
    """A stale stored rollout that changes while a later one uploads stays: the bucket never got its new
    bytes. The walk finds a .zst in date order before a .jsonl, with no archived_sessions/ at all."""
    sessions, (dest, client, said) = Path(tmp) / "sessions", _dest()
    a, b = (_rollout(sessions, day, u, {"session_id": u, "cwd": "/p"}, 10, zst) for day, u, zst in (("20", "1-1-1-1-1", 1), ("21", "2-2-2-2-2", 0)))
    client.fail_puts.add(f"sessions/{_CODEX.project_hash('/p')}/project.json")
    with mock.patch.object(client, "put_object", wraps=client.put_object, side_effect=lambda **put: (  # a gains a frame while b uploads, and still reads as stale
            "2-2-2-2-2" in put["Key"] and _write(a, a.read_bytes() + zstd.compress(b"{}\n"), days_old=10) and None) or mock.DEFAULT):
        assert (_codex_walk(sessions, dest, _cutoff()), a.exists(), b.exists()) == ((2, 1, 1, 0), True, False)
    assert f"  {_KEPT}: {a}" in said and any("marker upload failed" in line for line in said), said


def test_codex_finds_what_archived_sessions_holds_without_a_sessions_dir(tmp):
    archived, _ = (_write(Path(tmp) / "archived" / sub / "rollout-x.jsonl.zst", "{}\n") for sub in ("", "nested"))
    with sandbox(_CODEX, SESSIONS_DIR=Path(tmp) / "absent", ARCHIVED_SESSIONS_DIR=archived.parent):
        assert _CODEX.find_rollouts() == [archived]
        twin = _write(archived.with_suffix(""), "{}\n")  # as a dangling link: listed, yet it does not exist
        with mock.patch.object(Path, "exists", lambda path: path != twin and os.path.lexists(path)):
            assert _CODEX.find_rollouts() == [twin, archived]


def test_codex_lists_nothing_behind_a_linked_directory_and_reports_no_unreadable_link(tmp):
    linked = _write(Path(tmp) / "sessions" / "linked" / "rollout-y.jsonl", "{}\n").parent
    real = os.path.islink  # patched: a real link needs a privilege on Windows
    with sandbox(_CODEX, SESSIONS_DIR=linked.parent, ARCHIVED_SESSIONS_DIR=Path(tmp) / "absent"), mock.patch.object(os.path, "islink", lambda path: Path(path) == linked or real(path)):
        assert _CODEX.find_rollouts(_CODEX._raise) == []
        with _untyped(linked):  # its target cannot be read: it hides nothing
            assert _CODEX.find_rollouts(_CODEX._raise) == []


def test_codex_stores_each_keys_newest_rollout_and_deletes_none_of_two(tmp):  # pylint: disable=too-many-locals
    """Two rollouts of one key: Codex reads a .jsonl before its .zst twin, and so does the walk; else (a move to archived_sessions/ that stopped part way, a copy in a second date dir) the bucket holds the newest,
    larger or not, the sessions/ one on an mtime tie. Neither goes while both exist; a stale `sessions/` one logs why. A key's copies, like a headless rollout (skipped), keep the stale rest of their thread. One
    marker per project; a subagent's uuid keys it, not the parent's session_id."""
    sessions, archived = Path(tmp) / "sessions", Path(tmp) / "archived_sessions"
    headless = _write(sessions / "rollout-9-9-9-9-9_0-0-0-0-0.jsonl", '{"type": "event_msg"}\n')
    rev7, root9 = (_rollout(sessions, "21", u, {"session_id": u[:9], "cwd": "/p"}, 10) for u in ("7-7-7-7-7_9-9-9-9-9", "9-9-9-9-9"))
    phash, rows = _CODEX.project_hash("/p"), {}
    # Rows (subagent of row 3, stored rollout, the other): twins, the issue's tie, the newer moved, a newer .zst either side, two date dirs, a fresh tied subagent. A rollout is
    # (moved to archived_sessions/, date dir, .zst, days old, extra records); equal days, equal mtimes. In rows 4, 7, 8 the stored rollout is the smaller one.
    for n, (sub, *pair) in enumerate((
            (0, (0, "21", 0, 10, 1), (0, "21", 1, 9, 0)), (0, (1, "21", 0, 10, 1), (1, "21", 1, 9, 0)), (0, (0, "21", 0, 10, 1), (1, "21", 0, 10, 0)),
            (0, (1, "21", 0, 9, 0), (0, "21", 0, 10, 1)), (0, (0, "21", 1, 9, 1), (1, "21", 0, 10, 0)), (0, (1, "21", 1, 9, 1), (0, "21", 0, 10, 0)),
            (0, (0, "20", 0, 9, 0), (0, "21", 0, 10, 1)), (1, (0, "21", 0, 0, 0), (1, "21", 0, 0, 1))), 1):
        uuid, thread = "-".join(str(n) * 5), "-".join(str(3 if sub else n) * 5)
        meta = {"session_id": thread, "cwd": "/p"} | ({"parent_thread_id": "t3"} if sub else {})
        paths = []
        for moved, day, zst, days, turns in pair:
            path = _rollout(archived if moved else sessions, day, uuid, meta, days, zst, turns)
            paths.append(path.rename(archived / path.name) if moved else path)
        if pair[0][3] == pair[1][3]:
            os.utime(paths[1], ns=(paths[0].stat().st_atime_ns, paths[0].stat().st_mtime_ns))
        rows[f"sessions/{phash}/{thread}/" + f"subagents/{uuid}/" * sub + "wire.jsonl.xz"] = paths
    dest, client, said = _dest()
    assert [_codex_walk(sessions, dest, _cutoff()) for _ in "12"] == [(11, 0, 0, 1), (0, 0, 0, 1)]
    assert len(client.puts) == 11
    assert [k for k in client.objects if k.endswith("project.json")] == [f"sessions/{phash}/project.json"]
    assert json.loads(client.objects[f"sessions/{phash}/project.json"]) == {"path": "/p"}
    for wire, (stored, other) in rows.items():
        assert stored.exists() and other.exists(), wire
        body = stored.read_bytes()
        assert lzma.decompress(client.objects[wire]) == (zstd.decompress(body) if stored.suffix == ".zst" else body), wire
    (twin, _), _, (kept, other), (newer, older), *_, (copy7, _), (young, _) = rows.values()
    shared = "  kept, another rollout of its thread is on disk ({}): {}".format
    assert [line for line in said if any(p.name in line for p in (twin, kept, older, young, rev7, root9)) and " on disk" in line] == [
        shared(other, kept), shared(newer, older), f"  kept, its .zst twin is still on disk: {twin}", shared(headless, root9), shared(copy7, rev7)] * 2, said


def test_codex_deletes_a_stale_stored_rollout_but_never_an_archived_one(tmp):
    """Codex unarchives a thread by moving its rollout back into sessions/. A .zst one is stored as the JSONL it inflates to, under the .jsonl key. A dry run uploads nothing, but counts what it would upload as
    stored, so its preview lists the deletion a real run makes. A revert (<thread-id>_<rollout-id>) has its own key; a thread goes whole; a subagent is a thread of its own."""
    meta, prefix = {"session_id": "1-2-3-4-5", "cwd": "/proj"}, f"sessions/{_CODEX.project_hash('/proj')}/1-2-3-4-5/"
    for zst, sessions in ((False, Path(tmp) / "jsonl" / "sessions"), (True, Path(tmp) / "zst" / "sessions")):
        paths = [_rollout(sessions, "21", "1-2-3-4-5" + tail, meta, 10, zst, n) for n, tail in enumerate(("", "_6-6-6-6-6"))]
        sub = _rollout(sessions, "21", "7-7-7-7-7", meta | {"parent_thread_id": "1-2-3-4-5"}, zst=zst)
        jsonl = {prefix + leg: zstd.decompress(p.read_bytes()) if zst else p.read_bytes() for leg, p in zip(("wire.jsonl.xz", "rollouts/6-6-6-6-6/wire.jsonl.xz"), paths)}
        (sessions.parent / "archived_sessions").mkdir()
        archived = paths[0].rename(sessions.parent / "archived_sessions" / paths[0].name)  # its stale revert stays too
        dest, archived_client, _ = _dest()
        assert (_codex_walk(sessions, dest, _cutoff(7)), [p.exists() for p in (archived, paths[1])]) == ((4, 0, 0, 0), [True] * 2)
        archived.rename(paths[0])
        dest, client, said = _dest(dry_run=True)
        assert (_codex_walk(sessions, dest, _cutoff(7)), client.puts, all(f"  DRY rm {p}" in said for p in paths)) == ((4, 0, 0, 0), [], True)
        dest, client, said = _dest()
        os.utime(paths[1])  # written today, the revert reads its stale root, so neither goes until both are stale
        first = _codex_walk(sessions, dest, _cutoff(7)), [p.exists() for p in paths]
        _age(paths[1], 10)
        assert (first, _codex_walk(sessions, dest, _cutoff(7))) == (((4, 0, 0, 0), [True] * 2), (1, 2, 0, 0))
        assert archived_client.objects == client.objects
        assert {k: lzma.decompress(v) for k, v in client.objects.items() if "wire" in k and "/subagents/" not in k} == jsonl
        assert [p.exists() for p in paths + [sub]] == [False, False, True]
        assert [s for s in said if "kept," in s] == [f"  kept, another rollout of its thread is on disk ({paths[1]}): {paths[0]}"], said


_FORK = {"session_id": "2-2-2-2-2", "cwd": "/p", "history_mode": "paginated", "forked_from_id": "1-1-1-1-1", "history_base": {"thread_id": "1-1-1-1-1", "end_ordinal_exclusive": 2, "end_byte_offset": 40}}


def test_codex_keeps_a_stale_rollout_a_fork_on_disk_reads_as_its_history_base(tmp):
    """The issue's walk: a fork written today keeps the stale parent it reads as its history base, as does one
    in archived_sessions/, and one first written while the parent uploads, as the listing after them names it."""
    issue, late, moved = (Path(tmp) / leg / "sessions" for leg in ("issue", "late", "moved"))
    parents = [_rollout(s, "20", "1-1-1-1-1", {"session_id": "1-1-1-1-1", "cwd": "/p", "history_mode": "paginated"}, 10) for s in (issue, late, moved)]
    fork, (dest, client, said) = _rollout(issue, "21", "2-2-2-2-2", _FORK), _dest()
    archived, (moved_dest, _, moved_said) = _write(moved.parent / "archived_sessions" / fork.name, fork.read_bytes()), _dest()
    assert (_codex_walk(issue, dest, _cutoff(7)), _codex_walk(moved, moved_dest, _cutoff(7))) == ((3, 0, 0, 0),) * 2
    dest, client, late_said = _dest()
    with mock.patch.object(client, "put_object", wraps=client.put_object, side_effect=lambda **put: ("1-1-1-1-1" in put["Key"] and _rollout(late, "21", "2-2-2-2-2", _FORK) and None) or mock.DEFAULT):
        assert _codex_walk(late, dest, _cutoff(7)) == (2, 0, 0, 0)
    line = "  kept, a rollout on disk reads it as its history base ({}): {}".format
    assert [p.exists() for p in parents] == [True] * 3
    assert line(fork, parents[0]) in said and line(late / fork.relative_to(issue), parents[1]) in late_said, said + late_said
    assert line(archived, parents[2]) in moved_said, moved_said


def _untyped(denied):
    """`os.scandir` whose entry for `denied` cannot tell whether it is a directory."""
    real = os.scandir

    def scandir(path="."):
        with real(path) as entries:
            return contextlib.nullcontext([SimpleNamespace(name=e.name, path=e.path, is_dir=lambda: _CODEX._raise(PermissionError(13, "denied", str(denied)))) if Path(e.path) == denied else e for e in entries])
    return mock.patch.object(os, "scandir", scandir)


def _denying(owner, name, denied):
    """`owner.name` raising PermissionError on `denied` alone: a mode-000 path does not stop root or Windows."""
    if name == "is_dir":
        return _untyped(denied)
    return mock.patch.object(owner, name, wraps=getattr(owner, name), side_effect=lambda path=".", *_, **__: (_CODEX._raise(PermissionError(13, "denied", str(path))) if Path(str(path)) == denied else mock.DEFAULT))


def test_codex_keeps_every_stale_rollout_while_a_fork_cannot_be_read_or_listed(tmp):
    """The fork may name the stale parent: it stays, logged; only an unread head or an untyped directory fails the run."""
    for n, (folder, call, failed) in enumerate((("sessions/2026/08/21", "open", 1), ("sessions/2026/08/21", "scandir", 0), ("archived_sessions", "scandir", 0), ("sessions/2026/08/21", "is_dir", 1))):
        sessions, (dest, _, said) = Path(tmp) / str(n) / "sessions", _dest()
        parent = _rollout(sessions, "20", "1-1-1-1-1", {"session_id": "1-1-1-1-1", "cwd": "/p"}, 10)
        fork = _write(sessions.parent / folder / "rollout-2026-08-21T10-00-00-2-2-2-2-2.jsonl", json.dumps({"type": "session_meta", "payload": _FORK}) + "\n")
        with _denying(builtins, "open", fork) if call == "open" else _denying(os, call, fork.parent):
            walk, _ = _codex_walk(sessions, dest, _cutoff(7)), _codex_walk(sessions, dest, _cutoff(30))
        lines = [line for line in said if "kept every stale rollout" in line]
        assert (walk, parent.exists(), len(lines)) == ((2, 0, failed, 0), True, 1), said
        assert str(fork if call == "open" else fork.parent) in lines[0], lines


def test_codex_stores_no_older_copy_over_a_newer_stored_one_while_anything_is_unseen(tmp):  # pylint: disable=too-many-locals
    """`new` in sessions/, an older `alt` (archived, another date dir, .zst twin): store `first`, walk as `how` says, walk with all readable."""
    head, name = json.dumps({"type": "session_meta", "payload": {"session_id": "1-1-1-1-1", "cwd": "/p"}}) + "\n", "rollout-2026-08-21T10-00-00-1-1-1-1-1.jsonl"
    wire = f"sessions/{_CODEX.project_hash('/p')}/1-1-1-1-1/wire.jsonl.xz"
    for n, (other, first, how, stored, failed, held) in enumerate((
            (None, None, "untyped", "new", 0, 0), (None, None, "untyped open", None, 1, 0), ("old", "old", "untyped", "new", 0, 0), ("old", "old", "untyped open", "old", 1, 0), ("old", "new", "headless", "new", 0, 1),
            ("old", "old", "untyped stat", "old", 1, 0), ("old", "old", "untyped open alt", "new", 1, 0), ("zst", None, "untyped open", None, 1, 0), ("zst", None, "untyped stat", "old", 1, 0),
            ("old", "new", "scandir", "new", 0, 1), ("day", "new", "scandir", "new", 0, 1), ("old", "new", "open", "new", 1, 1), ("old", "new", "untyped open", "new", 1, 1), ("day", "new", "headless", "new", 0, 1),
            ("old", "new", "untyped stat", "new", 1, 1), ("old", None, "scandir", "old", 0, 0), ("old", "new", "unlink", "old", 0, 0), ("old", "old", "headless", "old", 0, 0))):
        sessions, (dest, client, said) = Path(tmp) / str(n) / "sessions", _dest()
        new, words = sessions / "2026" / "08" / "21" / name, how.split()
        alt = {"old": sessions.parent / "archived_sessions" / name, "day": sessions / "2026" / "08" / "20" / name}.get(other, new.with_name(name + ".zst"))
        if other:
            _write(alt, zstd.compress((head + "old\n").encode()) if other == "zst" else head + "old\n", days_old=2)
        if first == "old":
            _codex_walk(sessions, dest, _cutoff())
        _write(new, head + "new\n", days_old=1)
        if first == "new":
            _codex_walk(sessions, dest, _cutoff())
        {"unlink": new.unlink, "headless": lambda path=new: _write(path, "new\n")}.get(how, lambda: None)()
        call = next((word for word in words if word in ("open", "stat", "scandir")), None)
        denied = new.parent if call == "scandir" else alt if "alt" in words else new
        with _untyped(new) if "untyped" in words else contextlib.nullcontext(), _denying(builtins if call == "open" else os, call, denied) if call else contextlib.nullcontext(), \
                mock.patch.object(Path, "exists", lambda path, hidden=denied if call == "stat" else None: path != hidden and os.path.lexists(path)):  # Windows asks no os.stat
            got = _codex_walk(sessions, dest, _cutoff())[2]
        if how == "headless":
            _write(new, head + "new\n", days_old=1)
        body = lzma.decompress(client.objects[wire]) if wire in client.objects else None
        assert (body, got, sum("held back" in s for s in said), sum(s.startswith(f"unreadable: {denied} ") for s in said)) == (stored and (head + stored + "\n").encode(), failed, held, failed), (n, said)
        got, last = _codex_walk(sessions, dest, _cutoff())[2], "new" if new.exists() else "old"
        assert (lzma.decompress(client.objects[wire]), got, [f"1 path(s) not seen, first {denied}: " in s for s in said if "held back" in s]) == ((head + last + "\n").encode(), 0, [True] * held), (n, said)


def _stored(dest, path, key):
    """Seed `dest` as holding `path`'s current bytes compressed at `key`."""
    st = path.stat()
    dest.remote = {key + ".xz": 40}
    dest.manifest = {key + ".xz": [st.st_mtime_ns, st.st_size]}


def test_codex_keeps_an_unproven_stale_rollout_and_a_fresh_stored_one(tmp):
    """`_retirable` refuses a stale one without proof the object is stored
    (absent, or stored from an earlier state of the file), and a fresh one
    the bucket holds, which it keeps without that log line."""
    for days, skew in ((10, None), (10, 1), (0, 0)):
        path = _write(Path(tmp) / "rollout.jsonl", "{}\n", days_old=days)
        dest, _, said = _dest()
        if skew is not None:
            _stored(dest, path, "sessions/h/t/wire.jsonl")
            dest.manifest["sessions/h/t/wire.jsonl.xz"][0] -= skew
        assert not _CODEX._retirable(path, "sessions/h/t/wire.jsonl", dest, _cutoff())
        assert path.exists()
        assert any(_KEPT in line and str(path) in line for line in said) == bool(days), said


def test_codex_main_archives_and_saves_the_manifest(tmp):
    """Saved with nothing uploaded too while its hostname-named one waits to
    go, never by an idle run; a failed save is logged and the prune runs, after the rollout pass."""
    sessions, db = Path(tmp) / "sessions", _history_db(Path(tmp) / "thread_history_1.sqlite", ["1-2-3-4-5", _thread_id(2)])
    _rollout(sessions, "21", "1-2-3-4-5", {"session_id": "1-2-3-4-5", "cwd": "/proj"})
    client = _util.FakeS3(_BUCKET)
    code, out = _run_main(_CODEX, tmp, ["archive-codex-sessions", "--days", "3"], client, SESSIONS_DIR=sessions)
    assert code == 0 and client.conditioned == []
    assert f"sessions/{_CODEX.project_hash('/proj')}/1-2-3-4-5/wire.jsonl.xz" in client.objects
    assert _STORE.manifest_key() in client.objects
    assert ("uploaded=2 deleted=0 failed=0 skipped=0" in out, "thread history: pruned" in out, _threads_in(db, "thread_items")) == (True, True, ["1-2-3-4-5"]), out
    for legacy, refused, writes in ((True, False, 1), (False, False, 0), (True, True, 0)):
        client.objects.update({_LEGACY: b"{}"} if legacy else {})
        client.fail_puts.update([_STORE.manifest_key()] if refused else [])
        puts = len(client.puts)
        code, out = _run_main(_CODEX, tmp, ["archive-codex-sessions"], client, SESSIONS_DIR=sessions)
        assert (code, len(client.puts) - puts, _LEGACY in client.objects) == (0, writes, refused), legacy
    assert out.index("manifest save failed") < out.rindex("thread history:")


def test_codex_main_keeps_logs_and_fails_a_rollout_it_cannot_store(tmp):
    """A revert's .zst that is garbage, cut off in or past its head or read by a Python without
    zstd, or a refused put; its stale root still archives, and stays: its thread goes whole."""
    sessions, meta = Path(tmp) / "sessions", {"session_id": "1-2-3-4-5", "cwd": "/a"}
    _rollout(sessions, "20", "1-2-3-4-5", meta, days_old=10)
    path = _rollout(sessions, "21", "1-2-3-4-5_6-6-6-6-6", meta, days_old=10, zst=True)
    whole = path.read_bytes()
    wire = f"sessions/{_CODEX.project_hash('/a')}/1-2-3-4-5/rollouts/6-6-6-6-6/wire.jsonl.xz"
    for n, (body, module, refused, said) in enumerate((
            (b"not zstd", zstd, (), "unreadable"), (whole, None, (), "unreadable"), (whole[:len(whole) // 2], zstd, (), "unreadable"),
            (whole + zstd.compress(b"{}\n")[:5], zstd, (), "upload failed"), (whole, zstd, (wire,), "upload failed"))):
        _write(path, body, days_old=10)
        client = _util.FakeS3(_BUCKET)
        client.fail_puts.update(refused)
        with mock.patch.dict(sys.modules, {"compression.zstd": module}):
            code, out = _run_main(_CODEX, tmp, ["archive-codex-sessions"], client, SESSIONS_DIR=sessions, LOG_FILE=Path(tmp) / f"{n}.log")
        assert (code, path.exists(), f"{said}: {path}" in out) == (1, True, True), out
        assert "uploaded=2 deleted=0 failed=1 skipped=0" in out, out


# --- codex: thread-history prune -------------------------------------------------------

# The four per-thread tables, column shape and the realtime cleanup trigger as
# Codex's own migrations create them.
_THREAD_HISTORY_SCHEMA = {
    "thread_turns": """CREATE TABLE thread_turns (
        thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
        rollout_ordinal INTEGER NOT NULL, status TEXT NOT NULL,
        error_json TEXT, started_at INTEGER, completed_at INTEGER,
        duration_ms INTEGER, first_user_item_id TEXT,
        final_agent_item_id TEXT, rollout_byte_offset INTEGER,
        rollout_end_ordinal INTEGER, rollout_end_byte_offset INTEGER,
        PRIMARY KEY (thread_id, turn_id))""",
    "thread_items": """CREATE TABLE thread_items (
        thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
        item_id TEXT NOT NULL, rollout_ordinal INTEGER NOT NULL,
        created_at_ms INTEGER NOT NULL, item_json TEXT NOT NULL,
        item_type TEXT NOT NULL DEFAULT '',
        updated_at_ordinal INTEGER NOT NULL DEFAULT 0,
        started_at_ms INTEGER, completed_at_ms INTEGER,
        PRIMARY KEY (thread_id, turn_id, item_id))""",
    "thread_history_projection_state": """CREATE TABLE thread_history_projection_state (
        thread_id TEXT PRIMARY KEY,
        next_rollout_byte_offset INTEGER NOT NULL,
        next_rollout_ordinal INTEGER NOT NULL)""",
    "thread_realtime_items": """CREATE TABLE thread_realtime_items (
        thread_id TEXT NOT NULL, item_id TEXT NOT NULL,
        rollout_ordinal INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
        item_type TEXT NOT NULL, item_json TEXT NOT NULL,
        PRIMARY KEY (thread_id, item_id))""",
}
_REALTIME_TRIGGER = """CREATE TRIGGER thread_realtime_items_projection_cleanup
    AFTER DELETE ON thread_history_projection_state
BEGIN
    DELETE FROM thread_realtime_items WHERE thread_id = OLD.thread_id;
END"""
_TABLES = ("thread_items", "thread_realtime_items", "thread_turns", "thread_history_projection_state")


def _thread_id(n):
    return f"0199{n:04x}-aaaa-7bbb-8ccc-{n:012x}"


def _history_db(path, threads, tables=_TABLES, item_bytes=64):
    """A WAL, incremental-auto-vacuum DB holding one row per table per thread."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as c:
        c.execute("PRAGMA auto_vacuum = INCREMENTAL")
        c.execute("PRAGMA journal_mode = WAL")
        for table in tables:
            c.execute(_THREAD_HISTORY_SCHEMA[table])
        if "thread_realtime_items" in tables and "thread_history_projection_state" in tables:
            c.execute(_REALTIME_TRIGGER)
        body = "x" * item_bytes
        for t in threads:
            if "thread_items" in tables:
                c.execute("INSERT INTO thread_items (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_json) VALUES (?, 'turn', 'item', 1, 0, ?)", (t, body))
            if "thread_realtime_items" in tables:
                c.execute("INSERT INTO thread_realtime_items VALUES (?, 'rt', 1, 0, 'realtime_session_started', '{}')", (t,))
            if "thread_turns" in tables:
                c.execute("INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status) VALUES (?, 'turn', 1, 'done')", (t,))
            if "thread_history_projection_state" in tables:
                c.execute("INSERT INTO thread_history_projection_state VALUES (?, 10, 1)", (t,))
    return path


def _threads_in(path, table):
    with contextlib.closing(sqlite3.connect(path)) as c:
        return sorted(r[0] for r in c.execute(f"SELECT thread_id FROM {table}"))


def _codex_home(tmp):
    """Every path the prune reads, under one temp CODEX_HOME."""
    home = Path(tmp) / "codex"
    return {"SESSIONS_DIR": home / "sessions", "ARCHIVED_SESSIONS_DIR": home / "archived_sessions", "WRITER_LOCKS_DIR": home / "thread-writer-locks", "THREAD_HISTORY_DB": home / "thread_history_1.sqlite"}


def _home_with_db(tmp, threads, **db_kwargs):
    dirs = _codex_home(tmp)
    dirs["SESSIONS_DIR"].mkdir(parents=True)
    _history_db(dirs["THREAD_HISTORY_DB"], threads, **db_kwargs)
    return dirs


def _rollout_file(root, thread_id, suffix=".jsonl"):
    return _write(root / "2026" / "08" / "21" / f"rollout-2026-08-21T10-00-00-{thread_id}{suffix}", "{}\n")


def _prune(dirs, dry_run=False, **extra):
    said = []
    with sandbox(_CODEX, **dirs, **extra):
        _CODEX.prune_thread_history(said.append, dry_run=dry_run)
    return said


@contextlib.contextmanager
def _held_writer_lock(locks_dir, thread_id):
    """Hold <id>.lock the way a live Codex writer does: an exclusive flock."""
    if sys.platform == "win32":
        _util.skip("Codex's writer lock is not probed on Windows")
    import fcntl  # pylint: disable=import-outside-toplevel
    locks_dir.mkdir(parents=True, exist_ok=True)
    with open(locks_dir / f"{thread_id}.lock", "wb") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def test_codex_prune_drops_every_table_row_of_a_thread_whose_rollout_is_gone(tmp):
    live, zst, reverted_zst, archived, gone = (_thread_id(n) for n in range(5))
    dirs = _home_with_db(tmp, [live, zst, reverted_zst, archived, gone])
    _rollout_file(dirs["SESSIONS_DIR"], live)
    _rollout_file(dirs["SESSIONS_DIR"], zst, ".jsonl.zst")
    _rollout_file(dirs["SESSIONS_DIR"], reverted_zst, f"_{_thread_id(9)}.jsonl.zst")  # a revert's
    _rollout_file(dirs["ARCHIVED_SESSIONS_DIR"], archived, f"_{_thread_id(9)}.jsonl")  # a revert's
    said = _prune(dirs)
    for table in _TABLES:
        assert _threads_in(dirs["THREAD_HISTORY_DB"], table) == [live, zst, reverted_zst, archived], table
    assert any("thread history: pruned" in line and "thread_items=1" in line and "thread_history_projection_state=1" in line for line in said), said


def test_codex_prune_reclaims_the_freed_pages_and_truncates_the_wal(tmp):
    """Empty is not absent: no rollout in the sessions dir means no thread is readable."""
    dirs = _home_with_db(tmp, [_thread_id(n) for n in range(40)], item_bytes=20000)
    db = dirs["THREAD_HISTORY_DB"]
    # An idle second connection, as a Codex process would hold: without it the prune's own close would checkpoint and delete the WAL anyway.
    with contextlib.closing(sqlite3.connect(db)) as idle:
        idle.execute("SELECT count(*) FROM thread_items").fetchall()
        _prune(dirs)
        assert _threads_in(db, "thread_items") == []
        wal = Path(str(db) + "-wal")
        assert wal.stat().st_size == 0, wal.stat().st_size
        assert idle.execute("PRAGMA freelist_count").fetchone()[0] == 0


def test_codex_prune_keeps_a_live_thread_with_no_rollout_yet(tmp):
    live, finished = _thread_id(1), _thread_id(2)
    dirs = _home_with_db(tmp, [live, finished])
    # A lock file alone is not liveness: Codex leaves unlocked ones behind.
    dirs["WRITER_LOCKS_DIR"].mkdir(parents=True)
    (dirs["WRITER_LOCKS_DIR"] / f"{finished}.lock").write_bytes(b"")
    with _held_writer_lock(dirs["WRITER_LOCKS_DIR"], live):
        _prune(dirs)
    assert _threads_in(dirs["THREAD_HISTORY_DB"], "thread_items") == [live]


def test_codex_prune_refuses_when_a_rollout_root_cannot_be_listed(tmp):
    """A missing or non-directory sessions/, a non-directory archived_sessions/ or locks path refuses."""
    for name, is_file in (("SESSIONS_DIR", False), ("SESSIONS_DIR", True), ("ARCHIVED_SESSIONS_DIR", True), ("WRITER_LOCKS_DIR", True)):
        dirs = _home_with_db(Path(tmp) / f"{name}-{is_file}", [_thread_id(1)])
        if dirs[name].exists():
            dirs[name].rmdir()
        if is_file:
            _write(dirs[name], "not a directory")
        said = _prune(dirs)
        assert _threads_in(dirs["THREAD_HISTORY_DB"], "thread_items") == [_thread_id(1)], (name, is_file)
        assert any("thread history: not pruned" in line for line in said), (name, said)


def test_codex_prune_refuses_when_a_walked_dir_cannot_be_listed(tmp):
    """A sessions subdir hides rollouts; the writer-locks dir hides live writers."""
    for name, sub, call in (("SESSIONS_DIR", "2026", "scandir"), ("WRITER_LOCKS_DIR", "", "listdir"), ("SESSIONS_DIR", "2026", "is_dir")):
        dirs = _home_with_db(Path(tmp) / f"{name}-{call}", [_thread_id(1)])
        _write(dirs[name] / sub / f"rollout-{_thread_id(1)}.jsonl", "{}\n")
        with _denying(os, call, dirs[name] / sub):
            said = _prune(dirs)
        assert _threads_in(dirs["THREAD_HISTORY_DB"], "thread_items") == [_thread_id(1)], name
        assert any("thread history: not pruned" in line for line in said), (name, said)


def test_codex_prune_skips_without_error_while_a_writer_holds_the_db(tmp):
    dirs = _home_with_db(tmp, [_thread_id(1)])
    with contextlib.closing(sqlite3.connect(dirs["THREAD_HISTORY_DB"], isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        said = _prune(dirs, DB_TIMEOUT=0.1)
        writer.execute("ROLLBACK")
    assert _threads_in(dirs["THREAD_HISTORY_DB"], "thread_items") == [_thread_id(1)]
    assert any("thread history: not pruned" in line and "locked" in line for line in said), said


def test_codex_prune_skips_a_table_an_older_schema_lacks(tmp):
    """With no archived_sessions dir too: Codex creates it on first archive; absent means none."""
    tables = tuple(t for t in _TABLES if t != "thread_realtime_items")
    kept, gone = _thread_id(1), _thread_id(2)
    dirs = _home_with_db(tmp, [kept, gone], tables=tables)
    _rollout_file(dirs["SESSIONS_DIR"], kept)
    assert not dirs["ARCHIVED_SESSIONS_DIR"].exists()
    said = _prune(dirs)
    for table in tables:
        assert _threads_in(dirs["THREAD_HISTORY_DB"], table) == [kept], table
    assert any("thread history: pruned" in line for line in said), said


def test_codex_prune_without_a_db_logs_and_creates_none(tmp):
    dirs = _codex_home(tmp)
    dirs["SESSIONS_DIR"].mkdir(parents=True)
    said = _prune(dirs)
    assert not dirs["THREAD_HISTORY_DB"].exists()
    assert any("thread history: no thread_history_1.sqlite" in line for line in said), said


def test_codex_prune_dry_run_counts_and_deletes_nothing(tmp):
    dirs = _home_with_db(tmp, [_thread_id(1), _thread_id(2)])
    said = _prune(dirs, dry_run=True)
    assert _threads_in(dirs["THREAD_HISTORY_DB"], "thread_items") == [_thread_id(1), _thread_id(2)]
    assert any("thread history: DRY prune" in line and "thread_items=2" in line for line in said), said


def test_codex_writer_lock_probe_reads_absent_unopenable_and_windows(tmp):
    locks = Path(tmp) / "locks"
    with sandbox(_CODEX, WRITER_LOCKS_DIR=locks):
        assert not _CODEX.writer_lock_held(_thread_id(1))  # no lock file
        if sys.platform == "win32":
            _util.skip("the flock arms below are POSIX-only")
        (locks / f"{_thread_id(2)}.lock").mkdir(parents=True)
        assert _CODEX.writer_lock_held(_thread_id(2))  # cannot be opened: keeping the thread is the safe error
        (locks / f"{_thread_id(3)}.lock").write_bytes(b"")
        assert not _CODEX.writer_lock_held(_thread_id(3))  # present, free
        with _held_writer_lock(locks, _thread_id(4)):
            assert _CODEX.writer_lock_held(_thread_id(4))
            with mock.patch.object(sys, "platform", "win32"):
                # Codex locks with LockFileEx there; nothing is probed, so even a held lock reads free.
                assert not _CODEX.writer_lock_held(_thread_id(4))


def test_codex_keeps_a_stale_rollout_a_live_writer_still_holds(tmp):
    """A thread idle past the retention gate is still being written, any form, a revert's too."""
    thread = _thread_id(1)
    locks = Path(tmp) / "locks"
    with sandbox(_CODEX, WRITER_LOCKS_DIR=locks), _held_writer_lock(locks, thread):
        for tail in (".jsonl", ".jsonl.zst", f"_{_thread_id(9)}.jsonl", f"_{_thread_id(9)}.jsonl.zst"):
            path = _write(Path(tmp) / tail / f"rollout-2026-08-21T10-00-00-{thread}{tail}", "{}\n", days_old=10)
            dest, _, said = _dest()
            _stored(dest, path, "sessions/h/t/wire.jsonl")
            assert not _CODEX._retirable(path, "sessions/h/t/wire.jsonl", dest, _cutoff())
            assert path.exists()
            assert any("kept, a live writer still holds it" in line for line in said), said


def test_codex_main_uploads_and_succeeds_while_the_db_is_locked(tmp):
    sessions = Path(tmp) / "sessions"
    _rollout(sessions, "21", _thread_id(1), {"session_id": _thread_id(1), "cwd": "/proj"})
    db = _history_db(Path(tmp) / "thread_history_1.sqlite", [_thread_id(2)])
    client = _util.FakeS3(_BUCKET)
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        code, out = _run_main(_CODEX, tmp, ["archive-codex-sessions"], client, SESSIONS_DIR=sessions, THREAD_HISTORY_DB=db, DB_TIMEOUT=0.1)
        writer.execute("ROLLBACK")
    assert code == 0 and f"sessions/{_CODEX.project_hash('/proj')}/{_thread_id(1)}/wire.jsonl.xz" in client.objects
    assert "thread history: not pruned" in out and _threads_in(db, "thread_items") == [_thread_id(2)]


# --- kimi ------------------------------------------------------------------------------

def test_kimi_project_map_reads_kimi_json(tmp):
    kimi_dir = Path(tmp) / "kimi"
    paths = ("/p/one", "/p/Árvíztűrő")
    _write(kimi_dir / "kimi.json", json.dumps({"work_dirs": [{"path": p} for p in paths] + [{"no_path": True}]}, ensure_ascii=False))
    with sandbox(_KIMI, KIMI_DIR=kimi_dir):
        mapping = _KIMI.load_project_map()
    assert mapping == {hashlib.md5(p.encode()).hexdigest(): p for p in paths}


def test_kimi_project_map_is_empty_without_or_with_a_corrupt_kimi_json(tmp):
    with sandbox(_KIMI, KIMI_DIR=Path(tmp) / "absent"):
        assert _KIMI.load_project_map() == {}
    kimi_dir = Path(tmp) / "kimi"
    for body in ("{not json", b"\xff\xfe{"):
        _write(kimi_dir / "kimi.json", body)
        with sandbox(_KIMI, KIMI_DIR=kimi_dir):
            assert _KIMI.load_project_map() == {}


def test_kimi_code_workdirs_maps_the_bucket_hash_to_the_project(tmp):
    kc = Path(tmp) / "kimi-code"
    lines = [
        json.dumps({"sessionDir": "/h/.kimi-code/sessions/wd_proj_0123456789ab/ses_1", "workDir": "/h/proj"}),
        json.dumps({"sessionDir": "/h/.kimi-code/sessions/wd_x_ffffffffffff/ses_2"}), "", "{not json",
        json.dumps({"sessionDir": "/nowhere/at/all", "workDir": "/h/other"})]
    _write(kc / "session_index.jsonl", "\n".join(lines) + "\n")
    with sandbox(_KIMI, KIMI_CODE_DIR=kc):
        assert _KIMI.load_kimi_code_workdirs() == {"0123456789ab": "/h/proj"}
    with sandbox(_KIMI, KIMI_CODE_DIR=Path(tmp) / "absent"):
        assert _KIMI.load_kimi_code_workdirs() == {}


def test_kimi_workdir_falls_back_to_the_session_state(tmp):
    """A bucket session_index.jsonl lacks takes the `cwd` state.json records,
    as recorded; an agent's homedir is not a working directory."""
    main = {"main": {"homedir": "/h/.kimi-code/sessions/wd_p_0123456789ab/ses_1/agents/main"}}
    rows = (("posix", {"cwd": "/h/proj", "agents": main}, "/h/proj"),
            ("windows", {"cwd": "C:\\Users\\a\\proj", "agents": main}, "C:\\Users\\a\\proj"),
            ("old shape", {"agents": main}, None), ("empty", {"cwd": "", "agents": main}, None),
            ("list", {"cwd": ["/h/proj"], "agents": main}, None), ("array", ["/h/proj"], None),
            ("broken", "{not json", None), ("binary", b"\xff", None))
    for name, body, want in rows:
        _write(Path(tmp) / name / "state.json", body if isinstance(body, (str, bytes)) else json.dumps(body))
        assert _KIMI._workdir_from_state(Path(tmp) / name) == want, name
    assert _KIMI._workdir_from_state(Path(tmp) / "no-session") is None


def test_kimi_archives_a_legacy_session_and_its_project_marker(tmp):
    kimi_dir = Path(tmp) / "kimi"
    phash = hashlib.md5(b"/p/one").hexdigest()
    _write(kimi_dir / "kimi.json", json.dumps({"work_dirs": [{"path": "/p/one"}]}))
    _write(kimi_dir / "sessions" / phash / "uuid-1" / "wire.jsonl", '{"a": 1}\n')
    dest, client, _ = _dest()
    assert _legacy_walk(tmp, dest, _cutoff()) == (2, 0, 0)
    assert f"sessions/{phash}/uuid-1/wire.jsonl.xz" in client.objects and json.loads(client.objects[f"sessions/{phash}/project.json"]) == {"path": "/p/one"}


def test_kimi_deletes_a_stale_legacy_session_and_prunes_the_hash_dir(tmp):
    uuid_dir = Path(tmp, "kimi", "sessions", "hash1", "uuid-1")
    _write(uuid_dir / "wire.jsonl", '{"a": 1}\n', days_old=10)
    dest, _, said = _dest()
    assert _legacy_walk(tmp, dest, _cutoff()) == (1, 1, 0)
    assert not uuid_dir.parent.exists() and not any(_KEPT in line for line in said), said


def test_kimi_legacy_dry_run_keeps_the_stale_session(tmp):
    uuid_dir = Path(tmp, "kimi", "sessions", "hash1", "uuid-1")
    _write(uuid_dir / "wire.jsonl", "{}\n", days_old=10)
    dest, client, said = _dest(dry_run=True)
    assert _legacy_walk(tmp, dest, _cutoff()) == (1, 1, 0)
    assert client.puts == [] and uuid_dir.exists() and any("DRY rmtree" in line for line in said)


def test_kimi_counts_a_failed_legacy_marker_upload(tmp):
    kimi_dir = Path(tmp) / "kimi"
    phash = hashlib.md5(b"/p/one").hexdigest()
    _write(kimi_dir / "kimi.json", json.dumps({"work_dirs": [{"path": "/p/one"}]}))
    _write(kimi_dir / "sessions" / phash / "uuid-1" / "wire.jsonl", "{}\n")
    dest, client, said = _dest()
    client.fail_puts.add(f"sessions/{phash}/project.json")
    uploaded, _, failed = _legacy_walk(tmp, dest, _cutoff())
    assert (uploaded, failed) == (1, 1) and any("marker upload failed" in line for line in said)


def test_kimi_counts_a_failed_legacy_session_upload_and_keeps_it(tmp):
    uuid_dir = Path(tmp, "kimi", "sessions", "hash1", "uuid-1")
    _write(uuid_dir / "wire.jsonl", "{}\n", days_old=10)
    dest, client, said = _dest()
    client.fail_puts.add("sessions/hash1/uuid-1/wire.jsonl.xz")
    assert _legacy_walk(tmp, dest, _cutoff()) == (0, 0, 1)
    assert uuid_dir.exists() and any("uuid_dir" in line for line in said)


def test_kimi_legacy_keeps_a_session_whose_same_size_copy_was_not_replaced(tmp):
    """The wire went up; the blob's same-length older copy was never
    replaced and nothing said so: the length match must not let it go."""
    uuid_dir = Path(tmp, "kimi", "sessions", "hash1", "uuid-1")
    _write(uuid_dir / "wire.jsonl", "{}\n", days_old=10)
    blob = _write(uuid_dir / "blob.bin", b"NEW!")
    dest, client, said = _skipping_dest("blob.bin")
    client.objects = {"sessions/hash1/uuid-1/blob.bin": b"OLD!"}
    dest.inventory()
    assert _legacy_walk(tmp, dest, _cutoff()) == (1, 0, 0)
    assert dest.skipped == ["sessions/hash1/uuid-1/blob.bin"] and "sessions/hash1/uuid-1/wire.jsonl.xz" in client.objects
    assert client.objects["sessions/hash1/uuid-1/blob.bin"] == b"OLD!" and uuid_dir.exists() and blob.read_bytes() == b"NEW!"
    assert any(_KEPT in line and str(uuid_dir) in line for line in said), said


def test_kimi_walks_on_a_machine_without_their_dirs(tmp):
    dest, _, _ = _dest()
    absent = Path(tmp) / "absent"
    assert _legacy_walk(absent, dest, 0) == _kc_walk(absent, dest, 0) == (0, 0, 0)
    with sandbox(_KIMI, USER_HISTORY_DIR=absent):
        assert _KIMI.archive_user_history(dest, 0) == (0, 0, 0)
    with sandbox(_KIMI, USER_HISTORY_DIR=_write(Path(tmp) / "gone" / "h.jsonl", "{}\n").parent), mock.patch.object(Path, "stat", side_effect=FileNotFoundError):
        assert _KIMI.archive_user_history(dest, 0) == (0, 0, 0)  # a history file gone by the walk's stat


def test_kimi_deletes_stale_user_history_stored_past_the_first_page(tmp):
    """Both stored earlier: the gate lists past every sessions/ key to see the stale one."""
    hist = Path(tmp) / "user-history"
    fresh = _write(hist / "hash-fresh.jsonl", '{"q": 1}\n')
    stale = _write(hist / "hash-stale.jsonl", '{"q": 2}\n', days_old=10)
    _write(hist / "notes.txt", "ignored")
    dest, client, said = _dest()
    client.objects = {k: b"" for k in ("sessions/a", "sessions/b", "user-history/hash-fresh.jsonl.xz", "user-history/hash-stale.jsonl.xz")}
    dest.inventory()
    dest.manifest = {f"user-history/{p.name}.xz": [p.stat().st_mtime_ns, p.stat().st_size] for p in (fresh, stale)}
    with sandbox(_KIMI, USER_HISTORY_DIR=hist):
        assert _KIMI.archive_user_history(dest, _cutoff()) == (0, 1, 0)
    assert (client.puts, client.pages, fresh.exists(), stale.exists()) == ([], 2, True, False) and not any(_KEPT in line for line in said), said


def test_kimi_user_history_keeps_a_file_whose_upload_was_silently_skipped(tmp):
    hist = Path(tmp) / "user-history"
    stale = _write(hist / "h.jsonl", "{}\n", days_old=10)
    dest, client, said = _skipping_dest("h.jsonl")
    with sandbox(_KIMI, USER_HISTORY_DIR=hist):
        assert _KIMI.archive_user_history(dest, _cutoff()) == (0, 0, 0)
    assert dest.skipped == ["user-history/h.jsonl"]
    assert client.objects == {} and stale.exists()
    assert any(_KEPT in line and str(stale) in line for line in said), said


_OLD, _NEW, _HKEY = b'{"content": "old"}\n', b'{"content": "new"}\n', "user-history/h.jsonl.xz"
_KEPT_OLD = f"user-history/h/{hashlib.sha256(_OLD).hexdigest()}.jsonl.xz"


def _history_run(client, hist, store=_STORE.Store):
    """One run as main() makes it: a fresh Store lists, loads the manifest, walks and saves it."""
    dest = store(client, _BUCKET, print)
    dest.inventory()
    dest.load_manifest()
    with sandbox(_KIMI, USER_HISTORY_DIR=hist):
        counts = _KIMI.archive_user_history(dest, _cutoff())
    dest.save_manifest()
    return counts


def test_kimi_user_history_keeps_what_the_next_file_of_its_name_does_not_extend(tmp):
    """Run 1 stores and deletes a stale file; the next one there goes over the key after the archived
    content, unless it starts with that, kept once: a retry finds it listed and stores only the file."""
    for n, new in enumerate((_NEW, b"", _OLD + _NEW)):
        entry = _write(Path(tmp) / str(n) / "h.jsonl", _OLD, days_old=10)
        client = _util.FakeS3(_BUCKET)
        kept = {} if new.startswith(_OLD) else {_KEPT_OLD: _OLD}
        assert _history_run(client, entry.parent) == (1, 1, 0) and not entry.exists()
        _write(entry, new)
        client.fail_puts.add(_HKEY)
        assert _history_run(client, entry.parent) == (len(kept), 0, 1)
        client.fail_puts.clear()
        assert _history_run(client, entry.parent) == (1, 0, 0)
        history = {k: lzma.decompress(v) for k, v in client.objects.items() if k.startswith("user-history/")}
        assert (history, [k for k in client.puts if k.startswith("user-history/")]) == ({_HKEY: new, **kept}, [_HKEY, *kept, _HKEY]), new


def test_kimi_user_history_uploads_nothing_unread_over_a_key_after_a_held_check(tmp):
    """Another machine stored its own over the key; a file appended after its held check waits for the next run, which keeps that first."""
    entry = _write(Path(tmp) / "h.jsonl", _OLD)

    class _Appending(_STORE.Store):  # pylint: disable=too-few-public-methods
        def needs(self, key, sig):  # Kimi CLI appends a prompt right after the walk's stat
            entry.write_bytes(entry.read_bytes() + _NEW)
            return super().needs(key, sig)
    client = _util.FakeS3(_BUCKET)
    assert _history_run(client, entry.parent) == (1, 0, 0)
    client.objects[_HKEY] = theirs = lzma.compress(b"theirs")
    assert _history_run(client, entry.parent, _Appending) == (0, 0, 0) and client.objects[_HKEY] == theirs
    assert _history_run(client, entry.parent) == (2, 0, 0) and f"user-history/h/{hashlib.sha256(b'theirs').hexdigest()}.jsonl.xz" in client.objects


def test_kimi_user_history_uploads_nothing_over_what_another_machine_stored_after_its_read(tmp):
    """Another machine's whole run lands between a run's read of a new key, then of a stored one, and its put, which
    fails, the file kept; the next run keeps theirs first. Only history puts carry a condition."""
    entry, theirs = _write(Path(tmp) / "a" / "h.jsonl", _OLD, days_old=10), _write(Path(tmp) / "b" / "h.jsonl", b"theirs")

    class _Raced(_STORE.Store):  # pylint: disable=too-few-public-methods
        def stored(self, key):
            read = super().stored(key)
            _history_run(self.client, theirs.parent)
            return read
    client, kept = _util.FakeS3(_BUCKET), f"user-history/h/{hashlib.sha256(b'theirs').hexdigest()}.jsonl.xz"
    assert _history_run(client, entry.parent, _Raced) == (0, 0, 1) and lzma.decompress(client.objects[_HKEY]) == b"theirs" and entry.exists()
    tag = client.get_object(Bucket=_BUCKET, Key=_HKEY)["ETag"]
    assert _history_run(client, entry.parent) == (2, 1, 0) and not entry.exists()
    ours = client.get_object(Bucket=_BUCKET, Key=_HKEY)["ETag"]
    _write(entry, _OLD + _NEW, days_old=10)
    assert _history_run(client, entry.parent, _Raced) == (0, 0, 1) and lzma.decompress(client.objects[_HKEY]) == b"theirs" and entry.exists()
    assert _history_run(client, entry.parent) == (1, 1, 0) and client.conditioned == [(_HKEY, None, "*"), *((_HKEY, t, None) for t in (tag, ours, tag))]
    assert {k: lzma.decompress(v) for k, v in client.objects.items() if k.startswith("user-history/")} == {_HKEY: _OLD + _NEW, _KEPT_OLD: _OLD, kept: b"theirs"}


def test_kimi_user_history_keeps_a_plain_form_before_dropping_it_and_a_dry_run_keeps_nothing(tmp):
    plain = _HKEY.removesuffix(".xz")
    for dry_run, xz, puts, deletes in ((True, _OLD, [], []), (False, _NEW[:9], [_KEPT_OLD, _HKEY], [plain])):
        stale = _write(Path(tmp) / str(dry_run) / "h.jsonl", _NEW, days_old=10)
        dest, client, said = _dest(dry_run)
        client.objects = {_HKEY: lzma.compress(xz), plain: _OLD}  # a twin of one content, then one the file extends
        dest.inventory()
        with sandbox(_KIMI, USER_HISTORY_DIR=stale.parent):
            assert _KIMI.archive_user_history(dest, _cutoff()) == (2, 1, 0)
        assert (client.puts, client.deletes, stale.exists()) == (puts, deletes, dry_run), dry_run
        assert dry_run or {k: lzma.decompress(v) for k, v in client.objects.items()} == {_HKEY: _NEW, _KEPT_OLD: _OLD}
        assert not dry_run or f"  DRY rm {stale}" in said and [line.startswith(f"  DRY upload {_KEPT_OLD} (") for line in said].count(True) == 1, said


def test_kimi_user_history_uploads_nothing_over_what_it_could_not_read_or_keep(tmp):
    """Each fails closed: one failure naming the file, the key's object as it was, the file kept."""
    for n, (refuse, err, kept) in enumerate((
            (lambda c: setattr(c, "fail_page", 2), "bucket 'test-bucket' not listed whole", []),
            (lambda c: c.fail_gets.add(_HKEY), repr(_HKEY), []),
            (lambda c: c.objects.update({_HKEY: b"not xz"}), "Input format not supported by decoder", []),
            (lambda c: c.fail_puts.add(_KEPT_OLD), f"put refused: {_KEPT_OLD}", []),
            (lambda c: c.fail_puts.add(_HKEY), f"put refused: {_HKEY}", [_KEPT_OLD]))):
        stale = _write(Path(tmp) / str(n) / "h.jsonl", _NEW, days_old=10)
        dest, client, said = _dest()
        client.objects = {"sessions/a": b"", "sessions/b": b"", _HKEY: lzma.compress(_OLD)}
        dest.inventory()
        refuse(client)
        held = client.objects[_HKEY]
        with sandbox(_KIMI, USER_HISTORY_DIR=stale.parent):
            assert _KIMI.archive_user_history(dest, _cutoff()) == (len(kept), 0, 1), err
        assert [line for line in said if line.startswith("upload failed")] == [f"upload failed: user-history={stale} err={err}"], said
        assert (client.objects[_HKEY], client.puts, stale.exists()) == (held, kept, True), err


def _kimi_code_session(kc, bucket, session, workdir=None):
    sess = kc / "sessions" / bucket / session
    _write(sess / "agents" / "main" / "wire.jsonl", '{"main": 1}\n')
    _write(sess / "agents" / "agent-1" / "wire.jsonl", '{"sub": 1}\n')
    _write(sess / "agents" / "agent-1" / "blobs" / "s" / "shot.json", "{}")
    state = {"agents": {"main": {"homedir": str(sess / "agents" / "main")}}}
    if workdir:
        state["cwd"] = workdir
    _write(sess / "state.json", json.dumps(state))
    for rel in ("agents/main/plans/p1.md", "tasks/t1/output.log", "upcoming-goals.json"):
        _write(sess / rel, "x\n")
    return sess


_KC_KEYS = (  # (kind, key, the marker its failed upload logs)
    ("main wire", "sessions/0123456789ab/ses_1/wire.jsonl.xz", "main_wire"),
    ("subagent wire", "sessions/0123456789ab/ses_1/subagents/agent-1/wire.jsonl.xz", "subagent_wire"),
    ("blob", "sessions/0123456789ab/ses_1/subagents/agent-1/blobs/s/shot.json.xz", "blobs="),
    ("state", "sessions/0123456789ab/ses_1/state.json.xz", "state="),
    ("plan", "sessions/0123456789ab/ses_1/agents/main/plans/p1.md", "file="),
    ("task log", "sessions/0123456789ab/ses_1/tasks/t1/output.log", "file="),
    ("goals", "sessions/0123456789ab/ses_1/upcoming-goals.json.xz", "file="),
)


def _old_kimi_code_session(kc):
    sess = _kimi_code_session(kc, "wd_p_0123456789ab", "ses_1")
    for wire in sess.rglob("wire.jsonl"):
        _age(wire, 10)
    return sess


def _kc_files(sess):
    return sorted(p for p in sess.rglob("*") if p.is_file())


def test_kimi_code_sessions_map_onto_the_legacy_key_layout(tmp):
    """One R2 layout for both, so a dashboard reads them the same way."""
    kc = Path(tmp) / "kimi-code"
    _kimi_code_session(kc, "wd_proj_0123456789ab", "ses_1", workdir="/h/proj")
    dest, client, _ = _dest()
    assert _kc_walk(kc, dest, _cutoff()) == (len(_KC_KEYS) + 1, 0, 0)
    assert sorted(client.objects) == sorted(["sessions/0123456789ab/project.json", *(key for _, key, _ in _KC_KEYS)])
    assert json.loads(client.objects["sessions/0123456789ab/project.json"]) == {"path": "/h/proj"}


def test_kimi_code_marker_prefers_the_session_index(tmp):
    kc = Path(tmp) / "kimi-code"
    _kimi_code_session(kc, "wd_proj_0123456789ab", "ses_1", workdir="/from/state")
    _write(kc / "session_index.jsonl", json.dumps({"sessionDir": "/h/.kimi-code/sessions/wd_proj_0123456789ab/ses_1", "workDir": "/from/index"}) + "\n")
    dest, client, _ = _dest()
    _kc_walk(kc, dest, _cutoff())
    assert json.loads(client.objects["sessions/0123456789ab/project.json"]) == {"path": "/from/index"}


def test_kimi_code_skips_a_bucket_with_no_hash_suffix(tmp):
    kc = Path(tmp) / "kimi-code"
    _kimi_code_session(kc, "wd_not_a_hash", "ses_1")
    dest, client, _ = _dest()
    assert _kc_walk(kc, dest, _cutoff()) == (0, 0, 0) and client.objects == {}


def test_kimi_ignores_loose_files_where_directories_should_be(tmp):
    kimi_dir = Path(tmp) / "kimi"
    sessions = kimi_dir / "sessions"
    _write(sessions / "stray.txt", "x")
    _write(sessions / "hash1" / "stray.txt", "x")
    kc = Path(tmp) / "kimi-code"
    _write(kc / "sessions" / "stray.txt", "x")
    _write(kc / "sessions" / "wd_p_0123456789ab" / "stray.txt", "x")
    dest, client, _ = _dest()
    with sandbox(_KIMI, KIMI_DIR=kimi_dir, SESSIONS_DIR=sessions, KIMI_CODE_DIR=kc, KC_SESSIONS_DIR=kc / "sessions"):
        assert _KIMI.archive_sessions(dest, _cutoff(1)) == _KIMI.archive_kimi_code_sessions(dest, _cutoff(1)) == (0, 0, 0) and client.objects == {}


def test_kimi_goes_on_past_a_directory_removed_during_the_run(tmp):
    """Each tree's first PUT is a project marker, before its sessions are listed."""
    paths = {hashlib.md5(path.encode()).hexdigest(): path for path in ("/p/one", "/p/two")}
    _write(Path(tmp) / "kimi" / "kimi.json", json.dumps({"work_dirs": [{"path": path} for path in paths.values()]}))
    kc = Path(tmp) / "kimi-code"
    for phash, path in paths.items():
        _write(Path(tmp) / "kimi" / "sessions" / phash / "s" / "wire.jsonl", "{}\n")
        _write(kc / "sessions" / f"wd_p_{phash[:12]}" / "s" / "state.json", json.dumps({"cwd": path}))
    for walk, home, tree, name in ((_legacy_walk, tmp, Path(tmp) / "kimi", "{}"), (_kc_walk, kc, kc, "wd_p_{}")):
        dest, client, _ = _dest()
        _removing(client, lambda key, tree=tree, name=name: tree / "sessions" / name.format(key.split("/")[1]))
        assert walk(home, dest, _cutoff()) == (3, 0, 0) and len(list((tree / "sessions").iterdir())) == 1, tree


def test_kimi_code_deletes_a_session_only_when_every_wire_is_stale(tmp):
    """One fresh wire, main or subagent, keeps the session by age alone: no
    kept-unverified line."""
    for name, fresh in (("stale", None), ("live subagent", "agent-1"), ("live main", "main")):
        kc = Path(tmp) / name
        sess = _old_kimi_code_session(kc)
        if fresh:
            _age(sess / "agents" / fresh / "wire.jsonl", 0)
        dest, client, said = _dest()
        assert _kc_walk(kc, dest, _cutoff()) == (len(_KC_KEYS), 0 if fresh else 1, 0), name
        assert sorted(client.objects) == sorted(key for _, key, _ in _KC_KEYS) and sess.parent.exists() is bool(fresh), name
        assert not any(_KEPT in line for line in said), (name, said)


def test_kimi_code_dry_run_keeps_the_session(tmp):
    kc = Path(tmp) / "kimi-code"
    sess = _old_kimi_code_session(kc)
    dest, client, said = _dest(dry_run=True)
    assert _kc_walk(kc, dest, _cutoff()) == (len(_KC_KEYS), 1, 0)
    assert client.puts == [] and sess.exists() and any("DRY rmtree" in line for line in said)


def test_kimi_code_counts_a_failed_marker_upload(tmp):
    kc = Path(tmp) / "kimi-code"
    _kimi_code_session(kc, "wd_p_0123456789ab", "ses_1", workdir="/h/proj")
    dest, client, said = _dest()
    client.fail_puts.add("sessions/0123456789ab/project.json")
    uploaded, _, failed = _kc_walk(kc, dest, _cutoff(1))
    assert (uploaded, failed) == (len(_KC_KEYS), 1) and any("marker upload failed" in line for line in said)


def test_kimi_code_keeps_a_stale_session_whose_upload_failed(tmp):
    """A file that never reached the bucket is the only copy. Each leg and
    each file outside them fails on its own."""
    for index, (kind, key, marker) in enumerate(_KC_KEYS):
        kc = Path(tmp) / f"kimi-code-{index}"
        sess = _old_kimi_code_session(kc)
        before = _kc_files(sess)
        dest, client, said = _dest()
        client.fail_puts.add(key)
        assert _kc_walk(kc, dest, _cutoff()) == (len(_KC_KEYS) - 1, 0, 1), kind
        assert any(marker in line for line in said) and key not in client.objects, kind
        assert _kc_files(sess) == before and any(_KEPT in line and str(sess) in line for line in said), kind


def test_kimi_code_keeps_a_stale_session_whose_upload_was_skipped(tmp):
    """Nothing raised and nothing counted: only the gate can keep it."""
    for index, (kind, key, _) in enumerate(_KC_KEYS):
        kc = Path(tmp) / f"kimi-code-{index}"
        sess = _old_kimi_code_session(kc)
        before = _kc_files(sess)
        dest, client, said = _skipping_dest(key.removesuffix(".xz"))
        assert _kc_walk(kc, dest, _cutoff()) == (len(_KC_KEYS) - 1, 0, 0), kind
        assert dest.skipped == [key.removesuffix(".xz")] and key not in client.objects, kind
        assert _kc_files(sess) == before and any(_KEPT in line and str(sess) in line for line in said), kind


def test_kimi_code_keeps_a_session_when_only_one_of_two_blobs_is_held(tmp):
    kc = Path(tmp) / "kimi-code"
    sess = _old_kimi_code_session(kc)
    other = _write(sess / "agents" / "agent-1" / "blobs" / "other.json", "{}")
    dest, client, said = _skipping_dest("blobs/other.json")
    assert _kc_walk(kc, dest, _cutoff()) == (len(_KC_KEYS), 0, 0)
    assert dest.skipped == ["sessions/0123456789ab/ses_1/subagents/agent-1/blobs/other.json"] and any(key.endswith("blobs/s/shot.json.xz") for key in client.objects)
    assert sess.exists() and other.exists() and any(_KEPT in line for line in said), said


def test_kimi_code_never_uploads_or_deletes_a_wire_no_leg_archives(tmp):
    """A reader takes either name for a transcript: its session stays."""
    for name in ("wire.jsonl", "wire.jsonl.xz"):
        sess = _old_kimi_code_session(Path(tmp) / name)
        nested = _write(sess / "agents/main/deep" / name, "{}\n", days_old=10)
        dest, client, said = _dest()
        assert _kc_walk(Path(tmp) / name, dest, _cutoff()) == (len(_KC_KEYS), 0, 0), name
        assert sorted(client.objects) == sorted(key for _, key, _ in _KC_KEYS) and nested.exists() and any(_KEPT in line for line in said), name


def test_kimi_cleanup_sweeps_logs_and_telemetry(tmp):
    root = Path(tmp) / "kimi"
    stale_log = _write(root / "logs" / "old.log", "x", days_old=10)
    fresh_log = _write(root / "logs" / "new.log", "x")
    stale_tel = _write(root / "telemetry" / "old.jsonl", "x", days_old=10)
    with sandbox(_KIMI, LOGS_DIR=root / "logs", TELEMETRY_DIR=root / "telemetry"):
        _KIMI.cleanup_local(_cutoff(), False, print)
    assert (stale_log.exists(), fresh_log.exists(), stale_tel.exists()) == (False, True, False)


def _kimi_main_dirs(tmp, kimi_dir, kc):
    return {"KIMI_DIR": kimi_dir, "SESSIONS_DIR": kimi_dir / "sessions", "USER_HISTORY_DIR": kimi_dir / "user-history",
            "LOGS_DIR": kimi_dir / "logs", "TELEMETRY_DIR": kimi_dir / "telemetry", "KIMI_CODE_DIR": kc, "KC_SESSIONS_DIR": kc / "sessions"}


def test_kimi_main_archives_all_three_sources(tmp):
    kimi_dir = Path(tmp) / "kimi"
    kc = Path(tmp) / "kimi-code"
    _write(kimi_dir / "sessions" / "hash1" / "uuid-1" / "wire.jsonl", '{"a": 1}\n')
    _write(kimi_dir / "user-history" / "hash1.jsonl", '{"q": 1}\n')
    _kimi_code_session(kc, "wd_p_0123456789ab", "ses_1")
    client = _util.FakeS3(_BUCKET)
    code, out = _run_main(_KIMI, tmp, ["archive-kimi-sessions", "--days", "3"], client, **_kimi_main_dirs(tmp, kimi_dir, kc))
    assert code == 0 and "sessions/hash1/uuid-1/wire.jsonl.xz" in client.objects and client.conditioned == [("user-history/hash1.jsonl.xz", None, "*")]
    assert "user-history/hash1.jsonl.xz" in client.objects and "sessions/0123456789ab/ses_1/wire.jsonl.xz" in client.objects
    assert _STORE.manifest_key() in client.objects and f"manifest {_STORE.manifest_key()}: 0 known stored objects" in out
    assert "done — uploaded=9 deleted=0 failures=0" in out


def test_kimi_main_fails_the_run_on_a_failed_upload_not_a_manifest_save(tmp):
    """As for claude: a failed manifest save is logged and costs the next run."""
    for refused, code, said in (("user-history/hash1.jsonl.xz", 1, "failures=1"),
                                (_STORE.manifest_key(), 0, "manifest save failed")):
        home = Path(tmp) / str(code)
        _write(home / "kimi" / "user-history" / "hash1.jsonl", "{}\n")
        client = _util.FakeS3(_BUCKET)
        client.fail_puts.add(refused)
        run = _run_main(_KIMI, home, ["archive-kimi-sessions"], client, **_kimi_main_dirs(home, home / "kimi", home / "absent-kc"))
        assert run[0] == code and said in run[1], (refused, run)
        assert ("user-history/hash1.jsonl.xz" in client.objects) == (code == 0), refused


def test_kimi_main_dry_run_writes_nothing_to_the_bucket(tmp):
    kimi_dir = Path(tmp) / "kimi"
    kc = Path(tmp) / "absent-kc"
    _write(kimi_dir / "user-history" / "hash1.jsonl", "{}\n")
    client = _util.FakeS3(_BUCKET)
    client.objects[_LEGACY] = b"{}"
    code, out = _run_main(_KIMI, tmp, ["archive-kimi-sessions", "--dry-run"], client, **_kimi_main_dirs(tmp, kimi_dir, kc))
    assert code == 0 and (client.puts, client.deletes) == ([], []) and not (Path(tmp) / "machine-id").exists()
    assert "DRY upload" in out and f"  DRY delete legacy manifest {_LEGACY}" in out


def test_every_main_exits_quietly_when_another_run_holds_the_lock(tmp):
    lock, absent = Path(tmp) / "run.lock", Path(tmp) / "absent"
    holder = _util.load_package_module("runtime").acquire_lock(lock)
    if holder is None:
        _util.skip("advisory locking unavailable on this platform")
    runs = (  # (archiver, its main() under the held lock, whether it says so)
        ("claude", lambda c, log: _claude_main(
            tmp, [], c, LOCK_FILE=lock, LOG_FILE=log, PROJECTS_DIR=absent), True),
        ("codex", lambda c, log: _run_main(
            _CODEX, tmp, ["archive-codex-sessions"], c, LOCK_FILE=lock,
            LOG_FILE=log, SESSIONS_DIR=absent), False),
        ("kimi", lambda c, log: _run_main(
            _KIMI, tmp, ["archive-kimi-sessions"], c, LOCK_FILE=lock, LOG_FILE=log,
            **_kimi_main_dirs(tmp, absent, absent)), True))
    try:
        for name, run, logs in runs:
            client = _util.FakeS3(_BUCKET)
            code, out = run(client, Path(tmp) / f"{name}.log")
            assert (code, client.puts) == (0, []), name
            assert not logs or "previous run still holds the lock" in out, name
    finally:
        holder.close()
