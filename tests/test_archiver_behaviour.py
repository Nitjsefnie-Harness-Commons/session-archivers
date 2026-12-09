"""What each archiver decides on its own, before anything is uploaded.

The shared halves are tested where they live: the destination in
test_store.py, the host scaffolding in test_runtime.py, the per-archiver
walks in test_archive_walks.py. What is left here is the reasoning no other
archiver shares.

  * KEY CONSTRUCTION decides where a session is filed in object storage,
    permanently. Ingest reads the project and the thread id straight back out
    of the key, so a wrong key is wrong for the life of the object. Codex is
    the interesting case: its on-disk layout carries no project at all, so
    the archiver derives one.

  * SETTINGS RESOLUTION decides which account and which bucket an archiver
    talks to, and refuses to run rather than guess. Every archiver reads its
    own R2_BUCKET_* through this.

Nothing here touches the network, and nothing here needs a client.
"""
# pylint: disable=protected-access
# `_file_env` is private because it is a cache, not because the resolution
# order it implements is an implementation detail -- that order IS the
# contract, and it is what these tests pin.
import json
import os
from compression import zstd
from pathlib import Path
from unittest import mock

import _util

# Imported as a PACKAGE, not by path: these modules use relative imports
# (`from .settings import ...`), which have no parent package when a file
# is loaded standalone. See _util.load_package_module.
_CODEX = _util.load_package_module("codex")
_PROVIDER = _util.load_package_module("provider")
_SETTINGS = _util.load_package_module("settings")
_STORE = _util.load_package_module("store")


# --- project hashing --------------------------------------------------------

def test_project_hash_is_stable_and_short(tmp):
    first = _CODEX.project_hash("/home/u/proj")
    assert first == _CODEX.project_hash("/home/u/proj")
    assert len(first) == 12
    assert all(c in "0123456789abcdef" for c in first)


def test_project_hash_separates_different_projects(tmp):
    assert _CODEX.project_hash("/home/u/a") != _CODEX.project_hash("/home/u/b")


def test_project_hash_tolerates_an_absent_cwd(tmp):
    """`rollout_key` guards against this, but the hash must not explode."""
    assert len(_CODEX.project_hash(None)) == 12
    assert len(_CODEX.project_hash("")) == 12


# --- rollout uuid extraction -------------------------------------------------

def test_rollout_uuid_thread_id_and_rollout_id_read_a_plain_a_reverted_and_an_odd_name(tmp):
    t, r = "0195f2a1-b2c3-4d5e-8f90-1a2b3c4d5e6f", "0195f2a1-0000-7000-8000-0000000000ff"
    head, revert = "rollout-2026-08-21T10-30-00-" + t, "_" + r
    for name, frozen_key_leg, thread, own in (
            (head + ".jsonl", t, t, t), (head + ".jsonl.zst", t, t, t),
            (os.path.join("a_b", head + revert + ".jsonl"), t[-12:] + revert, t, r),
            (head + revert + ".jsonl.zst", t[-12:] + revert, t, r), ("x.jsonl", "x", "x", "x"),
            ("1-2-3-4_5.jsonl", "1-2-3-4_5", "1-2-3-4_5", "1-2-3-4_5"),
            ("1-2-3-4-5_6.jsonl", "1-2-3-4-5_6", "1-2-3-4-5", "1-2-3-4-5_6"),
            ("1-2-3-4-5_6-7-8-9.jsonl", "4-5_6-7-8-9", "1-2-3-4-5", "4-5_6-7-8-9")):
        assert (_CODEX.rollout_uuid(name), _CODEX.rollout_thread_id(name),
                _CODEX.rollout_id(name)) == (frozen_key_leg, thread, own), name


# --- rollout key construction -----------------------------------------------

def _meta(**over):
    meta = {"session_id": "thread-1", "cwd": "/home/u/proj"}
    meta.update(over)
    return meta


def test_rollout_key_places_a_main_rollout(tmp):
    """The root rollout, named by its session_id, takes the thread's key; any
    other main one its own. A subagent, by either marker, keeps its leg."""
    t, r = "0195f2a1-b2c3-4d5e-8f90-1a2b3c4d5e6f", "0195f2a1-0000-7000-8000-0000000000ff"
    prefix = f"sessions/{_CODEX.project_hash('/home/u/proj')}/{t}/"
    for name, sub, leg in (
            (t + ".jsonl", {}, ""), (t + ".jsonl.zst", {}, ""),
            (f"{t}_{r}.jsonl", {}, f"rollouts/{r}/"), (r + ".jsonl", {}, f"rollouts/{r}/"),
            (f"{t}_{r}.jsonl", {"agent_path": "/a"}, f"subagents/{t[-12:]}_{r}/"),
            (r + ".jsonl", {"parent_thread_id": "p"}, f"subagents/{r}/")):
        key = _CODEX.rollout_key("rollout-2026-08-21T10-30-00-" + name, _meta(session_id=t, **sub))
        assert key == prefix + leg + "wire.jsonl", name


def test_rollout_key_refuses_to_guess(tmp):
    """No identity means skipped, not filed under a guess.

    ingest reads the project and thread id straight back out of the key, so
    a guessed key is wrong for the life of the object.
    """
    assert _CODEX.rollout_key("r.jsonl", None) is None
    assert _CODEX.rollout_key("r.jsonl", {}) is None
    assert _CODEX.rollout_key("r.jsonl", {"session_id": "t"}) is None
    assert _CODEX.rollout_key("r.jsonl", {"cwd": "/p"}) is None


def _history(rollout_id):
    return {"history_base": {"thread_id": rollout_id, "end_ordinal_exclusive": 2, "end_byte_offset": 40}}


def test_retiring_keeps_what_a_staying_rollout_reads_newest_first_dry_run_too(tmp):
    """A rollout staying on disk keeps the rest of its thread (a revert reads its source) and the one its
    history_base names by rollout id (a fork reads it), to a fixpoint, never the reverse; a failed rm stays.
    No edge from a head that cannot be read or names no other rollout as a mapping with a string id."""
    p, f, g, root, rev = "1-1-1-1-1", "2-2-2-2-2", "3-3-3-3-3", "4-4-4-4-4", "4-4-4-4-4_5-5-5-5-5"
    real_unlink, said_as = Path.unlink, {"T": "  kept, another rollout of its thread is on disk ({1}): {0}",
                                         "B": "  kept, a rollout on disk reads it as its history base ({1}): {0}",
                                         "D": "  DRY rm {0}", "X": "  rm failed: {0}: held"}
    for n, (dry, rollouts, lines) in enumerate((  # (name, head, ready / fails rm / moved out of found / stays)
            (1, ((root, {}, "r"), (rev, {}, "")), [("T", root, rev)]),
            (0, ((root, {}, "r"), (rev, {}, "f")), [("X", rev), ("T", root, rev)]),
            (0, ((root, {}, "m"), (rev, {}, "")), [("T", root, rev)]), (1, ((p, {}, "r"), (f, _history(p), "")), [("B", p, f)]),
            (0, ((p, {}, "r"), (f, _history(p), "r"), (g, _history(f), "")), [("B", f, g), ("B", p, f)]),
            (0, ((root, {}, "r"), (rev, {}, "r"), (f, _history("5-5-5-5-5"), "")), [("B", rev, f), ("T", root, rev)]),
            (0, ((p, {}, ""), (f, _history(p), "r")), []), (0, ((p, {}, "r"), (f, _history(p), "r")), []),
            (1, ((p, {}, "r"), (f, _history(p), "r")), [("D", f), ("D", p)]),
            (0, (("0-0-0-0-0", {}, "r"), (p, _history("0-0-0-0-0"), "r"), (f, _history(p), "f")),
             [("X", f), ("B", p, f), ("B", "0-0-0-0-0", p)]),
            (0, ((p, {}, "r"), ("7-7-7-7-7_9-9-9-9-9", {}, "r"), ("9-9-9-9-9", _history("9-9-9-9-9"), ""),
                 ("6-6-6-6-6", _history("8-8-8-8-8"), ""), ("a-a-a-a-a.jsonl.zst", b"not zstd", ""),
                 ("b-b-b-b-b", b'{"type": "event_msg"}\n', ""), ("c-c-c-c-c", {"history_base": p}, ""),
                 ("d-d-d-d-d", {"history_base": {"thread_id": [p]}}, "")), []))):
        paths = {name: _util.write(Path(tmp) / str(n) / f"rollout-2026-08-21T10-00-00-{name}{'' if '.' in name else '.jsonl'}",
                                   head if isinstance(head, bytes) else json.dumps({"type": "session_meta", "payload": {
                                       "session_id": name[:9], "cwd": "/p"} | head}) + "\n") for name, head, _ in rollouts}
        failing, said = tuple(name + ".jsonl" for name, _, ready in rollouts if ready == "f"), []
        with mock.patch.object(Path, "unlink", lambda path, failing=failing: _CODEX._raise(OSError("held"))
                               if path.name.endswith(failing) else real_unlink(path)):
            deleted = _CODEX._retire_threads(_STORE.Store(_util.FakeS3("b"), "b", said.append, dry), [
                paths[name] for name, _, ready in rollouts if ready], sorted(paths[name] for name, _, ready in rollouts if ready != "m"))
        gone = {name for name, _, ready in rollouts if ready == "r" and not dry} - {name for _, name, *_ in lines}
        assert (deleted, {name for name, path in paths.items() if not path.exists()}) == (len(gone), gone), n
        assert said == [said_as[kind].format(*(paths[name] for name in names)) for kind, *names in lines], n


def test_retiring_keeps_every_stale_rollout_while_this_python_cannot_read_a_head_codex_can(tmp):
    """A .zst fork read without compression.zstd may name any base, so none goes; with nothing ready no
    head is read. A .zst that will not inflate names none (the garbage row above)."""
    fork = _util.write(Path(tmp) / "rollout-2026-08-21T10-00-00-2-2-2-2-2.jsonl.zst", zstd.compress((json.dumps(
        {"type": "session_meta", "payload": {"session_id": "2-2-2-2-2", "cwd": "/p"} | _history("1-1-1-1-1")}) + "\n").encode()))
    base, said = _util.write(Path(tmp) / "rollout-2026-08-20T10-00-00-1-1-1-1-1.jsonl", "{}\n"), []
    with mock.patch.object(_CODEX, "_zstd", side_effect=ImportError("no zstd")) as no_zstd:
        runs = [_CODEX._retire_threads(_STORE.Store(_util.FakeS3("b"), "b", said.append, False), ready, [base, fork])
                for ready in ([], [base])]
    assert (runs, base.exists(), no_zstd.call_count) == ([0, 0], True, 1), said
    assert said == [f"  kept every stale rollout this run, as {fork} may name one as its history base: no zstd"]


# --- session_meta reading ---------------------------------------------------

def test_read_session_meta_reads_the_first_payload_in_the_head_only(tmp):
    """A rollout can be 20MB; the meta is the opening record. Pinned because the bound
    is the reason this is safe to call on every file in a directory."""
    def meta(**payload):
        return {"type": "session_meta", "payload": payload}
    for records, expected in (
            ([meta(session_id="t1", cwd="/p")], {"session_id": "t1", "cwd": "/p"}),
            ([{"type": "other"}, meta(session_id="t2")], {"session_id": "t2"}),
            (['{"session_meta": broken', meta(session_id="t3")], {"session_id": "t3"}),
            ([{"type": "session_meta", "payload": "nope"}], None), ([{"type": "other"}, {"type": "another"}], None),
            ([{"type": "filler", "i": i} for i in range(200)] + [meta(session_id="late")], None)):
        path = _util.write(Path(tmp) / "rollout-2026-01-01T00-00-00-a-b-c-d-e.jsonl", "".join(
            (rec if isinstance(rec, str) else json.dumps(rec)) + "\n" for rec in records))
        assert _CODEX.read_session_meta(path) == expected, records[:2]
    assert _CODEX.read_session_meta(Path(tmp) / "nope.jsonl") is None


# --- settings resolution -----------------------------------------------------

def test_setting_prefers_the_environment(tmp, ):
    os.environ["ARCHIVER_TEST_KEY"] = "from-env"
    try:
        assert _SETTINGS.setting("ARCHIVER_TEST_KEY") == "from-env"
    finally:
        del os.environ["ARCHIVER_TEST_KEY"]


def test_an_empty_environment_variable_counts_as_unset(tmp):
    """An exported-but-blank value is what a shell accident looks like.

    Adopting "" would take a deployment value down to nothing silently.
    """
    os.environ["ARCHIVER_TEST_KEY"] = ""
    try:
        assert _SETTINGS.setting("ARCHIVER_TEST_KEY", "fallback") == "fallback"
    finally:
        del os.environ["ARCHIVER_TEST_KEY"]


def test_setting_returns_the_default_when_absent(tmp):
    os.environ.pop("ARCHIVER_ABSENT_KEY", None)
    assert _SETTINGS.setting("ARCHIVER_ABSENT_KEY", "d") == "d"
    assert _SETTINGS.setting("ARCHIVER_ABSENT_KEY") is None


def test_required_names_the_key_and_the_file_it_belongs_in(tmp):
    os.environ.pop("ARCHIVER_ABSENT_KEY", None)
    try:
        _SETTINGS.required("ARCHIVER_ABSENT_KEY", hint="the bucket")
    except SystemExit as exc:
        message = str(exc)
        assert "ARCHIVER_ABSENT_KEY" in message
        assert "settings.json" in message
        assert "the bucket" in message
    else:
        raise AssertionError("required() accepted a missing value")


def test_required_returns_a_present_value(tmp):
    os.environ["ARCHIVER_TEST_KEY"] = "v"
    try:
        assert _SETTINGS.required("ARCHIVER_TEST_KEY") == "v"
    finally:
        del os.environ["ARCHIVER_TEST_KEY"]


def test_settings_files_are_read_and_merged(tmp):
    """settings.local.json wins, matching the order Claude Code uses."""
    base = Path(tmp) / "base"
    base.mkdir()
    (base / "settings.json").write_text(
        json.dumps({"env": {"K1": "a", "K2": "b"}}), encoding="utf-8")
    (base / "settings.local.json").write_text(
        json.dumps({"env": {"K2": "override"}}), encoding="utf-8")

    orig_dir, orig_legacy = _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR
    try:
        _SETTINGS.SETTINGS_DIR = base
        _SETTINGS.LEGACY_SETTINGS_DIR = Path(tmp) / "absent"
        merged = _SETTINGS._file_env(force=True)
        assert merged["K1"] == "a"
        assert merged["K2"] == "override"
    finally:
        _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR = orig_dir, orig_legacy
        _SETTINGS._file_env(force=True)


def test_a_malformed_settings_file_is_skipped_not_fatal(tmp):
    base = Path(tmp) / "base"
    base.mkdir()
    (base / "settings.json").write_text("{not json", encoding="utf-8")

    orig_dir, orig_legacy = _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR
    try:
        _SETTINGS.SETTINGS_DIR = base
        _SETTINGS.LEGACY_SETTINGS_DIR = Path(tmp) / "absent"
        assert _SETTINGS._file_env(force=True) == {}
    finally:
        _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR = orig_dir, orig_legacy
        _SETTINGS._file_env(force=True)


def test_non_string_settings_values_are_ignored(tmp):
    """These become environment variables, which are strings."""
    base = Path(tmp) / "base"
    base.mkdir()
    (base / "settings.json").write_text(
        json.dumps({"env": {"OK": "s", "BAD": 5, "ALSO_BAD": {"x": 1}}}),
        encoding="utf-8")

    orig_dir, orig_legacy = _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR
    try:
        _SETTINGS.SETTINGS_DIR = base
        _SETTINGS.LEGACY_SETTINGS_DIR = Path(tmp) / "absent"
        assert _SETTINGS._file_env(force=True) == {"OK": "s"}
    finally:
        _SETTINGS.SETTINGS_DIR, _SETTINGS.LEGACY_SETTINGS_DIR = orig_dir, orig_legacy
        _SETTINGS._file_env(force=True)


# --- transcript provider classification --------------------------------------

def _assistant(model, **extra):
    return {"type": "assistant",
            "message": {"role": "assistant", "model": model, **extra}}


def _jsonl_bytes(*entries):
    return ("\n".join(json.dumps(e) for e in entries) + "\n").encode("utf-8")


def test_a_glm_model_classifies_as_zai(tmp):
    path = Path(tmp) / "s.jsonl"
    path.write_bytes(_jsonl_bytes(
        {"type": "user", "message": {"role": "user", "content": "hi"}},
        _assistant("glm-5.3-flash")))
    assert _PROVIDER.of_file(path) == ({"zai"}, set())


def test_bonsai_llama_and_local_prefixed_models_classify_as_local(tmp):
    for model in ("bonsai-2-27b", "llama-3.3-70b", "local/qwen4-35b-a3b"):
        path = Path(tmp) / "s.jsonl"
        path.write_bytes(_jsonl_bytes(_assistant(model)))
        assert _PROVIDER.of_file(path) == ({"local"}, set()), model


def test_a_claude_model_classifies_as_claude(tmp):
    path = Path(tmp) / "s.jsonl"
    path.write_bytes(_jsonl_bytes(_assistant("claude-opus-5")))
    assert _PROVIDER.of_file(path) == ({"claude"}, set())


def test_a_fable_model_also_classifies_as_claude(tmp):
    path = Path(tmp) / "s.jsonl"
    path.write_bytes(_jsonl_bytes(_assistant("claude-fable-5")))
    assert _PROVIDER.of_file(path) == ({"claude"}, set())


def test_every_family_present_is_collected_not_just_the_first(tmp):
    """A session can switch harnesses mid-stream, so the scan reads every
    assistant entry and returns EVERY family it names — the first no longer
    decides, and file order does not matter."""
    glm_first = Path(tmp) / "glm-first.jsonl"
    glm_first.write_bytes(_jsonl_bytes(_assistant("glm-5.3-flash"),
                                       _assistant("claude-opus-5")))
    assert _PROVIDER.of_file(glm_first) == ({"zai", "claude"}, set())

    claude_first = Path(tmp) / "claude-first.jsonl"
    claude_first.write_bytes(_jsonl_bytes(_assistant("claude-opus-5"),
                                          _assistant("glm-5.3-flash")))
    assert _PROVIDER.of_file(claude_first) == ({"zai", "claude"}, set())


def test_a_model_mention_in_user_text_never_classifies(tmp):
    """Only `type: assistant` entries carry a model the archiver trusts."""
    path = Path(tmp) / "s.jsonl"
    path.write_bytes(_jsonl_bytes(
        {"type": "user", "message": {"role": "user",
         "content": 'run this on "model":"claude-opus-5" please'}}))
    assert _PROVIDER.of_file(path) == (set(), set())


def test_unknown_models_are_collected_and_synthetic_is_ignored(tmp):
    """Unknown ids come back so the caller can log them; `<synthetic>` is
    Claude Code's placeholder for locally generated messages and counts as
    neither known nor unknown."""
    mixed = Path(tmp) / "s.jsonl"
    mixed.write_bytes(_jsonl_bytes(_assistant("glm-5.3-flash"),
                                   _assistant("mystery-model-7b")))
    assert _PROVIDER.of_file(mixed) == ({"zai"}, {"mystery-model-7b"})

    only_unknown = Path(tmp) / "unknown.jsonl"
    only_unknown.write_bytes(_jsonl_bytes(_assistant("qwen-4-coder")))
    assert _PROVIDER.of_file(only_unknown) == (set(), {"qwen-4-coder"})

    synthetic = Path(tmp) / "synthetic.jsonl"
    synthetic.write_bytes(_jsonl_bytes(_assistant("<synthetic>")))
    assert _PROVIDER.of_file(synthetic) == (set(), set())

    synthetic_and_glm = Path(tmp) / "synthetic-glm.jsonl"
    synthetic_and_glm.write_bytes(_jsonl_bytes(_assistant("<synthetic>"),
                                               _assistant("glm-5.3-flash")))
    assert _PROVIDER.of_file(synthetic_and_glm) == ({"zai"}, set())


def test_a_gen_message_id_classifies_as_openrouter_whatever_the_model_names(tmp):
    """OpenRouter's Anthropic-compatible endpoint is the only source of `gen-`
    assistant message ids, and its model ids name OpenRouter's catalog —
    `anthropic/claude-…` there is an OpenRouter session, not an Anthropic one.
    So the id prefix decides the entry: the model text is never matched
    against the needles and never counted unknown."""
    gen_id = "gen-1758000000-abc123"
    for index, model in enumerate((
            "stealth/space-bunny-alpha",          # unknown to the needles
            "anthropic/claude-opus-5",            # would match claude
            "glm-5.3-flash",                      # would match zai
            "nvidia/nemotron-3-ultra-550b-a55b:free")):
        path = Path(tmp) / f"gen-{index}.jsonl"
        path.write_bytes(_jsonl_bytes(_assistant(model, id=gen_id)))
        assert _PROVIDER.of_file(path) == ({"openrouter"}, set()), model


def test_an_openrouter_entry_alongside_other_families_collects_all_of_them(tmp):
    """The gen- rule decides one entry, not the file: the other entries are
    still read, and a session that switched providers mid-stream files under
    every family it names."""
    mixed = Path(tmp) / "mixed.jsonl"
    mixed.write_bytes(_jsonl_bytes(_assistant("claude-opus-5", id="msg_01"),
                                   _assistant("glm-5.3-flash"),
                                   _assistant("stealth/space-bunny-alpha",
                                              id="gen-1758000000-abc123")))
    assert _PROVIDER.of_file(mixed) == ({"openrouter", "claude", "zai"}, set())


def test_an_openrouter_catalog_slug_classifies_as_openrouter_whatever_the_id(tmp):
    """OpenRouter's endpoint now answers with `msg_` ids like Anthropic's, so
    the `gen-` prefix no longer marks every OpenRouter entry. Its model ids
    still name OpenRouter's catalog — `vendor/model`, optionally `:variant` —
    a shape no Anthropic, z.ai or llama.cpp alias takes, so the slug decides
    the entry before any needle: `anthropic/claude-…` and `meta-llama/…`
    there are OpenRouter sessions, not Anthropic or llama ones."""
    for index, model in enumerate((
            "deepseek/deepseek-v4.1-flash",
            "xiaomi/mimo-v2.6-flash",
            "inclusionai/ling-3.1-flash",
            "stealth/space-bunny-alpha",
            "anthropic/claude-opus-5",            # would match claude
            "meta-llama/llama-4-maverick",        # would match llama
            "z-ai/glm-5.3",                       # would match zai
            "nvidia/nemotron-3-ultra-550b-a55b:free")):
        path = Path(tmp) / f"slug-{index}.jsonl"
        path.write_bytes(_jsonl_bytes(
            _assistant(model, id="msg_zqqRuytZUGqNTA9ftW5V")))
        assert _PROVIDER.of_file(path) == ({"openrouter"}, set()), model


def test_a_path_shaped_model_id_is_not_an_openrouter_slug(tmp):
    """A llama.cpp server started without an alias reports the model path it
    loaded. A path is not a catalog slug: it keeps its needle family, or
    stays unknown, and never lands in the openrouter bucket."""
    for index, (model, expected) in enumerate((
            ("/models/llama-3.3-70b.gguf", ({"local"}, set())),
            ("models/bonsai-2-27b.gguf", ({"local"}, set())),
            ("a/b/c", (set(), {"a/b/c"})))):
        path = Path(tmp) / f"path-{index}.jsonl"
        path.write_bytes(_jsonl_bytes(_assistant(model)))
        assert _PROVIDER.of_file(path) == expected, model


def test_a_synthetic_model_with_a_gen_id_stays_ignored(tmp):
    """`<synthetic>` is Claude Code's local placeholder — evidence of nothing
    even when some id rides along."""
    path = Path(tmp) / "synthetic.jsonl"
    path.write_bytes(_jsonl_bytes(_assistant("<synthetic>",
                                             id="gen-1758000000-abc123")))
    assert _PROVIDER.of_file(path) == (set(), set())


def test_a_truncated_final_line_still_classifies_from_what_precedes(tmp):
    body = _jsonl_bytes(_assistant("claude-opus-5")) + b'{"type": "as'
    path = Path(tmp) / "s.jsonl"
    path.write_bytes(body)
    assert _PROVIDER.of_file(path) == ({"claude"}, set())


def test_an_absent_transcript_classifies_as_none(tmp):
    assert _PROVIDER.of_file(Path(tmp) / "nope.jsonl") == (set(), set())


def test_transcript_in_takes_the_first_jsonl(tmp):
    directory = Path(tmp) / "uuid-dir"
    _write_jsonl(directory / "b.jsonl", _assistant("claude-opus-5"))
    _write_jsonl(directory / "a.jsonl", _assistant("glm-5.3-flash"))
    assert _PROVIDER.transcript_in(directory) == directory / "a.jsonl"


def test_transcript_in_is_none_without_a_jsonl(tmp):
    directory = Path(tmp) / "uuid-dir"
    directory.mkdir()
    assert _PROVIDER.transcript_in(directory) is None
    assert _PROVIDER.transcript_in(Path(tmp) / "absent") is None


def _write_jsonl(path, *entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_jsonl_bytes(*entries))


if __name__ == "__main__":
    raise SystemExit(_util.runner(_util.collect(dict(globals()))))
