"""Receipt documents, written through the real ledger, agree with the reader."""
from __future__ import annotations

import hashlib
import json

import pytest

from rig import ITEM
from review_gate.refusal import Refusal


def document(r, **changes):
    value = {"pr_repo": r.subject.repo, "pr": r.subject.number,
             "reviewed_head": r.subject.head, "base": r.repo.base_oid,
             "lane": "sol", "round": 1, "counts_toward_cap": True,
             "served_model": "gpt-x", "requested_model": "gpt-x",
             "tier": "full-live", "changed_files_sha256": r.subject.files_sha256,
             "severity_rubric": "v2", "verdict": "approved", "open_bugs": 0,
             "cells": {"block": 0, "harden": 0, "nit": 0}, "findings": [],
             "hardened_carried": [], "blocks_carried": [], "nits_carried": [],
             "resolved_carried": [], "standing_carried": [], "unsettled_carried": []}
    value.update(changes)
    return json.dumps(value).encode()


def block_finding(description, file="f.py", line=1):
    return dict(file=file, line=line, description=description, cell="block",
                reach="lane", breaks="gate", evidence="probed")


def write(r, data):
    from review_gate.receipt_writer import write_receipt
    return write_receipt(data, records=r.port, store_check=r.store.check).event


def refused(r, name, data):
    from ledger.store import open_ledger_readonly
    with open_ledger_readonly(r.db) as lg:
        before = len(lg.events())
    with pytest.raises(Refusal) as exc:
        write(r, data)
    assert exc.value.name == name, exc.value.line()
    with open_ledger_readonly(r.db) as lg:
        assert len(lg.events()) == before, "refused document wrote events"


@pytest.mark.parametrize("settle", [False, True])
def test_replacing_record_in_a_deciding_slot_counts(ledger_rig, settle):
    from test_ledger_records import adjudicated_chain, settlement_chain
    r = ledger_rig
    if settle:
        _, _, last, other, _ = settlement_chain(r)
    else:
        _, last, other = adjudicated_chain(r)
    result = r.run()
    assert result.code == 0, result.err
    assert {e[0] for e in r.port.receipts(r.subject, ITEM)[0]} == {last.id, other.id}
    assert len(r.merge_calls()) == 1


def test_event_fields_come_from_the_document(ledger_rig):
    r = ledger_rig
    data = document(r, imported_from={"store": "/unused", "sha256": "0" * 64})
    first = write(r, data)
    assert first.payload["doc_sha256"] == hashlib.sha256(data).hexdigest()
    assert first.payload["family"] == "openai"
    assert first.harness == "review-gate"
    assert "imported_from" not in first.payload
    assert write(r, data).id == first.id
    from ledger.store import open_ledger_readonly
    with open_ledger_readonly(r.db) as lg:
        assert [e.kind for e in lg.events()][2:] == ["doc.attached", "review.receipt"]


@pytest.mark.parametrize("changes,name", [
    ({"family": "anthropic"}, "receipt_family_mismatch"),
    ({"counts_toward_cap": None}, "receipt_document_shape"),
    ({"round": True}, "receipt_document_shape"),
    ({"pr": 7.0}, "receipt_document_shape"),
    ({"open_bugs": 1}, "receipt_contradictory"),
    ({"cells": {"block": 1, "harden": 0, "nit": 0}}, "receipt_contradictory"),
    ({"findings": [{"file": "f.py", "line": 1, "description": "Count differs", "cell": "other"}]},
     "receipt_cell_unknown"),
])
def test_document_disagreements_refuse_without_writes(ledger_rig, changes, name):
    refused(ledger_rig, name, document(ledger_rig, **changes))


def test_repeated_keys_refuse_without_writes(ledger_rig):
    data = document(ledger_rig)
    refused(ledger_rig, "receipt_doc_not_json", data[:-1] + b', "verdict": "approved"}')


def test_missing_cap_flag_refuses_without_writes(ledger_rig):
    value = json.loads(document(ledger_rig))
    del value["counts_toward_cap"]
    refused(ledger_rig, "receipt_document_shape", json.dumps(value).encode())


def test_round_numbers_continue_across_heads(ledger_rig):
    r = ledger_rig
    write(r, document(r))
    refused(r, "receipt_round_restart", document(r, reviewed_head="f" * 40))


def test_second_document_for_a_slot_needs_a_named_source(ledger_rig):
    r = ledger_rig
    write(r, document(r))
    refused(r, "receipt_supersedes_required", document(r, result_sha256="1" * 64))


def test_finding_locations_must_be_waivable(ledger_rig):
    entry = {"file": "a:b.py", "line": 1, "description": "Location", "cell": "block"}
    refused(ledger_rig, "receipt_finding_id_invalid", document(
        ledger_rig, findings=[entry], open_bugs=1, cells={"block": 1, "harden": 0, "nit": 0}))


def test_carried_entries_are_counted_and_keep_their_root(ledger_rig):
    r = ledger_rig
    entry = block_finding("Count this")
    first = write(r, document(r, findings=[entry], open_bugs=1,
                              cells={"block": 1, "harden": 0, "nit": 0}))
    root = "f.py:1@" + hashlib.sha256(b"Count this").hexdigest()[:16]
    carried = dict(entry, line=9, residual_root=root)
    second = write(r, document(r, round=2, prior_receipt={"sha256": first.payload["doc_sha256"]},
                               blocks_carried=[carried], open_bugs=1,
                               cells={"block": 1, "harden": 0, "nit": 0}))
    finding = second.payload["findings"][0]
    assert finding["id"].split("#")[1] == first.payload["findings"][0]["id"].split("#")[1]
    assert finding["carried_from"] == first.id


def test_carried_target_must_hold_the_root(ledger_rig):
    r = ledger_rig
    first = write(r, document(r))
    entry = {"file": "f.py", "line": 1, "description": "Missing root", "cell": "block",
             "residual_root": "f.py:1@" + "0" * 16}
    refused(r, "receipt_carried_root_missing", document(
        r, round=2, prior_receipt={"sha256": first.payload["doc_sha256"]},
        blocks_carried=[entry], open_bugs=1, cells={"block": 1, "harden": 0, "nit": 0}))


def test_unlocated_findings_have_description_bound_roots(ledger_rig):
    r = ledger_rig
    entries = [block_finding(text, file=None, line=None)
               for text in ("First count", "Second count")]
    event = write(r, document(r, findings=entries, open_bugs=2,
                             cells={"block": 2, "harden": 0, "nit": 0}))
    ids = [f["id"] for f in event.payload["findings"]]
    assert ids[0] != ids[1], "unlocated descriptions must have different roots"
    assert all(value.startswith("/unlocated:1#") for value in ids)


def test_writer_and_reader_share_waivers_along_a_carry(ledger_rig):
    r = ledger_rig
    entry = block_finding("Count this")
    first = write(r, document(r, findings=[entry], open_bugs=1,
                              cells={"block": 1, "harden": 0, "nit": 0}))
    write(r, document(r, lane="claude", served_model="claude-opus-x"))
    result = r.run()
    assert result.reason == "open_bug_unwaived", result.err
    ident = first.payload["findings"][0]["id"]
    assert ident in result.err
    from review_gate.records import waiver_grant_id
    r.grant(waiver_grant_id(r.subject.repo, r.subject.number, ident))
    root = "f.py:1@" + hashlib.sha256(b"Count this").hexdigest()[:16]
    write(r, document(r, round=2, prior_receipt={"sha256": first.payload["doc_sha256"]},
                      blocks_carried=[dict(entry, line=5, residual_root=root)], open_bugs=1,
                      cells={"block": 1, "harden": 0, "nit": 0}))
    result = r.run()
    assert result.code == 0, result.err


@pytest.mark.parametrize("older_head", [False, True])
def test_older_siblings_leave_round_cap_and_carry_usable(ledger_rig, older_head):
    r = ledger_rig
    head = "e" * 40 if older_head else r.subject.head
    entry = block_finding("Still open")
    changes = dict(reviewed_head=head, findings=[entry], open_bugs=1,
                   reconcile_base=r.repo.base_oid, cells={"block": 1, "harden": 0, "nit": 0})
    data = document(r, **changes)
    first = write(r, data)
    from test_settlement import settled
    final = settled(json.loads(data))
    final["settled_from"]["sha256"] = first.payload["doc_sha256"]
    sibling = write(r, json.dumps(final).encode())
    other = write(r, document(r, lane="claude", served_model="claude-opus-x", reviewed_head=head))
    from dataclasses import replace
    assert {e[0] for e in r.port.receipts(replace(r.subject, head=head), ITEM)[0]} == {sibling.id, other.id}
    root = "f.py:1@" + hashlib.sha256(b"Still open").hexdigest()[:16]
    write(r, document(r, round=2, prior_receipt={"sha256": sibling.payload["doc_sha256"]},
                      blocks_carried=[dict(entry, line=8, residual_root=root)], open_bugs=1,
                      cells={"block": 1, "harden": 0, "nit": 0}))
    if older_head:
        write(r, document(r, lane="claude", served_model="claude-opus-x", round=2,
                          prior_receipt={"sha256": other.payload["doc_sha256"]}))
    r.port.round_cap(r.subject, ITEM)
    from review_gate.records import waiver_grant_id
    r.grant(waiver_grant_id(r.subject.repo, r.subject.number, first.payload["findings"][0]["id"]))
    result = r.run()
    assert result.code == 0, result.err


def test_writer_admits_database_before_writing(ledger_rig):
    from test_store import settings
    r = ledger_rig
    settings(r.db.parent.parent, [r.db.parent])
    refused(r, "receipt_store_lane_writable", document(r))


def test_missing_database_stays_missing(ledger_rig):
    from review_gate.ledger_records import LedgerRecords
    r = ledger_rig
    absent = r.db.parent / "absent.db"
    r.port = LedgerRecords(str(absent), plugin_check=r.plugin_check, guard_patterns=r.port.guard_patterns)
    with pytest.raises(Refusal) as exc:
        write(r, document(r))
    assert exc.value.name == "receipt_store_database_missing"
    assert not absent.exists()


def test_database_removed_after_admission_is_not_created(ledger_rig, monkeypatch):
    r = ledger_rig
    check = r.store.check.check
    saved = r.db.with_suffix(".saved")

    def move_after_check(paths):
        result = check(paths)
        r.db.rename(saved)
        return result

    monkeypatch.setattr(r.store.check, "check", move_after_check)
    with pytest.raises(Refusal) as exc:
        write(r, document(r))
    assert exc.value.name == "receipt_store_database_missing"
    assert not r.db.exists(), "write open created a missing database"
    saved.rename(r.db)


def test_working_directory_ledger_package_is_not_loaded(ledger_rig, tmp_path, monkeypatch):
    r = ledger_rig
    local = tmp_path / "local"
    package = local / "ledger"
    package.mkdir(parents=True)
    marker = local / "loaded"
    (package / "__init__.py").write_text(
        "from pathlib import Path\nPath(" + repr(str(marker)) + ").touch()\nraise RuntimeError('local ledger')\n")
    monkeypatch.chdir(local)
    event = write(r, document(r))
    assert event.kind == "review.receipt"
    assert not marker.exists(), "working-directory ledger was loaded"
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", "import review_gate.receipt_writer"],
        cwd=local, env=dict(os.environ, PYTHONPATH=str(root)),
        capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert not marker.exists(), "fresh import loaded the working-directory ledger"


def test_retry_keeps_the_existing_receipt_with_different_attribution(ledger_rig):
    from review_gate import receipt_writer
    from ledger import open_ledger
    from ledger.receipts import write_receipt
    from receipt_policy import derive_document, prepare_receipt
    r = ledger_rig
    data = document(r)
    fields = prepare_receipt(derive_document(data), data, [], base=r.repo.base_oid)
    with open_ledger(r.db, create=False) as lg:
        original = write_receipt(lg, ITEM, fields, data, harness="other-runner")
        before = lg.events()
    result = receipt_writer.write_receipt(data, records=r.port, store_check=r.store.check)
    assert not result.appended
    assert result.event == original
    with open_ledger(r.db, create=False) as lg:
        assert lg.events() == before


def test_ledger_writer_after_locked_check_still_conflicts(ledger_rig, monkeypatch):
    from ledger import receipts, open_ledger
    r = ledger_rig
    append = receipts.write_receipt
    landed = []

    def competing_write(lg, item, fields, data, **stamps):
        append(lg, item, fields, data, harness="other-runner")
        landed.extend(lg.events())
        return append(lg, item, fields, data, **stamps)

    monkeypatch.setattr(receipts, "write_receipt", competing_write)
    with pytest.raises(Refusal) as exc:
        write(r, document(r))
    assert exc.value.name == "receipt_idempotency_conflict"
    with open_ledger(r.db, create=False) as lg:
        assert lg.events() == landed


def test_unknown_model_is_recorded_as_unknown(ledger_rig):
    event = write(ledger_rig, document(ledger_rig, served_model="unlisted-model"))
    assert event.payload["family"] == "unknown"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_writer_requires_one_existing_item(ledger_rig, ambiguous):
    r = ledger_rig
    if ambiguous:
        r.append("item.created", {"type": "ticket", "title": "Other pull request"}, item="it-other")
        r.append("item.linked", {"rel": "pr", "target": r.repo.url}, item="it-other")
        data, reason = document(r), "pr_item_ambiguous"
    else:
        data, reason = document(r, pr=8), "pr_item_missing"
    refused(r, reason, data)


def test_duplicate_finding_ids_refuse(ledger_rig):
    entry = block_finding("Same finding")
    refused(ledger_rig, "receipt_finding_duplicate", document(
        ledger_rig, findings=[entry, entry], open_bugs=2, cells={"block": 2, "harden": 0, "nit": 0}))


@pytest.mark.parametrize("kind", ["missing", "other_lane", "wrong_round"])
def test_prior_digest_must_name_previous_round_of_lane(ledger_rig, kind):
    r = ledger_rig
    first = write(r, document(r, lane="claude" if kind == "other_lane" else "sol"))
    digest = "0" * 64 if kind == "missing" else first.payload["doc_sha256"]
    refused(r, "receipt_prior_mismatch", document(
        r, round=3 if kind == "wrong_round" else 2, prior_receipt={"sha256": digest}))


@pytest.mark.parametrize("kind", ["missing", "older", "other_slot"])
def test_sibling_source_must_be_newest_document_of_slot(ledger_rig, kind):
    r = ledger_rig
    first = write(r, document(r))
    if kind == "older":
        write(r, document(r, settled_from={"sha256": first.payload["doc_sha256"]}))
    if kind == "other_slot":
        first = write(r, document(r, lane="claude", served_model="claude-opus-x"))
    digest = "0" * 64 if kind == "missing" else first.payload["doc_sha256"]
    refused(r, "receipt_supersedes_mismatch", document(
        r, settled_from={"sha256": digest}, result_path="another"))


def test_unlocated_findings_across_receipts_have_distinct_roots(ledger_rig):
    r = ledger_rig
    ids = []
    for lane, text in [("sol", "First description"), ("claude", "Second description")]:
        entry = block_finding(text, file=None, line=None)
        event = write(r, document(r, lane=lane, findings=[entry], open_bugs=1,
                                  cells={"block": 1, "harden": 0, "nit": 0}))
        ids.append(event.payload["findings"][0]["id"])
    assert ids[0] != ids[1], "unlocated roots must bind the first-raise description"


def test_concurrent_exact_writers_append_one_receipt(ledger_rig):
    from concurrent.futures import ThreadPoolExecutor
    r = ledger_rig
    r.port.database_paths()
    data = document(r)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: write(r, data), range(2)))
    assert results[0].id == results[1].id
    from ledger.store import open_ledger_readonly
    with open_ledger_readonly(r.db) as lg:
        assert len(lg.events(kind="review.receipt")) == 1
        assert len(lg.events(kind="doc.attached")) == 1


def test_only_document_bytes_supply_decided_fields():
    import inspect
    from review_gate.receipt_writer import write_receipt
    from review_gate.grammar import parse_import_args
    assert tuple(inspect.signature(write_receipt).parameters) == ("document", "records", "store_check")
    for flag in ("--round", "--lane", "--family", "--verdict", "--supersedes"):
        with pytest.raises(Refusal):
            parse_import_args(["import", "--store", "/unused", "--pr",
                               "https://github.com/example/repo/pull/1", flag, "value"])


@pytest.mark.parametrize("fragment", [
    b'NaN', b'Infinity', b'-Infinity', b'1e999', b'"\\ud800"', b'{"\\udfff": 1}',
    b'[' * 1100 + b'{"verdict": 0, "verdict": 1}' + b']' * 1100,
], ids=["nan", "infinity", "negative-infinity", "overflow", "surrogate-value", "surrogate-key", "deep-repeated-key"])
def test_document_numbers_and_text_have_one_json_meaning(ledger_rig, fragment):
    data = document(ledger_rig)
    refused(ledger_rig, "receipt_doc_not_json", data[:-1] + b', "extra": ' + fragment + b'}')


def receipt_events(r):
    from ledger.store import open_ledger_readonly
    with open_ledger_readonly(r.db) as lg:
        return lg.events(item_id=ITEM, kind="review.receipt")


def assert_inline(r, event, data):
    from ledger.store import open_ledger_readonly
    from ledger.verbs.doc import item_documents, verified_content
    with open_ledger_readonly(r.db) as lg:
        attached = [d for d in item_documents(lg, ITEM)
                    if d.payload.get("sha256") == event.payload["doc_sha256"]]
        assert len(attached) == 1
        assert "path" not in attached[0].payload
        assert verified_content(attached[0], r.port.root) == data
    assert event.payload["doc_sha256"] == hashlib.sha256(data).hexdigest()


def failed_document(r, verdict="crashed", **changes):
    return document(r, verdict=verdict, open_bugs=None, **changes)


def rerun_document(r, source, **changes):
    return document(r, rerun_of={"sha256": source.payload["doc_sha256"]}, **changes)


def test_A01_rerun_links_failed_attempt(ledger_rig):
    r = ledger_rig
    first_data = failed_document(r)
    first = write(r, first_data)
    data = rerun_document(r, first)
    final = accepted(write, r, data)
    assert final.payload.get("supersedes") == first.id
    assert [e.id for e in receipt_events(r)] == [first.id, final.id]
    assert_inline(r, first, first_data)
    assert_inline(r, final, data)


def prepare(r, data, history=None):
    from receipt_policy import derive_document, prepare_receipt
    return prepare_receipt(derive_document(data), data,
                           receipt_events(r) if history is None else history,
                           base=r.repo.base_oid)


def prepare_refused(r, name, data, history=None):
    before = all_events(r)
    try:
        prepare(r, data, history)
    except Refusal as exc:
        assert exc.name == name, exc.line()
    else:
        pytest.fail(f"expected {name}, preparation admitted the document")
    assert all_events(r) == before, "preparation changed receipts or attachments"


def all_events(r):
    from ledger.store import open_ledger_readonly
    with open_ledger_readonly(r.db) as lg:
        return lg.events()


def test_A02_rerun_preserves_blocks(ledger_rig):
    from review_gate.receipt_document import finding_id
    r = ledger_rig
    first = write(r, failed_document(r, "unparseable"))
    entry = block_finding("Still broken")
    data = rerun_document(r, first, verdict="changes_requested", findings=[entry],
                          cells={"block": 1, "harden": 0, "nit": 0}, open_bugs=1)
    final = accepted(write, r, data)
    assert final.payload["supersedes"] == first.id
    assert final.payload["findings"] == [{"id": finding_id(entry), "cell": "block"}]
    assert final.payload["open_bugs"] == 1
    assert_inline(r, final, data)


@pytest.mark.parametrize("verdict", ["crashed", "unparseable"])
def test_A03_failed_reruns_chain(ledger_rig, verdict):
    r = ledger_rig
    first = write(r, failed_document(r))
    middle_data = rerun_document(r, first, verdict=verdict, open_bugs=None)
    middle = accepted(write, r, middle_data)
    final_data = rerun_document(r, middle)
    final = write(r, final_data)
    assert [e.id for e in receipt_events(r)] == [first.id, middle.id, final.id]
    assert middle.payload["supersedes"] == first.id
    assert final.payload["supersedes"] == middle.id
    assert {e.payload["round"] for e in receipt_events(r)} == {1}
    assert_inline(r, middle, middle_data)
    assert_inline(r, final, final_data)


@pytest.mark.parametrize("verdict", ["approved", "changes_requested"])
def test_A04_counted_rerun_refuses(ledger_rig, verdict):
    r = ledger_rig
    entry = block_finding("Counted block")
    first = write(r, document(r, verdict=verdict, findings=[entry], open_bugs=1,
                              cells={"block": 1, "harden": 0, "nit": 0}))
    before = receipt_events(r)
    refused(r, "receipt_rerun_verdict_forbidden", rerun_document(r, first))
    assert receipt_events(r) == before
    assert first.payload["open_bugs"] == 1


def test_A05_future_verdict_refuses(ledger_rig):
    from dataclasses import replace
    r = ledger_rig
    first = write(r, failed_document(r))
    future = replace(first, payload=dict(first.payload, verdict="future_nonfailed"))
    prepare_refused(r, "receipt_rerun_verdict_forbidden", rerun_document(r, first), [future])


def test_A06_unnamed_replacement_refuses_in_preparation(ledger_rig):
    r = ledger_rig
    write(r, failed_document(r))
    prepare_refused(r, "receipt_supersedes_required", document(r))


@pytest.mark.parametrize("location", ["absent", "another_item"])
def test_A07_missing_rerun_refuses(ledger_rig, location):
    r = ledger_rig
    digest = "0" * 64
    if location == "another_item":
        r.append("item.created", {"type": "ticket", "title": "Other pull request"}, item="it-other")
        r.append("item.linked", {"rel": "pr", "target": f"https://github.com/{r.subject.repo}/pull/999"},
                 item="it-other")
        other = write(r, failed_document(r, pr=999))
        digest = other.payload["doc_sha256"]
    refused(r, "receipt_supersedes_mismatch", document(r, rerun_of={"sha256": digest}))


@pytest.mark.parametrize("foreign", ["repo", "pr"])
def test_A08a_foreign_identity_does_not_ambiguate(ledger_rig, foreign):
    from dataclasses import replace
    r = ledger_rig
    first = write(r, failed_document(r))
    payload = dict(first.payload, **{foreign: "other/repo" if foreign == "repo" else 999})
    other = replace(first, id=first.id + 1, payload=payload)
    fields = accepted(prepare, r, rerun_document(r, first), [first, other])
    assert fields["supersedes"] == first.id


@pytest.mark.parametrize("field,value", [("lane", "other"), ("round", 2), ("head", "f" * 40)])
def test_A08b_other_slot_refuses(ledger_rig, field, value):
    from dataclasses import replace
    r = ledger_rig
    first = write(r, failed_document(r))
    other = replace(first, id=first.id + 1,
                    payload=dict(first.payload, doc_sha256="0" * 64, **{field: value}))
    prepare_refused(r, "receipt_supersedes_mismatch",
                    document(r, rerun_of={"sha256": "0" * 64}), [first, other])


def test_A09_stale_source_refuses(ledger_rig):
    r = ledger_rig
    first = write(r, failed_document(r))
    write(r, rerun_document(r, first, verdict="crashed", open_bugs=None))
    prepare_refused(r, "receipt_supersedes_mismatch", rerun_document(r, first))


def test_A10_ambiguous_digest_refuses(ledger_rig):
    from dataclasses import replace
    r = ledger_rig
    first = write(r, failed_document(r))
    duplicate = replace(first, id=first.id - 1)
    prepare_refused(r, "receipt_supersedes_mismatch",
                    rerun_document(r, first), [first, duplicate])


@pytest.mark.parametrize("later", [False, True], ids=["immediate", "settled"])
def test_A11_exact_rerun_retry_is_idempotent(ledger_rig, later):
    from review_gate.receipt_writer import write_receipt
    r = ledger_rig
    first = write(r, failed_document(r))
    data = rerun_document(r, first)
    final = write(r, data)
    if later:
        correction = dict(json.loads(data), settled_from={"sha256": final.payload["doc_sha256"]})
        write(r, json.dumps(correction).encode())
    before = all_events(r)
    retry = accepted(write_receipt, data, records=r.port, store_check=r.store.check)
    assert retry.event.id == final.id
    assert retry.appended is False
    assert all_events(r) == before
    assert_inline(r, final, data)


def test_A12_next_round_names_rerun(ledger_rig):
    r = ledger_rig
    first = write(r, failed_document(r))
    rerun_data = rerun_document(r, first)
    final = write(r, rerun_data)
    data = document(r, round=2, prior_receipt={"sha256": final.payload["doc_sha256"]})
    next_round = write(r, data)
    assert next_round.payload["prior_receipt"] == final.id
    assert_inline(r, final, rerun_data)
    assert_inline(r, next_round, data)


def test_A13_unrecorded_prior_cannot_use_root(ledger_rig):
    r = ledger_rig
    first = write(r, failed_document(r))
    missing_digest = hashlib.sha256(rerun_document(r, first)).hexdigest()
    refused(r, "receipt_prior_mismatch", document(r, round=2, prior_receipt={"sha256": missing_digest}))


def test_A14_carried_root_stays_in_previous_round(ledger_rig):
    r = ledger_rig
    entry = block_finding("Carried block")
    prior = write(r, document(r, findings=[entry], open_bugs=1,
                              cells={"block": 1, "harden": 0, "nit": 0}))
    previous = {"sha256": prior.payload["doc_sha256"]}
    first = write(r, failed_document(r, round=2, prior_receipt=previous))
    data = rerun_document(r, first, round=2, prior_receipt=previous,
                          blocks_carried=[entry], open_bugs=1,
                          cells={"block": 1, "harden": 0, "nit": 0})
    final = accepted(write, r, data)
    assert final.payload["supersedes"] == first.id
    assert final.payload["prior_receipt"] == prior.id
    assert final.payload["findings"] == [dict(prior.payload["findings"][0], carried_from=prior.id)]
    assert final.payload["open_bugs"] == 1
    assert_inline(r, final, data)


@pytest.mark.parametrize("marker", [{}, {"sha256": "A" * 64}, {"sha256": "a" * 63}, "not-an-object"],
                         ids=["missing", "uppercase", "short", "nonobject"])
def test_A15_rerun_digest_shape_refuses(ledger_rig, marker):
    refused(ledger_rig, "receipt_document_shape", document(ledger_rig, rerun_of=marker))


@pytest.mark.parametrize("kind", ["adjudicated", "settled", "settled-adjudicated"])
def test_A16_inherited_marker_is_not_secondary_edge(ledger_rig, kind):
    from receipt_policy import derive_document
    r = ledger_rig
    first = write(r, failed_document(r))
    data = rerun_document(r, first, **({"verdict": "unparseable", "open_bugs": None}
                                     if "adjudicated" in kind else {}))
    attempt = write(r, data)
    source = attempt
    if "adjudicated" in kind:
        corrected = dict(json.loads(data), verdict="approved", open_bugs=0,
                         adjudicated_from={"sha256": attempt.payload["doc_sha256"]})
        correction_data = json.dumps(corrected).encode()
        derived = derive_document(correction_data)
        assert derived.source_kind == "adjudicated_from"
        assert derived.source == attempt.payload["doc_sha256"]
        assert derived.adjudicated is None
        source = write(r, correction_data)
        assert source.payload["supersedes"] == attempt.id
        assert_inline(r, source, correction_data)
        data = correction_data
    if "settled" in kind:
        correction_data = json.dumps(dict(json.loads(data),
            settled_from={"sha256": source.payload["doc_sha256"]})).encode()
        derived = derive_document(correction_data)
        assert derived.source_kind == "settled_from"
        assert derived.source == source.payload["doc_sha256"]
        assert derived.adjudicated == (attempt.payload["doc_sha256"]
                                       if kind == "settled-adjudicated" else None)
        final = write(r, correction_data)
        assert final.payload["supersedes"] == source.id
        assert_inline(r, final, correction_data)


def test_A17_unrecognized_source_set_refuses(ledger_rig):
    marker = {"sha256": "0" * 64}
    refused(ledger_rig, "receipt_document_shape",
            document(ledger_rig, rerun_of=marker, reparsed_from=marker, adjudicated_from=marker))


def test_A18_settlement_precedes_inherited_rerun(ledger_rig):
    r = ledger_rig
    first = write(r, failed_document(r))
    data = rerun_document(r, first)
    attempt = write(r, data)
    correction_data = json.dumps(dict(json.loads(data),
        settled_from={"sha256": attempt.payload["doc_sha256"]})).encode()
    final = accepted(write, r, correction_data)
    assert final.payload["supersedes"] == attempt.id
    assert_inline(r, final, correction_data)


def accepted(call, *args, **kwargs):
    """Make an unexpected policy refusal a semantic acceptance assertion."""
    try:
        return call(*args, **kwargs)
    except Refusal as exc:
        raise AssertionError(f"expected acceptance, got {exc.line()}") from exc

def test_settled_fixed_root_can_be_reraised_without_rewriting_prior(ledger_rig):
    from test_ledger_records import settlement_chain
    from test_receipt_runner_documents import cells, root
    r = ledger_rig
    raised, source, prior, _, settled_data = settlement_chain(r)
    fixed = json.loads(settled_data)["fixed_by_delta"][0]
    current = dict(file="moved.py", line=19, description="Synthetic regression",
                   cell="block", reach="lane", breaks="gate", evidence="probed",
                   residual_of=root(fixed["file"], fixed["line"], fixed["description"]),
                   residual_root=fixed["settle"]["root"])
    data = document(r, round=3, prior_receipt={"sha256": prior.payload["doc_sha256"]},
                    findings=[current], cells=cells(block=1), open_bugs=1)
    event = accepted(write, r, data)
    assert event.payload["prior_receipt"] == prior.id, "canonical settled prior was replaced"
    assert event.payload["findings"] == [
        {"id": "moved.py:19#" + raised.payload["findings"][0]["id"].rsplit("#", 1)[1],
         "cell": "block", "carried_from": source.id}]
    assert event.payload["open_bugs"] == 1, "re-raised block was lost"
    assert prior.payload["open_bugs"] == 0
    assert_inline(r, prior, settled_data)
    assert_inline(r, event, data)


def settled_documents(r, *, adjudicated=False):
    """A first raise, active carry, canonical settlement and own re-raise."""
    from test_receipt_runner_documents import cells, entry, root
    from test_settlement import settled
    bug = entry("Synthetic bound check", "block", path="sample.py", line=10, evidence="probed")
    first = document(r, reviewed_head="b" * 40, findings=[bug],
                     cells=cells(block=1), open_bugs=1)
    source = document(r, round=2, prior_receipt={"sha256": hashlib.sha256(first).hexdigest()},
                      blocks_carried=[bug], reconcile_base="b" * 40,
                      cells=cells(block=1), open_bugs=1)
    documents = [first]
    if adjudicated:
        failed = dict(json.loads(source), verdict="unparseable", open_bugs=None)
        failed_data = json.dumps(failed).encode()
        documents.append(failed_data)
        source = json.dumps(dict(json.loads(source),
            adjudicated_from={"sha256": hashlib.sha256(failed_data).hexdigest()},
            adjudicated_by="synthetic reviewer",
            adjudication_reason="Synthetic output records the decision.")).encode()
    documents.append(source)
    prior = settled(json.loads(source))
    prior["settled_from"]["sha256"] = hashlib.sha256(source).hexdigest()
    prior_data = json.dumps(prior).encode()
    current = dict(bug, file="moved.py", line=19, description="Synthetic regression",
                   residual_of=root(bug["file"], bug["line"], bug["description"]),
                   residual_root=root(bug["file"], bug["line"], bug["description"]))
    data = document(r, round=3, prior_receipt={"sha256": hashlib.sha256(prior_data).hexdigest()},
                    findings=[current], cells=cells(block=1), open_bugs=1)
    return [*documents, prior_data, data]


@pytest.mark.parametrize("publication", ["native", "import"])
@pytest.mark.parametrize("adjudicated", [False, True])
def test_bridge_publication_and_origin_policy(ledger_rig, publication, adjudicated):
    from test_receipt_import import events, invoke, store
    from review_gate.records import waiver_grant_id
    r = ledger_rig
    documents = settled_documents(r, adjudicated=adjudicated)
    documents[-1] = b" \n" + documents[-1] + b"\n "
    before = len(events(r))
    if publication == "native":
        written = [accepted(write, r, data) for data in documents]
    else:
        directory = store(r, list(reversed(documents)))
        code, out, err = invoke(r, directory, heads=[r.subject.head, "b" * 40])
        assert code == 0 and f"written={len(documents)}" in out, err
        written = [e for e in events(r) if e.kind == "review.receipt"]
    first, source, prior, current = written[0], written[-3], written[-2], written[-1]
    assert current.item_id == ITEM
    assert current.payload["prior_receipt"] == prior.id
    assert current.payload["findings"] == [{
        "id": "moved.py:19#" + first.payload["findings"][0]["id"].rsplit("#", 1)[1],
        "cell": "block", "carried_from": source.id}]
    assert current.payload["open_bugs"] == 1 and prior.payload["open_bugs"] == 0
    assert (current.payload["lane"], current.payload["round"], current.payload["head"]) == (
        "sol", 3, r.subject.head)
    assert prior.payload["supersedes"] == source.id
    for event, data in zip(written, documents):
        assert_inline(r, event, data)
    assert [e.kind for e in events(r)[before:]] == ["doc.attached", "review.receipt"] * len(documents)
    before_retry = events(r)
    if publication == "native":
        from review_gate.receipt_writer import write_receipt
        retry = accepted(write_receipt, documents[-1], records=r.port, store_check=r.store.check)
        assert retry.event.id == current.id and retry.appended is False
    else:
        code, out, err = invoke(r, directory, heads=[r.subject.head, "b" * 40])
        assert code == 0 and "written=0" in out, err
    assert events(r) == before_retry
    other = write(r, document(r, lane="claude", served_model="claude-opus-x"))
    assert {identity[0] for identity in accepted(r.port.receipts, r.subject, ITEM)[0]} == {
        current.id, other.id}
    origin = first.payload["findings"][0]["id"]
    with pytest.raises(Refusal) as exc:
        r.port.open_bugs(r.subject, ITEM)
    assert exc.value.name == "open_bug_unwaived" and exc.value.detail.startswith(origin + ":")
    grant = waiver_grant_id(r.subject.repo, r.subject.number, origin)
    r.grant(grant)
    proof = accepted(r.port.open_bugs, r.subject, ITEM)
    assert proof[1][0][0] == origin


@pytest.mark.parametrize("publication", ["native", "import"])
@pytest.mark.parametrize("defect", ["residual-of", "root", "list", "nit", "implicit-root"])
def test_bridge_requires_exact_own_fixed_block(ledger_rig, publication, defect):
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    for data in documents[:-1]:
        write(r, data)
    current = json.loads(documents[-1])
    entry = current["findings"][0]
    if defect == "residual-of":
        entry["residual_of"] = "unrelated.py:1@" + "0" * 16
    elif defect == "root":
        entry["residual_root"] = "unrelated.py:1@" + "0" * 16
    elif defect == "list":
        current["blocks_carried"], current["findings"] = [entry], []
    elif defect == "nit":
        entry["cell"] = "nit"
        entry["breaks"] = "docs"
        current["cells"] = {"block": 0, "harden": 0, "nit": 1}
        current["open_bugs"] = 0
    else:
        del entry["residual_root"]
    name = "receipt_document_shape" if defect == "implicit-root" else "receipt_carried_root_missing"
    data = json.dumps(current).encode()
    before = events(r)
    if publication == "native":
        refused(r, name, data)
    else:
        directory = store(r, [document(r, lane="aaa"), data])
        code, _, err = invoke(r, directory)
        assert code == 2 and err.startswith(name + ":"), err
    assert events(r) == before, "provenance refusal appended evidence"


@pytest.mark.parametrize("publication", ["native", "import"])
@pytest.mark.parametrize("defect,name", [
    ("source-lane", "receipt_carried_root_missing"),
    ("source-round", "receipt_carried_root_missing"),
    ("source-head", "receipt_carried_root_missing"),
    ("source-repo", "receipt_carried_root_missing"),
    ("source-pr", "receipt_carried_root_missing"),
    ("source-projection", "receipt_document_inconsistent"),
    ("supersedes", "receipt_sibling_chain_invalid"),
    ("digest", "receipt_sibling_chain_invalid"),
    ("partition", "receipt_settlement_invalid"),
    ("settle-root", "receipt_settlement_invalid"),
    ("raised-witness", "receipt_settlement_invalid"),
])
def test_bridge_binds_selected_ancestry_before_writing(ledger_rig, publication, defect, name):
    from test_ledger_records import corrupt_event, replace_runner_document
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    if defect == "settle-root":
        # A second real raised root keeps the raised-witness check satisfied
        # when only settle.root equality is mutated.
        first_doc = json.loads(documents[0])
        other = dict(first_doc["findings"][0], file="other.py", description="Another raised root")
        first_doc["findings"].append(other)
        first_doc["cells"]["block"] = first_doc["open_bugs"] = 2
        documents[0] = json.dumps(first_doc).encode()
        first_digest = hashlib.sha256(documents[0]).hexdigest()
        source_doc = json.loads(documents[1])
        source_doc["prior_receipt"]["sha256"] = first_digest
        documents[1] = json.dumps(source_doc).encode()
        prior_doc = json.loads(documents[2])
        prior_doc["prior_receipt"]["sha256"] = first_digest
        prior_doc["settled_from"]["sha256"] = hashlib.sha256(documents[1]).hexdigest()
        documents[2] = json.dumps(prior_doc).encode()
    first, source, prior = [write(r, data) for data in documents[:-1]]
    if defect.startswith("source-"):
        key = defect.removeprefix("source-")
        changes = {"lane": "foreign", "round": 9, "head": "c" * 40,
                   "repo": "foreign/repo", "pr": 99,
                   "projection": None}
        payload = dict(source.payload)
        if key == "projection":
            payload["requested_model"] = "different-model"
        else:
            payload[key] = changes[key]
        corrupt_event(r, source.id, payload=payload)
    elif defect == "supersedes":
        corrupt_event(r, prior.id, payload=dict(prior.payload, supersedes=first.id))
    else:
        value = json.loads(documents[-2])
        if defect == "digest":
            value["settled_from"]["sha256"] = first.payload["doc_sha256"]
        elif defect == "partition":
            value["fixed_by_delta"][0]["extra"] = "Not present in the source entry"
        elif defect == "settle-root":
            from test_receipt_runner_documents import root
            value["fixed_by_delta"][0]["settle"]["root"] = root(
                other["file"], other["line"], other["description"])
        else:
            value["fixed_by_delta"][0]["settle"]["raised_head"] = "c" * 40
        replace_runner_document(r, prior, value)
        documents[-1] = json.dumps(dict(json.loads(documents[-1]),
            prior_receipt={"sha256": hashlib.sha256(json.dumps(value).encode()).hexdigest()})).encode()
    before = events(r)
    if publication == "native":
        refused(r, name, documents[-1])
    else:
        directory = store(r, [document(r, lane="aaa"), documents[-1]])
        code, _, err = invoke(r, directory)
        assert code == 2 and err.startswith(name + ":"), err
    assert events(r) == before, "ancestry refusal appended evidence"


@pytest.mark.parametrize("defect", ["missing", "duplicate", "future", "foreign-item"])
@pytest.mark.parametrize("publication", ["native", "import"])
def test_bridge_source_must_be_unique_earlier_item_evidence(ledger_rig, publication, defect):
    from test_ledger_records import corrupt_event
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    first, source = [write(r, data) for data in documents[:2]]
    other = write(r, document(r, lane="other")) if defect == "duplicate" else None
    prior = write(r, documents[-2])
    if defect == "duplicate":
        corrupt_event(r, other.id, payload=dict(other.payload,
                                               doc_sha256=source.payload["doc_sha256"]))
    elif defect == "future":
        # The carried graph has a forward edge to its own settled successor.
        findings = [dict(f, carried_from=prior.id) for f in source.payload["findings"]]
        corrupt_event(r, source.id, payload=dict(source.payload, findings=findings))
    else:
        if defect == "foreign-item":
            from ledger import open_ledger
            from ledger.receipts import write_receipt
            foreign = "it-foreign"
            r.append("item.created", {"type": "ticket", "title": "Foreign item"}, item=foreign)
            r.append("item.linked", {"rel": "pr", "target": "https://github.com/foreign/repo/pull/99"},
                     item=foreign)
            fields = {k: v for k, v in source.payload.items() if k != "doc_sha256"}
            fields.update(repo="foreign/repo", pr=99, lane="foreign", round=1)
            fields.pop("prior_receipt")
            fields["findings"] = [dict(id=f["id"], cell=f["cell"]) for f in fields["findings"]]
            with open_ledger(r.db, create=False) as lg:
                write_receipt(lg, foreign, fields, documents[1])
        corrupt_event(r, source.id, kind="review.note")
    before = events(r)
    if publication == "native":
        refused(r, "receipt_carried_root_missing", documents[-1])
    else:
        code, _, err = invoke(r, store(r, [document(r, lane="aaa"), documents[-1]]))
        assert code == 2 and err.startswith("receipt_carried_root_missing:"), err
    assert events(r) == before


@pytest.mark.parametrize("publication", ["native", "import"])
def test_fixed_witness_count_rejects_planted_duplicate_source(ledger_rig, publication):
    """S14: duplicate identities cannot be published, so plant store damage."""
    from test_ledger_records import replace_runner_document
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    _, source, prior = [write(r, data) for data in documents[:-1]]
    source_doc = json.loads(documents[1])
    source_doc["blocks_carried"] *= 2
    source_doc["cells"]["block"] = source_doc["open_bugs"] = 2
    replace_runner_document(r, source, source_doc)
    prior_doc = json.loads(documents[-2])
    prior_doc["fixed_by_delta"] *= 2
    prior_doc["settled_from"]["sha256"] = hashlib.sha256(json.dumps(source_doc).encode()).hexdigest()
    replace_runner_document(r, prior, prior_doc)
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = hashlib.sha256(json.dumps(prior_doc).encode()).hexdigest()
    data = json.dumps(current).encode()
    before = events(r)
    if publication == "native":
        with pytest.raises(Refusal) as exc:
            write(r, data)
        assert exc.value.name == "receipt_carried_root_missing", exc.value.line()
        assert exc.value.detail == "fixed root must have exactly one witness"
    else:
        code, _, err = invoke(r, store(r, [document(r, lane="aaa"), data]))
        assert code == 2 and err == (
            "receipt_carried_root_missing: fixed root must have exactly one witness\n"), err
    assert events(r) == before, "ambiguous fixed witness appended evidence"


@pytest.mark.parametrize("publication", ["native", "import"])
def test_fixed_witness_count_rejects_zero_without_searching_old_roots(ledger_rig, publication):
    from test_receipt_import import events, invoke, store
    from test_receipt_runner_documents import cells, root
    r = ledger_rig
    documents = settled_documents(r)
    first = json.loads(documents[0])
    old = dict(first["findings"][0], file="older.py", description="An older distinct root")
    first["findings"].append(old)
    first["cells"]["block"] = first["open_bugs"] = 2
    documents[0] = json.dumps(first).encode()
    source = json.loads(documents[1])
    source["prior_receipt"]["sha256"] = hashlib.sha256(documents[0]).hexdigest()
    documents[1] = json.dumps(source).encode()
    prior = json.loads(documents[2])
    prior["prior_receipt"]["sha256"] = hashlib.sha256(documents[0]).hexdigest()
    prior["settled_from"]["sha256"] = hashlib.sha256(documents[1]).hexdigest()
    documents[2] = json.dumps(prior).encode()
    current = json.loads(documents[3])
    current["prior_receipt"]["sha256"] = hashlib.sha256(documents[2]).hexdigest()
    current["findings"] = [dict(old, residual_of=root(old["file"], old["line"], old["description"]),
                                residual_root=root(old["file"], old["line"], old["description"]))]
    current["cells"] = cells(block=1)
    documents[3] = json.dumps(current).encode()
    for data in documents[:-1]:
        write(r, data)
    before = events(r)
    if publication == "native":
        with pytest.raises(Refusal) as exc:
            write(r, documents[-1])
        assert (exc.value.name, exc.value.detail) == (
            "receipt_carried_root_missing", "fixed root must have exactly one witness")
    else:
        code, _, err = invoke(r, store(r, [document(r, lane="aaa"), documents[-1]]))
        assert code == 2 and err == (
            "receipt_carried_root_missing: fixed root must have exactly one witness\n"), err
    assert events(r) == before


@pytest.mark.parametrize("publication", ["native", "import"])
def test_two_fixed_entries_on_one_root_with_distinct_toolkit_ids_are_valid(ledger_rig, publication):
    from test_receipt_import import events, invoke, store
    from test_receipt_runner_documents import root
    from test_settlement import settled
    r = ledger_rig
    documents = settled_documents(r)
    source = json.loads(documents[1])
    bug = source["blocks_carried"][0]
    full_root = root(bug["file"], bug["line"], bug["description"])
    source["blocks_carried"].append(dict(bug, line=11, description="Another carried location",
                                         residual_root=full_root))
    source["cells"]["block"] = source["open_bugs"] = 2
    documents[1] = json.dumps(source).encode()
    prior = settled(source)
    prior["settled_from"]["sha256"] = hashlib.sha256(documents[1]).hexdigest()
    documents[2] = json.dumps(prior).encode()
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = hashlib.sha256(documents[2]).hexdigest()
    documents[-1] = json.dumps(current).encode()
    if publication == "native":
        written = [accepted(write, r, data) for data in documents]
    else:
        code, out, err = invoke(r, store(r, documents), heads=[r.subject.head, "b" * 40])
        assert code == 0 and "written=4" in out, err
        written = [e for e in events(r) if e.kind == "review.receipt"]
    first, source_event, prior_event, current_event = written
    assert len(source_event.payload["findings"]) == 2
    assert {f["carried_from"] for f in source_event.payload["findings"]} == {first.id}
    assert current_event.payload["prior_receipt"] == prior_event.id
    assert current_event.payload["findings"][0]["carried_from"] == source_event.id
    assert current_event.payload["open_bugs"] == 1 and prior_event.payload["open_bugs"] == 0
    for event, data in zip(written, documents):
        assert_inline(r, event, data)



@pytest.mark.parametrize("publication", ["native", "import"])
def test_crossed_identity_and_root_is_not_one_fixed_witness(ledger_rig, publication):
    """A settlement of two roots must not bind a re-raise that names one id and the other root."""
    from test_receipt_import import events, invoke, store
    from test_receipt_runner_documents import cells, entry, root
    from test_settlement import settled
    r = ledger_rig
    origin = entry("Synthetic bound check", "block", path="sample.py", line=10, evidence="probed")
    other = entry("Other fixed block", "block", path="other.py", line=20, evidence="probed")
    first = document(r, reviewed_head="b" * 40, findings=[origin, other],
                     cells=cells(block=2), open_bugs=2)
    source = document(r, round=2, prior_receipt={"sha256": hashlib.sha256(first).hexdigest()},
                      blocks_carried=[origin, other], reconcile_base="b" * 40,
                      cells=cells(block=2), open_bugs=2)
    prior = settled(json.loads(source))
    prior["settled_from"]["sha256"] = hashlib.sha256(source).hexdigest()
    prior_data = json.dumps(prior).encode()
    for data in (first, source, prior_data):
        write(r, data)
    crossed = dict(file="moved.py", line=19, description="Synthetic regression", cell="block",
                   reach="lane", breaks="gate", evidence="probed",
                   residual_of=root(origin["file"], origin["line"], origin["description"]),
                   residual_root=root(other["file"], other["line"], other["description"]))
    data = document(r, round=3, prior_receipt={"sha256": hashlib.sha256(prior_data).hexdigest()},
                    findings=[crossed], cells=cells(block=1), open_bugs=1)
    before = events(r)
    expected = "receipt_carried_root_missing: fixed root must have exactly one witness"
    if publication == "native":
        with pytest.raises(Refusal) as exc:
            write(r, data)
        assert exc.value.line() == expected
    else:
        code, _, err = invoke(r, store(r, [data]), heads=[r.subject.head])
        assert (code, err) == (2, expected + "\n"), err
    assert events(r) == before, "crossed witness refusal appended evidence"


def publication_refusal(r, publication, data, expected):
    """The whole public diagnostic, and no document or receipt append."""
    from test_receipt_import import events, invoke, store
    before = events(r)
    if publication == "native":
        with pytest.raises(Refusal) as exc:
            write(r, data)
        assert exc.value.line() == expected
    else:
        code, _, err = invoke(r, store(r, [document(r, lane="aaa"), data]))
        assert (code, err) == (2, expected + "\n")
    assert events(r) == before, "refusal appended evidence"


@pytest.mark.parametrize("publication", ["native", "import"])
def test_withdrawn_origin_waiver_does_not_approve_a_bridge(ledger_rig, publication):
    from review_gate.records import waiver_grant_id
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    if publication == "native":
        written = [write(r, data) for data in documents]
    else:
        code, _, err = invoke(r, store(r, documents), heads=[r.subject.head, "b" * 40])
        assert code == 0, err
        written = [e for e in events(r) if e.kind == "review.receipt"]
    write(r, document(r, lane="claude", served_model="claude-opus-x"))
    origin = written[0].payload["findings"][0]["id"]
    grant = waiver_grant_id(r.subject.repo, r.subject.number, origin)
    r.grant(grant)
    r.grant(grant, label="withdrawn")
    with pytest.raises(Refusal) as exc:
        r.port.open_bugs(r.subject, ITEM)
    assert exc.value.name == "open_bug_unwaived" and exc.value.detail.startswith(origin + ":")


@pytest.mark.parametrize("publication", ["native", "import"])
def test_active_broken_root_cannot_rescue_from_unrelated_settlement(ledger_rig, publication):
    from test_ledger_records import corrupt_event
    from test_receipt_runner_documents import cells
    r = ledger_rig
    documents = settled_documents(r)
    current = [write(r, data) for data in documents][-1]
    findings = [dict(f, carried_from=999999) for f in current.payload["findings"]]
    corrupt_event(r, current.id, payload=dict(current.payload, findings=findings))
    data = document(r, round=4, prior_receipt={"sha256": current.payload["doc_sha256"]},
                    blocks_carried=json.loads(documents[-1])["findings"],
                    cells=cells(block=1), open_bugs=1)
    publication_refusal(r, publication, data,
                        "receipt_carried_root_missing: " + findings[0]["id"])


@pytest.mark.parametrize("publication", ["native", "import"])
def test_same_pr_source_on_foreign_item_is_not_evidence(ledger_rig, publication):
    """Plant item-only damage: repo, PR, bytes and all links stay unchanged."""
    import sqlite3
    from test_ledger_records import corrupt_event
    r = ledger_rig
    documents = settled_documents(r)
    _, source, _ = [write(r, data) for data in documents[:-1]]
    r.append("item.created", {"type": "ticket", "title": "Foreign item"}, item="it-foreign")
    # Use the existing damage helper to remove append-only triggers first.
    corrupt_event(r, source.id, payload=source.payload)
    with sqlite3.connect(r.db) as conn:
        conn.execute("UPDATE events SET item_id=? WHERE id=?", ("it-foreign", source.id))
    publication_refusal(r, publication, documents[-1],
        "receipt_carried_root_missing: document digest must resolve exactly once on this item")


@pytest.mark.parametrize("publication", ["native", "import"])
def test_missing_canonical_prior_never_infers_an_older_root(ledger_rig, publication):
    r = ledger_rig
    documents = settled_documents(r)
    for data in documents[:-1]:
        write(r, data)
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = "f" * 64
    publication_refusal(r, publication, json.dumps(current).encode(),
        "receipt_prior_mismatch: document digest must resolve exactly once on this item")


@pytest.mark.parametrize("publication", ["native", "import"])
@pytest.mark.parametrize("form,name", [
    ("group", "receipt_settlement_group_unsupported"),
    ("reparse-source", "receipt_reparse_unsupported"),
    ("reparse-prior", "receipt_reparse_unsupported"),
])
def test_bridge_rejects_unsupported_selected_chain_forms(ledger_rig, publication, form, name):
    from test_ledger_records import replace_runner_document
    r = ledger_rig
    documents = settled_documents(r)
    _, source, prior = [write(r, data) for data in documents[:-1]]
    source_doc, prior_doc = json.loads(documents[1]), json.loads(documents[-2])
    if form == "group":
        prior_doc["fixed_by_delta"][0]["settle"]["group"] = "unsupported"
    elif form == "reparse-source":
        source_doc["reparsed_from"] = {"sha256": "f" * 64}
        replace_runner_document(r, source, source_doc)
        prior_doc["settled_from"]["sha256"] = hashlib.sha256(json.dumps(source_doc).encode()).hexdigest()
    else:
        prior_doc["reparsed_from"] = {"sha256": "f" * 64}
    replace_runner_document(r, prior, prior_doc)
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = hashlib.sha256(json.dumps(prior_doc).encode()).hexdigest()
    target = source if form == "reparse-source" else prior
    publication_refusal(r, publication, json.dumps(current).encode(),
                        f"{name}: {target.id} " + ("group" if form == "group" else "reparse"))


@pytest.mark.parametrize("publication", ["native", "import"])
def test_source_with_fixed_entries_refuses_chained_settlement_on_clean_store(ledger_rig, publication):
    """S34 reaches the fixed_by_delta half through real writer publication."""
    from test_settlement import settled
    r = ledger_rig
    documents = settled_documents(r)
    source_doc = json.loads(documents[1])
    source_doc["fixed_by_delta"] = [json.loads(documents[2])["fixed_by_delta"][0]]
    documents[1] = json.dumps(source_doc).encode()
    prior_doc = settled(source_doc)
    prior_doc["settled_from"]["sha256"] = hashlib.sha256(documents[1]).hexdigest()
    documents[2] = json.dumps(prior_doc).encode()
    _, _, prior = [write(r, data) for data in documents[:-1]]
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = hashlib.sha256(documents[2]).hexdigest()
    publication_refusal(r, publication, json.dumps(current).encode(),
                        f"receipt_settlement_invalid: {prior.id} chained")


@pytest.mark.parametrize("publication", ["native", "import"])
def test_second_settlement_refuses_at_sibling_grammar(ledger_rig, publication):
    r = ledger_rig
    documents = settled_documents(r)
    _, _, prior = [write(r, data) for data in documents[:-1]]
    second_doc = dict(json.loads(documents[2]),
                      settled_from={"sha256": prior.payload["doc_sha256"]})
    second_data = json.dumps(second_doc).encode()
    second = write(r, second_data)
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = hashlib.sha256(second_data).hexdigest()
    publication_refusal(r, publication, json.dumps(current).encode(),
                        f"receipt_sibling_chain_invalid: {second.id} grammar")


@pytest.mark.parametrize("publication", ["native", "import"])
def test_bridge_reader_hardening_uses_exact_origin_child(ledger_rig, publication):
    from test_receipt_import import events, invoke, store
    from test_receipt_runner_documents import follow_ups
    from test_settlement import settled
    r = ledger_rig
    documents = settled_documents(r)
    first_doc = json.loads(documents[0])
    harden = dict(first_doc["findings"][0], cell="harden", breaks="avail", line=20,
                  description="Independent hardening root")
    first_doc["findings"].append(harden)
    first_doc["cells"]["harden"] = 1
    documents[0] = json.dumps(first_doc).encode()
    source_doc = json.loads(documents[1])
    source_doc["prior_receipt"]["sha256"] = hashlib.sha256(documents[0]).hexdigest()
    source_doc["hardened_carried"] = [harden]
    documents[1] = json.dumps(source_doc).encode()
    prior_doc = settled(source_doc)
    prior_doc["resolved_carried"] = []
    prior_doc["settled_from"]["sha256"] = hashlib.sha256(documents[1]).hexdigest()
    documents[2] = json.dumps(prior_doc).encode()
    current = json.loads(documents[-1])
    current["prior_receipt"]["sha256"] = hashlib.sha256(documents[2]).hexdigest()
    current["hardened_carried"] = prior_doc["hardened_carried"]
    current["cells"]["harden"] = 0
    documents[-1] = json.dumps(current).encode()
    if publication == "native":
        written = [accepted(write, r, data) for data in documents]
    else:
        code, _, err = invoke(r, store(r, documents), heads=[r.subject.head, "b" * 40])
        assert code == 0, err
        written = [e for e in events(r) if e.kind == "review.receipt"]
    write(r, document(r, lane="claude", served_model="claude-opus-x"))
    origin = written[0].payload["findings"][1]["id"]
    assert written[-1].payload["findings"][0]["carried_from"] == written[-3].id
    with pytest.raises(Refusal) as exc:
        r.port.hardening(r.subject, ITEM)
    assert exc.value.name == "hardening_missing"
    assert follow_ups(r, origin) == [(origin, [written[-2].id, written[0].id])]
    for event, data in zip(written, documents):
        assert_inline(r, event, data)


@pytest.mark.parametrize("field,value", [("repo", "foreign/repo"), ("pr", 99)])
def test_planted_foreign_source_reaches_slot_identity_guard(ledger_rig, field, value):
    """Plant store damage and bypass the two earlier indexes, not the slot guard."""
    from dataclasses import replace
    from receipt_policy import derive_document, VerifiedHistory
    from review_gate.receipt_writer import resolve_carried_sources
    from test_ledger_records import corrupt_event
    r = ledger_rig
    documents = settled_documents(r)
    first, source, prior = [write(r, data) for data in documents[:-1]]
    foreign = replace(source, payload=dict(source.payload, **{field: value}))
    corrupt_event(r, source.id, payload=foreign.payload)
    history = [first, foreign, prior]
    context = VerifiedHistory(history, dict(zip((e.id for e in history), documents[:-1])))
    # Simulate damage past item/PR history admission and digest indexing.
    context.digests[(prior.payload["repo"], prior.payload["pr"], source.payload["doc_sha256"])] = [foreign]
    context.slots[context.slot(prior)] = [foreign, prior]
    before = all_events(r)
    with pytest.raises(Refusal) as exc:
        resolve_carried_sources(derive_document(documents[-1]), prior, history, context)
    assert exc.value.line() == "receipt_carried_root_missing: settlement source is not in the prior slot"
    assert all_events(r) == before


@pytest.mark.parametrize("publication", ["native", "import"])
def test_import_preserves_native_bridge_dependencies_and_retries(ledger_rig, publication):
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    for data in documents[:-1]:
        write(r, data)
    before = events(r)
    directory = store(r, documents)
    if publication == "native":
        from review_gate.receipt_writer import write_receipt
        result = accepted(write_receipt, documents[-1], records=r.port, store_check=r.store.check)
        assert result.appended
        retry = accepted(write_receipt, documents[-1], records=r.port, store_check=r.store.check)
        assert retry.event.id == result.event.id and retry.appended is False
    else:
        code, out, err = invoke(r, directory, heads=[r.subject.head, "b" * 40])
        assert code == 0 and "written=1" in out, err
        code, out, err = invoke(r, directory, heads=[r.subject.head, "b" * 40])
        assert code == 0 and "written=0" in out, err
    after = events(r)
    assert after[:len(before)] == before, "recorded dependency was rewritten"
    assert [e.kind for e in after[len(before):]] == ["doc.attached", "review.receipt"]


def test_concurrent_exact_writer_status_is_decided_under_lock(ledger_rig, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    from review_gate.receipt_writer import write_receipt
    r = ledger_rig
    data = document(r)
    first_read, second_read, second_admission, release = (Event() for _ in range(4))
    mutex = Lock()
    reads = admissions = 0
    original_events, original_check = r.port._events, r.store.check.check

    def check(paths):
        nonlocal admissions
        original_check(paths)
        with mutex:
            admissions += 1
            if admissions == 2:
                second_admission.set()

    def snapshot(*args, **kwargs):
        nonlocal reads
        result = original_events(*args, **kwargs)
        with mutex:
            reads += 1
            first = reads == 1
        if first:
            first_read.set()
            assert release.wait(5), "first writer was not released"
        else:
            second_read.set()
        return result

    monkeypatch.setattr(r.store.check, "check", check)
    monkeypatch.setattr(r.port, "_events", snapshot)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(write_receipt, data, records=r.port, store_check=r.store.check)
        assert first_read.wait(5), "first writer did not read"
        second = pool.submit(write_receipt, data, records=r.port, store_check=r.store.check)
        try:
            assert second_admission.wait(5), "second writer did not reach admission"
            second_read.wait(0.2)
        finally:
            release.set()
        results = [first.result(timeout=5), second.result(timeout=5)]
    assert results[0].event.id == results[1].event.id
    assert [result.appended for result in results] == [True, False]
    assert [e.kind for e in all_events(r) if e.kind in ("review.receipt", "doc.attached")] == [
        "doc.attached", "review.receipt"]


@pytest.mark.parametrize("publication", ["native", "import"])
@pytest.mark.parametrize("damage,name", [
    ("bytes", "receipt_doc_altered"), ("path", "receipt_doc_not_inline"),
    ("missing", "receipt_doc_missing"),
])
def test_bridge_ancestor_attachment_must_be_verified_inline(ledger_rig, publication, damage, name):
    import base64
    from ledger.store import open_ledger_readonly
    from test_ledger_records import corrupt_event
    r = ledger_rig
    documents = settled_documents(r)
    _, source, _ = [write(r, data) for data in documents[:-1]]
    with open_ledger_readonly(r.db) as lg:
        attachment = next(e for e in lg.events(kind="doc.attached")
                          if e.payload["sha256"] == source.payload["doc_sha256"])
    payload = dict(attachment.payload)
    if damage == "bytes":
        payload["content_b64"] = base64.b64encode(documents[1] + b"\n").decode()
    elif damage == "missing":
        payload["role"] = "other"
    else:
        from pathlib import Path
        root = Path(str(r.db) + ".documents")
        root.mkdir()
        (root / "source.json").write_bytes(documents[1])
        payload.pop("content_b64")
        payload["path"] = "source.json"
    corrupt_event(r, attachment.id, payload=payload)
    publication_refusal(r, publication, documents[-1], f"{name}: {source.id}")


@pytest.mark.parametrize("publication", ["native", "import"])
def test_only_origin_standing_waiver_approves_a_bridge(ledger_rig, publication):
    from review_gate.records import waiver_grant_id
    from test_receipt_import import events, invoke, store
    r = ledger_rig
    documents = settled_documents(r)
    if publication == "native":
        written = [write(r, data) for data in documents]
    else:
        code, _, err = invoke(r, store(r, documents), heads=[r.subject.head, "b" * 40])
        assert code == 0, err
        written = [e for e in events(r) if e.kind == "review.receipt"]
    write(r, document(r, lane="claude", served_model="claude-opus-x"))
    origin = written[0].payload["findings"][0]["id"]
    r.grant(waiver_grant_id(r.subject.repo, r.subject.number, origin))
    proof = accepted(r.port.open_bugs, r.subject, ITEM)
    assert proof[1][0][0] == origin
    assert [e[0] for e in proof[1][0][1]] == [written[-3].id, written[0].id]


@pytest.mark.parametrize("publication", ["native", "import"])
def test_two_active_nits_share_one_origin_without_fixed_witness(ledger_rig, publication):
    from test_receipt_import import events, invoke, store
    from test_receipt_runner_documents import cells, entry, moved
    r = ledger_rig
    nit = entry("Synthetic nit origin", "nit", line=40)
    first_data = document(r, findings=[nit], cells=cells(nit=1))
    second_data = document(r, round=2,
        prior_receipt={"sha256": hashlib.sha256(first_data).hexdigest()},
        nits_carried=[moved(nit, "nit", 41), moved(nit, "nit", 42)])
    third_data = document(r, round=3,
        prior_receipt={"sha256": hashlib.sha256(second_data).hexdigest()},
        nits_carried=[moved(nit, "nit", 43)])
    documents = [first_data, second_data, third_data]
    if publication == "native":
        written = [accepted(write, r, data) for data in documents]
    else:
        code, _, err = invoke(r, store(r, documents))
        assert code == 0, err
        written = [e for e in events(r) if e.kind == "review.receipt"]
    first, second, third = written
    assert len(second.payload["findings"]) == 2
    assert third.payload["findings"][0]["cell"] == "nit"
    assert third.payload["findings"][0]["carried_from"] == second.id
    assert third.payload["open_bugs"] == 0
    from review_gate.carried_root import carried_origin
    origin, history = carried_origin(third.payload["findings"][0], written)
    assert origin == first.payload["findings"][0]["id"]
    assert [e.id for e in history] == [second.id, first.id]
    for event, data in zip(written, documents):
        assert_inline(r, event, data)

@pytest.mark.parametrize("publication", ["native", "import"])
def test_planted_forward_carry_reaches_nondecreasing_walk_cache(ledger_rig, publication):
    """S26: a planted forward edge reaches bind only through the walk cache.

    Three rounds of one carried block are written normally. The middle receipt's
    stored carried_from is then pointed at the third, and the third's carried_from
    is removed. A new carried publication whose prior is that middle receipt fills
    the unbounded walk cache with the forward edge; bind reuses the cache and must
    refuse before appending.
    """
    from test_ledger_records import corrupt_event
    from test_receipt_import import events, invoke, store
    from test_receipt_runner_documents import cells, entry, moved
    r = ledger_rig
    bug = entry("Walk cache block", "block")
    first_data = document(r, findings=[bug], cells=cells(block=1), open_bugs=1)
    second_data = document(r, round=2,
                           prior_receipt={"sha256": hashlib.sha256(first_data).hexdigest()},
                           blocks_carried=[moved(bug, "block", 2)], cells=cells(block=1), open_bugs=1)
    third_data = document(r, round=3,
                          prior_receipt={"sha256": hashlib.sha256(second_data).hexdigest()},
                          blocks_carried=[moved(bug, "block", 3)], cells=cells(block=1), open_bugs=1)
    first, second, third = [write(r, data) for data in (first_data, second_data, third_data)]
    assert second.payload["findings"][0]["carried_from"] == first.id
    assert third.payload["findings"][0]["carried_from"] == second.id
    middle = dict(second.payload)
    middle["findings"] = [dict(finding, carried_from=third.id) for finding in middle["findings"]]
    corrupt_event(r, second.id, payload=middle)
    tail = dict(third.payload)
    tail["findings"] = [{key: value for key, value in finding.items() if key != "carried_from"}
                        for finding in tail["findings"]]
    corrupt_event(r, third.id, payload=tail)
    data = document(r, round=3, reviewed_head="c" * 40,
                    prior_receipt={"sha256": second.payload["doc_sha256"]},
                    blocks_carried=[moved(bug, "block", 4)], cells=cells(block=1), open_bugs=1)
    before = events(r)
    expected = "receipt_carried_root_missing: nondecreasing receipt dependency"
    if publication == "native":
        with pytest.raises(Refusal) as exc:
            write(r, data)
        assert exc.value.line() == expected
    else:
        code, _, err = invoke(r, store(r, [data]), heads=["c" * 40])
        assert (code, err) == (2, expected + "\n")
    assert events(r) == before, "walk-cache refusal appended evidence"
