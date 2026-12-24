"""The filled port decides only on real ledger events and verified documents."""
from __future__ import annotations

from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from rig import ITEM, oid
from ledger_rig import document_id
from review_gate.records import merge_key, waiver_grant_id, exception_grant_id, review_round_grant_id
from review_gate.refusal import Refusal


def refused(name, call, *args):
    with pytest.raises(Refusal) as exc:
        call(*args)
    assert exc.value.name == name, exc.value.line()


def test_real_merge_records_intent_done_then_closes(ledger_rig):
    r = ledger_rig
    r.documented_receipt()
    r.documented_receipt("claude")
    result = r.run()
    assert result.code == 0, result.err
    from ledger import open_ledger
    with open_ledger(r.db, create=False) as lg:
        records = [e for e in lg.events() if e.kind.startswith("review.merge-")]
        assert [e.kind for e in records] == ["review.merge-intent", "review.merge-done"]
        assert set(records[1].payload) == {"key", "pr", "head"}
        assert lg.item(ITEM)["status"] == "closed"
    assert len(r.merge_calls()) == 1


def test_paths_open_nothing_and_missing_database_stays_missing(ledger_rig, monkeypatch):
    r = ledger_rig
    from ledger import resolve_db_path
    from ledger.verbs.doc import document_root
    from review_gate.ledger_records import LedgerRecords
    path = r.db.parent / "missing.db"
    p = LedgerRecords(str(path), plugin_check=r.plugin_check)
    paths = p.database_paths()
    assert paths.database == str(resolve_db_path(path))
    assert paths.documents == document_root(resolve_db_path(path)).path
    assert not path.exists(), "database_paths created the database before admission"
    r.port = p
    result = r.run()
    assert result.reason == "receipt_store_database_missing", result.err
    assert not path.exists(), "stage 1 created a missing database"
    assert r.fake.calls() == []


def test_relative_database_refuses_before_resolution(ledger_rig):
    from review_gate.ledger_records import LedgerRecords
    refused("ledger_db_relative", LedgerRecords("ledger.db").database_paths)


def test_pr_item_missing_ambiguous_and_current_parent(ledger_rig):
    r = ledger_rig
    from ledger import open_ledger
    missing = replace(r.subject, number=8, url=r.repo.url.replace("/7", "/8"))
    refused("pr_item_missing", r.port.item, missing)
    r.append("item.created", {"type": "ticket", "title": "Parent"}, item="it-parent")
    r.append("item.linked", {"rel": "child-of", "target": "it-parent"})
    assert r.port.item(replace(r.subject, items=("it-parent",))) == ITEM
    r.append("item.created", {"type": "ticket", "title": "Other"}, item="it-other")
    r.append("item.linked", {"rel": "child-of", "target": "it-other", "moved_from": "it-parent"})
    refused("pr_item_not_in_items", r.port.item, replace(r.subject, items=("it-parent",)))
    refused("close_item_missing", r.port.item, replace(r.subject, items=("it-missing",)))
    r.append("item.linked", {"rel": "pr", "target": "OCTO/WIDGET#7"}, item="it-other")
    refused("pr_item_ambiguous", r.port.item, r.subject)


@pytest.mark.parametrize("field,value", [("head", oid("other")), ("repo", "other/widget"), ("pr", 8)])
def test_receipts_bind_repo_number_head(ledger_rig, field, value):
    r = ledger_rig
    if field != "head":
        target = f"https://github.com/{value if field == 'repo' else r.repo.slug}/pull/{value if field == 'pr' else 7}"
        r.append("item.linked", {"rel": "pr", "target": target})
    r.pair(**{field: value})
    refused("receipts_missing", r.port.receipts, r.subject, ITEM)


def test_files_digest_is_not_waivable(ledger_rig):
    r = ledger_rig
    r.pair(changed_files_sha256="f" * 64)
    refused("receipt_files_mismatch", r.port.receipts, r.subject, ITEM)


def test_two_distinct_lanes_required(ledger_rig):
    r = ledger_rig
    first = r.receipt()
    r.receipt(round_=2, prior_receipt=first.id)
    refused("receipts_insufficient", r.port.receipts, r.subject, ITEM)


@pytest.mark.parametrize("verdict", ["crashed", "unparseable"])
def test_latest_lane_round_never_falls_back(ledger_rig, verdict):
    r = ledger_rig
    first, _ = r.pair()
    r.receipt(round_=2, prior_receipt=first.id, verdict=verdict)
    refused("receipts_insufficient", r.port.receipts, r.subject, ITEM)


def test_changes_requested_empty_is_contradictory(ledger_rig):
    r = ledger_rig
    r.pair(verdict="changes_requested")
    refused("receipt_changes_requested_empty", r.port.receipts, r.subject, ITEM)


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
@pytest.mark.parametrize("earlier", [
    {"verdict": "changes_requested"},
    {"changed_files_sha256": "f" * 64},
], ids=["empty-request", "wrong-files"])
def test_later_round_approval_replaces_decision_only_failure(ledger_rig, stage, earlier):
    r = ledger_rig
    first = r.receipt(**earlier)
    latest = r.documented_receipt(round_=2, prior_receipt=first.id)
    other = r.documented_receipt("claude")
    answer = getattr(r.port, stage)(r.subject, ITEM)
    assert {identity[0] for identity in answer[0]} == {latest.id, other.id}


def test_family_is_derived_not_trusted(ledger_rig):
    r = ledger_rig
    r.receipt(family="anthropic")
    r.receipt("claude")
    refused("receipt_family_mismatch", r.port.receipts, r.subject, ITEM)


def test_second_family_exception_is_head_bound(ledger_rig):
    r = ledger_rig
    r.receipt("one")
    r.receipt("two")
    (r.db.parent / "config.json").write_text('{"review_second_family":"anthropic"}')
    r.grant(exception_grant_id(r.subject.repo, 7, oid("old")))
    refused("second_family_missing", r.port.receipts, r.subject, ITEM)
    election = r.grant(exception_grant_id(r.subject.repo, 7, r.subject.head))
    assert str(election) in repr(r.port.receipts(r.subject, ITEM))


@pytest.mark.parametrize("text", ['{', '[]', '{"review_second_family":"unknown"}', '{"review_second_family":null}'])
def test_bad_second_family_config_refuses(ledger_rig, text):
    r = ledger_rig
    r.pair()
    (r.db.parent / "config.json").write_text(text)
    refused("second_family_config_invalid", r.port.receipts, r.subject, ITEM)


def test_second_family_config_symlink_refuses(ledger_rig):
    r = ledger_rig
    r.pair()
    target = r.db.parent / "target.json"
    target.write_text('{}')
    (r.db.parent / "config.json").symlink_to(target)
    refused("second_family_config_unreadable", r.port.receipts, r.subject, ITEM)


def test_each_block_needs_its_own_waiver(ledger_rig):
    r = ledger_rig
    r.receipt(findings=[{"id": "f.py:1#x", "cell": "block"}, {"id": "f.py:2#y", "cell": "block"}])
    r.receipt("claude")
    r.grant(waiver_grant_id(r.subject.repo, 7, "f.py:1#x"))
    refused("open_bug_unwaived", r.port.open_bugs, r.subject, ITEM)
    r.grant(waiver_grant_id(r.subject.repo, 7, "f.py:2#y"))
    assert r.port.open_bugs(r.subject, ITEM)


def first_raised(r, *findings, **changes):
    """A round 1 receipt holding ``findings``, through review-gate's own writer."""
    from test_receipt_runner_documents import first_round
    return first_round(r, list(findings), **changes)


def carried_blocks(r, first, *findings):
    """Round 2 of the same lane, carrying ``findings`` as open blocks."""
    from test_receipt_runner_documents import cells, second_round
    from test_receipt_writer import write
    count = len(findings)
    return write(r, second_round(r, first, blocks_carried=list(findings),
                                 cells=cells(block=count), open_bugs=count))


def block_ids(event):
    return [finding["id"] for finding in event.payload["findings"]]


def waive(r, *finding_ids):
    """A standing waiver for each id, read back so a refusal is never a missing grant."""
    for finding_id in finding_ids:
        grant_id = waiver_grant_id(r.subject.repo, r.subject.number, finding_id)
        r.grant(grant_id)
        assert r.port.standing(grant_id).status == "STANDING"


def spy_on_lookups(r, monkeypatch):
    """Every grant id the port is asked for from here on; the real answers still stand."""
    asked, standing = [], r.port.standing

    def spy(grant_id):
        asked.append(grant_id)
        return standing(grant_id)

    monkeypatch.setattr(r.port, "standing", spy)
    return asked


def refused_unlocated(r, *named):
    with pytest.raises(Refusal) as exc:
        r.port.open_bugs(r.subject, ITEM)
    assert exc.value.name == "open_bug_unlocated", exc.value.line()
    for text in (*named, "cannot be waived", "owner's disposition"):
        assert text in exc.value.detail, exc.value.line()


@pytest.mark.parametrize("path,line,prefix", [
    (None, None, "/unlocated:1#"),
    ("src/app.py", None, "/unlocated/src/app.py:1#"),
    ("/unlocated/a.py", 7, "/unlocated/a.py:7#"),
], ids=["no-location", "file-only", "reserved-path"])
def test_unlocated_block_is_not_waivable(ledger_rig, monkeypatch, path, line, prefix):
    from test_receipt_runner_documents import entry
    r = ledger_rig
    event = first_raised(r, entry("Nowhere in particular", "block", path=path, line=line))
    r.documented_receipt("claude")
    (ident,) = block_ids(event)
    assert ident.startswith(prefix)
    waive(r, ident)
    asked = spy_on_lookups(r, monkeypatch)
    refused_unlocated(r, ident)
    assert asked == [], "an unlocated block reached a waiver lookup"


@pytest.mark.parametrize("path", [None, "f.py"], ids=["no-location", "file-only"])
def test_unlocated_current_block_cannot_reuse_located_origin_waiver(ledger_rig, monkeypatch, path):
    from test_receipt_runner_documents import entry, root
    r = ledger_rig
    bug = entry("Lost its line", "block", line=3)
    first = first_raised(r, bug)
    second = carried_blocks(r, first, dict(bug, file=path, line=None,
                                           residual_root=root("f.py", 3, "Lost its line")))
    r.documented_receipt("claude")
    (origin,), (current,) = block_ids(first), block_ids(second)
    assert origin.startswith("f.py:3#") and current.startswith("/unlocated")
    waive(r, origin)
    asked = spy_on_lookups(r, monkeypatch)
    refused_unlocated(r, current)
    assert asked == [], "an unlocated block reached its origin's waiver"


@pytest.mark.parametrize("path,origin_path", [(None, "/unlocated"), ("f.py", "/unlocated/f.py")],
                         ids=["no-location", "file-only"])
def test_located_current_block_cannot_use_unlocated_origin_waiver(ledger_rig, monkeypatch, path, origin_path):
    from test_receipt_runner_documents import entry, root
    r = ledger_rig
    bug = entry("Found its line", "block", path=path, line=None)
    first = first_raised(r, bug)
    second = carried_blocks(r, first, dict(bug, file="f.py", line=3,
                                           residual_root=root(origin_path, 1, "Found its line")))
    r.documented_receipt("claude")
    (origin,), (current,) = block_ids(first), block_ids(second)
    assert origin.startswith(f"{origin_path}:1#") and current.startswith("f.py:3#")
    waive(r, origin, current)
    asked = spy_on_lookups(r, monkeypatch)
    refused_unlocated(r, current, origin)
    assert asked == [], "an unlocated origin reached a waiver lookup"


@pytest.mark.parametrize("waived", [False, True], ids=["unwaived", "waived"])
@pytest.mark.parametrize("across_lanes", [False, True], ids=["one-receipt", "across-lanes"])
@pytest.mark.parametrize("located_first", [True, False], ids=["located-first", "unlocated-first"])
def test_unlocated_block_precedes_all_waiver_lookups(ledger_rig, monkeypatch, located_first, across_lanes, waived):
    from test_receipt_runner_documents import entry
    r = ledger_rig
    located = entry("Here", "block", line=3)
    unlocated = entry("Nowhere", "block", path=None, line=None)
    pair = [located, unlocated] if located_first else [unlocated, located]
    if across_lanes:
        events = [first_raised(r, pair[0]),
                  first_raised(r, pair[1], lane="claude", served_model="claude-opus-x")]
    else:
        events = [first_raised(r, *pair)]
        r.documented_receipt("claude")
    found = [ident for event in events for ident in block_ids(event)]
    assert [ident.startswith("/unlocated:") for ident in found] == [not located_first, located_first]
    if waived:
        waive(r, *found)
    asked = spy_on_lookups(r, monkeypatch)
    refused_unlocated(r, found[1 if located_first else 0])
    assert asked == [], "a waiver was looked up before every block was judged"


def test_unlocated_origin_precedes_all_waiver_lookups(ledger_rig, monkeypatch):
    from test_receipt_runner_documents import entry, root
    r = ledger_rig
    here, nowhere = entry("Here", "block", line=3), entry("Nowhere", "block", path=None, line=None)
    first = first_raised(r, here, nowhere)
    second = carried_blocks(r, first, dict(here, residual_root=root("f.py", 3, "Here")),
                            dict(nowhere, file="g.py", line=4, residual_root=root("/unlocated", 1, "Nowhere")))
    r.documented_receipt("claude")
    assert [ident.partition("#")[0] for ident in block_ids(second)] == ["f.py:3", "g.py:4"]
    asked = spy_on_lookups(r, monkeypatch)
    refused_unlocated(r, block_ids(second)[1], block_ids(first)[1])
    assert asked == [], "a waiver was looked up before every origin was judged"


def test_located_blocks_keep_independent_origin_waivers(ledger_rig):
    from test_receipt_runner_documents import entry, moved
    r = ledger_rig
    bugs = [entry("First bug", "block", line=3), entry("Second bug", "block", path="g.py", line=5)]
    first = first_raised(r, *bugs)
    second = carried_blocks(r, first, moved(bugs[0], "block", 13), moved(bugs[1], "block", 15))
    r.documented_receipt("claude")
    origins = block_ids(first)
    assert not set(origins) & set(block_ids(second)), "the carried copies must have moved"
    waive(r, origins[0])
    with pytest.raises(Refusal) as exc:
        r.port.open_bugs(r.subject, ITEM)
    assert exc.value.name == "open_bug_unwaived", exc.value.line()
    assert exc.value.detail.startswith(origins[1] + ":"), exc.value.line()
    waive(r, origins[1])
    proofs = r.port.open_bugs(r.subject, ITEM)[1]
    assert [(origin, [identity[0] for identity in history], proof.grant_id)
            for origin, history, proof in proofs] == [
        (origin, [first.id], waiver_grant_id(r.subject.repo, r.subject.number, origin)) for origin in origins]


@pytest.mark.parametrize("path", [
    "/unlocated-extra.py", "/unlocatedness/a.py", "/Unlocated/a.py", "unlocated/a.py", "src/unlocated/a.py"])
def test_unlocated_prefix_neighbors_remain_waivable(ledger_rig, path):
    from test_receipt_runner_documents import entry
    r = ledger_rig
    event = first_raised(r, entry("An ordinary path", "block", path=path, line=3))
    r.documented_receipt("claude")
    (ident,) = block_ids(event)
    assert ident.startswith(f"{path}:3#")
    refused("open_bug_unwaived", r.port.open_bugs, r.subject, ITEM)
    waive(r, ident)
    assert [origin for origin, _, _ in r.port.open_bugs(r.subject, ITEM)[1]] == [ident]


@pytest.mark.parametrize("path", [None, "src/app.py"], ids=["no-location", "file-only"])
def test_unlocated_nit_is_not_an_open_bug(ledger_rig, monkeypatch, path):
    from test_receipt_runner_documents import entry
    r = ledger_rig
    event = first_raised(r, entry("Tidy somewhere", "nit", path=path, line=None))
    r.documented_receipt("claude")
    (finding,) = event.payload["findings"]
    assert finding["cell"] == "nit" and finding["id"].startswith("/unlocated")
    asked = spy_on_lookups(r, monkeypatch)
    assert r.port.open_bugs(r.subject, ITEM)[1] == ()
    assert asked == []


@pytest.mark.parametrize("cell", ["block", "harden"])
def test_carried_root_is_exact(ledger_rig, cell):
    r = ledger_rig
    first = r.documented_receipt(findings=[{"id": "f.py:1#prefix-root", "cell": cell}])
    r.documented_receipt(round_=2, prior_receipt=first.id,
                         findings=[{"id": "g.py:1#root", "cell": cell, "carried_from": first.id}])
    r.documented_receipt("claude")
    if cell == "block":
        r.grant(waiver_grant_id(r.subject.repo, 7, document_id("f.py:1#prefix-root")))
    else:
        r.append("item.created", {"type": "ticket", "title": "Follow-up",
                 "source": f"{ITEM}:harden:{document_id('f.py:1#prefix-root')}"}, item="it-followup")
        r.append("item.linked", {"rel": "child-of", "target": ITEM}, item="it-followup")
    refused("receipt_carried_root_missing", getattr(r.port, "open_bugs" if cell == "block" else "hardening"), r.subject, ITEM)


def root_walk(r, cell):
    """The merge port's answer for the newest sol round: (finding id, history event ids) per entry."""
    if cell == "block":
        r.grant(waiver_grant_id(r.subject.repo, 7, document_id("f.py:1#root")))
        answer = r.port.open_bugs(r.subject, ITEM)[1]
    else:
        r.append("item.created", {"type": "ticket", "title": "Follow-up",
                 "source": f"{ITEM}:harden:{document_id('f.py:1#root')}"}, item="it-followup")
        r.append("item.linked", {"rel": "child-of", "target": ITEM}, item="it-followup")
        answer = r.port.hardening(r.subject, ITEM)[1]
    return [(finding, [h[0] for h in history]) for finding, history, _ in answer]


def refused_with(detail, call, *args):
    with pytest.raises(Refusal) as exc:
        call(*args)
    assert (exc.value.name, exc.value.detail) == ("receipt_carried_root_missing", detail), exc.value.line()


@pytest.mark.parametrize("cell", ["block", "harden"])
def test_entries_on_one_root_that_reach_one_origin_merge(ledger_rig, cell):
    """Appended by the ledger's own writer, so only the merge port walks them."""
    r = ledger_rig
    first = r.documented_receipt(findings=[{"id": "f.py:1#root", "cell": cell}])
    second = r.documented_receipt(round_=2, prior_receipt=first.id, findings=[
        {"id": "f.py:2#root", "cell": "harden", "carried_from": first.id},
        {"id": "f.py:3#root", "cell": "nit", "carried_from": first.id}])
    r.documented_receipt(round_=3, prior_receipt=second.id,
                         findings=[{"id": "f.py:4#root", "cell": cell, "carried_from": second.id}])
    r.documented_receipt("claude")
    assert root_walk(r, cell) == [(document_id("f.py:1#root"), [second.id, first.id])]


@pytest.mark.parametrize("cell", ["block", "harden"])
def test_entries_on_one_root_with_two_origins_refuse_at_the_merge_port(ledger_rig, cell):
    r = ledger_rig
    first = r.documented_receipt(findings=[{"id": "f.py:1#root", "cell": cell}, {"id": "f.py:2#root", "cell": "nit"}])
    r.documented_receipt(round_=2, prior_receipt=first.id,
                         findings=[{"id": "f.py:3#root", "cell": cell, "carried_from": first.id}])
    r.documented_receipt("claude")
    refused_with(f"{document_id('f.py:3#root')}: root matches several entries that do not reach one origin",
                 root_walk, r, cell)


@pytest.mark.parametrize("cell", ["block", "harden"])
def test_a_branch_to_an_event_without_the_root_refuses(ledger_rig, cell):
    r = ledger_rig
    other = r.documented_receipt("other", findings=[{"id": "h.py:1#other", "cell": "nit"}])
    first = r.documented_receipt(findings=[{"id": "f.py:1#root", "cell": cell}])
    second = r.documented_receipt(round_=2, prior_receipt=first.id, findings=[
        {"id": "f.py:2#root", "cell": "nit", "carried_from": first.id},
        {"id": "f.py:3#root", "cell": "nit", "carried_from": first.id}])
    broken = [dict(f) for f in second.payload["findings"]]
    broken[1]["carried_from"] = other.id
    corrupt_event(r, second.id, payload=dict(second.payload, findings=broken))
    r.documented_receipt(round_=3, prior_receipt=second.id,
                         findings=[{"id": "f.py:4#root", "cell": cell, "carried_from": second.id}])
    r.documented_receipt("claude")
    refused_with(document_id("f.py:3#root"), root_walk, r, cell)


def test_hardening_needs_exact_current_child_not_closing_item(ledger_rig):
    r = ledger_rig
    r.documented_receipt(findings=[{"id": "f.py:1#x", "cell": "harden"}])
    r.documented_receipt("claude")
    source = f"{ITEM}:harden:{document_id('f.py:1#x')}"
    r.append("item.created", {"type": "ticket", "title": "Follow-up", "source": source}, item="it-followup")
    r.append("item.linked", {"rel": "item", "target": ITEM}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)
    r.append("item.linked", {"rel": "child-of", "target": ITEM}, item="it-followup")
    assert r.port.hardening(r.subject, ITEM)
    refused("hardening_missing", r.port.hardening, replace(r.subject, items=(ITEM, "it-followup")), ITEM)


@pytest.fixture
def hardening_rig(ledger_rig):
    r = ledger_rig
    r.documented_receipt(findings=[{"id": "f.py:1#x", "cell": "harden"}])
    r.documented_receipt("claude")
    r.followup(document_id("f.py:1#x"))
    return r


def test_hardening_item_link_to_current_parent_still_covers(hardening_rig):
    r = hardening_rig
    before = r.port.hardening(r.subject, ITEM)
    r.append("item.linked", {"rel": "item", "target": ITEM}, item="it-followup")
    after = r.port.hardening(r.subject, ITEM)
    assert [child for child, _ in after[1][0][2]] == ["it-followup"]
    assert after != before, "the parent item link must remain in the hardening evidence"


@pytest.mark.parametrize("rel", ["pr", "url", "item"])
@pytest.mark.parametrize("form", ["url", "qualified"])
@pytest.mark.parametrize("upper", [False, True])
def test_hardening_excludes_child_identifying_this_pr(hardening_rig, rel, form, upper):
    r = hardening_rig
    repo = r.subject.repo.upper() if upper else r.subject.repo
    target = (f"https://github.com/{repo}/pull/{r.subject.number}" if form == "url"
              else f"{repo}#{r.subject.number}")
    r.append("item.linked", {"rel": "item", "target": ITEM}, item="it-followup")
    r.append("item.linked", {"rel": rel, "target": target}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


@pytest.mark.parametrize("rel", ["url", "pr", "blocks", "duplicate-of"])
def test_hardening_other_links_to_parent_refuse(hardening_rig, rel):
    r = hardening_rig
    r.append("item.linked", {"rel": rel, "target": ITEM}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


@pytest.mark.parametrize("rel", ["url", "pr", "blocks", "duplicate-of", "item"])
@pytest.mark.parametrize("target", [
    "http://github.com/{repo}/pull/{number}",
    "https://www.github.com/{repo}/pull/{number}",
    "github.com/{repo}/pull/{number}",
    "https://github.com/{repo}/pull/{number}.diff",
    "https://github.com/{repo}/pull/{number}.patch",
    "https://api.github.com/repos/{repo}/pulls/{number}",
    "https://api.github.com/repos/{repo}/pulls/{number}?diff=split",
    "https://www.github.com/{repo}/pull/{number}#discussion",
    "github.com/{repo}/pull/{number}/files",
    "https://api.github.com/repos/{repo}/pulls/{number}/",
    "http://github.com/{repo}/pulls/{number}",
    "HTTPS://WWW.GITHUB.COM/{repo}/PULL/{number}.PATCH",
], ids=["http", "www", "schemeless", "diff", "patch", "api", "api-query",
        "www-fragment", "schemeless-files", "api-slash", "pulls", "uppercase"])
def test_hardening_common_pr_url_in_any_link_type_refuses(hardening_rig, rel, target):
    r = hardening_rig
    target = target.format(repo=r.subject.repo, number=r.subject.number)
    r.append("item.linked", {"rel": rel, "target": target}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


@pytest.mark.parametrize("target", [
    "https://github.com/{repo}/pull/{number}.json",
    "https://GITHUB.COM/{repo}/pull/{number}.json",
    "https://www.github.com/{repo}/pull/{number}.json",
    "http://github.com:80/{repo}/pull/{number}.json",
    "https://github.com:443/{repo}/pull/{number}",
    "https://github.com/{repo}/pull/{number}.diff",
    "https://github.com/{repo}/pull/{number}.patch",
    "https://github.com/{repo}/pull/{number}/files",
    "https://github.com/{repo}/pull/{number}/commits",
    "https://api.github.com/repos/{repo}/pulls/{number}.json",
    "{repo}#{number}",
    "https://github.com/{upper_repo}/pull/{number}.json",
    "https://github.com/{repo}/pull/{number}.json?diff=split#discussion",
    "github.com/{repo}/pull/{number}.json",
    "#{number}",
    "{number}",
], ids=["json", "host-case", "www", "http-port", "https-port", "diff", "patch",
        "files", "commits", "api", "short", "repo-case", "query-fragment", "schemeless",
        "bare-hash", "bare-number"])
def test_hardening_parsed_pr_identity_refuses(hardening_rig, target):
    r = hardening_rig
    target = target.format(repo=r.subject.repo, upper_repo=r.subject.repo.upper(), number=r.subject.number)
    r.append("item.linked", {"rel": "url", "target": target}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


@pytest.mark.parametrize("target", [
    "https://example.com/design/notes",
    "https://github.com/{repo}/issues/{number}",
    "https://github.com/elsewhere/widget/pull/{number}.json",
    "https://github.com/{repo}/pull/{other}.json",
    "https://github.com:8443/{repo}/pull/{number}",
    "http://github.com:8443/{repo}/pull/{number}",
], ids=["doc", "issue", "other-repo", "other-number", "https-nondefault-port", "http-nondefault-port"])
def test_hardening_unrelated_parsed_link_still_covers(hardening_rig, target):
    r = hardening_rig
    target = target.format(repo=r.subject.repo, number=r.subject.number, other=r.subject.number + 1)
    r.append("item.linked", {"rel": "url", "target": target}, item="it-followup")
    evidence = r.port.hardening(r.subject, ITEM)[1]
    assert [child for child, _ in evidence[0][2]] == ["it-followup"]


@pytest.mark.parametrize("target,identifies", [
    pytest.param("https://github.com/octo/widget/pull/7", True, id="row-01"),
    pytest.param("http://github.com/octo/widget/pull/7", True, id="row-02"),
    pytest.param("github.com/octo/widget/pull/7", True, id="row-03"),
    pytest.param("//github.com/octo/widget/pull/7", True, id="row-04"),
    pytest.param("ftp://github.com/octo/widget/pull/7", False, id="row-05"),
    pytest.param("git+https://github.com/octo/widget/pull/7", False, id="row-06"),
    pytest.param("prefix/https://github.com/octo/widget/pull/7", False, id="row-07"),
    pytest.param("github.com/octo/widget/pull/7?from=https://example.com", True, id="row-08"),
    pytest.param("github.com/octo/widget/pull/7#see://x", True, id="row-09"),
    pytest.param("www.github.com/octo/widget/pull/7?next=http://x", True, id="row-10"),
    pytest.param("https://github.com/octo/widget/pull/7?from=https://example.com", True, id="row-11"),
    pytest.param("https://github.com/octo/widget/pull/7#see://x", True, id="row-12"),
    pytest.param("https://github.com:80/octo/widget/pull/7", False, id="row-13"),
    pytest.param("https://github.com:443/octo/widget/pull/7", True, id="row-14"),
    pytest.param("https://github.com:8443/octo/widget/pull/7", False, id="row-15"),
    pytest.param("http://github.com:80/octo/widget/pull/7", True, id="row-16"),
    pytest.param("http://github.com:443/octo/widget/pull/7", False, id="row-17"),
    pytest.param("http://github.com:8443/octo/widget/pull/7", False, id="row-18"),
    pytest.param("github.com:80/octo/widget/pull/7", True, id="row-19"),
    pytest.param("github.com:443/octo/widget/pull/7", True, id="row-20"),
    pytest.param("github.com:8443/octo/widget/pull/7", False, id="row-21"),
    pytest.param("//github.com:443/octo/widget/pull/7", True, id="row-22"),
    pytest.param("https://github.com./octo/widget/pull/7", True, id="row-23"),
    pytest.param("github.com./octo/widget/pull/7", True, id="row-24"),
    pytest.param("https://www.github.com./octo/widget/pull/7", True, id="row-25"),
    pytest.param("https://GITHUB.COM/octo/widget/pull/7", True, id="row-26"),
    pytest.param("https://www.github.com/octo/widget/pull/7", True, id="row-27"),
    pytest.param("https://gist.github.com/octo/widget/pull/7", False, id="row-28"),
    pytest.param("https://github.com.example.com/octo/widget/pull/7", False, id="row-29"),
    pytest.param("https://user@github.com/octo/widget/pull/7", True, id="row-30"),
    pytest.param("https://user:pw@github.com/octo/widget/pull/7", True, id="row-31"),
    pytest.param("user@github.com/octo/widget/pull/7", True, id="row-32"),
    pytest.param("user:pw@github.com/octo/widget/pull/7", True, id="row-33"),
    pytest.param("https://github.com@evil.example/octo/widget/pull/7", False, id="row-34"),
    pytest.param("https://github.com/%6Fcto/widget/pull/7", True, id="row-35"),
    pytest.param("https://github.com/octo/%77idget/pull/7", True, id="row-36"),
    pytest.param("https://github.com/octo/widget/%70ull/7", True, id="row-37"),
    pytest.param("https://github.com/octo/widget/pull/%37", True, id="row-38"),
    pytest.param("https://github.com/octo%2Fwidget/pull/7", False, id="row-39"),
    pytest.param("https://github.com/octo/widget/pull/7%2Ffiles", False, id="row-40"),
    pytest.param("https://github.com/octo/widget/pull/%2537", False, id="row-41"),
    pytest.param("https://github.com/octo/widget/pull/7/", True, id="row-42"),
    pytest.param("https://github.com/octo/widget/pull/7/files", True, id="row-43"),
    pytest.param("https://github.com/octo/widget/pull/7/commits/abc", True, id="row-44"),
    pytest.param("https://github.com/octo/widget/pull/7.json", True, id="row-45"),
    pytest.param("https://github.com/octo/widget/pull/7.diff", True, id="row-46"),
    pytest.param("https://github.com/octo/widget/pull/7.patch", True, id="row-47"),
    pytest.param("https://github.com/octo/widget/pull/7#discussion_r1", True, id="row-48"),
    pytest.param("https://github.com/octo/widget/pull/7?x=1", True, id="row-49"),
    pytest.param("https://github.com/octo/widget/pull/7.json?x=1#discussion_r1", True, id="row-50"),
    pytest.param("https://api.github.com/repos/octo/widget/pulls/7", True, id="row-51"),
    pytest.param("https://api.github.com/repos/octo/widget/pulls/7.json", True, id="row-52"),
    pytest.param("octo/widget#7", True, id="row-53"),
    pytest.param("#7", True, id="row-54"),
    pytest.param("7", True, id="row-55"),
    pytest.param("OCTO/WIDGET#7", True, id="row-56"),
    pytest.param("https://github.com/OCTO/WIDGET/pull/7", True, id="row-57"),
    pytest.param("HTTPS://WWW.GITHUB.COM/OCTO/WIDGET/PULL/7.PATCH", True, id="row-58"),
    pytest.param("octo/widget#007", True, id="row-59"),
    pytest.param("https://github.com/octo/widget/pull/007", True, id="row-60"),
    pytest.param("https://github.com/octo/widget/pull/70", False, id="row-61"),
    pytest.param("https://github.com/octo/widget/pull/7x", False, id="row-62"),
    pytest.param("https://github.com/octo/widget/pull/7x.json", False, id="row-63"),
    pytest.param("https://github.com/octo/widget/pull/8", False, id="row-64"),
    pytest.param("https://github.com/other/widget/pull/7", False, id="row-65"),
    pytest.param("other/widget#7", False, id="row-66"),
    pytest.param("#8", False, id="row-67"),
    pytest.param("https://github.com/octo/widget/issues/7", False, id="row-68"),
    pytest.param("https://example.com/design/notes", False, id="row-69"),
    pytest.param("https://github.com/octo/widget", False, id="row-70"),
    pytest.param("octo/widget#", False, id="row-71"),
    pytest.param(" https://github.com/octo/widget/pull/7", True, id="row-72"),
    pytest.param("https://github.com/octo/widget/pull/7 ", True, id="row-73"),
    pytest.param("  #7\t", True, id="row-74"),
    pytest.param("", False, id="row-75"),
    pytest.param(None, False, id="row-76"),
    pytest.param("   ", False, id="row-77"),
    pytest.param("https://[github.com/octo/widget/pull/7", False, id="row-78"),
    pytest.param("https://github.com:99999/octo/widget/pull/7", False, id="row-79"),
    pytest.param("https://github.com:abc/octo/widget/pull/7", False, id="row-80"),
    pytest.param("github.com:99999/octo/widget/pull/7", False, id="row-81"),
    pytest.param("github.com:abc/octo/widget/pull/7", False, id="row-82"),
    pytest.param("http://github.com/octo/widget/pulls/7", True, id="row-83"),
    pytest.param("https://api.github.com/octo/widget/pulls/7", False, id="row-84"),
    pytest.param("#007", True, id="row-85"),
    pytest.param("octo/widget#70", False, id="row-86"),
    pytest.param("https://github.com/octo/widget/pull/7.xyz", True, id="row-87"),
])
def test_hardening_pr_identity_contract(hardening_rig, target, identifies):
    r = hardening_rig
    if target is None or target == "":
        # Rows 75–76 have no identity, but invalid evidence refuses before matching.
        link = r.append("item.linked", {"rel": "url", "target": "it-other"}, item="it-followup")
        corrupt_event(r, link.id, payload={"rel": "url", "target": target})
        refused("hardening_missing", r.port.hardening, r.subject, ITEM)
    else:
        r.append("item.linked", {"rel": "url", "target": target}, item="it-followup")
        if identifies:
            refused("hardening_missing", r.port.hardening, r.subject, ITEM)
        else:
            evidence = r.port.hardening(r.subject, ITEM)[1]
            assert [child for child, _ in evidence[0][2]] == ["it-followup"]


@pytest.mark.parametrize("other", ["repository", "number", "issue"])
@pytest.mark.parametrize("target", [
    "http://github.com/{repo}/{kind}/{number}",
    "https://www.github.com/{repo}/{kind}/{number}",
    "github.com/{repo}/{kind}/{number}",
    "https://github.com/{repo}/{kind}/{number}.diff",
    "https://github.com/{repo}/{kind}/{number}.patch",
    "https://api.github.com/repos/{repo}/{kinds}/{number}",
], ids=["http", "www", "schemeless", "diff", "patch", "api"])
def test_hardening_unrelated_common_pr_url_still_covers(hardening_rig, other, target):
    r = hardening_rig
    target = target.format(
        repo="elsewhere/widget" if other == "repository" else r.subject.repo,
        number=r.subject.number + 1 if other == "number" else r.subject.number,
        kind="issues" if other == "issue" else "pull",
        kinds="issues" if other == "issue" else "pulls",
    )
    r.append("item.linked", {"rel": "url", "target": target}, item="it-followup")
    evidence = r.port.hardening(r.subject, ITEM)[1]
    assert [child for child, _ in evidence[0][2]] == ["it-followup"]


def test_hardening_legitimate_child_still_covers_same_finding(hardening_rig):
    r = hardening_rig
    r.append("item.linked", {"rel": "url", "target": r.subject.url}, item="it-followup")
    r.followup(document_id("f.py:1#x"), item="it-legitimate")
    evidence = r.port.hardening(r.subject, ITEM)[1]
    assert [child for child, _ in evidence[0][2]] == ["it-legitimate"]


@pytest.mark.parametrize("rel", ["pr", "url"])
@pytest.mark.parametrize("other", ["repository", "number"])
@pytest.mark.parametrize("form", ["url", "qualified"])
def test_hardening_child_identifying_another_pr_still_covers(hardening_rig, rel, other, form):
    r = hardening_rig
    repo = "elsewhere/widget" if other == "repository" else r.subject.repo
    number = r.subject.number + 1 if other == "number" else r.subject.number
    target = (f"https://github.com/{repo}/pull/{number}" if form == "url"
              else f"{repo}#{number}")
    r.append("item.linked", {"rel": rel, "target": target}, item="it-followup")
    evidence = r.port.hardening(r.subject, ITEM)[1]
    assert [child for child, _ in evidence[0][2]] == ["it-followup"]


@pytest.mark.parametrize("rel", ["pr", "url"])
@pytest.mark.parametrize("target", [
    "https://example.com/design/notes",
    "https://github.com/elsewhere/widget/issues/3",
    "https://github.com/{repo}/issues/{number}",
    "#999", "999",
    "https://github.com/{repo}/pull/{other}",
    "https://github.com/{repo}/pull/{other}/files",
    "https://github.com/{repo}/pull/{other}#discussion",
    "https://github.com/{repo}/pull/{other}?diff=split",
    "https://github.com/elsewhere/widget/pull/{number}/files",
    "https://github.com/elsewhere/widget/pull/{number}/",
    # An incomplete qualified reference names no PR, so it is not an identity.
    "{repo}#",
])
def test_hardening_unrelated_child_link_still_covers(hardening_rig, rel, target):
    r = hardening_rig
    target = target.format(repo=r.subject.repo, number=r.subject.number, other=r.subject.number + 1)
    r.append("item.linked", {"rel": rel, "target": target}, item="it-followup")
    evidence = r.port.hardening(r.subject, ITEM)[1]
    assert [child for child, _ in evidence[0][2]] == ["it-followup"]


@pytest.mark.parametrize("rel", ["pr", "url"])
@pytest.mark.parametrize("target", [
    "{number}", "{url}/files", "{url}#discussion", "{url}?diff=split",
])
def test_hardening_same_number_ambiguous_child_link_refuses(hardening_rig, rel, target):
    r = hardening_rig
    target = target.format(number=r.subject.number, url=r.subject.url)
    r.append("item.linked", {"rel": rel, "target": target}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


@pytest.mark.parametrize("repo", ["widget", "org/team/widget", ""])
def test_hardening_invalid_subject_repository_refuses(hardening_rig, repo):
    r = hardening_rig
    refused("hardening_missing", r.port.hardening, replace(r.subject, repo=repo), ITEM)


@pytest.mark.parametrize("rel", ["pr", "url"])
@pytest.mark.parametrize("form", [
    "trailing-space", "leading-space", "trailing-slash", "bare-number",
    "zero-padded", "wrong-host-case",
])
def test_hardening_ambiguous_child_identity_fails_closed(hardening_rig, rel, form):
    r = hardening_rig
    target = {
        "trailing-space": r.subject.url + " ",
        "leading-space": " " + r.subject.url,
        "trailing-slash": r.subject.url + "/",
        "bare-number": f"#{r.subject.number}",
        "zero-padded": f"{r.subject.repo}#0{r.subject.number}",
        "wrong-host-case": r.subject.url.replace("github.com", "GITHUB.COM"),
    }[form]
    r.append("item.linked", {"rel": rel, "target": target}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


@pytest.mark.parametrize("payload", [
    [], {}, {"rel": "pr"}, {"target": ITEM},
    {"rel": "pr", "target": None}, {"rel": "url", "target": 7},
    {"rel": "item", "target": ""}, {"rel": "PR", "target": ITEM},
    {"rel": "url", "target": "elsewhere/widget#8", "extra": True},
])
def test_hardening_malformed_child_link_fails_closed(hardening_rig, payload):
    r = hardening_rig
    link = r.append("item.linked", {"rel": "item", "target": "it-other"}, item="it-followup")
    corrupt_event(r, link.id, payload=payload)
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


def test_hardening_added_child_changes_successful_read(hardening_rig):
    r = hardening_rig
    before = r.port.hardening(r.subject, ITEM)
    r.followup(document_id("f.py:1#x"), item="it-added")
    after = r.port.hardening(r.subject, ITEM)
    assert after != before, "adding an eligible child must change the hardening token"
    assert {child for child, _ in after[1][0][2]} == {"it-followup", "it-added"}


def test_hardening_reparented_child_refuses_next_read(hardening_rig):
    r = hardening_rig
    r.append("item.linked", {"rel": "item", "target": ITEM}, item="it-followup")
    assert r.port.hardening(r.subject, ITEM)[1][0][2][0][0] == "it-followup"
    r.append("item.created", {"type": "ticket", "title": "Other parent"}, item="it-other")
    r.append("item.linked", {"rel": "child-of", "target": "it-other", "moved_from": ITEM},
             item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


def test_hardening_item_link_after_reparent_refuses_next_read(hardening_rig):
    r = hardening_rig
    assert r.port.hardening(r.subject, ITEM)[1][0][2][0][0] == "it-followup"
    r.append("item.created", {"type": "ticket", "title": "Other parent"}, item="it-other")
    r.append("item.linked", {"rel": "child-of", "target": "it-other", "moved_from": ITEM},
             item="it-followup")
    r.append("item.linked", {"rel": "item", "target": ITEM}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


def test_hardening_removed_child_refuses_next_read(hardening_rig):
    import sqlite3
    r = hardening_rig
    assert r.port.hardening(r.subject, ITEM)[1][0][2][0][0] == "it-followup"
    # The ledger is append-only; simulate a removed child in this scratch database.
    with sqlite3.connect(r.db) as conn:
        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='events'").fetchall()
        for (name,) in triggers:
            conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
        conn.execute("DELETE FROM events WHERE item_id=?", ("it-followup",))
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


def test_hardening_child_identifying_this_pr_after_read_refuses(hardening_rig):
    r = hardening_rig
    assert r.port.hardening(r.subject, ITEM)[1][0][2][0][0] == "it-followup"
    r.append("item.linked", {"rel": "url", "target": r.subject.url}, item="it-followup")
    refused("hardening_missing", r.port.hardening, r.subject, ITEM)


def test_round_cap_covers_earlier_heads_and_exact_pr(ledger_rig):
    r = ledger_rig
    prior = None
    for n in range(1, 5):
        kwargs = {} if prior is None else {"prior_receipt": prior.id}
        prior = r.receipt(round_=n, head=oid("old"), **kwargs)
    r.pair()
    r.grant(review_round_grant_id(r.subject.repo, 70, 4))
    refused("review_round_not_granted", r.port.round_cap, r.subject, ITEM)
    r.grant(review_round_grant_id(r.subject.repo, 7, 5))
    assert r.port.round_cap(r.subject, ITEM)


@pytest.mark.parametrize("round_,counts", [(1, True), (4, False)])
def test_old_head_empty_request_does_not_require_round_grant(ledger_rig, round_, counts):
    r = ledger_rig
    prior = None
    for n in range(1, round_ + 1):
        prior = r.receipt(head=oid("old"), round_=n, verdict="changes_requested",
                          counts_toward_cap=counts,
                          **({} if prior is None else {"prior_receipt": prior.id}))
    r.pair()
    _, grants = r.port.round_cap(r.subject, ITEM)
    assert grants == (), "an old empty request must not introduce a round-grant requirement"


def test_a_lower_round_grant_never_lifts_a_later_round(ledger_rig):
    # Five rounds in one lane and only an r4 grant: round 5 stays past the cap.
    r = ledger_rig
    prior = None
    for n in range(1, 6):
        prior = r.receipt(round_=n, **({} if prior is None else {"prior_receipt": prior.id}))
    r.grant(review_round_grant_id(r.subject.repo, 7, 4))
    with pytest.raises(Refusal) as exc:
        r.port.round_cap(r.subject, ITEM)
    assert (exc.value.name, exc.value.detail) == ("review_round_not_granted", "5"), exc.value.line()
    r.grant(review_round_grant_id(r.subject.repo, 7, 5))
    assert r.port.round_cap(r.subject, ITEM)


def test_second_intent_never_authorizes_second_merge(ledger_rig):
    r = ledger_rig
    key = merge_key(r.subject.repo, 7, r.subject.head)
    assert r.port.merge_state(ITEM, key) == "absent"
    r.port.write_intent(ITEM, key)
    assert r.port.merge_state(ITEM, key) == "started"
    refused("merge_intent_unreconciled", r.port.write_intent, ITEM, key)
    assert r.merge_calls() == []


def test_recovery_never_merges_and_never_finishes_a_started_intent_but_retries_a_finished_close(ledger_rig):
    r = ledger_rig
    key = merge_key(r.subject.repo, 7, r.subject.head)
    r.port.write_intent(ITEM, key)
    for _ in range(2):
        result = r.run(recovery=True)
        assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
        assert r.port.merge_state(ITEM, key) == "started"
    # A finished record (written only by a run that confirmed its own call) is closed, again and again.
    r.port.write_finished(ITEM, key, oid("merge"))
    assert r.run(recovery=True).code == 0
    assert r.run(recovery=True).code == 0
    assert r.port.merge_state(ITEM, key) == "finished"
    assert r.merge_calls() == []


def test_recovery_without_intent_refuses(ledger_rig):
    r = ledger_rig
    result = r.run(recovery=True)
    assert result.reason == "merge_intent_missing", result.err
    assert r.merge_calls() == []


def test_intent_is_visible_to_merge_process_before_call(ledger_rig):
    r = ledger_rig
    r.documented_receipt()
    r.documented_receipt("claude")
    proof = r.db.parent / "process-proof.json"
    code = (
        "import sqlite3\n"
        "if sys.argv[1:3] == ['pr', 'merge']:\n"
        f"    c = sqlite3.connect({str(r.db)!r})\n"
        "    kinds = [x[0] for x in c.execute(\"SELECT kind FROM events WHERE kind LIKE 'review.merge-%' ORDER BY id\")]\n"
        f"    open({str(proof)!r}, 'w').write(json.dumps(kinds))\n"
        "    c.close()\n"
    )
    text = r.fake.path.read_text()
    r.fake.path.write_text(text.replace("argv = sys.argv[1:]", code + "\nargv = sys.argv[1:]"))
    result = r.run()
    assert result.code == 0, result.err
    assert json.loads(proof.read_text()) == ["review.merge-intent"], "merge process did not see committed intent"


def test_grant_withdrawal_between_passes_is_live(ledger_rig):
    r = ledger_rig
    r.documented_receipt(findings=[{"id": "f.py:1#x", "cell": "block"}])
    r.documented_receipt("claude")
    grant_id = waiver_grant_id(r.subject.repo, 7, document_id("f.py:1#x"))
    r.grant(grant_id)
    transport = r.fake.transport()

    class WithdrawingGh:
        def run(self, argv):
            if argv[:2] == ["api", f"repos/{r.repo.slug}/git/ref/heads/main"]:
                r.append("decision.elected", {"question": "Withdraw", "chosen": "withdrawn",
                    "chosen_description": "Withdraw", "rejected": ["granted"], "scope": "test",
                    "quote_ref": 1, "quotes": ["withdraw"], "question_id": grant_id})
            return transport.run(argv)

    result = r.run(gh=WithdrawingGh())
    assert result.reason == "open_bug_unwaived", result.err
    assert r.merge_calls() == []


def test_superseding_evidence_changes_recheck_token(ledger_rig):
    r = ledger_rig
    _, first, _, other, data = settlement_chain(r, write_sibling=False)
    origin = first.payload["findings"][0]["id"]
    r.grant(waiver_grant_id(r.subject.repo, r.subject.number, origin))
    before = r.port.receipts(r.subject, ITEM)
    transport = r.fake.transport()
    changed = False

    class ChangingGh:
        def run(self, argv):
            nonlocal changed
            if not changed and argv[:2] == ["api", f"repos/{r.repo.slug}/git/ref/heads/main"]:
                changed = True
                from test_receipt_writer import write
                write(r, data)
            return transport.run(argv)

    result = r.run(gh=ChangingGh())
    assert result.reason == "records_moved_before_merge", result.err
    assert r.merge_calls() == []
    from ledger import open_ledger
    with open_ledger(r.db, create=False) as lg:
        assert lg.events(kind="review.merge-intent") == []
    assert r.port.receipts(r.subject, ITEM) != before, "superseding evidence must change the receipts token"
    after = r.port.receipts(r.subject, ITEM)
    assert first.id not in {e[0] for e in after[0]}
    assert other.id in {e[0] for e in after[0]}


def corrupt_event(r, event_id, *, payload=None, version=None, kind=None):
    """Damage a scratch database after the real writer; never fabricate a receipt."""
    import sqlite3
    with sqlite3.connect(r.db) as conn:
        triggers = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='events'").fetchall()
        for (name,) in triggers:
            conn.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
        if payload is not None:
            conn.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(payload), event_id))
        if version is not None:
            conn.execute("UPDATE events SET payload_version=? WHERE id=?", (version, event_id))
        if kind is not None:
            conn.execute("UPDATE events SET kind=? WHERE id=?", (kind, event_id))


def settlement_chain(r, *, verdict="approved", hardens=False, own_block=False, write_sibling=True):
    """Real runner bytes, with an old-head raised root and exact writer digests."""
    from test_receipt_runner_documents import cells, entry, first_round, second_round
    from test_receipt_writer import document, write
    from test_settlement import settled
    bug = entry("Raised bug", "block", evidence="probed")
    resolved = entry("Resolved harden", "harden", line=2, evidence="probed")
    own = entry("Keep hardening", "harden", line=3)
    raised = first_round(r, [bug, resolved] if hardens else [bug], reviewed_head="b" * 40)
    findings = [entry("Own nit", "nit", line=4)] if verdict == "changes_requested" else []
    if hardens:
        findings.append(own)
    if own_block:
        findings.append(entry("Own block", "block", line=9))
    data = second_round(
        r, raised, verdict=verdict, findings=findings, blocks_carried=[bug],
        hardened_carried=[resolved] if hardens else [], reconcile_base="b" * 40,
        cells=cells(block=1 + int(own_block), harden=int(hardens),
                    nit=int(verdict == "changes_requested")), open_bugs=1 + int(own_block))
    source = write(r, data)
    final = settled(json.loads(data))
    final["settled_from"]["sha256"] = source.payload["doc_sha256"]
    sibling_data = json.dumps(final).encode()
    other = write(r, document(r, lane="claude", served_model="claude-opus-x"))
    if hardens:
        from review_gate.receipt_document import finding_id
        r.followup(finding_id(own))
    sibling = write(r, sibling_data) if write_sibling else None
    return raised, source, sibling, other, sibling_data


@pytest.mark.parametrize("verdict", ["approved", "changes_requested"])
def test_settled_sibling_clears_carried_block(ledger_rig, verdict):
    r = ledger_rig
    raised, source, sibling, other, data = settlement_chain(r, verdict=verdict, hardens=True)
    result = r.run()
    assert result.code == 0, result.err
    selected = r.port.receipts(r.subject, ITEM)[0]
    assert {e[0] for e in selected} == {sibling.id, other.id}
    assert sibling.payload["verdict"] == json.loads(data)["verdict"] == verdict
    assert other.payload["verdict"] == "approved"
    assert r.port.open_bugs(r.subject, ITEM)[1] == (), "settled block needs no waiver"
    hardening = r.port.hardening(r.subject, ITEM)
    own = next(f["id"] for f in sibling.payload["findings"] if f["cell"] == "harden")
    assert [e[0] for e in hardening[1]] == [own]
    assert dict(hardening[2])[sibling.id] == (own,)
    assert len(r.merge_calls()) == 1


def adjudicated_chain(r, *, settle=False):
    from test_receipt_writer import document, write
    from test_settlement import settled
    original = write(r, document(r, verdict="unparseable", open_bugs=None))
    data = document(r, adjudicated_from={"sha256": original.payload["doc_sha256"]},
                    adjudicated_by="reviewer", adjudication_reason="The output confirms approval.",
                    reconcile_base=r.repo.base_oid)
    adjudicated = write(r, data)
    last = adjudicated
    if settle:
        final = settled(json.loads(data))
        final["settled_from"]["sha256"] = adjudicated.payload["doc_sha256"]
        last = write(r, json.dumps(final).encode())
    other = write(r, document(r, lane="claude", served_model="claude-opus-x"))
    return original, last, other


@pytest.mark.parametrize("settle", [False, True], ids=["adjudicated", "adjudicated-settled"])
def test_adjudicated_slot_decides_approved(ledger_rig, settle):
    r = ledger_rig
    original, last, other = adjudicated_chain(r, settle=settle)
    result = r.run()
    assert result.code == 0, result.err
    assert {e[0] for e in r.port.receipts(r.subject, ITEM)[0]} == {last.id, other.id}
    assert last.payload["verdict"] == "approved"
    assert len(r.merge_calls()) == 1


def imported_adjudicated_chain(r, *, document_base):
    from hashlib import sha256
    from test_receipt_import import invoke, store
    from test_receipt_writer import document, receipt_events, write
    original = json.loads(document(r, verdict="unparseable", open_bugs=None))
    if document_base is None:
        del original["base"]
    else:
        original["base"] = document_base
    original_data = json.dumps(original).encode()
    final = dict(original, verdict="approved", open_bugs=0,
                 adjudicated_from={"sha256": sha256(original_data).hexdigest()},
                 adjudicated_by="reviewer", adjudication_reason="The output confirms approval.",
                 reconcile_base=r.repo.base_oid)
    final_data = json.dumps(final).encode()
    code, _, err = invoke(r, store(r, [original_data, final_data]))
    assert code == 0, err
    original_event, final_event = receipt_events(r)
    other = write(r, document(r, lane="claude", served_model="claude-opus-x"))
    return original_event, final_event, other


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
def test_imported_adjudication_uses_resolved_base(ledger_rig, stage):
    from test_receipt_writer import accepted
    r = ledger_rig
    original, final, other = imported_adjudicated_chain(r, document_base=oid("different-base"))
    assert original.payload["base"] == final.payload["base"] == r.repo.base_oid
    answer = accepted(getattr(r.port, stage), r.subject, ITEM)
    assert {identity[0] for identity in answer[0]} == {final.id, other.id}
    if stage in ("open_bugs", "hardening"):
        assert answer[1] == ()
    if stage == "hardening":
        assert dict(answer[2]) == {final.id: (), other.id: ()}


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
def test_imported_adjudication_without_document_base_still_refuses(ledger_rig, stage):
    r = ledger_rig
    _, final, _ = imported_adjudicated_chain(r, document_base=None)
    with pytest.raises(Refusal) as exc:
        getattr(r.port, stage)(r.subject, ITEM)
    assert (exc.value.name, exc.value.detail) == ("receipt_adjudication_invalid", f"{final.id} copied")


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
def test_live_settlement_binds_older_import_without_document_base(ledger_rig, stage):
    from test_receipt_import import invoke, store
    from test_receipt_runner_documents import cells, entry, second_round
    from test_receipt_writer import accepted, document, receipt_events, write
    from test_settlement import settled
    r = ledger_rig
    bug = entry("Raised bug", "block", evidence="probed")
    raised = json.loads(document(r, reviewed_head="b" * 40, findings=[bug],
                                 cells=cells(block=1), open_bugs=1))
    del raised["base"]
    code, _, err = invoke(r, store(r, [json.dumps(raised).encode()]), heads=["b" * 40])
    assert code == 0, err
    original, = receipt_events(r)
    assert original.payload["base"] == r.repo.base_oid
    data = second_round(r, original, blocks_carried=[bug], reconcile_base="b" * 40,
                        cells=cells(block=1), open_bugs=1)
    source = write(r, data)
    final = settled(json.loads(data))
    final["settled_from"]["sha256"] = source.payload["doc_sha256"]
    sibling = write(r, json.dumps(final).encode())
    other = write(r, document(r, lane="claude", served_model="claude-opus-x"))
    answer = accepted(getattr(r.port, stage), r.subject, ITEM)
    assert {identity[0] for identity in answer[0]} == {sibling.id, other.id}
    if stage in ("open_bugs", "hardening"):
        assert answer[1] == ()


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
def test_nonimported_adjudication_refuses_payload_base_mismatch(ledger_rig, stage):
    r = ledger_rig
    _, final, _ = adjudicated_chain(r)
    corrupt_event(r, final.id, payload=dict(final.payload, base=oid("different-base")))
    with pytest.raises(Refusal) as exc:
        getattr(r.port, stage)(r.subject, ITEM)
    assert (exc.value.name, exc.value.detail) == ("receipt_document_inconsistent", str(final.id))


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
def test_imported_adjudication_refuses_requested_model_tamper(ledger_rig, stage):
    r = ledger_rig
    _, final, _ = imported_adjudicated_chain(r, document_base=r.repo.base_oid)
    corrupt_event(r, final.id, payload=dict(final.payload, requested_model="gpt-altered"))
    with pytest.raises(Refusal) as exc:
        getattr(r.port, stage)(r.subject, ITEM)
    assert (exc.value.name, exc.value.detail) == ("receipt_document_inconsistent", str(final.id))


def replace_runner_document(r, event, value):
    """Keep ledger byte verification intact while forging semantic evidence."""
    import base64
    import hashlib
    from ledger import open_ledger
    with open_ledger(r.db, create=False) as lg:
        attached = next(e for e in lg.events(kind="doc.attached")
                        if e.payload["sha256"] == event.payload["doc_sha256"])
    data = json.dumps(value).encode()
    digest = hashlib.sha256(data).hexdigest()
    corrupt_event(r, attached.id, payload=dict(attached.payload, sha256=digest, size=len(data),
                                             content_b64=base64.b64encode(data).decode()))
    corrupt_event(r, event.id, payload=dict(event.payload, doc_sha256=digest))


@pytest.mark.parametrize("verdict", ["crashed", "unparseable"])
@pytest.mark.parametrize("key", ["findings", "nits_carried"])
def test_failed_round_null_list_does_not_block_merge(ledger_rig, verdict, key):
    r = ledger_rig
    healthy = (
        r.writer_receipt(),
        r.writer_receipt(lane="claude", served_model="claude-opus-x"),
    )
    failed = r.writer_receipt(lane="failed", verdict=verdict, open_bugs=None, **{key: None})
    assert "findings" not in failed.payload and "open_bugs" not in failed.payload
    result = r.run()
    assert result.code == 0, result.err
    assert {e[0] for e in r.port.receipts(r.subject, ITEM)[0]} == {e.id for e in healthy}
    assert len(r.merge_calls()) == 1


@pytest.mark.parametrize("grammar", ["crashed", "adjudicated"])
def test_null_fixed_by_delta_does_not_block_merge(ledger_rig, grammar):
    from test_receipt_writer import document, write
    r = ledger_rig
    healthy = (
        r.writer_receipt(),
        r.writer_receipt(lane="claude", served_model="claude-opus-x"),
    )
    source = write(r, document(r, lane="failed", verdict=(
        "crashed" if grammar == "crashed" else "unparseable"),
        open_bugs=None, fixed_by_delta=None))
    if grammar == "adjudicated":
        write(r, document(r, lane="failed", fixed_by_delta=None,
                          adjudicated_from={"sha256": source.payload["doc_sha256"]},
                          adjudicated_by="reviewer",
                          adjudication_reason="The output confirms approval."))
    result = r.run()
    assert result.code == 0, result.err
    selected = {e[0] for e in r.port.receipts(r.subject, ITEM)[0]}
    assert {e.id for e in healthy} <= selected
    assert source.id not in selected
    assert len(r.merge_calls()) == 1


def test_non_null_unbound_fixed_by_delta_still_refuses(ledger_rig):
    r = ledger_rig
    r.writer_receipt()
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    failed = r.writer_receipt(lane="failed", verdict="crashed", open_bugs=None,
                              fixed_by_delta=[{}])
    result = r.run()
    assert (result.code, result.reason) == (2, "receipt_settlement_invalid"), result.err
    assert result.err.strip() == f"receipt_settlement_invalid: {failed.id} unbound"
    assert r.merge_calls() == []


def test_counted_null_blocks_carried_still_refuses(ledger_rig):
    from test_receipt_writer import document, write
    r = ledger_rig
    data = document(r)
    event = write(r, data)
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    replace_runner_document(r, event, dict(json.loads(data), blocks_carried=None))
    result = r.run()
    assert (result.code, result.reason) == (2, "receipt_document_shape"), result.err
    assert result.err.strip() == "receipt_document_shape: blocks_carried"
    assert r.merge_calls() == []


def test_counted_null_findings_still_refuses(ledger_rig):
    from test_receipt_writer import document, write
    r = ledger_rig
    data = document(r)
    event = write(r, data)
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    replace_runner_document(r, event, dict(json.loads(data), findings=None))
    result = r.run()
    assert (result.code, result.reason) == (2, "receipt_document_shape"), result.err
    assert result.err.strip() == "receipt_document_shape: findings"
    assert r.merge_calls() == []


def test_earlier_raised_event_projection_is_bound(ledger_rig):
    r = ledger_rig
    raised, _, _, _, _ = settlement_chain(r)
    corrupt_event(r, raised.id, payload=dict(raised.payload, requested_model="different-model"))
    result = r.run()
    assert (result.code, result.reason) == (2, "receipt_document_inconsistent"), result.err
    assert result.err.strip() == f"receipt_document_inconsistent: {raised.id}"
    assert r.merge_calls() == []


@pytest.mark.parametrize("forgery", ["predecessor", "digest", "verdict", "missing-block"])
def test_forged_sibling_refuses_by_name(ledger_rig, forgery):
    r = ledger_rig
    _, source, sibling, _, data = settlement_chain(
        r, verdict="changes_requested", own_block=forgery == "missing-block")
    if forgery == "predecessor":
        corrupt_event(r, sibling.id, payload=dict(sibling.payload, supersedes=999999))
        name, detail = "receipt_sibling_chain_invalid", f"{sibling.id} grammar"
    elif forgery == "digest":
        value = json.loads(data)
        value["settled_from"]["sha256"] = "f" * 64
        replace_runner_document(r, sibling, value)
        name, detail = "receipt_sibling_chain_invalid", f"{sibling.id} digest"
    else:
        payload = dict(sibling.payload)
        if forgery == "verdict":
            payload["verdict"] = "approved"
        else:
            payload["findings"] = [f for f in payload["findings"] if f["cell"] != "block"]
            payload["open_bugs"] = 0
        corrupt_event(r, sibling.id, payload=payload)
        name, detail = "receipt_document_inconsistent", str(sibling.id)
    result = r.run()
    assert (result.code, result.reason) == (2, name), result.err
    assert result.err.strip() == f"{name}: {detail}"
    assert r.merge_calls() == []


def test_group_settlement_still_refuses(ledger_rig):
    r = ledger_rig
    _, _, sibling, _, data = settlement_chain(r)
    value = json.loads(data)
    value["fixed_by_delta"][0]["settle"]["group"] = "unsupported"
    replace_runner_document(r, sibling, value)
    result = r.run()
    assert (result.code, result.reason) == (2, "receipt_settlement_group_unsupported"), result.err
    assert r.merge_calls() == []


def test_reparse_still_refuses(ledger_rig):
    from ledger import open_ledger
    from ledger.receipts import write_receipt
    from receipt_policy import derive_document
    from test_receipt_writer import document, write
    r = ledger_rig
    data = document(r, reparsed_from={"sha256": "f" * 64})
    fields = dict(derive_document(data).fields, base=r.repo.base_oid)
    with open_ledger(r.db, create=False) as lg:
        write_receipt(lg, ITEM, fields, data)
    write(r, document(r, lane="claude", served_model="claude-opus-x"))
    result = r.run()
    assert (result.code, result.reason) == (2, "receipt_reparse_unsupported"), result.err
    assert r.merge_calls() == []


# The sibling rules also hold on every slot of each lane's prior_receipt chain.

RAISED_HEAD, OLD_HEAD, SPARE_HEAD = "b" * 40, "c" * 40, "d" * 40


def refused_before_merge(r, name, detail):
    result = r.run()
    assert r.merge_calls() == [], f"merged past the chain check, exit {result.code}"
    assert (result.code, result.reason) == (2, name), result.err
    assert result.err.strip() == f"{name}: {detail}", result.err


def clean_lane(r):
    from test_receipt_writer import document, write
    return write(r, document(r, lane="claude", served_model="claude-opus-x"))


def next_round(r, prior_sha256, round_, **changes):
    """A later round that names a prior document and carries nothing, through review-gate's writer."""
    from test_receipt_writer import document, write
    return write(r, document(r, round=round_, prior_receipt={"sha256": prior_sha256}, **changes))


def unchecked(r, data, **fields):
    """Append, through the ledger's own writer, a document review-gate's writer refuses."""
    from ledger import open_ledger
    from ledger.receipts import write_receipt
    from receipt_policy import derive_document
    with open_ledger(r.db, create=False) as lg:
        return write_receipt(lg, ITEM, dict(derive_document(data).fields, base=r.repo.base_oid, **fields), data)


def old_round_one(r, **changes):
    from test_receipt_writer import document, write
    return write(r, document(r, **{"reviewed_head": RAISED_HEAD, **changes}))


def carried_round_two(r, lane="sol"):
    """r1 raises a block and r2, at an old head, carries it. Returns r1, r2 and r2's bytes."""
    from test_receipt_runner_documents import cells, entry, first_round, second_round
    from test_receipt_writer import write
    bug = entry("Raised bug", "block", evidence="probed")
    raised = first_round(r, [bug], lane=lane, reviewed_head=RAISED_HEAD)
    data = second_round(r, raised, lane=lane, reviewed_head=OLD_HEAD, blocks_carried=[bug],
                        reconcile_base=RAISED_HEAD, cells=cells(block=1), open_bugs=1)
    return raised, write(r, data), data


def settle_round_two(r, source, data, *, group=False, **changes):
    """The settlement sibling that clears r2's block."""
    from test_receipt_writer import write
    from test_settlement import settled
    final = dict(settled(json.loads(data)), **changes)
    final["settled_from"]["sha256"] = source.payload["doc_sha256"]
    if group:
        final["fixed_by_delta"][0]["settle"]["group"] = "unsupported"
    return write(r, json.dumps(final).encode())


def stored_document(r, event):
    from ledger import open_ledger
    from ledger.verbs.doc import verified_content
    r.port.database_paths()
    with open_ledger(r.db, create=False) as lg:
        attached = next(e for e in lg.events(kind="doc.attached")
                        if e.payload["sha256"] == event.payload["doc_sha256"])
    return json.loads(verified_content(attached, r.port.root))


def relink(r, event, target):
    """Point a written round, document and payload, at an event both writers refuse as its prior."""
    from hashlib import sha256
    value = dict(stored_document(r, event), prior_receipt={"sha256": target.payload["doc_sha256"]})
    replace_runner_document(r, event, value)
    corrupt_event(r, event.id, payload=dict(event.payload, prior_receipt=target.id,
                                            doc_sha256=sha256(json.dumps(value).encode()).hexdigest()))


def receipt_identities(*events):
    return tuple((e.id, "review.receipt", 1, json.dumps(e.payload, sort_keys=True)) for e in events)


def test_group_settled_earlier_round_refuses(ledger_rig):
    r = ledger_rig
    _, source, data = carried_round_two(r)
    sibling = settle_round_two(r, source, data, group=True)
    next_round(r, sibling.payload["doc_sha256"], 3)
    clean_lane(r)
    refused_before_merge(r, "receipt_settlement_group_unsupported", f"{sibling.id} group")


def test_reparsed_single_event_earlier_round_refuses(ledger_rig):
    from test_receipt_writer import document
    r = ledger_rig
    first = old_round_one(r)
    second = unchecked(r, document(r, round=2, reviewed_head=OLD_HEAD,
                                   prior_receipt={"sha256": first.payload["doc_sha256"]},
                                   reparsed_from={"sha256": "f" * 64}), prior_receipt=first.id)
    next_round(r, second.payload["doc_sha256"], 3)
    clean_lane(r)
    refused_before_merge(r, "receipt_reparse_unsupported", f"{second.id} reparse")


def test_reparsed_round_two_steps_back_refuses(ledger_rig):
    from test_receipt_writer import document
    r = ledger_rig
    first = unchecked(r, document(r, reviewed_head=RAISED_HEAD, reparsed_from={"sha256": "f" * 64}))
    second = next_round(r, first.payload["doc_sha256"], 2, reviewed_head=OLD_HEAD)
    next_round(r, second.payload["doc_sha256"], 3)
    clean_lane(r)
    refused_before_merge(r, "receipt_reparse_unsupported", f"{first.id} reparse")


def test_ordinary_settled_earlier_round_still_merges(ledger_rig):
    r = ledger_rig
    _, source, data = carried_round_two(r)
    sibling = settle_round_two(r, source, data)
    third = next_round(r, sibling.payload["doc_sha256"], 3)
    other = clean_lane(r)
    result = r.run()
    assert result.code == 0, result.err
    assert r.port.receipts(r.subject, ITEM) == (receipt_identities(third, other), None, None)
    assert len(r.merge_calls()) == 1


def test_prior_link_to_another_lane_refuses(ledger_rig):
    r = ledger_rig
    claude = {"lane": "claude", "served_model": "claude-opus-x"}
    first = old_round_one(r)
    second = next_round(r, first.payload["doc_sha256"], 2, reviewed_head=OLD_HEAD)
    other_first = old_round_one(r, **claude)
    other = next_round(r, other_first.payload["doc_sha256"], 2, **claude)
    third = next_round(r, second.payload["doc_sha256"], 3)
    relink(r, third, other)
    refused_before_merge(r, "receipt_prior_mismatch", str(third.id))


def test_prior_link_that_skips_a_round_refuses(ledger_rig):
    r = ledger_rig
    raised, source, data = carried_round_two(r)
    sibling = settle_round_two(r, source, data, group=True)
    third = next_round(r, sibling.payload["doc_sha256"], 3)
    clean_lane(r)
    relink(r, third, raised)
    refused_before_merge(r, "receipt_prior_mismatch", str(third.id))


@pytest.mark.parametrize("twin", ["before-the-naming-round", "after-the-naming-round"])
def test_prior_digest_resolves_exactly_once_below_the_naming_round(ledger_rig, twin):
    r = ledger_rig
    first = old_round_one(r)
    second = next_round(r, first.payload["doc_sha256"], 2, reviewed_head=OLD_HEAD)

    def other_slot():
        return next_round(r, first.payload["doc_sha256"], 2, reviewed_head=SPARE_HEAD)

    spare = other_slot() if twin == "before-the-naming-round" else None
    third = next_round(r, second.payload["doc_sha256"], 3)
    spare = spare or other_slot()
    # A second event, in another slot, now holds the digest the third round names.
    corrupt_event(r, spare.id, payload=dict(spare.payload, doc_sha256=second.payload["doc_sha256"]))
    clean_lane(r)
    if twin == "before-the-naming-round":
        refused_before_merge(r, "receipt_prior_mismatch", str(third.id))
    else:
        result = r.run()
        assert result.code == 0, result.err
        assert len(r.merge_calls()) == 1


def test_payload_prior_that_disagrees_with_the_document_refuses(ledger_rig):
    r = ledger_rig
    first = old_round_one(r)
    second = next_round(r, first.payload["doc_sha256"], 2, reviewed_head=OLD_HEAD)
    third = next_round(r, second.payload["doc_sha256"], 3)
    clean_lane(r)
    corrupt_event(r, third.id, payload=dict(third.payload, prior_receipt=first.id))
    refused_before_merge(r, "receipt_prior_mismatch", str(third.id))


@pytest.mark.parametrize("form", ["absent", "bare-string", "other-key", "upper-case", "trailing-space"])
def test_earlier_round_without_an_exact_prior_link_refuses(ledger_rig, form):
    from hashlib import sha256
    r = ledger_rig
    first = old_round_one(r)
    second = next_round(r, first.payload["doc_sha256"], 2, reviewed_head=OLD_HEAD)
    digest = first.payload["doc_sha256"]
    value = stored_document(r, second)
    if form == "absent":
        del value["prior_receipt"]
    else:
        value["prior_receipt"] = {"bare-string": digest, "other-key": {"digest": digest},
                                  "upper-case": {"sha256": digest.upper()},
                                  "trailing-space": {"sha256": digest + " "}}[form]
    replace_runner_document(r, second, value)
    next_round(r, sha256(json.dumps(value).encode()).hexdigest(), 3)
    clean_lane(r)
    refused_before_merge(r, "receipt_prior_mismatch", str(second.id))


@pytest.mark.parametrize("when", ["before-the-run", "between-the-passes"])
def test_group_sibling_joining_a_named_slot_later_refuses(ledger_rig, when):
    from ledger import open_ledger
    r = ledger_rig
    _, source, data = carried_round_two(r)
    # The third round names the plain r2; the group sibling is recorded after it.
    next_round(r, source.payload["doc_sha256"], 3)
    clean_lane(r)
    if when == "before-the-run":
        sibling = settle_round_two(r, source, data, group=True)
        refused_before_merge(r, "receipt_settlement_group_unsupported", f"{sibling.id} group")
        return
    transport = r.fake.transport()
    added = []

    class ChangingGh:
        def run(self, argv):
            if not added and argv[:2] == ["api", f"repos/{r.repo.slug}/git/ref/heads/main"]:
                added.append(settle_round_two(r, source, data, group=True))
            return transport.run(argv)

    result = r.run(gh=ChangingGh())
    assert added, "the sibling was never recorded"
    assert r.merge_calls() == [], f"merged past the chain check, exit {result.code}"
    assert result.reason == "receipt_settlement_group_unsupported", result.err
    with open_ledger(r.db, create=False) as lg:
        assert lg.events(kind="review.merge-intent") == []


def test_every_deciding_lane_chain_is_walked(ledger_rig):
    r = ledger_rig
    clean_lane(r)
    _, source, data = carried_round_two(r)
    sibling = settle_round_two(r, source, data, group=True)
    next_round(r, sibling.payload["doc_sha256"], 3)
    refused_before_merge(r, "receipt_settlement_group_unsupported", f"{sibling.id} group")


def test_chain_of_a_lane_whose_newest_round_crashed_is_walked(ledger_rig):
    from test_receipt_writer import document, write
    r = ledger_rig
    clean_lane(r)
    write(r, document(r))
    _, source, data = carried_round_two(r, lane="third")
    sibling = settle_round_two(r, source, data, group=True)
    next_round(r, sibling.payload["doc_sha256"], 3, lane="third", verdict="crashed", open_bugs=None)
    refused_before_merge(r, "receipt_settlement_group_unsupported", f"{sibling.id} group")


@pytest.mark.parametrize("stage", ["receipts", "open_bugs", "hardening"])
def test_plain_chain_tokens_hold_only_the_deciding_receipts(ledger_rig, stage):
    r = ledger_rig
    thirds = []
    # Both lanes share heads, and r1 and r2 share one: only lane and round keep their slots apart.
    for changes in ({}, {"lane": "claude", "served_model": "claude-opus-x"}):
        first = old_round_one(r, reviewed_head=OLD_HEAD, **changes)
        second = next_round(r, first.payload["doc_sha256"], 2, reviewed_head=OLD_HEAD, **changes)
        thirds.append(next_round(r, second.payload["doc_sha256"], 3, **changes))
    identities = receipt_identities(*thirds)
    expected = {"receipts": (identities, None, None), "open_bugs": (identities, ()),
                "hardening": (identities, (), tuple((e.id, ()) for e in thirds))}
    assert getattr(r.port, stage)(r.subject, ITEM) == expected[stage]


def test_invalid_ordinary_settlement_in_an_earlier_round_refuses(ledger_rig):
    r = ledger_rig
    _, source, data = carried_round_two(r)
    sibling = settle_round_two(r, source, data, settle_reason="Too short.")
    next_round(r, sibling.payload["doc_sha256"], 3)
    clean_lane(r)
    refused_before_merge(r, "receipt_settlement_invalid", f"{sibling.id} record")


@pytest.mark.parametrize("damage,name", [
    ("missing", "receipt_doc_missing"), ("path", "receipt_doc_not_inline"),
    ("bytes", "receipt_doc_altered")])
def test_settlement_document_is_verified_inline(ledger_rig, damage, name):
    import base64
    from ledger import open_ledger
    r = ledger_rig
    _, _, sibling, _, data = settlement_chain(r)
    with open_ledger(r.db, create=False) as lg:
        attached = next(e for e in lg.events(kind="doc.attached")
                        if e.payload["sha256"] == sibling.payload["doc_sha256"])
    payload = dict(attached.payload)
    if damage == "missing":
        payload["role"] = "other"
    elif damage == "bytes":
        payload["content_b64"] = base64.b64encode(data + b"\n ").decode()
    else:
        root = Path(str(r.db) + ".documents")
        root.mkdir()
        (root / "settlement.json").write_bytes(data)
        payload.pop("content_b64")
        payload["path"] = "settlement.json"
    corrupt_event(r, attached.id, payload=payload)
    result = r.run()
    assert (result.code, result.reason) == (2, name), result.err
    assert r.merge_calls() == []


@pytest.mark.parametrize("shape", ["settled", "adjudicated", "cell", "verdict-settled", "verdict-adjudicated"])
def test_synthetic_settlement_shapes_still_refuse(ledger_rig, shape):
    r = ledger_rig
    first, _ = r.pair()
    payload = dict(first.payload)
    if shape == "cell":
        payload["findings"] = [{"id": "f.py:1#x", "cell": "settled"}]
    elif shape.startswith("verdict-"):
        payload["verdict"] = shape.removeprefix("verdict-")
    else:
        payload[shape] = True
    corrupt_event(r, first.id, payload=payload)
    refused("receipt_settlement_unsupported", r.port.receipts, r.subject, ITEM)


def test_unknown_payload_version_refuses(ledger_rig):
    r = ledger_rig
    first, _ = r.pair()
    corrupt_event(r, first.id, version=2)
    refused("receipt_version_unsupported", r.port.receipts, r.subject, ITEM)


@pytest.mark.parametrize("stage", ["receipts", "hardening"])
@pytest.mark.parametrize("damage", ["bytes", "path", "missing"])
def test_receipt_document_is_verified_inline(ledger_rig, damage, stage):
    from ledger import open_ledger
    r = ledger_rig
    first, _ = r.pair()
    with open_ledger(r.db, create=False) as lg:
        document = next(e for e in lg.events(kind="doc.attached") if e.payload["sha256"] == first.payload["doc_sha256"])
    payload = dict(document.payload)
    if damage == "bytes":
        payload["content_b64"] = "e30="
        name = "receipt_doc_altered"
    elif damage == "path":
        import base64
        root = Path(str(r.db) + ".documents")
        root.mkdir()
        (root / "receipt.json").write_bytes(base64.b64decode(payload.pop("content_b64")))
        payload["path"] = "receipt.json"
        name = "receipt_doc_not_inline"
    else:
        payload["role"] = "other"
        name = "receipt_doc_missing"
    corrupt_event(r, document.id, payload=payload)
    refused(name, getattr(r.port, stage), r.subject, ITEM)


@pytest.mark.parametrize("mismatch", ["event_only", "document_only", "event_nit"])
def test_hardening_binds_event_cells_to_document_ids(ledger_rig, mismatch):
    from test_receipt_runner_documents import cells, entry
    r = ledger_rig
    if mismatch == "event_only":
        event = r.writer_receipt()
        payload = dict(event.payload, findings=[{"id": "f.py:1#other", "cell": "harden"}])
        r.followup("f.py:1#other")
    else:
        event = r.writer_receipt(findings=[entry("Harden this", "harden")], cells=cells(harden=1))
        ident = event.payload["findings"][0]["id"]
        payload = dict(event.payload, findings=[] if mismatch == "document_only" else
                       [{"id": ident, "cell": "nit"}])
        r.followup(ident)
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    corrupt_event(r, event.id, payload=payload)
    with pytest.raises(Refusal) as exc:
        r.port.hardening(r.subject, ITEM)
    assert (exc.value.name, exc.value.detail) == ("receipt_document_inconsistent", str(event.id)), exc.value.line()


def test_resolved_carried_harden_does_not_need_a_followup(ledger_rig):
    from test_receipt_runner_documents import entry, first_round, root, second_round
    from test_receipt_writer import write
    r = ledger_rig
    harden = entry("Resolved harden", "harden")
    first = first_round(r, [harden])
    write(r, second_round(r, first, hardened_carried=[
        dict(harden, residual_root=root("f.py", 1, "Resolved harden"))],
        resolved_carried=[dict(harden)]))
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    token = r.port.hardening(r.subject, ITEM)
    assert token[1] == (), "resolved carried harden must not require a follow-up"
    assert all(ids == () for _, ids in token[2])


def test_verified_document_that_cannot_derive_refuses_at_hardening(ledger_rig):
    r = ledger_rig
    event, _ = r.pair()
    from ledger import open_ledger
    from ledger.verbs.doc import verified_content
    r.port.database_paths()
    with open_ledger(r.db, create=False) as lg:
        attached = next(e for e in lg.events(kind="doc.attached")
                        if e.payload["sha256"] == event.payload["doc_sha256"])
    value = json.loads(verified_content(attached, r.port.root))
    value.pop("pr_repo")
    replace_runner_document(r, event, value)
    refused("receipt_repository_missing", r.port.hardening, r.subject, ITEM)


def test_hardening_token_retains_document_ids_under_a_block(ledger_rig):
    r = ledger_rig
    first, event = r.overlap_receipt()
    origin = first.payload["findings"][0]["id"]
    r.followup(origin)
    token = r.port.hardening(r.subject, ITEM)
    assert (event.id, (event.payload["findings"][0]["id"],)) in token[2]
    assert token[1][0][0] == origin


def test_informal_review_and_document_are_not_receipts(ledger_rig):
    r = ledger_rig
    r.append("review.recorded", {"round": 1, "reviewer": "lane", "verdict": "pass"})
    r.cli("doc", "add", ITEM, "-", "--role", "review-receipt", stdin={"verdict": "approved"})
    refused("receipts_missing", r.port.receipts, r.subject, ITEM)
    first, second = r.pair()
    corrupt_event(r, first.id, kind="review.receipt-forged")
    corrupt_event(r, second.id, kind="review.receipt-forged")
    refused("receipts_missing", r.port.receipts, r.subject, ITEM)


def test_generic_cli_cannot_write_receipt(ledger_rig):
    r = ledger_rig
    first = r.receipt()
    env = dict(os.environ, PYTHONPATH=str(r.plugin), LEDGER_HARNESS="pytest")
    done = subprocess.run([sys.executable, "-m", "ledger", "--json", "--db", str(r.db),
        "append", "--kind", "review.receipt", "--item", ITEM, "--payload", json.dumps(first.payload)],
        cwd=r.db.parent, env=env, text=True, capture_output=True)
    assert done.returncode != 0
    from ledger import open_ledger
    with open_ledger(r.db, create=False) as lg:
        assert [e.id for e in lg.events(kind="review.receipt")] == [first.id]


@pytest.mark.parametrize("forgery", ["elect", "raw", "typed", "annotated"])
def test_forged_grants_reach_real_standing_and_refuse(ledger_rig, forgery):
    r = ledger_rig
    r.receipt(findings=[{"id": "f.py:1#x", "cell": "block"}])
    r.receipt("claude")
    grant_id = waiver_grant_id(r.subject.repo, 7, "f.py:1#x")
    if forgery in ("typed", "annotated"):
        r.grant(grant_id, label="Other: granted" if forgery == "typed" else "granted",
                annotations={"notes": "only docs"} if forgery == "annotated" else None, raw=True)
    else:
        asked = r.append("decision.asked", {"question_id": grant_id, "question": "Stand?",
            "scope": "test", "options": [{"label": "granted", "description": "Stand"},
                                       {"label": "withdrawn", "description": "Withdraw"}]})
        quote = r.cli("append", "--kind", "utterance.captured", "--item", ITEM,
                      "--payload", '{"text":"granted","origin":"person"}',
                      "--provenance-class", "submitted-prompt")["event"]["id"]
        payload = {"question": "Stand?", "chosen": "granted", "chosen_description": "Stand",
            "rejected": ["withdrawn"], "scope": "test", "quote_ref": quote, "quotes": ["granted"],
            "question_id": grant_id, "asked_event_id": asked.id}
        if forgery == "raw":
            r.cli("append", "--kind", "decision.elected", "--item", ITEM, "--payload", json.dumps(payload))
        else:
            r.cli("elect", ITEM, "--question", "Stand?", "--chosen", "granted",
                  "--chosen-description", "Stand", "--rejected", "withdrawn", "--scope", "test",
                  "--quote-ref", str(quote), "--quote", "granted", "--ask", str(asked.id))
    from ledger.verbs import CliError
    with pytest.raises(CliError, match="UNVERIFIED"):
        r.port.standing(grant_id)
    refused("open_bug_unwaived", r.port.open_bugs, r.subject, ITEM)


def test_withdrawn_cite_and_old_election_cannot_lift_cap(ledger_rig):
    from ledger import open_ledger
    from ledger.receipts import write_grant_cite
    r = ledger_rig
    prior = None
    for n in range(1, 5):
        prior = r.receipt(round_=n, **({} if prior is None else {"prior_receipt": prior.id}))
    r.receipt("claude")
    grant_id = "grant:review-round-past-cap"
    r.grant(grant_id)
    with open_ledger(r.db, create=False) as lg:
        write_grant_cite(lg, ITEM, repo=r.subject.repo, pr=7, round=4, scope="test")
    assert r.port.round_cap(r.subject, ITEM)
    r.grant(grant_id, label="withdrawn")
    refused("review_round_not_granted", r.port.round_cap, r.subject, ITEM)
    r.grant(grant_id)
    refused("review_round_cite_stale", r.port.round_cap, r.subject, ITEM)


def test_checkout_local_ledger_never_executes(ledger_rig, tmp_path):
    r = ledger_rig
    checkout = tmp_path / "checkout"
    (checkout / "ledger").mkdir(parents=True)
    marker = tmp_path / "imported"
    (checkout / "ledger" / "__init__.py").write_text(f"open({str(marker)!r}, 'w').write('executed')\nraise RuntimeError('local ledger')\n")
    from test_arguments import runtime_probe
    done = runtime_probe(checkout, r.plugin)
    assert not marker.exists(), "checkout-local ledger code executed"
    assert done.returncode == 2
    assert done.stderr.startswith("receipt_store_in_temp_root:"), done.stderr
    admitted = runtime_probe(checkout, r.plugin, check=r.plugin_check)
    assert not marker.exists(), "checkout-local ledger code executed"
    assert admitted.returncode == 0, admitted.stderr
    assert admitted.stdout == str(r.plugin / "ledger" / "__init__.py") + "\n"


def test_database_in_git_tree_is_rejected_before_open(ledger_rig):
    r = ledger_rig
    (r.db.parent / ".git").mkdir()
    result = r.run()
    assert result.reason == "receipt_store_in_lane_root", result.err
    assert r.fake.calls() == []


@pytest.mark.parametrize("body", ["", "Waiver: f.py:1 — grant\nReview round grant: r9 — grant\nHardening: f.py:1 — ticket"])
def test_body_authority_lines_do_not_change_decision(ledger_rig, body):
    r = ledger_rig
    r.documented_receipt()
    r.documented_receipt("claude")
    r.repo.pull_record["body"] = body
    result = r.run()
    assert result.code == 0, result.err
    assert len(r.merge_calls()) == 1


def test_concurrent_intents_have_one_winner(ledger_rig):
    from concurrent.futures import ThreadPoolExecutor
    from review_gate.ledger_records import LedgerRecords
    r = ledger_rig
    key = merge_key(r.subject.repo, 7, r.subject.head)
    ports = [LedgerRecords(str(r.db), plugin_check=r.plugin_check),
             LedgerRecords(str(r.db), plugin_check=r.plugin_check)]
    for port in ports:
        port.database_paths()

    def start(port):
        try:
            port.write_intent(ITEM, key)
            return "created"
        except Refusal as exc:
            return exc.name

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, ports))
    assert sorted(results) == ["created", "merge_intent_unreconciled"]


@pytest.mark.parametrize("state,head", [("OPEN", None), ("MERGED", oid("other"))])
def test_recovery_needs_live_merged_head(ledger_rig, state, head):
    r = ledger_rig
    key = merge_key(r.subject.repo, 7, r.subject.head)
    r.port.write_intent(ITEM, key)
    r.repo.merged.update(state=state, merged=state == "MERGED", headRefOid=head)
    result = r.run(recovery=True)
    assert result.reason == "merge_intent_unreconciled", result.err
    assert r.port.merge_state(ITEM, key) == "started"
    assert r.merge_calls() == []


@pytest.mark.parametrize("window", ["before-intent", "intent-only", "merged", "done", "one-close"])
def test_crash_windows_reconcile_without_repeating_merge(ledger_rig, window):
    from ledger import open_ledger
    r = ledger_rig
    key = merge_key(r.subject.repo, 7, r.subject.head)
    if window != "before-intent":
        r.port.write_intent(ITEM, key)
    if window == "intent-only":
        r.repo.merged.update(state="OPEN", merged=False)
    if window in ("done", "one-close"):
        r.port.write_finished(ITEM, key, oid("merge"))
    if window == "one-close":
        r.port.close_items((ITEM,), r.subject.url, r.subject.head)
    result = r.run(recovery=True)
    if window in ("before-intent", "intent-only", "merged"):
        assert result.code == 2, result.err
        # A started intent over a merged read is never finished by recover: the key stays started.
        assert result.reason == {"before-intent": "merge_intent_missing", "intent-only": "merge_intent_unreconciled",
                                 "merged": "merge_not_by_gate"}[window], result.err
        assert r.port.merge_state(ITEM, key) == ("absent" if window == "before-intent" else "started")
    else:
        assert result.code == 0, result.err
        with open_ledger(r.db, create=False) as lg:
            assert lg.item(ITEM)["status"] == "closed"
        assert r.run(recovery=True).code == 0
    assert r.merge_calls() == []


def test_version_and_package_origin_are_required_before_database_paths(ledger_rig, tmp_path):
    from ledger_rig import plugin_check_for
    from review_gate.ledger_runtime import load_ledger
    r = ledger_rig
    checkout = tmp_path / "bad-plugin"
    (checkout / ".claude-plugin").mkdir(parents=True)
    (checkout / ".claude-plugin" / "plugin.json").write_text('{"name":"ledger-hooks","version":"0.4.0"}')
    check = plugin_check_for(r.plugin_check, checkout, r.plugin)
    refused("ledger_version_unsupported", load_ledger, check)
    (checkout / ".git").mkdir()
    refused("receipt_store_in_lane_root", load_ledger, check)


def test_D01_base_port_refuses_rerun_only_slot(ledger_rig):
    from test_receipt_writer import assert_inline, document, failed_document, rerun_document, write
    r = ledger_rig
    first_data = failed_document(r)
    first = write(r, first_data)
    final_data = rerun_document(r, first)
    final = write(r, final_data)
    other_data = document(r, lane="claude", served_model="claude-opus-x")
    other = write(r, other_data)
    for event, data in [(first, first_data), (final, final_data), (other, other_data)]:
        assert_inline(r, event, data)
    refused("receipt_settlement_unsupported", r.port.receipts, r.subject, ITEM)


@pytest.mark.parametrize("kind", ["adjudicated", "settled"])
def test_D02_base_port_refuses_correction_of_rerun(ledger_rig, kind):
    from test_receipt_writer import assert_inline, document, failed_document, rerun_document, write
    r = ledger_rig
    first_data = failed_document(r)
    first = write(r, first_data)
    attempt_data = rerun_document(r, first, **({"verdict": "unparseable", "open_bugs": None}
                                              if kind == "adjudicated" else {}))
    attempt = write(r, attempt_data)
    correction = dict(json.loads(attempt_data), verdict="approved", open_bugs=0)
    correction["adjudicated_from" if kind == "adjudicated" else "settled_from"] = {
        "sha256": attempt.payload["doc_sha256"]}
    correction_data = json.dumps(correction).encode()
    final = write(r, correction_data)
    other_data = document(r, lane="claude", served_model="claude-opus-x")
    other = write(r, other_data)
    for event, data in [(first, first_data), (attempt, attempt_data),
                        (final, correction_data), (other, other_data)]:
        assert_inline(r, event, data)
    refused("receipt_settlement_unsupported", r.port.receipts, r.subject, ITEM)


def test_D03_base_port_keeps_plain_deciding_identities(ledger_rig):
    from test_receipt_writer import accepted, assert_inline, document, write
    r = ledger_rig
    data = document(r)
    other_data = document(r, lane="claude", served_model="claude-opus-x")
    first, other = write(r, data), write(r, other_data)
    assert_inline(r, first, data)
    assert_inline(r, other, other_data)
    token = accepted(r.port.receipts, r.subject, ITEM)
    assert {identity[0] for identity in token[0]} == {first.id, other.id}
