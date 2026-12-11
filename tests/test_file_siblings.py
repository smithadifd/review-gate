"""The file store's sibling readers: adjudications, settlements, the retired forms and what is gone."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os

import pytest

from review_gate import file_store as fs
from review_gate.refusal import Refusal

from rig import make_store
from test_file_store import snapshot

GUARDS = ("guarded/**",)
OPENAI, ANTHROPIC = "openai/gpt-test", "anthropic/claude-test"
# The review lane and launch kind of each model's family.
WORDS = {OPENAI: ("sol", "lane-launch"), ANTHROPIC: ("claude-empirical", "claude-p")}
HEAD1, HEAD2 = "1" * 40, "2" * 40
INDEX = "review-run.index"
ONE, TWO = "pr-7-sol-r1", "pr-7-sol-r2"
ADJUDICATED, SETTLED, REPARSED = TWO + "-adjudicated", TWO + "-settled", TWO + "-reparsed"
FIRST, SECOND, OPEN = b"first turn\n", b"second turn\n", b"open turn\n"


def entry(cell="block", path="lib/p.py", line=7, description="the path reads the wrong field", evidence="probed"):
    reach, breaks = {"block": ("lane", "gate"), "harden": ("owner", "data")}[cell]
    return {"file": path, "line": line, "description": description, "reach": reach, "breaks": breaks,
            "evidence": evidence, "cell": cell, "cell_reason": None}


A = entry()
B = entry(path="lib/q.py", line=3, description="the second path skips the check")
H = entry("harden", "lib/h.py", 5, "the cache is read twice")


def ident(found) -> str:
    return "%s:%d@%s" % (found["file"], found["line"], hashlib.sha256(found["description"].encode()).hexdigest()[:16])


def document(round_number=2, head=HEAD2, findings=(), blocks=(), hardened=(), **extra) -> dict:
    cells = {name: sum(each["cell"] == name for each in findings) for name in ("block", "harden", "nit")}
    cells["block"] += len(blocks)
    doc = {"lane": "sol", "served_model": OPENAI, "requested_model": OPENAI, "pr_repo": "example/repo", "pr": 7,
           "reviewed_head": head, "round": round_number, "tier": "code", "counts_toward_cap": True,
           "changed_files_sha256": "c" * 64, "base": HEAD1, "verdict": "approved", "open_bugs": cells["block"],
           "severity_rubric": "v2", "findings": list(findings), "blocks_carried": list(blocks),
           "hardened_carried": list(hardened), "nits_carried": [], "resolved_carried": [], "cells": cells}
    if round_number > 1:
        doc.update(reconcile_base=HEAD1, reconcile_diff_sha256="d" * 64, blind_violated=[],
                   prior_receipt={"sha256": "e" * 64})
    doc.update(extra)
    return doc


def first(**extra) -> dict:
    return document(1, HEAD1, [A, B, H], **extra)


def second(**extra) -> dict:
    return document(blocks=[A, B], hardened=[H], **extra)


def data_of(doc) -> bytes:
    return json.dumps(doc).encode("utf-8")


def digest(doc) -> str:
    return hashlib.sha256(data_of(doc)).hexdigest()


def line(data, relative) -> str:
    return "\t".join([hashlib.sha256(data).hexdigest(), relative, HEAD2, "sol", "2", "7", ""]) + "\n"


def put(store, name, doc) -> str:
    """Write a receipt and append its index line, as its writer does; return its path."""
    path = store.root / name / "review-run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data_of(doc))
    with (store.root / INDEX).open("a", encoding="utf-8") as handle:
        handle.write(line(data_of(doc), path.relative_to(store.root).as_posix()))
    return str(path)


def archive(found, suffix=".raw", directory=SETTLED) -> str:
    return "%s/settle-%s%s" % (directory, hashlib.sha256(ident(found).encode()).hexdigest()[:16], suffix)


def turn(model, output, path) -> dict:
    lane, kind = WORDS[model]
    return {"lane": lane, "launch_kind": kind, "served_model": model, "command": "pytest tests/test_p.py",
            "red": 1, "green": 0, "output_sha256": hashlib.sha256(output).hexdigest(), "output_path": path}


def record(found, kind="lane-probe", models=(OPENAI, ANTHROPIC)) -> dict:
    settle = {"kind": kind, "prior": ident(found), "root": ident(found), "raised_head": HEAD1,
              "touched_hunks": [[[found["line"], 1], [found["line"], 2]]]}
    if kind == "lane-probe":
        settle["lane_probe"] = turn(models[0], FIRST, archive(found))
        if found["cell"] == "block":
            settle["lane_probe"]["second"] = turn(models[1], SECOND, archive(found, ".second.raw"))
    else:
        text = "the guard now reads the second field"
        settle["quote"] = {"prompt_sha256": "5" * 64, "quote": text, "answer": "Settle: fixed — " + text,
                           "region": {"file": found["file"], "first": 1, "last": 9, "sha256": "6" * 64},
                           "requested_model": OPENAI, "served_model": models[0]}
    return settle


def open_record() -> dict:
    return {"prior": ident(B), "root": ident(B), "answer": "open", "lane": "sol", "launch_kind": "lane-launch",
            "served_model": OPENAI, "why": "the test passes without the fix",
            "output_sha256": hashlib.sha256(OPEN).hexdigest(), "output_path": archive(B)}


def settlement_of(source, name=TWO, moved=None, **extra) -> dict:
    """The settled sibling of ``source``: A fixed by a lane's two turns, B left open by a third."""
    doc = deepcopy(source)
    moved = record(A) if moved is None else moved
    doc.update(settled_from={"receipt": f"{name}/review-run.json", "sha256": digest(source)},
               settled_by="seat", settled_at="2026-01-01T00:00:00Z",
               settle_reason="the named test went red unfixed and green at head",
               fixed_by_delta=[dict(A, settle=moved)], settle_open=[open_record()],
               blocks_carried=[deepcopy(B)], open_bugs=1)
    doc["cells"]["block"] = 1
    doc.update(extra)
    return doc


def adjudication_of(source, **extra) -> dict:
    doc = dict(deepcopy(source), verdict="approved", open_bugs=2, adjudicated_by="seat",
               adjudication_reason="the raw output ends in an approval",
               adjudicated_from={"receipt": f"{TWO}/review-run.json", "sha256": digest(source)})
    doc.update(extra)
    return doc


def write_archives(store) -> None:
    for relative, data in ((archive(A), FIRST), (archive(A, ".second.raw"), SECOND), (archive(B), OPEN)):
        (store.root / relative).write_bytes(data)


@pytest.fixture
def store(tmp_path):
    made = make_store(tmp_path, "receipts")
    (made.root / INDEX).write_text("", encoding="utf-8")
    return made


def rounds(store, two=None) -> tuple:
    return put(store, ONE, first()), put(store, TWO, two or second())


def settled(store, two=None, **changes) -> tuple:
    """Round 1, round 2 and round 2's settled sibling with its archives; return their paths."""
    two = two or second()
    one, source = rounds(store, two)
    sibling = put(store, SETTLED, settlement_of(two, **changes))
    write_archives(store)
    return one, source, sibling


def adjudicated(store, settle=False, **changes) -> tuple:
    two = second(verdict="unparseable", open_bugs=None)
    one, source = rounds(store, two)
    approved = adjudication_of(two, **changes)
    paths = [one, source, put(store, ADJUDICATED, approved)]
    if settle:
        paths.append(put(store, SETTLED, settlement_of(approved, ADJUDICATED)))
        write_archives(store)
    return tuple(paths)


def read(store, guards=GUARDS) -> tuple:
    root = str(store.root)
    return fs.read_in_place(root, fs.collect(root), guard_patterns=guards)


def refused(call, *args, **kwargs) -> Refusal:
    with pytest.raises(Refusal) as caught:
        call(*args, **kwargs)
    return caught.value


def refuses(store, name, why=None) -> Refusal:
    """``why`` starts what the detail says after the receipt's path: a temp path never matches it."""
    found = refused(read, store)
    assert found.name == name, found.line()
    if why is not None:
        _, marker, said = found.detail.partition("review-run.json ")
        assert (said if marker else found.detail).startswith(why), found.line()
    return found


# ---- precedence ----


def test_a_store_with_no_sibling_replaces_nothing(store):
    rounds(store)
    assert read(store) == (set(), set(), set())


def test_a_settled_sibling_stands_for_its_receipt(store):
    _, source, sibling = settled(store)
    root = str(store.root)
    found = fs.collect(root)
    assert [path for path, _ in found] == [str(store.root / ONE / "review-run.json"), source, sibling]
    assert read(store) == ({source}, {sibling}, set())
    assert fs.settlements(root, found, guard_patterns=GUARDS) == {source: sibling}
    assert fs.adjudications(root, found, guard_patterns=GUARDS) == {}
    assert fs.reparsings(root, found, guard_patterns=GUARDS) == {}


def test_an_adjudication_stands_for_its_receipt(store):
    _, source, approved = adjudicated(store)
    root = str(store.root)
    assert read(store) == ({source}, set(), set())
    assert fs.adjudications(root, fs.collect(root), guard_patterns=GUARDS) == {source: approved}


def test_a_settlement_of_an_adjudication_stands_for_both(store):
    _, source, approved, sibling = adjudicated(store, settle=True)
    root = str(store.root)
    assert read(store) == ({source, approved}, {sibling}, set())
    assert fs.settlements(root, fs.collect(root), guard_patterns=GUARDS) == {source: sibling}


def test_a_finding_raised_in_an_earlier_round_of_the_row_settles(store):
    settled(store)
    put(store, "pr-7-sol-r3", document(3, "3" * 40, blocks=[B], hardened=[H]))
    assert len(read(store)[1]) == 1


@pytest.mark.parametrize("name", ["pr-7-other-r1", "pr-7-sol-r3"], ids=["another-row", "a-later-round"])
def test_a_finding_raised_outside_the_earlier_rounds_of_the_row_does_not_settle(store, name):
    put(store, name, first())
    put(store, TWO, second())
    put(store, SETTLED, settlement_of(second()))
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", "raised")


# ---- the family check ----


def test_a_block_settled_on_the_other_family_refuses(store):
    settled(store, moved=record(A, models=(ANTHROPIC, OPENAI)))
    refuses(store, "receipt_settlement_invalid", "lane_probe")


def test_a_block_settled_on_another_family_than_the_one_served_refuses(store):
    """The first turn is of the lane's family here; only the served model's family is against it."""
    sibling = settlement_of(second(served_model=ANTHROPIC))
    del sibling["settle_open"]
    rounds(store, second(served_model=ANTHROPIC))
    put(store, SETTLED, sibling)
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", "lane_probe")


def test_a_quote_by_the_other_family_refuses(store):
    quoted = entry(evidence="quoted")
    put(store, ONE, document(1, HEAD1, [quoted]))
    two = document(blocks=[quoted])
    put(store, TWO, two)
    sibling = settlement_of(two, fixed_by_delta=[dict(quoted, settle=record(quoted, "quote", (ANTHROPIC,)))],
                            blocks_carried=[], open_bugs=0, cells={"block": 0, "harden": 0, "nit": 0})
    del sibling["settle_open"]
    put(store, SETTLED, sibling)
    refuses(store, "receipt_settlement_invalid", "quote")


# ---- the retired forms ----


@pytest.mark.parametrize("marker", ["group", "member"])
def test_a_group_settled_sibling_refuses_by_name(store, marker):
    moved = record(A)
    if marker == "group":
        moved["group"] = {}
    else:
        moved["kind"] = "group-member"
    settled(store, moved=moved)
    found = refuses(store, "receipt_settlement_group_unsupported", "group")
    assert f"/{SETTLED}/review-run.json " in found.detail, found.line()


def test_a_group_record_in_a_receipt_with_no_sibling_refuses_by_name(store):
    put(store, ONE, document(1, HEAD1, [dict(A, settle={"group": {}})]))
    refuses(store, "receipt_settlement_group_unsupported")


def test_a_reparsed_sibling_refuses_by_name(store):
    rounds(store)
    put(store, REPARSED, second(reparsed_from={"sha256": digest(second())}))
    found = refuses(store, "receipt_reparse_unsupported", "reparse")
    assert f"/{REPARSED}/review-run.json " in found.detail, found.line()


# ---- what is gone ----


def gone(path) -> None:
    os.remove(path)


@pytest.mark.parametrize("which", [0, 1, 2], ids=["an-earlier-round", "the-source", "the-sibling"])
def test_an_indexed_receipt_that_is_gone_refuses(store, which):
    path = settled(store)[which]
    gone(path)
    found = refused(fs.collect, str(store.root))
    assert (found.name, found.detail.startswith(path + " ")) == ("receipt_indexed_file_missing", True), found


def test_an_adjudication_that_is_gone_refuses(store):
    gone(adjudicated(store)[2])
    assert refused(fs.collect, str(store.root)).name == "receipt_indexed_file_missing"


@pytest.mark.parametrize("which", [1, 2], ids=["the-source", "the-sibling"])
def test_a_receipt_that_went_after_the_collect_refuses_the_read(store, which):
    paths = settled(store)
    root = str(store.root)
    found = fs.collect(root)
    gone(paths[which])
    caught = refused(fs.read_in_place, root, found, guard_patterns=GUARDS)
    assert caught.name == "receipt_indexed_file_missing", caught.line()


def test_a_sibling_a_rerun_retired_is_passed_over(store):
    _, source, sibling = settled(store)
    gone(sibling)
    put(store, TWO, second(note="rerun"))
    assert read(store) == (set(), set(), set())
    assert source in [path for path, _ in fs.collect(str(store.root))]


def test_a_rerun_of_another_round_retires_nothing(store):
    sibling = settled(store)[2]
    gone(sibling)
    put(store, ONE, first(note="rerun"))
    assert refused(fs.collect, str(store.root)).name == "receipt_indexed_file_missing"


def test_old_bytes_put_back_under_a_gone_sibling_retire_nothing(store):
    sibling = settled(store)[2]
    put(store, TWO, second(note="rerun"))
    (store.root / TWO / "review-run.json").write_bytes(data_of(second()))
    gone(sibling)
    assert refused(fs.collect, str(store.root)).name == "receipt_indexed_file_missing"


def test_an_index_line_that_names_no_receipt_file_is_passed_over(store):
    rounds(store)
    with (store.root / INDEX).open("a", encoding="utf-8") as handle:
        handle.write(line(b"x", "grants/one.grant"))
    assert read(store) == (set(), set(), set())


@pytest.mark.parametrize("change", ["fewer", "more", "altered"])
def test_receipts_that_are_not_the_store_s_refuse(store, change):
    settled(store)
    root = str(store.root)
    found = fs.collect(root)
    if change == "fewer":
        found = found[:-1]
    elif change == "more":
        found = [*found, found[0]]
    else:
        found[-1] = (found[-1][0], dict(found[-1][1], open_bugs=0))
    assert refused(fs.read_in_place, root, found, guard_patterns=GUARDS).name == "receipt_store_changed"


# ---- archived outputs ----

ARCHIVES = {"first": (A, ".raw"), "second": (A, ".second.raw"), "open": (B, ".raw")}


def archived(store, which):
    return store.root / archive(*ARCHIVES[which])


def archive_refuses(store, which) -> None:
    field = {"first": "lane_probe (lane_probe.", "second": "lane_probe (lane_probe.second.",
             "open": "open (settle_open."}[which]
    refuses(store, "receipt_settlement_invalid", field + "output_")


@pytest.mark.parametrize("which", ["first", "open"])
def test_an_archived_output_with_other_bytes_refuses(store, which):
    settled(store)
    path = archived(store, which)
    path.write_bytes(path.read_bytes()[:-1] + b"!")
    archive_refuses(store, which)


@pytest.mark.parametrize("which", sorted(ARCHIVES))
def test_an_archived_output_that_is_absent_refuses(store, which):
    settled(store)
    archived(store, which).unlink()
    archive_refuses(store, which)


def test_a_changed_second_output_alone_refuses(store):
    settled(store)
    archived(store, "second").write_bytes(b"other\n")
    archive_refuses(store, "second")


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory"])
@pytest.mark.parametrize("which", sorted(ARCHIVES))
def test_an_archived_output_that_is_not_the_store_s_own_file_refuses(store, which, kind):
    settled(store)
    path = archived(store, which)
    kept = store.root.parent / "kept.raw"  # the same bytes, so only the kind of file is wrong
    os.replace(path, kept)
    if kind == "symlink":
        path.symlink_to(kept)
    elif kind == "hardlink":
        os.link(kept, path)
    else:
        path.mkdir()
    archive_refuses(store, which)


@pytest.mark.parametrize("where", ["above-the-store", "absolute", "another-name"])
def test_an_output_path_other_than_the_entry_s_archive_refuses(store, where):
    (store.root.parent / "outside.raw").write_bytes(FIRST)
    named = {"above-the-store": "../outside.raw", "absolute": str(store.root.parent / "outside.raw"),
             "another-name": f"{SETTLED}/other.raw"}[where]
    moved = record(A)
    moved["lane_probe"]["output_path"] = named
    settled(store, moved=moved)
    (store.root / SETTLED / "other.raw").write_bytes(FIRST)
    refuses(store, "receipt_settlement_invalid", "lane_probe (lane_probe.output_path=")


# ---- where a sibling sits and what it names ----


@pytest.mark.parametrize("name, doc, refusal, why", [
    (ONE, first(settled_from={"receipt": "x", "sha256": "0" * 64}), "receipt_settlement_invalid", "directory"),
    (ONE, first(adjudicated_from={"receipt": "x"}), "receipt_adjudication_invalid", "directory"),
    ("deep/" + SETTLED, first(settled_from={}), "receipt_settlement_invalid", "directory"),
    (SETTLED, second(), "receipt_settlement_invalid", "unmarked"),
    (ADJUDICATED, second(), "receipt_adjudication_invalid", "unmarked"),
    (REPARSED, second(), "receipt_reparse_invalid", "unmarked"),
    (SETTLED, [], "receipt_settlement_invalid", "unmarked"),
], ids=["settled-from-outside", "adjudicated-from-outside", "nested", "settled", "adjudicated", "reparsed",
        "not-an-object"])
def test_a_marker_and_its_directory_go_together(store, name, doc, refusal, why):
    put(store, name, doc)
    refuses(store, refusal, why)


def test_a_settled_directory_with_no_name_is_not_a_sibling_of_the_store_root(store):
    put(store, "", first(verdict="approved"))
    put(store, "-settled", dict(first(), settled_from={"receipt": "/review-run.json", "sha256": digest(first())}))
    refuses(store, "receipt_settlement_invalid", "directory")


@pytest.mark.parametrize("link, why", [
    ({"receipt": f"{ONE}/review-run.json"}, "source"),
    ({"verdict": "approved"}, "source"),
    ({"sha256": "0" * 64}, "digest"),
], ids=["another-receipt", "an-extra-key", "other-bytes"])
def test_a_settlement_that_does_not_name_its_source_refuses(store, link, why):
    rounds(store)
    sibling = settlement_of(second())
    sibling["settled_from"].update(link)
    put(store, SETTLED, sibling)
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", why)


def test_a_settlement_beside_an_adjudication_settles_the_adjudication(store):
    adjudicated(store)
    put(store, SETTLED, settlement_of(second(verdict="unparseable", open_bugs=None)))
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", "source")


def test_a_settlement_with_no_receipt_beside_it_refuses(store):
    put(store, ONE, first())
    put(store, SETTLED, settlement_of(second()))
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", "unindexed")


def test_a_settlement_of_a_settlement_refuses(store):
    sibling = settled(store)[2]
    again = settlement_of(second(), SETTLED)
    put(store, SETTLED + "-settled", again)
    assert os.path.exists(sibling)
    found = refuses(store, "receipt_settlement_invalid", "unindexed")
    assert f"/{SETTLED}-settled/review-run.json " in found.detail, found.line()


@pytest.mark.parametrize("link, why", [
    ({"receipt": f"{ONE}/review-run.json"}, "source"),
    ({"sha256": "0" * 64}, "digest"),
], ids=["another-receipt", "other-bytes"])
def test_an_adjudication_that_does_not_name_its_source_refuses(store, link, why):
    two = second(verdict="unparseable", open_bugs=None)
    rounds(store, two)
    approved = adjudication_of(two)
    approved["adjudicated_from"].update(link)
    put(store, ADJUDICATED, approved)
    refuses(store, "receipt_adjudication_invalid", why)


def test_an_adjudication_with_no_receipt_beside_it_refuses(store):
    put(store, ADJUDICATED, adjudication_of(second(verdict="unparseable", open_bugs=None)))
    refuses(store, "receipt_adjudication_invalid", "unindexed")


@pytest.mark.parametrize("settle", [False, True], ids=["adjudication", "settlement"])
def test_a_chain_the_grammar_refuses_takes_the_sibling_s_name(store, settle):
    rerun = {"sha256": "0" * 64}
    two = second(rerun_of=rerun) if settle else second(rerun_of=rerun, verdict="unparseable", open_bugs=None)
    rounds(store, two)
    put(store, SETTLED if settle else ADJUDICATED, settlement_of(two) if settle else adjudication_of(two))
    write_archives(store) if settle else None
    refuses(store, "receipt_settlement_invalid" if settle else "receipt_adjudication_invalid", "grammar")


def test_an_adjudication_that_clears_a_carried_block_refuses_the_store(store):
    adjudicated(store, blocks_carried=[], open_bugs=0)
    refuses(store, "receipt_adjudication_invalid", "carried")


def test_an_adjudication_that_moves_a_block_refuses_as_contradictory(store):
    adjudicated(store, fixed_by_delta=[dict(A, settle=record(A))])
    refuses(store, "receipt_contradictory", "fixed_by_delta")


@pytest.mark.parametrize("where", ["field", "moved"])
def test_a_settlement_may_not_change_path_metadata(store, where):
    sibling = settlement_of(second())
    if where == "field":
        sibling["result_path"] = "/elsewhere"
    else:
        sibling["fixed_by_delta"][0]["result_path"] = "/elsewhere"
    rounds(store)
    put(store, SETTLED, sibling)
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", "copied" if where == "field" else "partition")


def test_a_moved_entry_whose_tags_give_another_cell_refuses(store):
    wrong = dict(A, reach="owner", breaks="data")
    put(store, ONE, document(1, HEAD1, [wrong, B, H]))
    two = document(blocks=[wrong, B], hardened=[H])
    put(store, TWO, two)
    put(store, SETTLED, settlement_of(two, fixed_by_delta=[dict(wrong, settle=record(wrong))]))
    write_archives(store)
    refuses(store, "receipt_contradictory", "fixed_by_delta lib/p.py:7 cell=block")


def test_a_document_of_an_unexpected_shape_refuses_by_name(store):
    settled(store, two=second(round="2"))
    refuses(store, "receipt_reader_failed", "TypeError: ")


# ---- the guard patterns are the caller's ----

ENTRY_POINTS = [fs.read_in_place, fs.adjudications, fs.settlements, fs.reparsings]


@pytest.mark.parametrize("call", ENTRY_POINTS, ids=lambda call: call.__name__)
@pytest.mark.parametrize("patterns, name", [
    (None, "guard_set_missing"),
    ((), "guard_set_missing"),
    ([], "guard_set_missing"),
    ("guarded/**", "guard_set_malformed"),
    (["guarded/**", 1], "guard_set_malformed"),
], ids=["none", "empty-tuple", "empty-list", "a-string", "a-number"])
def test_no_guard_patterns_is_never_nothing_guarded(store, call, patterns, name):
    rounds(store)
    root = str(store.root)
    assert refused(call, root, fs.collect(root), guard_patterns=patterns).name == name


@pytest.mark.parametrize("pattern, normal", [
    ("synthetic/**/./x", "synthetic/**/x"),
    ("synthetic//**", "synthetic/**"),
    ("./**/x", "**/x"),
    ("synthetic/**/", "synthetic/**"),
    ("synthetic/gone/../**", "synthetic/**"),
])
def test_a_globstar_pattern_that_normalizing_changes_refuses(store, pattern, normal):
    rounds(store)
    found = refused(read, store, guards=("other/*", pattern))
    assert (found.name, found.detail) == ("guard_pattern_unnormalized", f"{pattern!r} has the normal form {normal!r}")


@pytest.mark.parametrize("pattern", ["synthetic/**/x", "**", "synthetic/**/..", "./synthetic/x", "synthetic/**x//y"])
def test_a_pattern_in_normal_form_or_with_no_globstar_segment_is_taken(store, pattern):
    rounds(store)
    assert read(store, guards=(pattern,)) == (set(), set(), set())


# ---- the store ----


def test_the_folder_checks_run_before_a_receipt_is_read(store):
    rounds(store)
    store.root.chmod(0o770)
    assert refused(fs.collect, str(store.root)).name == "receipt_store_permissions"


def test_reading_the_siblings_leaves_the_store_as_it_was(store):
    adjudicated(store, settle=True)
    before = snapshot(store.root)
    read(store)
    assert snapshot(store.root) == before
    archived(store, "second").write_bytes(b"other\n")
    before = snapshot(store.root)
    refuses(store, "receipt_settlement_invalid")
    assert snapshot(store.root) == before


# ---- the lane words ----


def probe_run(found) -> dict:
    run = {"exit": 1, "output_sha256": "3" * 64}
    return {"kind": "probe-run", "prior": ident(found), "root": ident(found), "raised_head": HEAD1,
            "touched_hunks": [[[found["line"], 1], [found["line"], 2]]],
            "probe": {"selector": "test:tests/test_p.py::test_p", "method": "reverse-apply",
                      "unfixed_tree": "d" * 40, "head_tree": "e" * 40, "red": run,
                      "green": {"exit": 0, "output_sha256": "4" * 64}}}


def put_settlement(store, sibling, two, one=None, names=(ONE, TWO, SETTLED)) -> str:
    """Round 1, round 2 and the settlement given, with A's and B's archives."""
    put(store, names[0], one or first())
    put(store, names[1], two)
    path = put(store, names[2], sibling)
    for found, suffix, data in ((A, ".raw", FIRST), (A, ".second.raw", SECOND), (B, ".raw", OPEN)):
        (store.root / archive(found, suffix, names[2])).write_bytes(data)
    return path


TURNS = {"first": ("lane_probe", "lane_probe"), "second": ("lane_probe", "lane_probe.second"),
         "open": ("open", "settle_open")}


def with_turn(store, which, **changes) -> None:
    moved, opened = record(A), open_record()
    {"first": moved["lane_probe"], "second": moved["lane_probe"]["second"], "open": opened}[which].update(changes)
    settled(store, moved=moved, settle_open=[opened])


@pytest.mark.parametrize("which", sorted(TURNS))
@pytest.mark.parametrize("lane", ["codex", "SOL", "sol ", "arbitrary"])
def test_a_turn_on_a_lane_that_is_no_review_lane_refuses(store, which, lane):
    with_turn(store, which, lane=lane, launch_kind="lane-launch")
    why, field = TURNS[which]
    refuses(store, "receipt_settlement_invalid", "%s (%s.lane=%r is not a review lane)" % (why, field, lane))


@pytest.mark.parametrize("which, kind", [
    ("first", "claude-p"), ("first", "Lane-Launch"), ("first", "lane-launch "),
    ("second", "lane-launch"), ("open", "claude-p"),
])
def test_a_turn_with_a_launch_kind_not_its_lane_s_refuses(store, which, kind):
    with_turn(store, which, launch_kind=kind)
    why, field = TURNS[which]
    refuses(store, "receipt_settlement_invalid", "%s (%s.launch_kind=%r is not lane " % (why, field, kind))


@pytest.mark.parametrize("which, lane, kind", [
    ("first", "claude-empirical", "claude-p"), ("second", "sol", "lane-launch"),
    ("open", "claude-empirical", "claude-p"),
])
def test_a_turn_served_by_another_family_than_its_lane_s_refuses(store, which, lane, kind):
    """The served model stays as it was, so only the lane's family is against it."""
    with_turn(store, which, lane=lane, launch_kind=kind)
    why, field = TURNS[which]
    refuses(store, "receipt_settlement_invalid", "%s (%s.served_model=" % (why, field))


def named(lane, served=OPENAI) -> tuple:
    """Both rounds of a row, naming this lane and served model."""
    return first(lane=lane, served_model=served), second(lane=lane, served_model=served)


@pytest.mark.parametrize("lane, served, models", [
    ("sol", ANTHROPIC, (ANTHROPIC, OPENAI)), ("lane-a", OPENAI, (OPENAI, ANTHROPIC)),
    ("claude-empirical", OPENAI, (OPENAI, ANTHROPIC)),
], ids=["sol-served-claude", "an-unknown-lane", "claude-served-gpt"])
def test_a_block_settled_off_the_family_of_its_receipt_s_lane_refuses(store, lane, served, models):
    one, two = named(lane, served)
    sibling = settlement_of(two, moved=record(A, models=models))
    del sibling["settle_open"]
    put_settlement(store, sibling, two, one)
    refuses(store, "receipt_settlement_invalid", "lane_probe (a block settles only on the family of its receipt's lane")


def answered(store, lane, served, answer, by) -> None:
    """A block moved by a probe run, and one left open with this answer by this model."""
    one, two = named(lane, served)
    opened = dict(open_record(), answer=answer, served_model=by, lane=WORDS[by][0], launch_kind=WORDS[by][1])
    put_settlement(store, settlement_of(two, moved=probe_run(A), settle_open=[opened]), two, one)


@pytest.mark.parametrize("lane, served, answer, by", [
    ("sol", ANTHROPIC, "open", ANTHROPIC), ("sol", ANTHROPIC, "disagree", OPENAI), ("lane-a", OPENAI, "open", OPENAI),
], ids=["open-by-the-served-family", "disagree-by-the-lane-s-family", "open-on-an-unknown-lane"])
def test_an_answer_on_a_block_that_does_not_pair_with_its_receipt_s_lane_refuses(store, lane, served, answer, by):
    answered(store, lane, served, answer, by)
    refuses(store, "receipt_settlement_invalid", "open (settle_open.answer=%r on a block does not pair" % answer)


@pytest.mark.parametrize("lane, answer, by", [
    ("sol", "open", OPENAI), ("sol", "disagree", ANTHROPIC), ("lane-a", "disagree", ANTHROPIC),
], ids=["open", "disagree", "disagree-on-an-unknown-lane"])
def test_an_answer_that_pairs_with_the_lane_is_read(store, lane, answer, by):
    answered(store, lane, OPENAI, answer, by)
    assert len(read(store)[1]) == 1


@pytest.mark.parametrize("turn_of_the_harden", ["moved", "open"])
def test_a_harden_is_not_held_to_the_family_of_its_receipt_s_lane(store, turn_of_the_harden):
    one, two = named("lane-a")
    sibling = settlement_of(two, fixed_by_delta=[], blocks_carried=[A, B], open_bugs=2,
                            cells={"block": 2, "harden": 0, "nit": 0})
    if turn_of_the_harden == "moved":
        sibling["resolved_carried"] = [dict(H, settle=record(H))]
        del sibling["settle_open"]
        data = FIRST
    else:
        sibling["settle_open"] = [dict(open_record(), prior=ident(H), root=ident(H), output_path=archive(H))]
        data = OPEN
    put(store, ONE, one)
    put(store, TWO, two)
    put(store, SETTLED, sibling)
    (store.root / archive(H)).write_bytes(data)
    assert len(read(store)[1]) == 1


# ---- the fallback lane ----


def fallback_rounds(**extra) -> tuple:
    return first(), second(lane="codex", **extra)


@pytest.mark.parametrize("form", ["lane-probe", "probe-run"])
def test_a_sol_row_whose_round_2_ran_on_the_fallback_lane_settles(store, form):
    one, two = fallback_rounds()
    sibling = put_settlement(store, settlement_of(two, moved=record(A) if form == "lane-probe" else probe_run(A)),
                             two, one)
    replaced, settlements_, _ = read(store)
    assert (replaced, settlements_) == ({str(store.root / TWO / "review-run.json")}, {sibling})


def not_raised(store, sibling, two, one=None, **where) -> None:
    put_settlement(store, sibling, two, one, **where)
    refuses(store, "receipt_settlement_invalid", "raised")


def test_a_fallback_round_settles_nothing_another_lane_raised(store):
    two = second(lane="codex")
    not_raised(store, settlement_of(two), two, first(lane="claude-empirical"))


def test_a_fallback_round_outside_a_sol_row_does_not_settle(store):
    names = ("pr-7-claude-empirical-r1", "pr-7-claude-empirical-r2", "pr-7-claude-empirical-r2-settled")
    two = second(lane="codex")
    not_raised(store, settlement_of(two, names[1], moved=probe_run(A)), two, names=names)


def test_a_fallback_round_with_no_round_number_in_its_directory_does_not_settle(store):
    names = (ONE, "pr-7-sol", "pr-7-sol-settled")
    two = second(lane="codex")
    not_raised(store, settlement_of(two, names[1], moved=probe_run(A)), two, names=names)


@pytest.mark.parametrize("number", [3, 2.0])
def test_a_fallback_round_other_than_round_2_does_not_settle(store, number):
    two = second(lane="codex", round=number)
    not_raised(store, settlement_of(two), two)


def test_a_fallback_round_served_by_another_family_does_not_settle(store):
    two = second(lane="codex", served_model=ANTHROPIC)
    sibling = settlement_of(two, moved=probe_run(A))
    del sibling["settle_open"]
    not_raised(store, sibling, two)


def test_a_fallback_settlement_that_resolves_a_harden_does_not_settle(store):
    two = second(lane="codex")
    sibling = settlement_of(two, resolved_carried=[dict(H, settle=record(H))])
    put(store, ONE, first())
    put(store, TWO, two)
    put(store, SETTLED, sibling)
    write_archives(store)
    (store.root / archive(H)).write_bytes(FIRST)
    refuses(store, "receipt_settlement_invalid", "raised")


def test_a_fallback_settlement_by_a_quote_does_not_settle(store):
    quoted = entry(evidence="quoted")
    two = document(blocks=[quoted], lane="codex")
    sibling = settlement_of(two, fixed_by_delta=[dict(quoted, settle=record(quoted, "quote"))],
                            blocks_carried=[], open_bugs=0, cells={"block": 0, "harden": 0, "nit": 0})
    del sibling["settle_open"]
    put(store, ONE, document(1, HEAD1, [quoted]))
    put(store, TWO, two)
    put(store, SETTLED, sibling)
    refuses(store, "receipt_settlement_invalid", "raised")


def test_a_settlement_of_an_adjudicated_fallback_round_does_not_settle(store):
    two = second(lane="codex", verdict="unparseable", open_bugs=None)
    approved = adjudication_of(two)
    put(store, ONE, first())
    put(store, TWO, two)
    put(store, ADJUDICATED, approved)
    put(store, SETTLED, settlement_of(approved, ADJUDICATED))
    write_archives(store)
    refuses(store, "receipt_settlement_invalid", "raised")


def test_a_sol_round_settles_nothing_a_fallback_round_raised(store):
    two = second()
    not_raised(store, settlement_of(two), two, first(lane="codex"))


@pytest.mark.parametrize("changes", [
    {"fixed_by_delta": None}, {"fixed_by_delta": ["x"]}, {"fixed_by_delta": [dict(A, settle="x")]},
], ids=["not-a-list", "not-an-object", "no-record"])
def test_a_malformed_fallback_settlement_refuses_as_any_other_does(store, changes):
    two = second(lane="codex")
    put_settlement(store, settlement_of(two, **changes), two)
    refuses(store, "receipt_settlement_invalid", "partition")


def test_a_fallback_settlement_of_a_receipt_that_is_no_object_refuses_by_name(store):
    two = second(lane="codex")
    sibling = settlement_of(two)
    sibling["settled_from"]["sha256"] = digest([])
    put_settlement(store, sibling, [])
    refuses(store, "receipt_settlement_invalid", "document")


# ---- a moved path that normalizes to nothing ----


def moved_nothing(store, path) -> None:
    """A guard-file block on ``path``, raised in round 1 and moved by a settlement."""
    found = dict(entry(path=path), breaks="evidence", cell_reason="guard-file")
    two = document(blocks=[found, B], hardened=[H])
    put(store, ONE, document(1, HEAD1, [found, B, H]))
    put(store, TWO, two)
    put(store, SETTLED, settlement_of(two, fixed_by_delta=[dict(found, settle=record(found))]))
    for each, suffix, data in ((found, ".raw", FIRST), (found, ".second.raw", SECOND), (B, ".raw", OPEN)):
        (store.root / archive(each, suffix)).write_bytes(data)


@pytest.mark.parametrize("pattern", ["", "."], ids=["a-guard-file-only-as-empty", "a-guard-file-only-as-dot"])
@pytest.mark.parametrize("path", ["a/..", "./"])
def test_a_moved_path_that_normalizes_to_nothing_refuses_when_one_reading_disagrees(store, path, pattern):
    moved_nothing(store, path)
    found = refused(read, store, guards=(pattern,))
    said = "cell=block cell_reason=guard-file, its tags give cell=harden cell_reason=None"
    assert (found.name, found.detail.endswith(said)) == ("receipt_contradictory", True), found.line()


@pytest.mark.parametrize("path", ["a/..", "./"])
def test_a_moved_path_that_normalizes_to_nothing_reads_when_both_readings_agree(store, path):
    moved_nothing(store, path)
    assert len(read(store, guards=("", "."))[1]) == 1
