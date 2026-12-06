"""Guard policy admission, CLI files and repeat history regressions."""
import io
import json
from functools import partial

import pytest

from review_gate import cli, receipt_document, receipt_record
from review_gate.ledger_records import LedgerRecords
from review_gate.receipt_cells import carried_id, repeat_problem, tag_cell
from review_gate.receipt_writer import write_receipt
from review_gate.refusal import Refusal
from receipt_policy import GUARD_PATTERNS
from rig import ITEM, key, ok
from test_receipt_cells import repeat_case
from test_receipt_document import finding, receipt
from test_receipt_import import events, store
from test_receipt_writer import document, write


@pytest.mark.parametrize('path', [
    'src/core/check.py', './SRC/CORE/check.py', 'src/./core/check.py',
    'src//core/check.py', 'src/other/../core/check.py',
])
def test_guard_locator_normalization(path):
    assert tag_cell(finding(file=path, breaks='evidence'),
                    guard_patterns=('src/core/*.py',)) == ('block', 'guard-file')


@pytest.mark.parametrize('pattern,expected', [
    # A single star cannot span the dot-dot segment.
    ('src/core/*.py', ('harden', None)),
    # Double-star covers the written dot-dot path even when it normalizes outside.
    ('src/core/**', ('block', 'guard-file')),
])
def test_normalization_outside_guard(pattern, expected):
    assert tag_cell(finding(file='src/core/../check.py', breaks='evidence'),
                    guard_patterns=(pattern,)) == expected


@pytest.mark.parametrize('path,patterns', [
    ('', ('',)), ('/src/core/../check.py', ('/src/core/**',)),
    ('../src/core/check.py', ('../src/core/*.py',)),
    ('/src/./core/check.py', ('/src/core/*.py',)),
    ('../src/./core/check.py', ('../src/core/*.py',)),
])
def test_unsafe_locators_match_written_and_normalized(path, patterns):
    from review_gate.receipt_cells import guard_match
    assert guard_match(path, guard_patterns=patterns) == list(patterns)


@pytest.mark.parametrize('pattern,path,guarded', [
    ('./src/core/*.py', './src/core/check.py', True),
    ('./SRC/CORE/*.PY', 'src/core/check.py', True),
    ('src//core/*.py', 'src//core/check.py', True),
    ('src//core/*.py', 'src/core/check.py', True),
    ('src/core/', 'src/core/', True),
    ('src/core/', 'src/core', True),
    ('src/core/', 'src/core/check.py', False),
    ('src/core/', 'src/other', False),
    ('src/other/../core/*.py', 'src/core/check.py', True),
    ('src/core/*/../check.py', 'src/core/../../check.py', True),
    ('src/core/../..', 'src/core/../..', True),
    ('src/core/../..', '.', False),
    ('/../src/core/*.py', '/src/core/check.py', True),
    ('//src/core/*.py', '/src/core/check.py', False),
    ('src/..', '', False),
    ('src/core/**', 'src/core/check.py', True),
    ('src/core/**', 'src/core/other/check.py', True),
    ('src/core/**/../check.py', 'src/core/other/../check.py', True),
    ('src/core/**/../check.py', 'src/core/check.py', False),
])
def test_guard_pattern_spellings(pattern, path, guarded):
    expected = ('block', 'guard-file') if guarded else ('harden', None)
    assert tag_cell(finding(file=path, breaks='evidence'),
                    guard_patterns=(pattern,)) == expected


@pytest.mark.parametrize('route', ['records', 'derive', 'writer'])
@pytest.mark.parametrize('bad', ['src/core/*.py', {'docs/**'}, {'patterns': []}, [1], 1])
def test_malformed_guard_policy(ledger_rig, route, bad):
    with pytest.raises(Refusal, match='guard_set_malformed'):
        if route == 'records':
            LedgerRecords('unused', guard_patterns=bad)
        elif route == 'derive':
            receipt_document.derive_document(receipt(finding()), guard_patterns=bad)
        else:
            ledger_rig.port.guard_patterns = bad
            write_receipt(receipt(finding()), records=ledger_rig.port, store_check=ledger_rig.store.check)


def test_generator_guard_policy_is_not_consumed():
    consumed = []
    def patterns():
        consumed.append(True)
        yield 'docs/**'
    with pytest.raises(Refusal, match='guard_set_malformed'):
        LedgerRecords('unused', guard_patterns=patterns())
    assert consumed == []


def test_explicit_empty_policy_is_valid():
    assert LedgerRecords('unused', guard_patterns=()).guard_patterns == ()
    assert tag_cell(finding(breaks='evidence'), guard_patterns=()) == ('harden', None)


@pytest.fixture
def cli_policy(ledger_rig, monkeypatch, capsys):
    r = ledger_rig
    policy = r.db.parent / 'guards.json'
    policy.write_text(json.dumps({'version': 1, 'patterns': ['SRC/CORE/*.PY'], 'extra': True}))
    monkeypatch.setenv('LEDGER_DB', str(r.db))
    monkeypatch.setattr(cli, 'LedgerRecords', partial(LedgerRecords, plugin_check=r.plugin_check))
    monkeypatch.setattr(cli, 'GhTransport', lambda executable: r.fake.transport())
    monkeypatch.setattr(cli.StoreCheck, 'shipped', lambda: r.store.check)
    def run(verb, option=None, position='last', form='separate'):
        entry = finding(file='src/core/check.py', breaks='evidence', cell_reason='guard-file')
        data = document(r, findings=[entry], cells={'block': 1, 'harden': 0, 'nit': 0}, open_bugs=1)
        if verb == 'check':
            if not any(e.kind == 'review.receipt' for e in events(r)):
                write(r, data)
                r.writer_receipt(lane='claude', served_model='claude-opus-x')
            argv = ['check', *r.repo.argv()[1:]]
        elif verb == 'record':
            monkeypatch.setattr('sys.stdin', io.TextIOWrapper(io.BytesIO(data)))
            argv = ['record']
        else:
            directory = store(r, [data])
            argv = ['import', '--store', str(directory), '--pr', r.repo.url]
        routes = r.repo.routes()
        routes[key(['api', f'repos/{r.repo.slug}/compare/main...{r.repo.head}'])] = [
            ok({'merge_base_commit': {'sha': r.repo.base_oid}})]
        r.fake.set_routes(routes)
        if option is not None:
            index = 1 if position == 'first' else len(argv)
            argv[index:index] = ([f'--guard-patterns={option}'] if form == 'equals'
                                 else ['--guard-patterns', str(option)])
        code = cli.main(argv)
        captured = capsys.readouterr()
        return code, captured.out, captured.err
    return r, policy, run


@pytest.mark.parametrize('verb', ['check', 'record', 'import'])
@pytest.mark.parametrize('position', ['first', 'last'])
def test_cli_guard_option_honored(cli_policy, verb, position):
    r, policy, run = cli_policy
    code, out, err = run(verb, policy, position)
    if verb == 'check':
        assert code == 2 and err.startswith('open_bug_unwaived:'), (code, out, err)
    else:
        assert code == 0, (out, err)
        assert next(e for e in events(r) if e.kind == 'review.receipt').payload['open_bugs'] == 1


def test_cli_check_leading_dot_guard_pattern(cli_policy):
    _, policy, run = cli_policy
    policy.write_text(json.dumps({'version': 1, 'patterns': ['./SRC/CORE/*.PY']}))
    code, out, err = run('check', policy)
    assert code == 2 and err.startswith('open_bug_unwaived:'), (code, out, err)


@pytest.mark.parametrize('verb', ['check', 'record', 'import'])
@pytest.mark.parametrize('position', ['first', 'last'])
def test_cli_guard_option_equals(cli_policy, verb, position):
    r, policy, run = cli_policy
    code, out, err = run(verb, policy, position, form='equals')
    if verb == 'check':
        assert code == 2 and err.startswith('open_bug_unwaived:'), (code, out, err)
    else:
        assert code == 0, (out, err)
        assert next(e for e in events(r) if e.kind == 'review.receipt').payload['open_bugs'] == 1


@pytest.mark.parametrize('verb', ['check', 'record', 'import'])
@pytest.mark.parametrize('form', ['separate', 'equals'])
def test_cli_guard_option_after_end_marker_is_not_consumed(cli_policy, capsys, verb, form):
    _, policy, _ = cli_policy
    option = ['--guard-patterns', str(policy)] if form == 'separate' else [f'--guard-patterns={policy}']
    assert cli.main([verb, '--', *option]) == 2
    captured = capsys.readouterr()
    assert not captured.out and captured.err.startswith('guard_set_missing:'), captured


@pytest.mark.parametrize('verb,value_option', [
    ('check', '--items'), ('import', '--store'), ('import', '--pr'),
])
@pytest.mark.parametrize('form', ['separate', 'equals'])
def test_cli_guard_option_as_value_is_not_consumed(cli_policy, capsys, verb, value_option, form):
    _, policy, _ = cli_policy
    token = '--guard-patterns' if form == 'separate' else f'--guard-patterns={policy}'
    argv = [verb, value_option, token]
    if form == 'separate':
        argv.append(str(policy))
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    assert not captured.out and captured.err.startswith('guard_set_missing:'), captured


@pytest.mark.parametrize('verb,value_option,token', [
    ('check', '--items', 'items_id_invalid'),
    ('import', '--store', 'import_store_relative'),
    ('import', '--pr', 'pr_url_invalid'),
])
def test_cli_preserves_guard_token_used_as_value(cli_policy, capsys, verb, value_option, token):
    r, policy, _ = cli_policy
    if verb == 'check':
        argv = ['check', r.repo.url, r.repo.head, '--items', '--guard-patterns']
    else:
        argv = ['import', '--store', str(policy.parent), '--pr', r.repo.url]
        argv[argv.index(value_option) + 1] = '--guard-patterns'
    assert cli.main([*argv, f'--guard-patterns={policy}']) == 2
    captured = capsys.readouterr()
    assert not captured.out and captured.err.startswith(token + ':'), captured


def test_cli_record_has_no_value_taking_options(cli_policy, capsys):
    _, policy, _ = cli_policy
    assert cli.main(['record', '--items', '--guard-patterns', str(policy)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and captured.err.startswith('argument_unknown:'), captured


@pytest.mark.parametrize('verb', ['check', 'record', 'import'])
def test_cli_guard_option_absent(cli_policy, verb):
    _, _, run = cli_policy
    code, out, err = run(verb)
    assert code == 2 and not out and err.startswith('guard_set_missing:'), (code, out, err)


@pytest.mark.parametrize('verb', ['check', 'record', 'import'])
@pytest.mark.parametrize('kind', ['missing', 'unreadable', 'utf8', 'json', 'array', 'version', 'bool-version', 'patterns', 'entry', 'no-patterns'])
def test_cli_guard_file_refusals(cli_policy, verb, kind):
    _, policy, run = cli_policy
    if kind == 'missing':
        policy = policy.with_name('absent.json')
    elif kind == 'unreadable':
        policy = policy.parent  # Opening a directory fails on every supported platform.
    elif kind == 'utf8':
        policy.write_bytes(b'\xff')
    else:
        policy.write_text({
            'json': '{', 'array': '[]', 'version': '{"version": 2, "patterns": []}',
            'bool-version': '{"version": true, "patterns": []}',
            'patterns': '{"version": 1, "patterns": "docs/**"}',
            'entry': '{"version": 1, "patterns": [1]}', 'no-patterns': '{"version": 1}',
        }[kind])
    code, out, err = run(verb, policy)
    token = 'guard_file_unreadable' if kind in ('missing', 'unreadable') else 'guard_file_malformed'
    assert code == 2 and not out and err.startswith(token + ':'), (code, out, err)


def repeat_documents(r, *, adjudicated=False, answer='same'):
    prior_entry = finding(file='src/core/check.py', reach='owner', breaks='data', cell='harden')
    counts = {'block': 0, 'harden': 1, 'nit': 0}
    if adjudicated:
        failed = write(r, document(r, verdict='unparseable', open_bugs=None))
        prior_data = document(r, findings=[prior_entry], cells=counts,
                              adjudicated_from={'sha256': failed.payload['doc_sha256']},
                              adjudicated_by='reviewer', adjudication_reason='Verified output.')
    else:
        prior_data = document(r, findings=[prior_entry], cells=counts)
    prior = write(r, prior_data)
    ident = carried_id(prior_entry)
    entry = dict(prior_entry, file=None, line=None, cell_reason='repeat_untouched',
                 residual_of=ident, residual_root=ident, reconcile={'answer': answer, 'prior': ident})
    data = document(r, round=2, findings=[entry], cells=counts,
                    prior_receipt={'sha256': prior.payload['doc_sha256']}, reconcile_base=r.repo.head)
    return data


def test_repeat_uses_adjudicated_effective_prior(ledger_rig):
    r = ledger_rig
    data = repeat_documents(r, adjudicated=True)
    current = write(r, data)
    r.writer_receipt(lane='claude', served_model='claude-opus-x')
    assert current.id in {row[0] for row in r.port.receipts(r.subject, ITEM)[0]}
    prior = next(e for e in events(r) if e.kind == 'review.receipt'
                 and e.payload['doc_sha256'] == json.loads(data)['prior_receipt']['sha256'])
    r.followup(prior.payload['findings'][0]['id'])
    r.port.hardening(r.subject, ITEM)
    out, err = io.StringIO(), io.StringIO()
    assert receipt_record.run(['record'], records=r.port, gh=None, store_check=r.store.check,
                              out=out, err=err, stdin=io.BytesIO(data)) == 0, err.getvalue()
    assert out.getvalue().startswith('already_recorded ')


def test_writer_rejects_wrong_case_repeat_answer(ledger_rig):
    r = ledger_rig
    data = repeat_documents(r, answer='Same')
    with pytest.raises(Refusal, match='receipt_contradictory'):
        write(r, data)


def test_record_exact_retry_rechecks_unverifiable_repeat(ledger_rig):
    from ledger import open_ledger
    from ledger.receipts import write_receipt as raw_write
    r = ledger_rig
    data = repeat_documents(r, answer='Same')
    derived = receipt_document.project_document(data, guard_patterns=GUARD_PATTERNS)
    prior = next(e for e in events(r) if e.kind == 'review.receipt'
                 and e.payload['doc_sha256'] == json.loads(data)['prior_receipt']['sha256'])
    with open_ledger(r.db, create=False) as lg:
        raw_write(lg, ITEM, dict(derived.fields, base=r.repo.base_oid, prior_receipt=prior.id), data)
    out, err = io.StringIO(), io.StringIO()
    code = receipt_record.run(['record'], records=r.port, gh=None, store_check=r.store.check,
                              out=out, err=err, stdin=io.BytesIO(data))
    assert code == 2 and not out.getvalue() and err.getvalue().startswith('receipt_contradictory:'), (
        code, out.getvalue(), err.getvalue())


@pytest.mark.parametrize('breaks', ['data', 'docs'])
def test_repeat_may_only_downgrade_derived_block(breaks):
    entry, doc, peers = repeat_case()
    entry.update(file='src/core/check.py', line=1, breaks=breaks)
    if breaks == 'docs':
        entry['cell'] = 'nit'
        peers[0][1]['findings'][0].update(breaks='docs', cell='nit')
    assert repeat_problem(entry, 'findings', doc, doc['lane'], peers,
                          guard_patterns=GUARD_PATTERNS) is not None


def test_carried_repeat_requires_same_reconcile_record():
    entry, doc, peers = repeat_case()
    peers.append((doc['lane'], doc))
    carried = dict(entry, reconcile=dict(entry['reconcile'], why='Different record'))
    assert repeat_problem(carried, 'hardened_carried', dict(doc, round=3), doc['lane'], peers,
                          guard_patterns=GUARD_PATTERNS) is not None


def test_competing_prior_siblings_still_refuse(ledger_rig):
    from ledger import open_ledger
    from ledger.receipts import write_receipt as raw_write
    r = ledger_rig
    data = repeat_documents(r)
    prior = next(e for e in events(r) if e.kind == 'review.receipt')
    other = document(r, result_sha256='a' * 64)
    fields = receipt_document.project_document(other, guard_patterns=GUARD_PATTERNS).fields
    with open_ledger(r.db, create=False) as lg:
        raw_write(lg, ITEM, dict(fields, base=r.repo.base_oid, supersedes=prior.id), other)
    with pytest.raises(Refusal, match='receipt_contradictory'):
        write(r, data)


@pytest.mark.parametrize('verb', ['check', 'record', 'import'])
@pytest.mark.parametrize('shape', ['missing-value', 'duplicate', 'empty-equals', 'mixed-duplicate'])
def test_cli_guard_option_arity(cli_policy, verb, shape, capsys):
    _, policy, _ = cli_policy
    argv = [verb, '--guard-patterns']
    if shape == 'duplicate':
        argv.extend([str(policy), '--guard-patterns', str(policy)])
    elif shape == 'empty-equals':
        argv = [verb, '--guard-patterns=']
    elif shape == 'mixed-duplicate':
        argv.extend([str(policy), f'--guard-patterns={policy}'])
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    assert not captured.out and captured.err.startswith('guard_file_malformed:'), captured
