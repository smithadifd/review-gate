"""Library-only admission and default-branch evidence for a train."""
import io
from dataclasses import replace

import pytest

from review_gate import cli, gate, main_green
from review_gate.github import files_digest
from review_gate.records import GrantProof
from rig import CI_YML, ITEM, Result, job, key, oid, ok, run_doc

CI = '.github/workflows/ci.yml'
OTHER = '.github/workflows/other.yml'
BASE = oid('start')
FIRST = oid('first')
STAGES = ('receipts', 'open_bugs', 'hardening', 'round_cap')


def admit(rig, *extra):
    rig.fake.set_routes(rig.repo.routes())
    err = io.StringIO()
    answer = gate.admit(['check', *rig.repo.argv(*extra)[1:]], records=rig.port,
                        gh=rig.fake.transport(), store_check=rig.store.check, err=err)
    return answer, err.getvalue()


def test_bound_admission(rig, capsys):
    tokens = tuple(object() for _ in STAGES)
    rig.port.token_answers = {name: [token] for name, token in zip(STAGES, tokens)}
    answer, err = admit(rig)
    assert err == ''
    assert answer == gate.Admission(rig.repo.url, ITEM, rig.repo.head, 'main',
                                    files_digest(['src/app.py']), (ITEM,), tokens)
    assert rig.port.names() == ['database_paths', 'item', *STAGES]
    assert [call[1] for call in rig.fake.calls()] == ['graphql', '--jq', '--jq', 'graphql']
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('stage', ('item', *STAGES))
def test_records_refusal(rig, stage):
    if stage == 'item':
        rig.port.item_answers = [None]
    else:
        rig.port.token_answers[stage] = [None]
    answer, err = admit(rig)
    assert err.startswith('records_answer_invalid: '), err
    assert answer is None and rig.port.names()[-1] == stage


@pytest.mark.parametrize('field', ['head', 'files'])
def test_mixed_admission(rig, field):
    if field == 'head':
        rig.repo.state2['headRefOid'] = oid('new')
    else:
        rig.repo.files_read2 = [['other.py', None]]
    answer, err = admit(rig)
    assert err.startswith(f'pr_{field}_moved_before_merge: '), err
    assert answer is None


def test_admission_error(rig):
    rig.store.check = None
    answer, err = admit(rig)
    assert err.startswith('internal_error: stage store: '), err
    assert answer is None


def selected(current):
    current.expected = {CI: 'CI'}


def invoke(rig, policy, *extra, check=False, ci=selected):
    rig.fake.set_routes(rig.repo.routes())
    out, err = io.StringIO(), io.StringIO()
    argv = rig.repo.argv(*extra)
    if check:
        argv[0] = 'check'
    code = (gate.check if check else gate.run)(argv, records=rig.port, gh=rig.fake.transport(),
        store_check=rig.store.check, out=out, err=err, train_main=policy, ci_stage=ci)
    if code:
        assert not rig.merge_calls() and not out.getvalue()
    return Result(code, out.getvalue(), err.getvalue())


def push(sha, number=201, **kwargs):
    return dict(run_doc(number, CI, event='push', head_sha=sha, head_branch='main', **kwargs), run_attempt=2)


def run_pages(repo, sha, pages):
    query = f'repos/{repo.slug}/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}&per_page=100'
    repo.extra[key(['api', '--paginate', '--slurp', query])] = [ok(pages)]


def runs(repo, sha, entries, count=None):
    run_pages(repo, sha, [{'total_count': len(entries) if count is None else count, 'workflow_runs': entries}])


def later(repo, *, parents=None, workflows=None, baseline=None):
    repo.tree_routes(repo.extra, BASE, workflows if workflows is not None else repo.tip_workflows)
    for parent, sha in [(BASE, FIRST), (FIRST, repo.tip)]:
        chain = parents if sha == FIRST and parents is not None else [parent]
        repo.extra[key(['api', f'repos/{repo.slug}/commits/{sha}'])] = [ok({
            'sha': sha, 'parents': [{'sha': value} for value in chain]})]
        runs(repo, sha, [])
    recorded = baseline if baseline is not None else push(BASE)
    repo.extra[key(['api', f'repos/{repo.slug}/actions/runs/201'])] = [ok(recorded)]
    runs(repo, BASE, [push(BASE)])
    return main_green.TrainMain(BASE, (FIRST, repo.tip), (), {CI: (201, 2)})


@pytest.mark.parametrize('pending', [True, False])
def test_ordinary_main(rig, pending):
    if pending:
        rig.repo.push_runs['ci.yml'][0]['status'] = 'queued'
    else:
        rig.repo.push_runs['ci.yml'] = []
    assert rig.run().reason == ('main_ci_run_pending' if pending else 'main_ci_run_missing')


@pytest.mark.parametrize('status', [None, 'queued', 'in_progress'])
def test_certified_prefix(rig, status):
    policy = later(rig.repo)
    if status:
        runs(rig.repo, FIRST, [push(FIRST, 301, status=status, conclusion=None)])
        rig.repo.jobs[301] = [] if status == 'queued' else [job('test', None)]
    result = invoke(rig, policy)
    assert result.code == 0, result.err
    assert rig.merge_calls() == [rig.repo.merge_call]


@pytest.mark.parametrize('status,conclusion', [('completed', 'failure'), ('completed', 'cancelled'),
                                               ('in_progress', 'failure')])
def test_tripwire(rig, status, conclusion):
    policy = later(rig.repo)
    runs(rig.repo, FIRST, [push(FIRST, 301, status=status, conclusion=None if status != 'completed' else conclusion),
                           push(FIRST, 302)])
    rig.repo.jobs[301] = [job('test', conclusion)]
    rig.repo.jobs[302] = [job('test')]
    assert invoke(rig, policy).reason == 'train_main_red'


def test_completed_prefix_job_without_result(rig):
    policy = later(rig.repo)
    runs(rig.repo, FIRST, [push(FIRST, 301)])
    rig.repo.jobs[301] = [job('lint'), job('test', None)]
    assert invoke(rig, policy).reason == 'main_ci_jobs_unreadable'
    assert not rig.merge_calls()


def test_capped_run_list(rig):
    policy = later(rig.repo)
    # Even ten full pages matching the reported count cannot prove completeness at the cap.
    entries = [push(BASE)] + [push(BASE, n, created='2020-01-01T00:00:00Z') for n in range(202, 1201)]
    run_pages(rig.repo, BASE, [{'total_count': 1000, 'workflow_runs': entries[i:i + 100]}
                               for i in range(0, 1000, 100)])
    assert invoke(rig, policy).reason == 'main_ci_runs_unreadable'


def test_changing_run_total(rig):
    policy = later(rig.repo)
    run_pages(rig.repo, BASE, [
        {'total_count': 102, 'workflow_runs': [push(BASE, n) for n in range(201, 101, -1)]},
        {'total_count': 101, 'workflow_runs': [push(BASE, 101)]},
    ])
    assert invoke(rig, policy).reason == 'main_ci_runs_unreadable'


def test_duplicate_run_id(rig):
    policy = later(rig.repo)
    runs(rig.repo, BASE, [push(BASE), push(BASE)], count=1)
    assert invoke(rig, policy).reason == 'main_ci_runs_unreadable'


def test_pending_prefix_with_conclusion(rig):
    policy = later(rig.repo)
    runs(rig.repo, FIRST, [push(FIRST, 301, status='in_progress', conclusion='success')])
    rig.repo.jobs[301] = [job('test')]
    assert invoke(rig, policy).reason == 'main_ci_runs_unreadable'


@pytest.mark.parametrize('status', ['waiting', 'requested', 'pending'])
def test_unknown_prefix_status(rig, status):
    policy = later(rig.repo)
    runs(rig.repo, FIRST, [push(FIRST, 301, status=status, conclusion=None)])
    rig.repo.jobs[301] = [job('test')]
    assert invoke(rig, policy).reason == 'main_ci_runs_unreadable'


def test_prefix_wrong_single_parent(rig):
    policy = later(rig.repo, parents=[oid('unrelated')])
    assert invoke(rig, policy).reason == 'train_prefix_not_linear'
    assert not rig.merge_calls()


@pytest.mark.parametrize('field,value', [
    ('path', OTHER),
    ('event', 'pull_request'),
    ('head_branch', 'feature'),
    ('repository', {'full_name': 'other/widget'}),
], ids=['path', 'event', 'branch', 'repository'])
def test_baseline_run_identity(rig, field, value):
    recorded = push(BASE)
    recorded[field] = value
    policy = later(rig.repo, baseline=recorded)
    runs(rig.repo, BASE, [])
    assert invoke(rig, policy).reason == 'main_run_misselected'
    assert not rig.merge_calls()


@pytest.mark.parametrize('change', [dict(status='in_progress'), dict(conclusion='failure')])
def test_baseline_run_disagreement(rig, change):
    policy = later(rig.repo)
    runs(rig.repo, BASE, [push(BASE, **change)])
    assert invoke(rig, policy).reason == 'train_baseline_moved'


@pytest.mark.parametrize('case,reason', [
    ('foreign', 'train_main_moved'), ('attempt', 'train_baseline_moved'),
    ('missing', 'train_baseline_missing'), ('newer', 'train_baseline_moved'),
    ('parents', 'train_prefix_not_linear'), ('blob', 'train_workflow_moved'),
    ('absent', 'main_workflow_added_or_renamed'), ('union', 'main_workflow_added_or_renamed'),
    ('partial', 'main_ci_runs_unreadable'), ('wrong_head', 'main_run_misselected'),
    ('proof', 'main_tree_proof_missing'), ('red', 'main_ci_red'),
    ('unattributed', 'main_ci_red_unattributed'), ('recheck', 'main_moved_during_gate'),
])
def test_refuse(rig, case, reason):
    repo = rig.repo
    options = {'parents': dict(parents=[BASE, FIRST]), 'blob': dict(workflows={'ci.yml': CI_YML + '\n'}),
               'absent': dict(workflows={}), 'attempt': dict(baseline=dict(push(BASE), run_attempt=3))}
    policy = later(repo, **options.get(case, {}))
    if case == 'foreign':
        repo.extra[key(['api', f'repos/{repo.slug}/git/ref/heads/main'])] = [ok({
            'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': oid('foreign')}})]
    elif case == 'missing':
        policy = replace(policy, baseline={})
    elif case == 'newer':
        runs(repo, BASE, [push(BASE, 202), push(BASE)])
    elif case == 'union':
        policy = replace(policy, workflows=(OTHER,))
    elif case == 'partial':
        runs(repo, FIRST, [], count=1)
    elif case == 'wrong_head':
        runs(repo, FIRST, [push(BASE)])
    elif case == 'proof':
        runs(repo, FIRST, [push(FIRST, 301)])
        repo.jobs[301] = [job('test', 'skipped')]
    elif case == 'red':
        repo.jobs[201] = [job('test', 'failure')]
    elif case == 'unattributed':
        runs(repo, FIRST, [push(FIRST, 301, conclusion='failure')])
        repo.jobs[301] = [job('test')]
    elif case == 'recheck':
        repo.base_compare[0]['base_commit']['sha'] = oid('new')
    assert invoke(rig, policy).reason == reason


def test_pr_only_check(rig):
    rig.repo.tip_workflows = {'ci.yml': 'name: CI\non: pull_request\n'}
    policy = replace(later(rig.repo), baseline={})
    result = invoke(rig, policy, check=True)
    assert result.code == 0, result.err
    assert not rig.merge_calls()


def test_pr_only_merge(rig):
    rig.repo.tip_workflows = {'ci.yml': 'name: CI\non: pull_request\n'}
    policy = replace(later(rig.repo), baseline={})
    result = invoke(rig, policy)
    assert result.code == 0, result.err
    assert rig.merge_calls() == [rig.repo.merge_call]


@pytest.mark.parametrize('changed', ['docs/a.md', 'src/a.py'])
def test_filtered_baseline(rig, changed):
    repo = rig.repo
    repo.tip_workflows['ci.yml'] = CI_YML.replace('  push:', '  push:\n    paths: [\"src/**\"]')
    ancestor = oid('ancestor')
    policy = later(repo, baseline=push(ancestor))
    runs(repo, BASE, [])
    repo.extra[key(['api', f'repos/{repo.slug}/compare/{ancestor}...{BASE}'])] = [ok({
        'status': 'ahead', 'ahead_by': 1, 'behind_by': 0, 'commits': [{'sha': BASE}]})]
    repo.extra[key(['api', f'repos/{repo.slug}/commits/{BASE}'])] = [ok({
        'sha': BASE, 'parents': [{'sha': ancestor}], 'files': [{'filename': changed}]})]
    result = invoke(rig, policy)
    if changed.startswith('src/'):
        assert result.reason == 'main_workflow_path_filtered'
    else:
        assert result.code == 0, result.err


@pytest.mark.parametrize('stop', [False, True])
def test_capture(rig, stop):
    seen = []

    def capture(evidence):
        seen.append(evidence)
        if stop:
            raise ValueError('not saved')

    rig.repo.push_runs['ci.yml'] = [push(rig.repo.tip)]
    policy = main_green.TrainMain(rig.repo.tip, (), (), {}, capture)
    result = invoke(rig, policy)
    assert seen == [{CI: (201, 2)}], result.err
    if stop:
        assert result.err == 'internal_error: stage main_green: ValueError: not saved\n'
        assert len(rig.port.subjects) == 1
    else:
        assert result.code == 0, result.err


@pytest.mark.parametrize('change', [dict(base='bad'), dict(prefix=(BASE,)), dict(prefix=(FIRST, FIRST)),
    dict(prefix=()), dict(workflows=('ci.yml',)), dict(baseline={CI: (True, 1)}), dict(baseline={CI: (1, 0)})])
def test_invalid_before_reads(rig, change):
    assert invoke(rig, replace(later(rig.repo), **change)).reason == 'train_main_invalid'
    assert not rig.fake.calls() and not rig.port.calls


def test_no_grant(rig):
    def grant(current):
        current.no_ci_grant = GrantProof('grant:no-ci:octo/widget', 1)
    assert invoke(rig, later(rig.repo), ci=grant).reason == 'train_main_no_ci_refused'


def test_no_remediation(rig):
    extra = '--remediation=test'
    assert admit(rig, extra)[1].startswith('train_remediation_refused: ')
    assert invoke(rig, later(rig.repo), extra).reason == 'train_remediation_refused'
    assert not rig.fake.calls() and not rig.port.calls


@pytest.mark.parametrize('token', ['--train', '--train-main=x', '--train_main'])
def test_cli(rig, token, capsys):
    assert cli.main(rig.repo.argv(token)) == 2
    assert capsys.readouterr().err.startswith('argument_unknown: ')
