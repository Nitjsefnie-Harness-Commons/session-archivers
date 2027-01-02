# Contributing to session-archivers

Issues and pull requests are welcome, especially ones that show an archiver
doing something other than what [README.md](README.md) says: a session file
removed that was never uploaded, a transcript filed under the wrong bucket, a
credential showing up where it should not. This package runs unattended from
cron or Task Scheduler with object-storage credentials, over transcripts that
hold whatever an agent saw, so a report that names the file, the run and the
output is the most valuable thing you can send.

## Getting it running

You need Python 3.14 or newer (`requires-python` in `pyproject.toml`). The
package is standard-library only at run time except for `boto3`, and the suites
need no network, no credential and no real transcript: a test that touches a
bucket does so through the in-memory `FakeS3` stub in `tests/_util.py`.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-test.txt
pip install .
python -m pytest tests/              # every suite in one process
python -m pytest -n auto tests/      # and across workers, as CI runs them
```

CI runs the suites on Linux, Windows and macOS on Python 3.14 and 3.15
(`.github/workflows/tests.yml`). `requires-python` admits 3.14 or newer, and
`pip install .` refuses anything older. The lint, types, wheel, audit and
actionlint jobs run on Python 3.15, and `report` gates the coverage of the
`ubuntu-latest-py3.15` cell.

## The gates, the way CI runs them

Each line below is a step of the workflow named beside it. Run them from the
repository root; the hashed manifests install in a `pip` command of their own,
because `--require-hashes` makes `pip` refuse a directory requirement such as
`.`.

```bash
# lint, types
pip install --require-hashes -r requirements-dev.txt
pip install .
git ls-files '*.py' | xargs pycodestyle
git ls-files '*.py' | xargs pylint --rcfile=.pylintrc
pyright

# tests, suites and report: CI runs each shard through test-ratchet's run and
# gates in report, which need a runner; this measures the same files against
# the floor, each suite file in its own process
pip install --require-hashes -r requirements-test.txt
for s in tests/test_*.py; do
  python -m coverage run --parallel-mode --source=session_archivers -m pytest "$s"
done
python -m coverage combine
python -m coverage report --precision=1 --fail-under="$(
  jq -er .coverage.python.floor .github/ci-thresholds.json)"

# tests, wheel job
pip install --require-hashes -r requirements-build.txt
python -m build --wheel

# tests, perf job: needs valgrind on PATH (CI installs it with apt) and the
# Python .github/perf-budget.json names, or check fails; a pull request is
# judged from its merge base, whose budget document is passed only when it
# exists. Only the CI runner's counts are budgets.
pip install .
python .github/scripts/perf_gate.py measure --out perf-counts.json
base="$(git merge-base origin/main HEAD)"
args=(--range "$base..HEAD")
if git cat-file -e "$base:.github/perf-budget.json" 2>/dev/null; then
  git show "$base:.github/perf-budget.json" > base-perf-budget.json
  args+=(--base-budget base-perf-budget.json)
fi
python .github/scripts/perf_gate.py check --counts perf-counts.json \
  --budget .github/perf-budget.json "${args[@]}"

# audit, through Nitjsefnie-Actions/dependency-audit: the package, then every
# root requirements manifest
pip install -r requirements-pip-audit.txt
pip-audit .
ls requirements*.txt | xargs -n1 pip-audit -r

# actionlint (zizmor half); CI sets GH_TOKEN so zizmor's online audits run,
# and without it zizmor runs offline with fewer audits
pip install --require-hashes -r requirements-zizmor.txt
GH_TOKEN="$(gh auth token)" zizmor --no-progress .github/workflows/

# ci gate, aggregate job: exit 1 (no match) passes, 0 is a committed
# merge-conflict marker, above 1 is a git grep error
git grep -nI -E '^(<{7}( |$)|>{7}( |$)|={7}$)' -- .

# ci gate, aggregate job, pull requests only: head freshness (the
# Nitjsefnie-Actions/freshness and Nitjsefnie-Actions/commit-scopes steps after
# it need a runner)
export SESSION_ARCHIVERS_HEAD_SHA="$(git rev-parse HEAD)"
python3 .github/scripts/gate_base_freshness.py

# ci gate, aggregate job: the perf gate's rules and the fold on inline fixtures
python3 .github/scripts/perf_gate.py --self-test
python3 .github/scripts/aggregate_gate.py --self-test
```

- `ci gate` calls `tests`, `lint`, `types`, `audit`, `codeql` and `actionlint`
  as reusable-workflow legs on every pull request and every push to `main` but
  one that changes only the ratchets' records under `.github/`, and
  `Nitjsefnie-Actions/test-ratchet`'s `report` as a job of its own after
  `tests`. Its `aggregate` job is green only when every leg and `report`
  succeeded, or was skipped
  because every changed path is `**/*.md`, `LICENSE` or `.gitignore`
  (`.github/scripts/aggregate_gate.py` folds the results and names the legs
  that decided). On a pull request it is also red when freshly fetched `main`
  holds a commit the head lacks that touches `.github/`, `requirements*.txt`,
  `pyproject.toml`, `setup.cfg`, `.pylintrc`, `pyrightconfig.json` or
  `tests/conftest.py` or, through `Nitjsefnie-Actions/freshness`, a file a required
  check reads (rebase onto `main`), or when a commit pairs a workflow-name
  scope with a type other than `ci`. The legs test the merge with `main` as
  it stood when the event fired, and a re-run reuses that merge; the
  freshness refusal fetches `main` during its own run, so it goes red when
  `main` gained such a commit while the run went on or before a re-run. It
  cannot see `main` move after the last green run: that takes the ruleset
  requiring branches to be up to date, or something that runs the check
  again on every push to `main`, neither of which this repository's files set
  up. A called leg reports as `<leg> / <job>`, such as `lint / pylint`.
  `tests`, `lint`, `types` and `codeql` run on a pull request only as legs;
  `audit` also runs on its own, on every push and pull request, daily and by
  dispatch, as `Nitjsefnie-Actions/dependency-audit`'s Usage workflow does,
  and `actionlint` on its own only by dispatch. Each leg keys its concurrency
  group on `github.workflow`, so its called and standalone runs never cancel
  each other. A new gate workflow needs `workflow_call`, a leg in
  `ci-gate.yml`, an entry in that job's `needs` and one in the script's
  `LEGS`.
- `git ls-files` sees only tracked files, so stage a new module before running
  pylint and pycodestyle: an untracked one is checked by nobody. (`git ls-files
  -co --exclude-standard` includes untracked files that are not ignored.)
- The `actionlint` workflow runs [Nitjsefnie-OSC/actionlint
  v1.7.12-queue.3](https://github.com/Nitjsefnie-OSC/actionlint/releases/tag/v1.7.12-queue.3),
  checksum-verified, not stock actionlint 1.7.12: `claim.yml` sets
  `queue: max` and `ci-gate.yml` calls its legs as `$/.github/workflows/...`,
  both of which the stock build rejects. Run `actionlint
  .github/workflows/*.yml` with that build.
- The `secrets` workflow runs `Nitjsefnie-Actions/secret-scan`:
  gitleaks 8.30.1 over the whole git history and the checked-out working tree,
  with no file exempt by its path alone (`.gitleaks.toml` extends the default
  rules and allows nothing). It reads `.gitleaks.toml` and
  `.gitleaksignore` from the commit the change is judged against: the pull
  request's base, the previous tip of `main` on a push, otherwise the default
  branch's tip. An allowlist or ignore entry therefore takes
  effect only once the trusted commit carries it: the pull request that adds
  it and the push that lands it on `main` (whose previous tip lacks it) are
  both scanned without it, so a finding it suppresses still fails both. No
  fixture or example may carry a credential-shaped value; use the reserved
  documentation values (`example.com`, `192.0.2.0/24`) for hosts and
  addresses.
- The coverage floor is a ratchet, not a target, recorded in
  `.github/ci-thresholds.json` with the total it was set from. `report` gates
  the `ubuntu-latest-py3.15` cell's merged total against the floor at the pull
  request's base. On a push to `main` whose gate passed and whose artifacts
  all passed and cover every shard of every cell, a total more than 1.5 points
  above the recorded one becomes the record, with a floor 1.5 under it unless
  the old floor is higher, and `report` commits it, with
  `.github/test-times.json`, as `chore(ratchet): update the test-ratchet
  records`. A hand raise is an edit to that file; write tests rather than
  lower it to fit a result.
- The perf budgets are a ratchet too, recorded in `.github/perf-budget.json`:
  a callgrind instruction count per workload, with the `tolerance` and the
  exact `python` they hold for; take every value from the CI runner's own
  measurement, never from a local run. The `perf` job fails a workload above
  its budget times one plus the tolerance. On a push to `main` it lowers each
  budget whose count is below the budget times one minus the tolerance to that
  count, and `ratchet push` commits the lowered document; a pull request
  lowers nothing, and the gate never raises a budget. A raise (a workload's
  value up, a workload added, `tolerance` up, `python` changed) passes only
  when, for each raised value, a commit in the judged range that changes
  `.github/perf-budget.json` and no other file carries exactly the line
  `Budget-Raise: .github/perf-budget.json <key> <from> -> <to>` (`<key>` is
  `workloads.<name>`, `tolerance` or `python`; `<from>` is `none` for an added
  workload; a failing check prints the line each raise needs), and the range
  also holds a commit whose subject type is `feat` (`feat:` or
  `feat(<scope>):`, each with an optional `!`). A raise with no line, a line
  the diff does not carry exactly (another value, a second copy, a key that did
  not rise), a line starting `Budget-Raise:` in any other form, or such a line
  on a commit that touches any other file fails the job. `schema_version` and
  `counter` never change. Removing a workload's budget needs no line, and the
  job then fails while that workload is still measured. A pull request is
  judged from its merge base to its own head, with the budget read at both,
  so a raise `main` took after the branch point is not charged to it. A push is
  judged from the previous tip of `main` to the pushed commit. A push that
  creates `main`, a dispatched run and a base with no budget document skip the
  raise check.
  The check's step summary prints the budget re-recorded from the run's
  counts, the values a deliberate raise takes.
- `ratchet push` runs when a `ci gate` run on a push to `main` succeeds and
  commits the lowered perf budgets that run staged onto freshly fetched `main`
  with a deploy key; it checks out and runs no repository code. If `main`
  moved past the measured commit, a change to any path but
  `.github/perf-budget.json` and test-ratchet's records
  (`.github/ci-thresholds.json`, `.github/test-times.json`) makes the
  measurement stale and drops the run; a change to the perf budget is merged
  three-way, so a hand edit in between survives, and a conflict drops the run,
  as do a measured commit missing from `main`'s history, a merge that is not
  valid JSON and a change `main` made to the perf budget's `python`, since the
  counts were measured under the one it replaced. A push rejected while `main`
  stood still fails the run; one rejected after `main` moved drops it. A perf
  document that is not a pure lowering of `main`'s (other keys, any other
  field changed, a workload that is not a positive integer at or below
  `main`'s, none below it) fails the run. A drop or a refusal pushes nothing
  the run staged.
- Four more workflows check a pull request and need GitHub to run, so they
  have no local command: `pr gate` (the description against
  `.github/PULL_REQUEST_TEMPLATE.md`, Conventional Commits subjects, issue
  assignment, commit attribution), `pin test screen`, `comment share` (a
  changed file with no record may not exceed a 15% comment share; a changed
  recorded file fails when it exceeds, on both comment share and comment bytes,
  its record in `.github/comment-share.json` or the effective limit the
  workflow derives from it, which can sit below the record) and `size baseline`
  (per-file line ceilings and the `tests/` total, recorded in
  `.github/size-baseline.json`). The CI table in `README.md` describes each.
- `codeql` analyses the Python and the workflow YAML, and findings go to the
  Security tab, not the build.
- `scorecard` runs the OpenSSF Scorecard weekly (Saturday 02:23 UTC) on the
  default branch and publishes its SARIF to code scanning; it gates nothing.
  `test-ratchet comment` runs after `ci gate` and, for a pull request from a
  fork or Dependabot, whose own `report` job cannot comment, runs `report` on
  that run's artifacts to write the comment; it checks out the default branch
  and runs nothing from the pull request.

## CI shapes that differ from the sibling repositories, on purpose

The weekly CI consistency audit compares this repository with the others. These
differences are kept, each for the reason named here.

- **`release.yml` without a gate-waiting job.** `tag.yml` waits for the gates
  and `ci gate`'s `aggregate` on the commit before it pushes `vX.Y.Z`, so the
  tag a release runs on has already passed them; `release.yml`'s `build` then
  re-runs every suite and `publish` attests and uploads. The jobs are `build`
  and `publish`, not `release-gates`, `release-build` and `release-publish`. A
  `v*` tag pushed by hand skips `tag.yml`'s wait and is gated only by that
  suite re-run.
- **`ci-gate.yml` as one workflow of reusable legs.** `ci gate` also runs on
  every push to `main` and by dispatch, because `ratchet push` (a `workflow_run`
  on `ci gate`) and `tag` read that push run's result; its legs are reusable
  workflows so that each reports as `<leg> / <job>`, the check names `tag`
  waits for. That is why it needs `contents: read` at the top, a group
  keyed on `github.run_id` outside a pull request, and a fold script rather than
  `discord-mailbox`'s single `ci-gate` job.
- **Leaf workflow triggers and concurrency groups.** A leg (`tests`, `lint`,
  `types` or `codeql`) has no `pull_request` or `push` trigger of its own
  because `ci gate` runs it on both. Its group `<leg>-<ref>` outside `ci gate`
  (a dispatch, or `codeql`'s weekly run) and `<leg>-called-<run id>` inside it
  keeps a called run from cancelling a standalone run and leaves cancelling to
  the caller's group (the same expression
  `Nitjsefnie-Actions/comment-ratchet`'s `audit.yml` uses).
  `audit.yml` is `Nitjsefnie-Actions/dependency-audit`'s Usage workflow
  instead: it also runs on every push, and its standalone group on a push is
  `audit-<sha>`. It also audits the project (`project: 'true'`), since
  `pyproject.toml` alone declares `boto3`.
- **Job names `pycodestyle`, `pylint` and `pyright`.** A failure names its
  tool, and `tag` waits for `lint / pycodestyle`, `lint / pylint` and
  `types / pyright` by name.
- **pyright run directly, not through `Nitjsefnie-Actions/type-ratchet`.** Any
  pyright error fails the job, so there is no error count to lower.
- **Freshness in `ci gate`'s `aggregate` job, not `lint.yml`.** `aggregate`
  reports on every change, while a docs-only change skips the `lint` leg.
- **`actionlint.yml` without PyYAML.** No step reads YAML from Python, so there
  is no `requirements-actionlint.txt`. The merge-conflict marker check is in
  `ci gate`'s `aggregate` job.
- **`tag.yml`.** It runs on every push to `main` that is not docs-only, not
  only on a version-file change, so that a later push carries a refused
  release's tag; its jobs are `tag` and `bump`, with no release-readiness job,
  because it waits for the gates' own results.

## A new file is invisible until you name it

`.gitignore` denies by default: it starts with `*` and names back exactly what
the repository ships. A file you create is **untracked and unstaged and will
not appear in `git status`** until `.gitignore` names it. Git never looks
inside a directory it has already ignored, so re-open the directory with
`!/dir/` before naming its files:

```
*
!/tests/
!/tests/test_new.py
```

Prove a change to it rather than reading it. `git ls-files <path>` printing the
path is the proof a new file is named: `git check-ignore` answers whether a
path is excluded, not whether it is named. Seed a junk file in the
directory you changed and check `git check-ignore -v` names the `*` rule for it
and that `git status --porcelain` lists only what you meant to add.

## Commit messages

Conventional Commits: `type(scope): subject`, the scope and a `!` optional; the
`pr gate` checks commit subjects against it. Beyond the subject grammar only
the workflow-scope rule below is checked, and the house convention is an
imperative subject with no trailing full stop and a body that says why the
change was needed.

| Type | For |
|---|---|
| `feat` | new behaviour a user can observe |
| `fix` | a defect in behaviour a user can observe |
| `perf` | faster, with the measurement in the body |
| `refactor` | no observable change in behaviour |
| `docs` | documentation only |
| `test` | the suites and their stub only |
| `build` | how the wheel is built (`pyproject.toml`), and Dependabot's `requirements*.txt` bumps |
| `ci` | workflows, Dependabot, repository automation and the CI tool manifests (`requirements*.txt`) |
| `style` | formatting that changes no behaviour |
| `chore` | housekeeping that fits nothing above |
| `revert` | undoing an earlier commit, which it names |

A scope names what the change is about, not the directory it landed in:
`ci(codeql): analyse the actions language as well`, `docs(readme): describe the
audit as it now runs`, `fix(codex): keep a rollout whose writer lock is held`.
A scope naming a workflow (its top-level `name:`, such as `tests` or `ci gate`)
is valid only with type `ci`, compared case-insensitively; `ci gate` refuses a
pull request carrying a commit that pairs one with any other type.
A manifest bump written by hand uses `ci(deps)`; Dependabot's pull requests
carry the prefix `.github/dependabot.yml` configures, with `include: scope`:
`build` for the pip manifests (`build(deps): Bump …` or
`build(deps-dev): Bump …`) and `ci` for the workflow actions
(`ci(deps): Bump …`).

`__version__` in `session_archivers/__init__.py` is the release. Between
releases `main` carries a development version, `X.Y.Z.devN`, which the `tag`
workflow never tags. The commit that sets it to a release version `X.Y.Z` is
the release: `tag` waits for the required gates and `ci gate`'s `aggregate` on
that commit (named in `tag.yml` and in the CI table of [README.md](README.md)),
refuses to tag if any check on it has failed, pushes `vX.Y.Z` and starts the
`release` workflow, which builds the wheel from that tag and publishes it with
its `SHA256SUMS` and a build-provenance attestation. `tag` then commits
`X.Y.(Z+1).dev0` to `main`. If it refused, a later push that changes more than
documentation and leaves `__version__` as it was is tagged in its place once its
checks pass. Say in the pull request when a change warrants a bump; the
maintainer decides which part.

## Issues

Use the [issue form](.github/ISSUE_TEMPLATE/issue.md). Its section order is
fixed and its **Description is observed behaviour only**: what is actually
wrong, not the mechanism and not the fix. A mechanism you have proved still goes
under Suggested Fix, marked unverified. A report whose description is a
hypothesis sends the reader to the wrong place when the hypothesis is wrong.

Not reliably reproducible? Drop the Reproduction Steps section and say so in the
description, rather than writing steps that do not trigger it. Do not attach a
real transcript or a credential to an issue: describe the shape of the file, or
build a synthetic one.

Something exploitable goes to a [security
advisory](https://github.com/Nitjsefnie-Harness-Commons/session-archivers/security/advisories/new),
not the tracker; [SECURITY.md](SECURITY.md) says what is in scope.

### Claim it before you start

Comment `/claim` on an open issue nobody holds and this repository's own
[`claim` workflow](.github/workflows/claim.yml) assigns you; you need no write
access. It runs [Nitjsefnie-Actions/claim](https://github.com/Nitjsefnie-Actions/claim)
against this repository, so a claim that does not work is itself a bug report.

- The comment body must be the command alone, optionally followed by the
  issue's number with or without `#`. A sentence that merely mentions
  `/claim` gets no reply. A line that starts with a command word but is not
  exactly one command, a wrong carried number, a closed issue and a pull
  request are each declined with a comment on the issue and a failed run.
- Re-read the issue afterwards and confirm your login is in `assignees`: a
  posted comment is not a claim.
- **Claim limits.** `claim.yml` sets `max-claims` to `read=2, triage=4, write=6,
  maintain=10, admin=-1`: the number of open issues one account may hold, by its
  role on this repository, with `-1` meaning unlimited. An account with no
  access to the repository counts as `read`, so it may hold two.
- **Claim expiry.** `claim.yml` sets `expire` to `7`: a claim the workflow made
  expires once it has been held longer than seven days, counted from the
  assignment, not from your last activity. After that, anyone's `/claim` takes
  the issue over, and an account with write access or above may `/release` it.
  An assignment a person made by hand does not expire.
- Release an issue you stop working with `/unclaim` or `/release`, before the
  merge that closes it. The workflow acts on open issues only, so a stale
  assignment on a closed one can no longer be removed.

## One maintainer, on purpose

One person maintains this project,
[@Nitjsefnie](https://github.com/Nitjsefnie), and that is the shape it is meant
to have rather than a stage it is passing through. It is written down here so a
contributor does not have to infer it from how long a pull request sits. There
is no second maintainer to fall back on.

As of 2026-11-17 the organisation had one member, the repository one
collaborator holding admin and push, no teams and no CODEOWNERS file, and the
only ruleset bypass actor was a deploy key, not a person. That is a reading of
the repository on that date, not a promise that it holds after it, so re-check
it before treating it as current:

```bash
gh api orgs/Nitjsefnie-Harness-Commons/members --jq '.[].login'
gh api repos/Nitjsefnie-Harness-Commons/session-archivers/collaborators \
  --jq '.[] | "\(.login) admin=\(.permissions.admin) push=\(.permissions.push)"'
gh api orgs/Nitjsefnie-Harness-Commons/teams --jq 'length'
git ls-files | grep -i codeowners
gh api repos/Nitjsefnie-Harness-Commons/session-archivers/rulesets --jq '.[].id' |
  while read -r id; do
    gh api "repos/Nitjsefnie-Harness-Commons/session-archivers/rulesets/$id" \
      --jq '.bypass_actors'
  done
```

[SECURITY.md](SECURITY.md) says what that means for someone reporting a
vulnerability: the response times it promises are one person's.

## Pull requests

Small and single-purpose beats large and comprehensive. One logical change per
commit, in the form [Commit messages](#commit-messages) sets out.

Claim the issue before you start, write the description in the form of
[`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md), and put
a closing keyword (`Fixes #N`) only under its **Related Issues and Pull
Requests** section. Under Testing, paste what you ran and what it printed.

Pull requests merge by rebase: as of 2026-11-17 the repository's settings allow
no other method. Each commit lands on `main` one by one, under a new hash, so
squash fixups away before you ask for review and let every remaining commit
stand on its own. Re-check the setting with:

```bash
gh api repos/Nitjsefnie-Harness-Commons/session-archivers \
  --jq '[.allow_merge_commit, .allow_squash_merge, .allow_rebase_merge]'
```

If you find a second defect while fixing the first, **file it** rather than
folding it in. A commit that fixes two things is a commit that cannot be
reverted for one of them.
