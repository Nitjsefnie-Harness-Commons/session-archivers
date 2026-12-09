"""Count each perf workload's instructions under callgrind and gate them.

measure writes {python, environment, workloads, failed}; a count is
Ir(--repeat K) - Ir(--repeat 0), so start-up and fixtures never count.
check exits 1 on a workload over budget * (1 + tolerance), missing, failed
or unbudgeted, a Python other than the budget's, or a raise over
--base-budget that --range does not declare; it prints the table and the
budget re-recorded from the counts. tighten lowers a count under budget *
(1 - tolerance): exit 0 written, 3 nothing lower. Exit 2 on a malformed
document or argument. ci-gate.yml's aggregate job runs --self-test.
"""
import argparse
import contextlib
import copy
import io
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

BUDGET_FILE = '.github/perf-budget.json'
KEYS = ['counter', 'environment', 'python', 'schema_version', 'tolerance', 'workloads']
REPEAT = 3
WORKLOADS = Path(__file__).with_name('perf_workloads.py')
PINS = {'PYTHONHASHSEED': '0', 'PYTHONDONTWRITEBYTECODE': '1', 'LC_ALL': 'C.UTF-8'}
INHERITED = ('PATH', 'LD_LIBRARY_PATH')
DECLARATION = re.compile(r'Budget-Raise: ' + re.escape(BUDGET_FILE) + r' (\S+) (\S+) -> (\S+)')
FEAT = re.compile(r'feat(\([^()\s]+\))?!?: ')


def _count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f'{value!r} is not a positive instruction count')
    return value


def budget(document):
    """The (workloads, tolerance, python) of a valid budget document."""
    if not isinstance(document, dict) or sorted(document) != KEYS:
        raise ValueError(f'a budget document has exactly the keys {", ".join(KEYS)}')
    if isinstance(document['schema_version'], bool) or document['schema_version'] != 1 or document['counter'] != 'callgrind Ir':
        raise ValueError('schema_version must be 1 and counter "callgrind Ir"')
    tolerance = document['tolerance']
    if type(tolerance) not in (int, float) or not 0 <= tolerance < 1:
        raise ValueError(f'tolerance {tolerance!r} is not a number in [0, 1)')
    if not isinstance(document['python'], str) or not re.fullmatch(r'\d+\.\d+\.\d+', document['python']):
        raise ValueError(f"python {document['python']!r} is not an exact X.Y.Z")
    if not isinstance(document['environment'], dict) or not isinstance(document['workloads'], dict):
        raise ValueError('environment and workloads must be objects')
    return {name: _count(value) for name, value in document['workloads'].items()}, Decimal(str(tolerance)), document['python']


def counts(document):
    """The (workloads, failed, python, environment) of a valid counts document."""
    if not isinstance(document, dict) or sorted(document) != ['environment', 'failed', 'python', 'workloads']:
        raise ValueError('a counts document has exactly the keys environment, failed, python, workloads')
    if not (isinstance(document['workloads'], dict) and isinstance(document['failed'], list)
            and isinstance(document['python'], str) and isinstance(document['environment'], dict)):
        raise ValueError('malformed counts document')
    return ({name: _count(value) for name, value in document['workloads'].items()}, set(document['failed']),
            document['python'], document['environment'])


def compare(measured, failed, budgets, tolerance):
    """[(name, measured, budget, verdict)]; every verdict but 'ok' fails."""
    rows = []
    for name in sorted(set(measured) | set(budgets) | failed):
        count, limit = measured.get(name), budgets.get(name)
        if name in failed:
            verdict = 'failed to measure'
        elif limit is None:
            verdict = 'unbudgeted'
        elif count is None:
            verdict = 'missing'
        else:
            verdict = 'over budget' if count > limit * (1 + tolerance) else 'ok'
        rows.append((name, count, limit, verdict))
    return rows


def render(value):
    """A value as a Budget-Raise line spells it; an absent one is none."""
    return 'none' if value is None else str(value)


def raises(head, base):
    """(key, from, to) for each value of the valid head document raised over the valid base."""
    found = [(f'workloads.{name}', render(base['workloads'].get(name)), render(value))
             for name, value in sorted(head['workloads'].items())
             if name not in base['workloads'] or value > base['workloads'][name]]
    if head['tolerance'] > base['tolerance']:
        found.append(('tolerance', render(base['tolerance']), render(head['tolerance'])))
    if head['python'] != base['python']:
        found.append(('python', base['python'], head['python']))
    return found


def declared(commits):
    """The declarations of commits changing only BUDGET_FILE, and a refusal for every other line."""
    found, refusals = [], []
    for commit in commits:
        lines = [line for line in commit['message'].splitlines() if line.startswith('Budget-Raise')]
        if lines and commit['files'] != [BUDGET_FILE]:
            refusals.append(f"commit {commit['sha'][:12]} declares a raise and changes {', '.join(commit['files']) or 'nothing'}, not only {BUDGET_FILE}")
            continue
        for line in lines:
            match = DECLARATION.fullmatch(line)
            if match:
                found.append(match.groups())
            else:
                refusals.append(f"commit {commit['sha'][:12]}: {line!r} is not 'Budget-Raise: {BUDGET_FILE} <key> <from> -> <to>'")
    return found, refusals


def undeclared(raised, declarations, has_feat):
    """A refusal per raise no declaration names exactly, per declaration left over, and for no feat commit."""
    pool, refusals = list(declarations), []
    for key, was, now in raised:
        if (key, was, now) in pool:
            pool.remove((key, was, now))
        else:
            refusals.append(f'{key} rose {was} -> {now} with no line "Budget-Raise: {BUDGET_FILE} {key} {was} -> {now}"')
    refusals += [f'"Budget-Raise: {BUDGET_FILE} {key} {was} -> {now}" matches no raise in the diff' for key, was, now in pool]
    if raised and not has_feat:
        refusals.append('a raise needs a feat commit (feat:, feat(<scope>):, either with !) in the range')
    return refusals


def raise_refusals(head_doc, base_doc, commits):
    """Every refusal of the head's raises over the base, judged on the range's commits."""
    budget(base_doc)
    declarations, refusals = declared(commits)
    return refusals + undeclared(raises(head_doc, base_doc), declarations, any(FEAT.match(c['message']) for c in commits))


def tighten(document, measured):
    """The document with each budget lowered to a count under budget * (1 - tolerance), or None."""
    budgets, tolerance, _ = budget(document)
    lowered = {name: count for name, count in measured.items() if name in budgets and count < budgets[name] * (1 - tolerance)}
    if not lowered:
        return None
    document = copy.deepcopy(document)
    document['workloads'].update(lowered)
    return document


def commits_in(revision_range, repo='.'):
    """Each commit's sha, message and changed files."""
    def git(*args):
        return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout
    for sha in git('rev-list', revision_range).split():
        files = git('diff-tree', '-c', '-r', '--root', '--no-commit-id', '--name-only', '-z', sha).split('\0')
        yield {'sha': sha, 'files': sorted(f for f in files if f), 'message': git('log', '-1', '--no-show-signature', '--format=%B', sha)}


def _summary(text):
    found = re.search(r'^summary: (\d+)$', text, re.M)
    return int(found.group(1)) if found else None


def _instructions(valgrind, workloads, name, repeat, work, env):
    out = work / f'callgrind.{name}.{repeat}.out'
    out.unlink(missing_ok=True)
    command = [*valgrind, '--tool=callgrind', '--trace-children=no', f'--callgrind-out-file={out}',
               sys.executable, str(workloads), name, '--repeat', str(repeat)]
    run = subprocess.run(command, env=env, capture_output=True, text=True, timeout=900, check=False)
    total = _summary(out.read_text(encoding='utf-8')) if out.exists() else None
    if run.returncode or total is None:
        print(f'{name} --repeat {repeat}: exit {run.returncode}, summary {total}', run.stderr[-3000:], sep='\n', file=sys.stderr)
        return None
    return total


def _runner():
    try:
        release = platform.freedesktop_os_release()
        return f"{release['ID']}-{release['VERSION_ID']}"
    except (OSError, KeyError):
        return platform.platform()


def measure(work, valgrind=('valgrind',), workloads=WORKLOADS):
    """The counts document, with HOME and TMPDIR inside `work`."""
    env = {key: os.environ[key] for key in INHERITED if key in os.environ}
    env.update(PINS, HOME=str(work / 'home'), TMPDIR=str(work / 'tmp'))
    for path in (work / 'home', work / 'tmp'):
        path.mkdir(parents=True, exist_ok=True)
    names = subprocess.run([sys.executable, str(workloads), '--list'], env=env, check=True, capture_output=True, text=True).stdout.split()
    if not names:
        raise ValueError(f'{workloads.name} lists no workload')
    version = subprocess.run([*valgrind, '--version'], env=env, check=True, capture_output=True, text=True).stdout.strip()
    result = {'python': platform.python_version(), 'environment': {'valgrind': version.removeprefix('valgrind-'), 'runner': _runner()},
              'workloads': {}, 'failed': []}
    for name in names:
        base, total = (_instructions(valgrind, workloads, name, repeat, work, env) for repeat in (0, REPEAT))
        if base is None or total is None or total <= base:
            result['failed'].append(name)
        else:
            result['workloads'][name] = total - base
        print(f"{name}: {result['workloads'].get(name, 'failed')}", file=sys.stderr)
    return result


def _report(rows, tolerance, notes, document):
    lines = ['### Perf workloads (callgrind instructions)', '',
             f'Tolerance {tolerance}: a workload fails above budget x (1 + tolerance).', '',
             '| workload | measured | budget | verdict |', '| --- | ---: | ---: | --- |']
    lines += [f"| {name} | {'-' if count is None else count} | {'-' if limit is None else limit} | {verdict} |" for name, count, limit, verdict in rows]
    lines += ['', *notes, '', f'{BUDGET_FILE} re-recorded from these counts:', '', '```json', json.dumps(document, indent=2), '```']
    text = '\n'.join(lines) + '\n'
    print(text, end='')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            summary.write(text)


def check(counts_doc, head_doc, base_doc=None, commits=()):
    measured, failed, python, environment = counts(counts_doc)
    budgets, tolerance, budget_python = budget(head_doc)
    notes = []
    if python != budget_python:
        notes.append(f'FAIL: measured on Python {python}; the budget records {budget_python}.')
    if environment != head_doc['environment']:
        notes.append(f"Notice: measured on {environment}; the budget records {head_doc['environment']}.")
    if base_doc is not None:
        notes += [f'FAIL: {refusal}' for refusal in raise_refusals(head_doc, base_doc, commits)]
    rows = compare(measured, failed, budgets, tolerance)
    document = {**copy.deepcopy(head_doc), 'python': python, 'environment': environment, 'workloads': dict(sorted(measured.items()))}
    _report(rows, tolerance, notes, document)
    return 1 if any(row[3] != 'ok' for row in rows) or any(note.startswith('FAIL') for note in notes) else 0


def _read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def run_command(args):
    if args.command == 'measure':
        work = args.work or Path(os.environ.get('RUNNER_TEMP') or tempfile.mkdtemp(prefix='perf-')) / 'perf-work'
        args.out.write_text(json.dumps(measure(work), indent=2) + '\n', encoding='utf-8')
        return 0
    if args.command == 'check':
        commits = list(commits_in(args.range)) if args.range else []
        return check(_read(args.counts), _read(args.budget), args.base_budget and _read(args.base_budget), commits)
    measured, _, python, _ = counts(_read(args.counts))
    document = _read(args.budget)
    if python != budget(document)[2]:
        raise ValueError(f'counts measured on Python {python}, not the budget\'s {document["python"]}')
    document = tighten(document, measured)
    if document is None:
        print('No workload got cheaper by more than the tolerance.')
        return 3
    args.output.write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
    print(f"perf budgets lowered: {document['workloads']}")
    return 0


@contextlib.contextmanager
def _environ(**values):
    saved = dict(os.environ)
    os.environ.update(values)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _doc(**changes):
    document = {'schema_version': 1, 'counter': 'callgrind Ir', 'tolerance': 0.01, 'python': '3.15.2',
                'environment': {'runner': 'r'}, 'workloads': {'a': 10000, 'b': 10000}}
    document.update(changes)
    return document


def _counts(workloads, failed=(), python='3.15.2'):
    return {'python': python, 'environment': {'runner': 'r'}, 'workloads': workloads, 'failed': list(failed)}


def _quiet(call, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        code = call(*args)
    return code, out.getvalue()


FAKE_VALGRIND = r'''import json, os, sys
args = sys.argv[1:]
if args == ['--version']:
    sys.exit(print('valgrind-9.9.9'))
out, name, repeat = args[2].split('=', 1)[1], args[-3], int(args[-1])
seen = {key: os.environ.get(key) for key in ('HOME', 'TMPDIR', 'PYTHONHASHSEED', 'PYTHONDONTWRITEBYTECODE', 'LC_ALL', 'PERF_GATE_LEAK')}
with open(os.path.join(os.environ['HOME'], f'{name}.{repeat}.json'), 'w', encoding='utf-8') as fh:
    json.dump({'env': seen, 'args': args}, fh)
summary = {'cheap': 1000 + 7 * repeat, 'free': 500, 'crash': 9 + repeat, 'stale': 100}.get(name)
if name == 'blank' or (name == 'stale' and repeat):
    sys.exit(0)
with open(out, 'w', encoding='utf-8') as fh:
    fh.write(f'events: Ir\nsummary: {summary}\ntotals: {summary}\n')
sys.exit(1 if name == 'crash' and repeat else 0)
'''
FAKE_WORKLOADS = "print('cheap free crash blank stale')\n"


def _self_test_documents():
    good = _doc()
    assert budget(good) == ({'a': 10000, 'b': 10000}, Decimal('0.01'), '3.15.2')
    for bad in (_doc(schema_version=2), _doc(schema_version=True), _doc(counter='Ir'), _doc(tolerance=1), _doc(tolerance=-0.1),
                _doc(tolerance=float('nan')), _doc(tolerance=True), _doc(tolerance='0.01'), _doc(python='3.15'), _doc(python=3),
                _doc(workloads={'a': 0}), _doc(workloads={'a': True}), _doc(workloads={'a': 1.5}), _doc(environment=[]),
                _doc(extra=1), {k: v for k, v in good.items() if k != 'python'}, {'python': '3', 'environment': {}, 'workloads': {}},
                _counts({'a': -1}), _counts([])):
        for reader in (budget, counts):
            with contextlib.suppress(ValueError):
                reader(bad)
                raise AssertionError(f'{reader.__name__} accepted {bad}')


def _self_test_verdicts(scratch):
    head = _doc(workloads={'at': 10000, 'over': 10000, 'gone': 10000, 'broke': 10000})
    rows = compare({'at': 10100, 'over': 10101, 'new': 5}, {'broke'}, budget(head)[0], Decimal('0.01'))
    assert rows == [('at', 10100, 10000, 'ok'), ('broke', None, 10000, 'failed to measure'), ('gone', None, 10000, 'missing'),
                    ('new', 5, None, 'unbudgeted'), ('over', 10101, 10000, 'over budget')], rows
    assert compare({'a': 10001}, set(), {'a': 10000}, Decimal('0'))[0][3] == 'over budget'
    summary = Path(scratch, 'summary.md')
    with _environ(GITHUB_STEP_SUMMARY=str(summary)):
        code, out = _quiet(check, _counts({'a': 10100, 'b': 9000}), _doc())
    assert code == 0 and out == summary.read_text(encoding='utf-8'), out
    assert '| a | 10100 | 10000 | ok |' in out and json.dumps(_doc(workloads={'a': 10100, 'b': 9000}), indent=2) in out, out
    for faulty in (_counts({'a': 10101, 'b': 1}), _counts({'a': 1}), _counts({'a': 1, 'b': 1, 'c': 1}),
                   _counts({'a': 1}, failed=['b']), _counts({'a': 1, 'b': 1}, python='3.15.1')):
        assert _quiet(check, faulty, _doc())[0] == 1, faulty
    code, out = _quiet(check, {**_counts({'a': 1, 'b': 1}), 'environment': {'runner': 'other'}}, _doc())
    assert code == 0 and 'Notice: measured on' in out, out


def _self_test_tighten():
    head = _doc(workloads={'at': 10000, 'under': 10000, 'above': 10000})
    lowered = tighten(head, {'at': 9900, 'under': 9899, 'above': 12000, 'new': 5})
    assert lowered == {**head, 'workloads': {'at': 10000, 'under': 9899, 'above': 10000}}, lowered
    assert head['workloads']['under'] == 10000 and tighten(head, {'at': 9900, 'under': 10000}) is None


def _self_test_raises():
    base = _doc(workloads={'a': 100, 'b': 100, 'gone': 50})
    head = _doc(workloads={'a': 101, 'b': 99, 'c': 5}, tolerance=0.02, python='3.15.3')
    expected = [('workloads.a', '100', '101'), ('workloads.c', 'none', '5'), ('tolerance', '0.01', '0.02'), ('python', '3.15.2', '3.15.3')]
    assert raises(head, base) == expected, raises(head, base)
    assert not raises(_doc(workloads={'a': 100}, tolerance=0.005), base)
    measured = _counts({'a': 101, 'b': 99, 'c': 5}, python='3.15.3')
    lines = '\n'.join(f'Budget-Raise: {BUDGET_FILE} {key} {was} -> {now}' for key, was, now in expected)

    def verdict(commits):
        return _quiet(check, measured, head, base, commits)[0]

    def commit(message, files=(BUDGET_FILE,)):
        return {'sha': '0' * 40, 'message': message, 'files': sorted(files)}

    feat, raise_ = commit('feat(perf): add c\n', ['session_archivers/x.py']), commit(f'chore: raise\n\n{lines}\n')
    assert verdict([feat, raise_]) == 0 and verdict([raise_, commit('feat!: x\n', ['x'])]) == 0
    assert verdict([raise_, commit('feat: x\n', ['x'])]) == 0 and _quiet(check, measured, head, None, [])[0] == 0
    for wrong in ([raise_], [commit('fix: x\n', ['x']), raise_], [commit('feature: x\n', ['x']), raise_], [commit('fix(feat): x\n', ['x']), raise_],
                  [feat, commit(f'chore: raise\n\n{lines}\n', [BUDGET_FILE, 'README.md'])], [feat, commit(f'chore: raise\n\n{lines}\n', [])],
                  [feat, commit('chore: raise\n\n' + lines.replace('101', '102'))], [feat, raise_, commit(f'chore: again\n\n{lines.splitlines()[0]}\n')],
                  [feat, commit(f'chore: raise\n\n{lines}\nBudget-Raise: {BUDGET_FILE} workloads.b 100 -> 99\n')],
                  [feat, commit(f'chore: raise\n\n{lines}\nBudget-Raise: .github/ci-thresholds.json floor 1 -> 2\n')],
                  [feat, commit('chore: raise\n\n' + '\n'.join(lines.splitlines()[1:]))], [feat], [commit('fix: x\n\nfeat: y\n', ['x']), raise_],
                  [feat, commit('chore: raise\n\n' + lines.replace(BUDGET_FILE, '.github/other.json', 1))]):
        assert verdict(wrong) == 1, wrong
    with contextlib.suppress(ValueError):
        _quiet(check, measured, head, _doc(counter='Ir'), [feat, raise_])
        raise AssertionError('a malformed base budget was read')
    removed = _doc(workloads={'a': 100})
    assert _quiet(check, _counts({'a': 100}), removed, base, [commit('chore: drop gone\n')])[0] == 0


def _self_test_git(scratch):
    repo, home = Path(scratch, 'repo'), Path(scratch, 'git-home')
    home.mkdir()
    with _environ(HOME=str(home), GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
                  GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid'):
        def git(*args):
            subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)
        repo.mkdir()
        git('init', '-q')
        for path, text in (('a.txt', 'a'), ('b.txt', 'b')):
            Path(repo, path).write_text(text, encoding='utf-8')
        git('add', '.')
        git('commit', '-q', '-m', 'feat(x): first')
        Path(repo, BUDGET_FILE).parent.mkdir(parents=True)
        Path(repo, BUDGET_FILE).write_text('{}', encoding='utf-8')
        git('add', '.')
        git('commit', '-q', '-m', 'chore: raise', '-m', f'Budget-Raise: {BUDGET_FILE} python 1 -> 2')
        found = [(c['files'], c['message']) for c in commits_in('HEAD', repo)]
    assert found == [([BUDGET_FILE], f'chore: raise\n\nBudget-Raise: {BUDGET_FILE} python 1 -> 2\n\n'), (['a.txt', 'b.txt'], 'feat(x): first\n\n')], found


def _self_test_measure(scratch):
    listed = subprocess.run([sys.executable, str(WORKLOADS), '--list'], check=True, capture_output=True, text=True).stdout.split()
    assert len(listed) == len(set(listed)) >= 4, listed
    assert _summary('events: Ir\nsummary: 123\ntotals: 123\n') == 123 and _summary('totals: 5\n') is None and _summary('summary: 1 2\n') is None
    fake, work = Path(scratch, 'valgrind.py'), Path(scratch, 'work')
    fake.write_text(FAKE_VALGRIND, encoding='utf-8')
    Path(scratch, 'workloads.py').write_text(FAKE_WORKLOADS, encoding='utf-8')
    work.mkdir()
    Path(work, 'callgrind.stale.3.out').write_text('summary: 99999\n', encoding='utf-8')
    with _environ(PERF_GATE_LEAK='leak'), contextlib.redirect_stderr(io.StringIO()):
        result = measure(work, (sys.executable, str(fake)), Path(scratch, 'workloads.py'))
    assert result == {'python': platform.python_version(), 'environment': {'valgrind': '9.9.9', 'runner': _runner()},
                      'workloads': {'cheap': 21}, 'failed': ['free', 'crash', 'blank', 'stale']}, result
    seen = json.loads(Path(work, 'home', 'cheap.3.json').read_text(encoding='utf-8'))
    assert seen['env'] == {'HOME': str(work / 'home'), 'TMPDIR': str(work / 'tmp'), 'PERF_GATE_LEAK': None, **PINS}, seen
    assert seen['args'][:2] == ['--tool=callgrind', '--trace-children=no'] and seen['args'][-2:] == ['--repeat', '3'], seen


def _self_test_main(scratch):
    path = Path(scratch)
    (path / 'counts.json').write_text(json.dumps(_counts({'a': 9000, 'b': 10000})), encoding='utf-8')
    (path / 'budget.json').write_text(json.dumps(_doc()), encoding='utf-8')
    (path / 'bad.json').write_text(json.dumps(_doc(counter='Ir')), encoding='utf-8')
    (path / 'old.json').write_text(json.dumps(_doc(python='3.14.0')), encoding='utf-8')
    tighten_args = ['tighten', '--counts', str(path / 'counts.json'), '--output', str(path / 'out.json'), '--budget']
    assert _quiet(main, tighten_args + [str(path / 'budget.json')])[0] == 0
    assert json.loads((path / 'out.json').read_text(encoding='utf-8')) == _doc(workloads={'a': 9000, 'b': 10000})
    (path / 'counts.json').write_text(json.dumps(_counts({'a': 10000, 'b': 10000})), encoding='utf-8')
    assert _quiet(main, tighten_args + [str(path / 'budget.json')])[0] == 3
    with contextlib.redirect_stderr(io.StringIO()):
        assert _quiet(main, tighten_args + [str(path / 'old.json')])[0] == 2
        assert _quiet(main, ['check', '--counts', str(path / 'counts.json'), '--budget', str(path / 'bad.json')])[0] == 2


def self_test():
    if not __debug__:
        sys.exit('perf_gate self-test needs its asserts: run it without -O')
    with tempfile.TemporaryDirectory() as scratch, _environ(GITHUB_STEP_SUMMARY=''):
        _self_test_documents()
        _self_test_verdicts(scratch)
        _self_test_tighten()
        _self_test_raises()
        _self_test_git(scratch)
        _self_test_measure(scratch)
        _self_test_main(scratch)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--self-test', action='store_true', help='check the gate rules on inline fixtures')
    commands = parser.add_subparsers(dest='command')
    gauge = commands.add_parser('measure')
    gauge.add_argument('--out', type=Path, required=True)
    gauge.add_argument('--work', type=Path, help='default: $RUNNER_TEMP/perf-work')
    gate = commands.add_parser('check')
    gate.add_argument('--counts', required=True)
    gate.add_argument('--budget', required=True)
    gate.add_argument('--base-budget')
    gate.add_argument('--range')
    ratchet = commands.add_parser('tighten')
    ratchet.add_argument('--counts', required=True)
    ratchet.add_argument('--budget', required=True)
    ratchet.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        print('perf_gate self-test passed')
        return 0
    if args.command is None:
        parser.error('a command (measure, check or tighten) or --self-test is required')
    try:
        return run_command(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'perf gate: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
