# session-archivers

Archives the session transcripts of Claude Code, Kimi and Codex to Cloudflare
R2, one command per harness, made to run hourly from cron or Task Scheduler. A
local session older than three days is deleted once the bucket verifiably holds
it.

| Command | Archives | Into bucket (default name) |
| --- | --- | --- |
| `archive-claude-sessions` | `~/.claude/projects/` | `claude`, `zai`, `local` or `openrouter`, by the provider that ran the session |
| `archive-kimi-sessions` | `~/.kimi-code/sessions/`, `~/.kimi/sessions/`, `~/.kimi/user-history/` | `kimi` |
| `archive-codex-sessions` | `~/.codex/sessions/`, `~/.codex/archived_sessions/` | `codex` |

A first run over one project with three sessions, one of them ten days old and
one that names no known model (the lines for the other three buckets are left
out):

```
$ archive-claude-sessions
2027-01-01T00:10:39 starting cleanup-sessions (DAYS=3, dry_run=False)
2027-01-01T00:10:39 first inventory page: 0 objects in bucket 'claude'
2027-01-01T00:10:39 manifest manifests/93046d4fa2185a30.json: 0 known stored objects
2027-01-01T00:10:39 unknown model ids in /home/alice/.claude/projects/-home-alice-app/e25a90c4.jsonl: mystery
2027-01-01T00:10:39 manifest saved: manifests/93046d4fa2185a30.json (4 entries)
2027-01-01T00:10:39 done — uploaded=4 deleted=1 failures=0 skipped_unknown=0
```

The bucket then holds, beside the manifest, the three transcripts and the one
file in the first session's data directory:

```
-home-alice-app/4f0c2a9e/4f0c2a9e.jsonl.xz
-home-alice-app/4f0c2a9e/data/tool-results/1.txt.xz
-home-alice-app/b81d7736/b81d7736.jsonl.xz
-home-alice-app/e25a90c4/e25a90c4.jsonl.xz
```

## Install

Needs Python 3.14 or newer: check `python3 --version`. Where it is older, as on
Debian 13 (3.13), install a newer one beside it, for example with
[uv](https://docs.astral.sh/uv/) (`uv python install 3.14`), and write
`python3.14` for `python3` below.

Not on PyPI: every release publishes the wheel with a `SHA256SUMS` file beside
it. In an empty directory, with `curl`, this downloads the latest release,
checks it and installs it into a virtual environment of its own:

```sh
url=https://github.com/Nitjsefnie-Harness-Commons/session-archivers/releases/latest/download
curl -fLO "$url/SHA256SUMS"
curl -fLO "$url/$(awk '{print $2}' SHA256SUMS)"
sha256sum -c SHA256SUMS &&
python3 -m venv ~/.local/share/session-archivers &&
~/.local/share/session-archivers/bin/pip install ./session_archivers-*-py3-none-any.whl
```

The commands are then in `~/.local/share/session-archivers/bin/`, and need the
R2 credentials [Configuration](#configuration) names. With `pipx`,
`pipx install --python python3 ./session_archivers-*-py3-none-any.whl` in place
of the last two lines puts them in `~/.local/bin/`.

- Update: run the block again in an empty directory (with `pipx`, add `--force`);
  `archive-claude-sessions --version` prints the installed release.
- Remove: `rm -r ~/.local/share/session-archivers`, or
  `pipx uninstall session-archivers`.

The `release` workflow also attests each wheel's build provenance, binding
it to the tagged commit and to the workflow run that built it (v1.7.0 and
earlier predate this and have none). With the GitHub CLI logged in to an
account, check it beside the checksum, before installing:

```sh
gh attestation verify <wheel> --repo Nitjsefnie-Harness-Commons/session-archivers
```

## Usage

```
archive-claude-sessions [--days N] [--dry-run] [--version]
archive-kimi-sessions   [--days N] [--dry-run] [--version]
archive-codex-sessions  [--days N] [--dry-run] [--version]
```

`--dry-run` uploads and deletes nothing, and logs instead, as `DRY …` lines,
the uploads, session and scratch deletions and manifest write it would make.
It still takes the archiver's lock, creating the lock file if it is missing,
and appends to its log as a real run does; it writes neither the Claude
provider memo nor the machine-id file, and the Codex thread-history prune
only counts the rows it would delete. It needs the R2 credentials, and reads
each bucket: it lists it, fetches this machine's manifest and may send HEAD
requests for single keys, and the Kimi archiver fetches the stored prompt
history it would upload over (below). Without the credentials it exits 1
naming the missing key; by then the Claude and Kimi archivers have created
their lock file and log and logged their local sweep (below), the Codex one
its lock file only.

`--days` sets the retention threshold for the delete gate; upload is
independent of it. A stale session or uploaded file is removed only once
the bucket verifiably holds every file in it, in every bucket the session
was filed under; one that does not stays, and the run logs why:
`kept, not verified in the bucket`, a failed upload, or a bucket it could
not list. The Claude archiver also keeps a session that is still running,
whatever its age, so that it can be resumed after a restart: one that a live
process names in `~/.claude/sessions/<pid>.json`. A run lists the first page of each bucket, and the rest only when
the delete gate checks a stale file, an upload checks for the other storage
form of what it stored, the Kimi archiver reads the prompt history an upload
would replace, or a write's key sorts past the keys listed so far, so
a run with nothing to do makes one list request a bucket however many objects
it holds, and no run makes more than one listing of the whole bucket; until
then a file whose object would sort past the keys listed so far counts as
uploaded when its manifest entry matches it, and one whose object would sort
among them but is not listed is uploaded again. A stale
file whose object that whole listing lacks is kept, and the next run uploads
it again. The Claude archiver counts each bucket it cannot list as one
failure and names those buckets at the end of its closing line
(`done — … failures=2 skipped_unknown=0 unreachable=zai,local`); a run whose
closing line counts any failure exits 1.

Before connecting to a bucket, the Claude and Kimi archivers delete local
scratch they never upload: the files directly under `~/.claude/debug/`,
`~/.claude/telemetry/`, `~/.kimi/logs/` and `~/.kimi/telemetry/`, and each
subdirectory of `~/.claude/file-history/`, whole, once its modification time
is more than `--days` days old (default 3). The `file-history` of a session
that is still running stays, since `/rewind` restores files from it. A real run
does this even when the credentials are missing; a dry run only logs it
(`DRY rm`, `DRY rmtree`).

Each line an archiver logs goes to stdout and to its own log file:
`~/.claude/cleanup-sessions.log`, `~/.kimi-code/archive-sessions.log` or
`~/.codex/archive-codex-sessions.log`. Once a log has reached 8 MiB, the next
line first moves it to `<log>.1`, replacing the previous one, and starts a
fresh log, so a log and its one older generation are all that is kept. A log
that cannot be moved (another process holding it open on Windows, say) keeps
growing as before.

The Codex archiver files every rollout file under its own key, below its
`session_id`: a thread's root rollout, whose file name carries that same id,
at `sessions/<hash>/<session_id>/wire.jsonl.xz`; a subagent's, which carries
its parent's `session_id`, under `subagents/<id>/`; and any other, such as the
new rollout a revert writes beside the old one
(`rollout-<timestamp>-<thread-id>_<rollout-id>.jsonl`, with the same
`session_id` and `cwd`), under `rollouts/<rollout-id>/`. Each is stored with
its own records. The archiver keeps a rollout whose thread-writer lock a live
Codex process still holds, however old it is. It archives
`~/.codex/archived_sessions/` too, filing each rollout there under the key it
would have in `sessions/`, and never deletes one there, whatever its age:
Codex unarchives a thread by moving its rollout back into `sessions/`. A
rollout Codex has compressed to `.jsonl.zst` is stored as the JSONL it
inflates to, under the key its `.jsonl` form has, so a thread already archived
is not stored twice. Where a `.jsonl` and its `.jsonl.zst` are both in one
directory, the archiver does what Codex does and reads the `.jsonl`: it stores
that one, leaves the `.zst` untouched, and deletes neither while both exist.
Any other copies of one rollout that share a key, such as its file in
`sessions/` and another in `archived_sessions/` after a move that stopped part
way, or the same name in two date directories, are stored once, from the
newest readable one by modification time (the `sessions/` one on a tie), and
none of them is deleted while another is on disk; a stale `sessions/` one is
logged as kept on every run. A rollout that cannot be opened or read,
including a `.zst` that will not inflate or that a Python built without
`compression.zstd` cannot read, is kept, logged and counted as a failure.
A run that could not list or read everything does not replace a stored copy
that this machine recorded as newer, and logs how many paths it did not see
and the first of them; the next run that sees everything stores the newest.
For this rule a rollout without a readable `session_meta` counts as not seen,
but not as a failure. An entry whose type cannot be read is treated as a
rollout whatever its name, so one that turns out to be a directory is also
logged and counted as a failure. A thread is retired whole: a revert reads the
rollout it was made from, so a rollout past the retention
gate is deleted only together with every other rollout of its thread (a
subagent is a thread of its own) on disk, and while any of them is kept for
any reason (still recent, not yet verified in the bucket, or one of the
reasons above), all of them are; a stale one kept that way is logged as kept
because another rollout of its thread is on disk. A fork reads, as the prefix
of its history, the rollout its `session_meta` `history_base` names by rollout
id (the `<rollout-id>` in a revert's file name, the thread id in any other's),
so a rollout that stays on disk, in `archived_sessions/` or kept for any
reason, keeps that one too, with its thread and the rollout it names in turn,
logged as kept because a rollout on disk reads it as its history base. Not the
reverse: a stale fork is deleted while the rollout it names stays. A run that
cannot open or read a rollout, or whose Python cannot read a `.jsonl.zst` (one
built without `compression.zstd`), cannot tell which rollout it names (a
`.zst` that will not inflate is no such case: it names none, as Codex cannot
read it either), and one that cannot list `sessions/`, a directory below it or
an existing `archived_sessions/`, or cannot read the type of an entry in one,
cannot tell which rollouts are there. Such a run keeps every rollout it would
delete and logs why; it still uploads what it can list and read, and a
directory it cannot list is not counted as a failure.
After the rollout pass it also prunes `~/.codex/thread_history_1.sqlite`,
Codex's rebuildable projection of the rollouts. Codex cannot read a thread's
rows there once the rollout is gone, and nothing else deletes them. The prune
keeps every thread that has a rollout under `sessions/` or
`archived_sessions/`, plus every thread whose writer lock is held (lock
probing is POSIX-only; on Windows the rollout alone decides). It refuses to
run when `sessions/` is missing or cannot be listed, and skips the run when a
Codex writer holds the database for more than 30 seconds. Neither case changes
the exit code.

Each bucket holds one manifest per machine that has uploaded a file there,
`manifests/<id>.json`, which records the files it stored. Project markers and
the Kimi CLI prompt history kept under `user-history/<md5>/` (below) are not
recorded, so a machine whose only objects in a bucket are markers has no
manifest there. A run writes the manifest only when it changed it or when it
retires the hostname-named one described below. `<id>` is a truncated SHA-256
of the machine's own id.
That is `/etc/machine-id` or `/var/lib/dbus/machine-id` where the OS keeps one,
and otherwise a random id the first real run generates and keeps in
`~/.session-archivers/machine-id` (a dry run writes none). Deleting or emptying
that file gives the machine a new manifest, every file still on disk uploads
again, and the old manifest stays in the bucket; a file that cannot be read
stops the run instead. Earlier releases named the manifest of a machine with no
OS id by its hostname's hash instead; the first run since reads that one, so
nothing uploads again, and deletes it once the manifest is saved under its new
name.

## Configuration

No credential is ever written into the source — this repository is public, and
a literal key would travel with the code to every machine that installs it. The
values are read at call time, so importing a module never demands them:

| name | meaning |
|---|---|
| `R2_ACCESS_KEY_ID` | R2 API token access key |
| `R2_SECRET_ACCESS_KEY` | R2 API token secret |
| `R2_ACCOUNT_ID` | account that owns the bucket; falls back to `CLOUDFLARE_ACCOUNT_ID`, because it is the same account |
| `R2_JURISDICTION` | optional; the R2 jurisdiction (`eu`, `fedramp`, …) the buckets were created under, selecting the jurisdiction endpoint for every destination bucket, so all of them must share it; unset uses the default endpoint. Leave it unset when `R2_ACCOUNT_ID` already ends in the jurisdiction (`<account>.eu`), since both together give `<account>.eu.eu` |
| `R2_BUCKET_CLAUDE` / `R2_BUCKET_KIMI` / `R2_BUCKET_CODEX` | destination buckets, defaulting to `claude` / `kimi` / `codex` |
| `R2_BUCKET_ZAI` | destination bucket for GLM transcripts the Claude archiver finds, defaulting to `zai` |
| `R2_BUCKET_LOCAL` | destination bucket for transcripts served by an inference server on your own hardware (llama.cpp or any other), defaulting to `local`; `R2_BUCKET_LLAMA`, its earlier name, is read when this one is unset |
| `R2_BUCKET_OPENROUTER` | destination bucket for transcripts served through OpenRouter's Anthropic-compatible endpoint, defaulting to `openrouter` |

Resolution order: the environment, then `~/.agent-bundle/settings.local.json`,
then `~/.agent-bundle/settings.json`, then legacy `~/.claude` settings, then the
built-in default. The bundle's settings file is read when present and is not
required — the wheel stands on its own.

A missing credential raises naming the exact key. A half-configured archiver
that silently uploads nowhere is worse than one that refuses to start.

### How a transcript is classified zai vs local vs claude vs openrouter

The archiver reads only what an assistant entry itself recorded — the
`message.model` field of `type: "assistant"` lines — never body text, because
a GLM session discussing "claude-opus-5" (or the reverse) is exactly what a
substring scan misfiles. Every assistant entry is read, and the session files
under the bucket of EVERY family it names, because a transcript that switched
harnesses mid-stream names more than one. An entry whose model id starts
`local/` is a local one, whatever else it looks like. An entry served through
OpenRouter's Anthropic-compatible endpoint is recognised by a `gen-`
`message.id` or, since that endpoint also answers with `msg_` ids, by a model
id shaped like an OpenRouter catalog slug (`vendor/model`, optionally
`:variant`; `anthropic/claude-…` among them). Either decides the entry: the
model text is never matched against the needles, and the entry is never
counted unknown. A path-shaped id (a llama.cpp server started without an
alias, `.gguf`, more than one `/`) is not a slug. Otherwise the model text
matches the known needles
(`glm` → zai, `bonsai`/`llama` → local, `claude`/`anthropic` → claude).
A transcript that names no known family, such as that of a session whose first
request failed, files under `claude`, and the run logs it: Claude Code deletes
a transcript 30 days after its last write (`cleanupPeriodDays`), so one left in
place would be lost. A session that gets its first reply only after a run has
filed it there, from another family, files under that family's bucket from then
on, and the earlier copy stays in `claude`. A llama.cpp
server reports whatever alias it was started with, so a new GGUF on that lane
means a new needle in `provider.KNOWN_FAMILIES`, never a catch-all.
Classifications are memoised in `~/.claude/cleanup-sessions.providers.json`
keyed by uuid and size, so an unchanged transcript is not re-read every run.
A real run saves only the entries of the sessions it found on disk, so the
next real run, which no longer finds a deleted session, drops its entry.

## What is uploaded

Files are uploaded as they are on disk, unredacted: a transcript holds what
the session saw, tool output and the contents of files the agent read
included.

The Claude archiver uploads each session under
`~/.claude/projects/<project>/`: its transcript `<uuid>.jsonl` as
`<project>/<uuid>/<uuid>.jsonl`, and every file under its `<uuid>/`
directory (where Claude Code keeps subagent transcripts and saved tool
output) as `<project>/<uuid>/data/<path>`. Any other directory in a project
directory, such as a `<uuid>/` whose transcript is gone, goes the same way,
under `<project>/<name>/data/`, filed by the first `*.jsonl` directly in it,
by sorted file name; one with none is no session and is skipped.
`<project>` is the name Claude Code gives the project directory, derived
from the session's working directory (`/home/alice/app` becomes
`-home-alice-app`), so every key carries that path. It skips the `memory/`
and `tasks/` directories of a project and everything else under `~/.claude`.

The Kimi archiver uploads each Kimi Code session,
`~/.kimi-code/sessions/wd_<slug>_<hash>/<session-id>/`, under
`sessions/<hash>/<session-id>/`: the main agent's `agents/main/wire.jsonl`
as `wire.jsonl`, each subagent's `agents/<agent>/wire.jsonl` and `blobs/`
under `subagents/<agent>/`, and every other file in the session directory
under its own relative path, `state.json` among them (each agent's
`homedir` in it is an absolute path inside the session directory). A
`wire.jsonl` or `wire.jsonl.xz` anywhere else in the session is not
uploaded, and keeps the session on disk. From the legacy
`~/.kimi/sessions/<hash>/<uuid>/` it uploads every file, under
`sessions/<hash>/<uuid>/`. It also uploads
`~/.kimi/user-history/<md5>.jsonl` as `user-history/<md5>.jsonl`: Kimi CLI
appends there the prompts typed in one working directory, from every session
there, `<md5>` being the MD5 of that directory's path. A file need not start
with what that key holds: Kimi CLI starts a new file after the archiver
deletes a stale one, a user can empty it, and another machine can store its
own for the same path. Before uploading such a file the archiver keeps
each stored content it does not start with as
`user-history/<md5>/<sha256>.jsonl`, `<sha256>` being that content's SHA-256,
so a working directory's archived prompts are in `user-history/<md5>.jsonl`
and the objects under `user-history/<md5>/`. When it cannot list or read what
the key holds, or keep it, it uploads nothing over the key, counts a failure
and leaves the file on disk.

The Codex archiver uploads the rollouts under `~/.codex/sessions/` and
`~/.codex/archived_sessions/`, each whole and a `.jsonl.zst` one as the JSONL
it inflates to, under the `sessions/<hash>/<session_id>/` keys described
above, `<hash>` being the first 12 hex digits of the MD5 of the `cwd` its
`session_meta` records. It skips a rollout with no `session_meta` naming a
`session_id` and a `cwd`, and uploads nothing else under `~/.codex`.

The Kimi and Codex archivers also write one `sessions/<hash>/project.json`,
`{"path": "<path>"}`, for each `<hash>` they find a path for: the working
directory as Codex or Kimi recorded it, or, for a Kimi Code
`wd_<slug>_<hash>/` that `~/.kimi-code/session_index.jsonl` does not list,
the `cwd` that the `state.json` of one of its sessions records, as recorded.
Either usually names the user account. Each bucket the machine
stores a file in also gets its manifest, `manifests/<id>.json` (see above),
which lists the key of each file the machine stored there, with the file's
modification time and size.

## Retention and erasure

The archivers set no expiry: a stored file's object stays in its bucket
until someone deletes it or the archiver replaces it with a newer upload of
a file of the same name. A Kimi CLI prompt history upload replaces only what
its file starts with or what the archiver has kept under
`user-history/<md5>/` (see above), and only while the key still holds what
the archiver read before keeping, nothing for a new key: when it has changed
since, as when another machine stores its own there, the bucket refuses the
upload, the run counts a failure and leaves the file on disk, and the next
run reads the key again first. So a run takes no uploaded prompt out of the
bucket while nothing but Kimi CLI's appends changes the file, and a kept
object stays until someone deletes it.

To expire objects, set a rule on the bucket, such as an
[R2 object lifecycle rule](https://developers.cloudflare.com/r2/buckets/object-lifecycles/),
and keep `manifests/` out of it: a run that finds no manifest stores again
each file it archives that is still on disk. A rule selects objects by
prefix, so that means one rule per data prefix: `sessions/` and
`user-history/` in a Kimi bucket, `sessions/` in a Codex one, and in a
Claude bucket each project directory's name. An object a rule expires while
its file is still on disk can be uploaded again too.

To erase a session, delete its local copy first, or let the archiver delete
it once it is past `--days` and verified in the bucket (it never deletes a
Codex rollout in `archived_sessions/`): while the file is on disk, a later
run can upload it again. Then delete every object under its prefix in every
bucket it was filed under: `<project>/<uuid>/` for a Claude session, in the
bucket of each model family its transcript names and in `claude`, which can
hold a copy from before its first reply;
`sessions/<hash>/<session-id>/` for a Kimi one;
`sessions/<hash>/<session_id>/` for a Codex thread, its reverts and
subagents included. Deleting by prefix takes every storage form:
a text file (`.jsonl`, `.txt`, `.json`, `.js`) is stored as `<key>.xz`, a
file already named `.xz` as it is, and any other as `<key>.xz` when xz makes
it smaller, else as `<key>`.

A Kimi CLI session's prompts can also be in its working directory's
`user-history/<md5>.jsonl.xz` and in objects under `user-history/<md5>/`,
among other prompts typed there, with nothing naming the session: remove them
from the local `~/.kimi/user-history/<md5>.jsonl` if it is still on disk, then
delete `user-history/<md5>.jsonl.xz` and every object under
`user-history/<md5>/` that holds them, with the other prompts each holds. A
run between the edit and the delete keeps the old contents under
`user-history/<md5>/`, which that delete removes; while the edited file is on
disk, the next run stores it again.

The `project.json` marker belongs to the `<hash>`, not the session, and
the machine's manifest keeps listing the erased keys: no run removes the
entry of a file that is gone.

## Where this came from

Extracted from a private agent-harness bundle, where they ran only on whichever
machine last exercised them by hand. Here CI runs the suite on every push. That
bundle keeps thin wrappers at the documented script paths, so every schedule and
doc naming one of them still works.

## License

Licensed under [MITNC-1.1](LICENSE) (MIT + No Capture). It gives the MIT permissions to everyone except the AI labs its section 2 excludes, and is source-available, not OSI open source. Versions published under MIT stay under [MIT](LICENSES/MIT.txt).

## Development

Each harness stores sessions differently (Claude by project directory, Kimi by
working directory, Codex in date buckets), so the three walks are three
modules. What they share is the way each bucket is written to:

| Module | What it owns |
| --- | --- |
| `store.py` | The destination. Per-machine manifest, bucket inventory, the upload forms. Takes the bucket name as an argument. |
| `uploads.py` | The compression policy: which keys are stored xz and at what preset, compression streamed from the file, and one compression per file for every bucket it goes to. |
| `runtime.py` | The host. The command-line flags, logging, the single-instance lock, the retention predicate, the one local-delete decision every walk makes through it, the local scratch sweeps. |
| `claude.py` / `kimi.py` / `codex.py` | One tree walk each, and the keys it files things under. |

```sh
python3 -m pytest tests/                                         # the suite
git ls-files -co --exclude-standard '*.py' | xargs pylint        # lint
git ls-files -co --exclude-standard '*.py' | xargs pycodestyle   # lint
pyright                                                          # types
pip-audit . && ls requirements*.txt | xargs -n1 pip-audit -r     # audit
actionlint .github/workflows/*.yml && zizmor .github/workflows/  # workflows
```

The workflow lint needs the actionlint build the `actionlint` workflow
installs, Nitjsefnie-OSC/actionlint v1.7.12-queue.3: stock 1.7.12 rejects
the `queue: max` key in `claim.yml` and the `$/` form `ci-gate.yml` calls
its legs with.

`pip install -r requirements-dev.txt -r requirements-test.txt` gets the
pinned toolchain. Use `-co --exclude-standard`, not a bare `git ls-files`:
a brand-new module is untracked until you stage it, and pylint would
otherwise report a clean run over every file except the one you just
wrote.

Coverage:

```sh
for s in tests/test_*.py; do
  python3 -m coverage run --parallel-mode --source=session_archivers -m pytest "$s"
done
python3 -m coverage combine && python3 -m coverage report
```

Each suite file in its own process, so a failing file still counts toward the
number. It measures the files CI measures: each `tests` shard runs through
`Nitjsefnie-Actions/test-ratchet`'s `run` with `source: session_archivers`,
and `ci gate`'s `report` job gates the merged total at the floor recorded in
[`.github/ci-thresholds.json`](.github/ci-thresholds.json), a ratchet under
the measured total recorded beside it, not a target.

Five suites, one per seam, and only four of them move that number:

| Suite | What it covers |
| --- | --- |
| `test_store.py` | The destination — compression policy, manifest round-trip, inventory paging, the upload and stale-twin forms, credential resolution. |
| `test_runtime.py` | The host — the logger, the lock's exclusivity and release, the retention predicate and the local-delete decision, the local sweeps. |
| `test_archive_walks.py` | The three walks and their `main()` drivers — which files each archiver finds, which key it files them under, what it counts, what it will delete. |
| `test_archiver_behaviour.py` | What no other archiver shares: Codex key construction, and settings resolution. |
| `test_package_contract.py` | Reads the package as TEXT and parses its ASTs — no credential literal ships, the wheel promises what it promises. Deliberately never imports the code, so it contributes nothing to line coverage. |

The whole suite stays off the network. `store.client()` is the only place a
real boto3 client is built, and the one test that builds one only reads its
endpoint, which sends no request. Every `Store` the suite constructs wraps the
in-memory stub in `tests/_util.py`, which answers the five S3 operations the
archivers actually use and raises on anything else — including a request
against a bucket other than the one the Store was given.

What is left uncovered is the Windows `msvcrt` leg of the single-instance
lock and the handful of `OSError` branches that need an unwritable filesystem
to reach.

### CI

| Workflow | What it does |
| --- | --- |
| `ci gate` | Runs `tests`, `lint`, `types`, `audit`, `codeql` and `actionlint` as legs on every pull request, every push to `main` but one changing only the ratchets' records under `.github/`, and manual dispatch, then `report`, and folds them into one `aggregate` check that always reports. A change touching only `**/*.md`, `LICENSE` or `.gitignore` skips the legs; any other change, or one whose path list cannot be read, runs them all. `aggregate` is red when a leg failed, was cancelled or was skipped otherwise, when a tracked file carries a merge-conflict marker, and when the `--self-test` of the perf gate or the fold fails; on a pull request also when `main`, fetched during the run, holds a commit the head lacks that touches a gate-defining path (a change `main` gains after the last green run is not seen until the check runs again) or, through `Nitjsefnie-Actions/freshness`, a file a required check reads, or `Nitjsefnie-Actions/commit-scopes` finds a commit whose scope names a workflow while its type is not `ci`. `tests`, `lint`, `types` and `codeql` run on a pull request only as its legs, and a leg reports as `<leg> / <job>`, such as `lint / pylint`. Its `report` job is `Nitjsefnie-Actions/test-ratchet`'s `report`: it combines the `tests` leg's shard coverage, gates it against the floor in `.github/ci-thresholds.json`, comments on the pull request and, on a push to `main`, commits the raised records with the `main-push` environment's deploy key; it is skipped whenever the `tests` leg is. |
| `test-ratchet comment` | Runs when a `ci gate` run completes. For a pull request from a fork or Dependabot, whose own `report` job cannot comment, it runs `report` on that run's artifacts to write the comment; it checks out the default branch and runs nothing from the pull request. |
| `scorecard` | Weekly (Saturday 02:23 UTC) and on dispatch: the OpenSSF Scorecard analysis of the default branch, its SARIF published to code scanning. It gates nothing. |
| `tests` | `Nitjsefnie-Actions/test-ratchet`: `plan` splits `tests/test_*.py` into shards balanced by the run times recorded in `.github/test-times.json`, and each `suites` job runs one shard's tests with coverage measured across 3 OSes × 2 Pythons (3.14 and 3.15) and uploads the result for `ci gate`'s `report`, which gates the `ubuntu-latest-py3.15` cell. The `perf` job, on `ubuntu-26.04` with valgrind, holds each perf workload's instruction count to `.github/perf-budget.json` (see below), uploads the counts as the `perf-counts` artifact once its measure step succeeds, and on a push to `main` that undercuts a budget by more than the tolerance it stages the lowered document as the `ratchet-push-perf` artifact. |
| `ratchet push` | Runs when a `ci gate` run on a push to `main` succeeds. When that run staged lowered perf budgets, it commits them onto freshly fetched `main` and pushes it with the `main-push` environment's deploy key; it checks out and runs no repository code. Everything the run staged is dropped, to return with the next push whose measurement clears the record's margin again, when the measured commit is not in `main`'s history, when `main` has since changed any file but the perf budget and test-ratchet's records, when a record changed in a conflicting way, when a merged record is not valid JSON, when `main` changed the perf budget's `python`, or when `main` moved before the push landed. A perf document that is not a pure lowering of `main`'s fails the run and pushes nothing. |
| `lint` / `types` | pylint + pycodestyle, and pyright. |
| `codeql` | Security analysis (Python and the `actions` workflow files — no JS here). Findings go to the Security tab, never the build. Weekly cron on top of push, because a query published today would otherwise only ever run against files touched after it shipped. |
| `audit` | `Nitjsefnie-Actions/dependency-audit`: `pip-audit` over the package (`pyproject.toml`) and over each root `requirements*.txt` manifest, one run per manifest, resolving the full transitive tree, on every push and pull request and by dispatch. **Daily** cron: this answers "is a version we froze months ago still safe", and that answer changes with no commit here to hang it on. |
| `secrets` | `Nitjsefnie-Actions/secret-scan`: gitleaks over the whole git history and the working tree, on every pull request, every push to `main`, a daily cron and manual dispatch. A finding fails the check. |
| `actionlint` | `actionlint` + `zizmor` over the workflow YAML. A broken workflow does not go red, it silently stops running. |
| `pr gate` | `Nitjsefnie-Actions/pr-gate`: the pull-request description against `.github/PULL_REQUEST_TEMPLATE.md`, every issue it closes assigned to its author, Conventional Commits subjects, and every commit's author and committer attributable to the pull-request author. |
| `claim` | `Nitjsefnie-Actions/claim`: `/claim`, `/unclaim` and `/release` on an issue assign and unassign the commenter. |
| `pin test screen` | `Nitjsefnie-Actions/pin-guard`: comments on test lines that assert a pinned dependency version, tag, SHA or digest. |
| `comment share` | `Nitjsefnie-Actions/comment-ratchet`: a pull request may not raise a tracked file's comment share above 15%, or above its record in `.github/comment-share.json`. |
| `size baseline` | `Nitjsefnie-Actions/size-ratchet`: per-file line ceilings and the `tests/` line total, recorded in `.github/size-baseline.json`. |
| `tag` | Runs on every push to `main` but one changing only `.md` files, `LICENSE`, `.gitignore` or the ratchets' records. A `.devN` `__version__` ends it green with nothing done. A release version `X.Y.Z` whose tag `vX.Y.Z` does not exist yet makes it wait for the named gates (`pycodestyle`, `pylint`, `pyright`, `pip-audit`, `analyze`, `plan`, `suites`, `wheel`, each as the `ci gate` leg reports it, such as `lint / pylint`) and `ci gate`'s `report` and `aggregate` to pass and every other check on that commit to end `success`, `skipped` or `neutral`, push `vX.Y.Z` and start `release`. Its `bump` job then commits `X.Y.(Z+1).dev0` to `main`, both after that push and on a push that finds `vX.Y.Z` already there and passes; if `main` has already left `X.Y.Z`, it commits nothing. A push that finds `vX.Y.Z` already there passes only if that tag's release is published or a `release` run for it is under way; otherwise it fails, saying how to start `release`. |
| `release` | Fires on that tag. A read-only `build` job runs every suite, builds the wheel reproducibly (pinned `setuptools`, `SOURCE_DATE_EPOCH` from the tagged commit, git's file modes on tracked files whatever the umask, and the `build/` and egg-info that the test install leaves removed first, so the build step's commands on a checkout of the tag with Python 3.15 give the published hash) and writes `SHA256SUMS`; a `publish` job, the only one holding write access, runs no repository code: it checks the wheel against `SHA256SUMS`, attests its build provenance, and publishes both. A release that already has assets is refused unless dispatched with `replace: true`, and a published immutable release is refused either way, since GitHub takes no asset on it; every refusal comes before the attestation. |

**Speed is gated by instructions retired, never by time.** The `tests` leg's
`perf` job runs each workload `.github/scripts/perf_workloads.py` lists (the
Claude walk over a tree the store already holds, `Store.upload_file` of a
transcript of at least 256 KiB, a three-page bucket inventory, and the Claude
archiver's read of a transcript whose size changed) in a process of its own
under valgrind's callgrind on the hosted `ubuntu-26.04` runner, outside the
pytest suite. A workload's count is its `Ir` at `--repeat 3` minus its `Ir` at
`--repeat 0`, so start-up, imports and fixture generation never count.
`.github/scripts/perf_gate.py` fails the job when a count is above its budget
in `.github/perf-budget.json` times one plus the recorded tolerance, when a
budgeted workload is missing or failed to measure, when a measured one has no
budget, when the run's Python is not the one the budget records, or when a
budget rose without the declaration CONTRIBUTING describes. On a push to
`main` it lowers each budget its count undercut by more than the tolerance,
for `ratchet push` to commit, and it never raises one.

**Releasing = one commit setting `__version__` to the release version.**
Between releases `main` carries a development version, `X.Y.Z.devN`,
which `tag` never tags. The commit that sets it to a release version
`X.Y.Z` is the release; choosing patch, minor or major stays a judgement
about what changed. `tag` waits for the named gates and `aggregate` on that
commit, tags it, starts `release`, which publishes from the tag, and then
commits `X.Y.(Z+1).dev0` to `main`, so no later commit claims a published
version. If a check on that commit fails, `tag` refuses it; a later push
that changes more than documentation and leaves `__version__` as it was
is tagged in its place once its own checks pass. If the `.dev0` push is
refused because `main` moved, re-run the failed `bump` job; the next push
that changes more than documentation, while `main` still carries `X.Y.Z`,
makes it too.

**Actions are hash-pinned**, with the version in a trailing comment. Do
not "tidy" one back to `@v4`: a tag is a moving pointer, and these jobs
run with a repository token. Dependabot keeps the hashes current.

**`.gitignore` is deny-by-default**: `*` first, then each shipped path
named back. `build/`, `dist/` and `*.egg-info/` need no rules at all now —
they are simply never named back. A new file of an unlisted type is
invisible to git and will NOT appear in `git status`;
`git check-ignore -v <path>` names the rule hiding it. Never "fix" it by
loosening the leading `*`.

**The comment-share and size records** are kept by their actions, and they
never rise. With the deploy key of the `main-push` environment, each push to
`main` tightens `.github/comment-share.json` and `.github/size-baseline.json`
and commits any change itself. The adoption pull request seeded
`.github/comment-share.json` by running the action's tighten over its own
head (`COMMENT_RATCHET_MODE=tighten GITHUB_WORKSPACE="$PWD" python3 -I
<comment-ratchet checkout>/run.py`); the first push to `main` seeds the size
records.
