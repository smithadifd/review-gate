"""Synthetic inventories only; strict expectations are independent of diagnostics."""
import os
from pathlib import Path

from review_gate import file_store as fs
from test_file_siblings import (
    A, GUARDS, INDEX, ONE, TWO, SETTLED, archive, first, put, read, refused, second,
    settled, settlement_of, store, write_archives,
)
from test_file_store import snapshot


def report(store, guards=GUARDS, **kwargs):
    result = fs.diagnose(str(store.root), guard_patterns=guards, **kwargs)
    assert result.schema_version == 1
    ids = [c.id for c in result.checks]
    assert ids == sorted(set(ids))
    for c in result.checks:
        assert (c.refusal is not None) == (c.status == 'failed')
        assert bool(c.blocked_by) == (c.status == 'cannot_assess')
        assert set(c.blocked_by) <= set(ids)
    return result


def failures(result):
    return [c.refusal.name for c in result.checks if c.refusal]


def checks(result, kind):
    return [c for c in result.checks if c.id[1] == kind]


def faults(store):
    moved = settlement_of(second())['fixed_by_delta']
    moved[0]['settle']['lane_probe']['launch_kind'] = 'wrong'
    paths = settled(store, settle_reason='', fixed_by_delta=moved)
    (store.root / archive(A)).write_bytes(b'changed')
    return paths


def test_same_path_independent_failures(store):
    _, _, sibling = faults(store)
    details = [c.refusal.detail for c in report(store).checks if c.refusal]
    assert sibling + ' record' in details
    assert any('launch_kind' in d for d in details)
    assert any('output_sha256' in d for d in details)


def test_nested_semantics_continue(store):
    _, _, sibling = settled(store, settle_reason='bad', pr=8, open_bugs=3)
    details = {c.refusal.detail for c in report(store).checks if c.refusal}
    assert details == {sibling + ' ' + why for why in ('record', 'copied', 'cells')}


def test_bytes_membership_and_json_independent(store):
    (store.root / fs.RECEIPT).write_bytes(b'{')
    assert sorted(failures(report(store))) == ['receipt_not_indexed', 'receipt_unparseable']


def test_dependencies_are_unknown(store):
    doc = settlement_of(second())
    doc['fixed_by_delta'][0]['settle']['lane_probe']['second'] = None
    put(store, SETTLED, doc)
    missing = str(store.root / SETTLED / fs.RECEIPT)
    assert refused(read, store).args == ('receipt_settlement_invalid', missing + ' unindexed')
    write_archives(store)
    result = report(store)
    assert result.coverage == 'partial'
    assert checks(result, 'copied')[0].status == 'cannot_assess'
    assert {c.status for c in checks(result, 'archive.digest')} == {'passed', 'cannot_assess'}
    assert any(c.refusal and c.refusal.detail.endswith(' unindexed') for c in result.checks)


def test_guard_failure_does_not_hide_retired_forms(store):
    put(store, ONE, first(reparsed_from={}, fixed_by_delta=[{'settle': {'group': 1}}]))
    assert set(failures(report(store, None))) == {
        'guard_set_missing', 'receipt_reparse_unsupported', 'receipt_settlement_group_unsupported'}

    put(store, 'misplaced', first(settled_from={}, adjudicated_from={}))
    result = report(store, None)
    assert {c.id[1] for c in result.checks if c.path.startswith('misplaced/') and c.refusal} == {
        'directory.settled', 'directory.adjudicated'}


def test_all_paths_and_instances_survive(store):
    faults(store)
    (store.root / archive(A, '.second.raw')).write_bytes(b'changed')
    put(store, 'another-settled', second())
    result = report(store)
    assert len({c.path for c in result.checks if c.refusal}) == 2
    assert len({c.locator for c in checks(result, 'archive.digest') if c.refusal}) == 2
    assert result == report(store)


def test_context_is_not_filtered(store):
    one, _, _ = settled(store)
    put(store, 'other', first(reparsed_from={}))
    result = report(store)
    assert 'receipt_reparse_unsupported' in failures(result)
    assert checks(result, 'raised')[0].status == 'passed'
    Path(one).unlink()
    assert checks(report(store), 'raised')[0].status == 'cannot_assess'


def test_snapshot_and_index_history(store):
    _, source, sibling = settled(store)
    found = fs.collect(str(store.root))
    for stale in (found[1:], found + found[:1], [(found[0][0], {})] + found[1:]):
        assert failures(report(store, found=stale)) == ['receipt_store_changed']
    Path(sibling).unlink()
    assert failures(report(store)) == ['receipt_indexed_file_missing']
    put(store, TWO, second())
    assert failures(report(store)) == []
    Path(source).unlink()
    assert any(c.path == TWO + '/' + fs.RECEIPT and c.refusal for c in report(store).checks)


def test_safety_and_no_writes(store, monkeypatch):
    settled(store)
    root = store.root
    with monkeypatch.context() as m:
        m.setattr(fs, '_read_bytes', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('unsafe open')))
        root.chmod(0o777)
        try:
            assert failures(report(store, store_check=store.check)) == ['receipt_store_permissions']
        finally:
            root.chmod(0o700)
    path = root / archive(A)
    path.unlink()
    for shape in ('missing', 'symlink', 'hardlink', 'fifo'):
        if shape == 'symlink':
            path.symlink_to(root / INDEX)
        elif shape == 'hardlink':
            os.link(root / archive(A, '.second.raw'), path)
        elif shape == 'fifo':
            os.mkfifo(path)
        before = snapshot(root)
        result = report(store)
        assert any(c.status == 'cannot_assess' for c in checks(result, 'archive.digest')), shape
        assert snapshot(root) == before
        path.unlink(missing_ok=True)
    with (root / INDEX).open('a') as stream:
        stream.write('bad\n\n' + 'A' * 64 + '\tname\t1\t2\t3\t4\t5\n')
    result = report(store)
    assert failures(result).count('receipt_index_unparseable') == 3
    assert {c.status for c in checks(result, 'membership')} == {'cannot_assess'}


def test_normal_decisions_unchanged(store):
    _, source, sibling = settled(store)
    assert read(store) == ({source}, {sibling}, set())
    assert report(store).coverage == 'complete'
    assert read(store) == ({source}, {sibling}, set())
    _, _, sibling = faults(store)
    for _ in range(2):
        assert refused(read, store).args == ('receipt_settlement_invalid', sibling + ' record')
        assert refused(read, store, None).args == ('guard_set_missing', 'the caller must supply guard patterns')
        report(store)
    doc = settlement_of(second())
    doc['fixed_by_delta'][0]['settle']['lane_probe']['launch_kind'] = 'wrong'
    put(store, SETTLED, doc)
    assert refused(read, store).detail == sibling + " lane_probe (lane_probe.launch_kind='wrong' is not lane sol's)"
    put(store, SETTLED, dict(doc, reparsed_from={}))
    assert refused(read, store).args == ('receipt_reparse_unsupported', sibling + ' reparse')
    put(store, SETTLED, [])
    assert refused(read, store).detail == sibling + ' unmarked (names no settled_from)'
    Path(sibling).unlink()
    put(store, TWO, second())
    assert read(store) == (set(), set(), set())
    Path(source).unlink()
    put(store, 'a-settled', settlement_of(second(), 'a'))
    assert refused(read, store).name == 'receipt_indexed_file_missing'
    missing = str(store.root / 'a-settled' / fs.RECEIPT)
    assert any(c.refusal and c.refusal.detail == missing + ' unindexed' for c in report(store).checks)
