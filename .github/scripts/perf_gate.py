"""Count each perf workload's instructions under callgrind and gate them.

measure writes {python, environment, workloads, failed}; a count is
Ir(--repeat K) - Ir(--repeat 0), so start-up and fixtures never count.
check exits 1 on a workload over budget * (1 + tolerance), missing, failed
or unbudgeted, a Python other than the budget's, or a raise of
--head-budget (default --budget) over --base-budget that --range does not
declare; it prints the table and the budget re-recorded from the counts. tighten lowers a count under budget *
(1 - tolerance): exit 0 written, 3 nothing lower. Exit 2 on a malformed
document or argument. --self-test runs perf_gate_selftest.py, as ci-gate.yml's
aggregate job does.
"""
import argparse
import copy
import importlib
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
    budget(head_doc)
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


def instructions_in(text):
    found = re.search(r'^summary: (\d+)$', text, re.M)
    return int(found.group(1)) if found else None


def _instructions(valgrind, workloads, name, repeat, work, env):
    out = work / f'callgrind.{name}.{repeat}.out'
    out.unlink(missing_ok=True)
    command = [*valgrind, '--tool=callgrind', '--trace-children=no', f'--callgrind-out-file={out}',
               sys.executable, str(workloads), name, '--repeat', str(repeat)]
    run = subprocess.run(command, env=env, capture_output=True, text=True, timeout=900, check=False)
    total = instructions_in(out.read_text(encoding='utf-8')) if out.exists() else None
    if run.returncode or total is None:
        print(f'{name} --repeat {repeat}: exit {run.returncode}, summary {total}', run.stderr[-3000:], sep='\n', file=sys.stderr)
        return None
    return total


def runner():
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
    result = {'python': platform.python_version(), 'environment': {'valgrind': version.removeprefix('valgrind-'), 'runner': runner()},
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


def check(counts_doc, head_doc, base_doc=None, commits=(), raised_doc=None):
    measured, failed, python, environment = counts(counts_doc)
    budgets, tolerance, budget_python = budget(head_doc)
    notes = []
    if python != budget_python:
        notes.append(f'FAIL: measured on Python {python}; the budget records {budget_python}.')
    if environment != head_doc['environment']:
        notes.append(f"Notice: measured on {environment}; the budget records {head_doc['environment']}.")
    if base_doc is not None:
        notes += [f'FAIL: {refusal}' for refusal in raise_refusals(head_doc if raised_doc is None else raised_doc, base_doc, commits)]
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
        return check(_read(args.counts), _read(args.budget), args.base_budget and _read(args.base_budget), commits,
                     args.head_budget and _read(args.head_budget))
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
    gate.add_argument('--head-budget', help='the document whose raises over --base-budget are judged; default --budget')
    gate.add_argument('--range')
    ratchet = commands.add_parser('tighten')
    ratchet.add_argument('--counts', required=True)
    ratchet.add_argument('--budget', required=True)
    ratchet.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.self_test:
        importlib.import_module('perf_gate_selftest').self_test()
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
