"""perf_gate.py's rules checked on inline fixtures; perf_gate.py --self-test runs this."""
import contextlib
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

import perf_gate as gate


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
    assert gate.budget(good) == ({'a': 10000, 'b': 10000}, Decimal('0.01'), '3.15.2')
    for bad in (_doc(schema_version=2), _doc(schema_version=True), _doc(counter='Ir'), _doc(tolerance=1), _doc(tolerance=-0.1),
                _doc(tolerance=float('nan')), _doc(tolerance=True), _doc(tolerance='0.01'), _doc(python='3.15'), _doc(python=3),
                _doc(workloads={'a': 0}), _doc(workloads={'a': True}), _doc(workloads={'a': 1.5}), _doc(environment=[]),
                _doc(extra=1), {k: v for k, v in good.items() if k != 'python'}, {'python': '3', 'environment': {}, 'workloads': {}},
                _counts({'a': -1}), _counts([]), {**_counts({}), 'failed': 'broke'}, {**_counts({}), 'python': 3}, {**_counts({}), 'environment': []}):
        for reader in (gate.budget, gate.counts):
            with contextlib.suppress(ValueError):
                reader(bad)
                raise AssertionError(f'{reader.__name__} accepted {bad}')


def _self_test_verdicts(scratch):
    head = _doc(workloads={'at': 10000, 'over': 10000, 'gone': 10000, 'broke': 10000})
    rows = gate.compare({'at': 10100, 'over': 10101, 'new': 5}, {'broke', 'lost'}, gate.budget(head)[0], Decimal('0.01'))
    assert rows == [('at', 10100, 10000, 'ok'), ('broke', None, 10000, 'failed to measure'), ('gone', None, 10000, 'missing'),
                    ('lost', None, None, 'failed to measure'), ('new', 5, None, 'unbudgeted'), ('over', 10101, 10000, 'over budget')], rows
    assert gate.compare({'a': 10001}, set(), {'a': 10000}, Decimal('0'))[0][3] == 'over budget'
    summary = Path(scratch, 'summary.md')
    with _environ(GITHUB_STEP_SUMMARY=str(summary)):
        code, out = _quiet(gate.check, _counts({'a': 10100, 'b': 9000}), _doc())
    assert code == 0 and out == summary.read_text(encoding='utf-8'), out
    assert '| a | 10100 | 10000 | ok |' in out and json.dumps(_doc(workloads={'a': 10100, 'b': 9000}), indent=2) in out, out
    for faulty in (_counts({'a': 10101, 'b': 1}), _counts({'a': 1}), _counts({'a': 1, 'b': 1, 'c': 1}),
                   _counts({'a': 1}, failed=['b']), _counts({'a': 1, 'b': 1}, python='3.15.1')):
        assert _quiet(gate.check, faulty, _doc())[0] == 1, faulty
    code, out = _quiet(gate.check, {**_counts({'a': 1, 'b': 1}), 'environment': {'runner': 'other'}}, _doc())
    assert code == 0 and 'Notice: measured on' in out, out
    code, out = _quiet(gate.check, {**_counts({'a': 1, 'b': 1}, python='3.15.1'), 'environment': {'runner': 'other'}}, _doc())
    assert code == 1 and json.dumps(_doc(python='3.15.1', environment={'runner': 'other'}, workloads={'a': 1, 'b': 1}), indent=2) in out, out


def _self_test_tighten():
    head = _doc(workloads={'at': 10000, 'under': 10000, 'above': 10000})
    lowered = gate.tighten(head, {'at': 9900, 'under': 9899, 'above': 12000, 'new': 5})
    assert lowered == {**head, 'workloads': {'at': 10000, 'under': 9899, 'above': 10000}}, lowered
    assert head['workloads']['under'] == 10000 and gate.tighten(head, {'at': 9900, 'under': 10000}) is None


def _self_test_raises():
    base = _doc(workloads={'a': 100, 'b': 100, 'gone': 50})
    head = _doc(workloads={'a': 101, 'b': 99, 'c': 5}, tolerance=0.02, python='3.15.3')
    expected = [('workloads.a', '100', '101'), ('workloads.c', 'none', '5'), ('tolerance', '0.01', '0.02'), ('python', '3.15.2', '3.15.3')]
    assert gate.raises(head, base) == expected, gate.raises(head, base)
    assert not gate.raises(_doc(workloads={'a': 100}, tolerance=0.005), base)
    measured = _counts({'a': 101, 'b': 99, 'c': 5}, python='3.15.3')
    lines = '\n'.join(f'Budget-Raise: {gate.BUDGET_FILE} {key} {was} -> {now}' for key, was, now in expected)

    def verdict(commits):
        return _quiet(gate.check, measured, head, base, commits)[0]

    def commit(message, files=(gate.BUDGET_FILE,)):
        return {'sha': '0' * 40, 'message': message, 'files': sorted(files)}

    feat, raise_ = commit('feat(perf): add c\n', ['session_archivers/x.py']), commit(f'chore: raise\n\n{lines}\n')
    assert verdict([feat, raise_]) == 0 and verdict([raise_, commit('feat!: x\n', ['x'])]) == 0
    assert verdict([raise_, commit('feat: x\n', ['x'])]) == 0 and _quiet(gate.check, measured, head, None, [])[0] == 0
    assert verdict([commit('feat(claude walk): x\n', ['x']), commit(f'chore: raise\n\nBudget-Raises land alone.\n{lines}\n')]) == 0
    for wrong in ([raise_], [commit('fix: x\n', ['x']), raise_], [commit('feature: x\n', ['x']), raise_], [commit('fix(feat): x\n', ['x']), raise_],
                  [feat, commit(f'chore: raise\n\n{lines}\n', [gate.BUDGET_FILE, 'README.md'])], [feat, commit(f'chore: raise\n\n{lines}\n', [])],
                  [feat, commit('chore: raise\n\n' + lines.replace('101', '102'))], [feat, raise_, commit(f'chore: again\n\n{lines.splitlines()[0]}\n')],
                  [feat, commit(f'chore: raise\n\n{lines}\nBudget-Raise: {gate.BUDGET_FILE} workloads.b 100 -> 99\n')],
                  [feat, commit(f'chore: raise\n\n{lines}\nBudget-Raise: .github/ci-thresholds.json floor 1 -> 2\n')],
                  [feat, commit('chore: raise\n\n' + '\n'.join(lines.splitlines()[1:]))], [feat], [commit('fix: x\n\nfeat: y\n', ['x']), raise_],
                  [feat, commit('chore: raise\n\n' + lines.replace(gate.BUDGET_FILE, '.github/other.json', 1))],
                  [feat, commit('chore: raise\n\n' + lines.replace('-> 101', '-> 101 extra'))], [commit('feat(): x\n', ['x']), raise_],
                  [feat, commit(f'chore: raise\n\n{lines}\nBudget-Raise:{lines.splitlines()[0][14:]}\n')]):
        assert verdict(wrong) == 1, wrong
    for documents in ((head, _doc(counter='Ir')), (head, base, _doc(counter='Ir'))):
        with contextlib.suppress(ValueError):
            _quiet(gate.check, measured, documents[0], documents[1], [feat, raise_], *documents[2:])
            raise AssertionError(f'a malformed document was read: {documents}')
    merged = _doc(workloads={'a': 100, 'b': 120, 'gone': 50})
    for raised_doc, code in ((base, 0), (None, 1)):
        assert _quiet(gate.check, _counts({'a': 100, 'b': 120, 'gone': 50}), merged, base, [commit('fix: x\n', ['x'])], raised_doc)[0] == code
    removed = _doc(workloads={'a': 100})
    assert _quiet(gate.check, _counts({'a': 100}), removed, base, [commit('chore: drop gone\n')])[0] == 0


def _self_test_git(scratch):
    repo, home = Path(scratch, 'repo'), Path(scratch, 'git-home')
    declaration = f'Budget-Raise: {gate.BUDGET_FILE} workloads.b 10000 -> 12000'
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
        Path(repo, gate.BUDGET_FILE).parent.mkdir(parents=True)
        Path(repo, gate.BUDGET_FILE).write_text('{}', encoding='utf-8')
        git('add', '.')
        git('commit', '-q', '-m', 'chore: raise', '-m', declaration)
        found = [(c['files'], c['message']) for c in gate.commits_in('HEAD', repo)]
        for name, document in (('counts', _counts({'a': 10000, 'b': 12000})), ('merged', _doc(workloads={'a': 10000, 'b': 12000})), ('base', _doc())):
            Path(scratch, f'{name}.json').write_text(json.dumps(document), encoding='utf-8')
        cli = ['check', '--counts', str(Path(scratch, 'counts.json')), '--budget', str(Path(scratch, 'merged.json')),
               '--base-budget', str(Path(scratch, 'base.json')), '--range']
        with contextlib.chdir(repo):
            codes = [_quiet(gate.main, cli + extra)[0] for extra in (['HEAD'], ['HEAD~1'], ['HEAD~1', '--head-budget', str(Path(scratch, 'base.json'))])]
    assert found == [([gate.BUDGET_FILE], f'chore: raise\n\n{declaration}\n\n'), (['a.txt', 'b.txt'], 'feat(x): first\n\n')], found
    assert codes == [0, 1, 0], codes


def _self_test_measure(scratch):
    listed = subprocess.run([sys.executable, str(gate.WORKLOADS), '--list'], check=True, capture_output=True, text=True).stdout.split()
    assert len(listed) == len(set(listed)) >= 4, listed
    assert gate.instructions_in('events: Ir\nsummary: 123\ntotals: 123\n') == 123 and gate.instructions_in('totals: 5\n') is None and gate.instructions_in('summary: 1 2\n') is None
    fake, work = Path(scratch, 'valgrind.py'), Path(scratch, 'work')
    fake.write_text(FAKE_VALGRIND, encoding='utf-8')
    Path(scratch, 'workloads.py').write_text(FAKE_WORKLOADS, encoding='utf-8')
    work.mkdir()
    Path(work, 'callgrind.stale.3.out').write_text('summary: 99999\n', encoding='utf-8')
    with _environ(PERF_GATE_LEAK='leak'), contextlib.redirect_stderr(io.StringIO()):
        result = gate.measure(work, (sys.executable, str(fake)), Path(scratch, 'workloads.py'))
    assert result == {'python': platform.python_version(), 'environment': {'valgrind': '9.9.9', 'runner': gate.runner()},
                      'workloads': {'cheap': 21}, 'failed': ['free', 'crash', 'blank', 'stale']}, result
    seen = json.loads(Path(work, 'home', 'cheap.3.json').read_text(encoding='utf-8'))
    assert seen['env'] == {'HOME': str(work / 'home'), 'TMPDIR': str(work / 'tmp'), 'PERF_GATE_LEAK': None, **gate.PINS}, seen
    assert seen['args'][:2] == ['--tool=callgrind', '--trace-children=no'] and seen['args'][-2:] == ['--repeat', '3'], seen
    Path(scratch, 'none.py').write_text('', encoding='utf-8')
    with contextlib.suppress(ValueError):
        gate.measure(work, (sys.executable, str(fake)), Path(scratch, 'none.py'))
        raise AssertionError('measure accepted a workload list naming nothing')


def _self_test_main(scratch):
    path = Path(scratch)
    (path / 'counts.json').write_text(json.dumps(_counts({'a': 9000, 'b': 10000})), encoding='utf-8')
    (path / 'budget.json').write_text(json.dumps(_doc()), encoding='utf-8')
    (path / 'bad.json').write_text(json.dumps(_doc(counter='Ir')), encoding='utf-8')
    (path / 'old.json').write_text(json.dumps(_doc(python='3.14.0')), encoding='utf-8')
    tighten_args = ['tighten', '--counts', str(path / 'counts.json'), '--output', str(path / 'out.json'), '--budget']
    assert _quiet(gate.main, tighten_args + [str(path / 'budget.json')])[0] == 0
    assert json.loads((path / 'out.json').read_text(encoding='utf-8')) == _doc(workloads={'a': 9000, 'b': 10000})
    (path / 'counts.json').write_text(json.dumps(_counts({'a': 10000, 'b': 10000})), encoding='utf-8')
    assert _quiet(gate.main, tighten_args + [str(path / 'budget.json')])[0] == 3
    with contextlib.redirect_stderr(io.StringIO()):
        assert _quiet(gate.main, tighten_args + [str(path / 'old.json')])[0] == 2
        assert _quiet(gate.main, ['check', '--counts', str(path / 'counts.json'), '--budget', str(path / 'bad.json')])[0] == 2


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


if __name__ == '__main__':
    sys.exit('run perf_gate.py --self-test, which imports this module')
