"""The ported file-store rules: ids, hunks, reconcile, carry, validation and refusal names."""
import copy
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from receipt_policy import GUARD_PATTERNS
from review_gate import receipt_cells, reconcile as rc
from review_gate.receipt_cells import ReceiptPeers
from review_gate.refusal import Refusal

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
tag_cell = partial(rc.tag_cell, guard_patterns=GUARD_PATTERNS)
guard_file_drift = partial(rc.guard_file_drift, guard_patterns=GUARD_PATTERNS)
carry_guard_file_drift = partial(rc.carry_guard_file_drift, guard_patterns=GUARD_PATTERNS)
repeat_problem = partial(rc.repeat_problem, guard_patterns=GUARD_PATTERNS)
cell_problem = partial(rc.cell_problem, guard_patterns=GUARD_PATTERNS)
contradictions = partial(rc.refuse_cell_contradictions, guard_patterns=GUARD_PATTERNS)


def finding(**changes):
    return dict(dict(file="f.py", line=1, description="The check admits a bad record",
                     reach="lane", breaks="gate", evidence="probed", cell="block"), **changes)


def refused(name, call, *args, **kwargs):
    with pytest.raises(Refusal) as exc:
        call(*args, **kwargs)
    assert exc.value.name == name, exc.value.line()
    return exc.value.detail


def starts(value, prefix):
    assert isinstance(value, str) and value.startswith(prefix), f"expected {prefix!r}, got {value!r}"


def rubric(findings=(), hardened=(), **changes):
    findings = list(findings)
    cells = {name: sum(e["cell"] == name for e in findings) for name in ("block", "harden", "nit")}
    cells["block"] += len(changes.get("blocks_carried", []))
    doc = {"severity_rubric": "v2", "findings": findings, "hardened_carried": list(hardened),
           "cells": cells, "open_bugs": cells["block"], "lane": "sol", "round": 2,
           "pr": 7, "pr_repo": "o/w", "reviewed_head": HEAD, "verdict": "approved"}
    return doc | changes


# Cells and ids.

@pytest.mark.parametrize("key,words", [
    ("reach", ("Lane", "gate", "probed")), ("breaks", ("lane", "gate ", "probed")),
    ("evidence", ("lane", "gate", "[probed]")),
])
def test_unknown_cell_word_keeps_the_file_store_name(key, words):
    value = words[("reach", "breaks", "evidence").index(key)]
    detail = refused("cell_word_unknown", rc.cell, *words, True, False)
    assert detail == f"{key}={value!r}"
    entry = finding(**dict(zip(("reach", "breaks", "evidence"), words)))
    refused("cell_word_unknown", tag_cell, entry)


def test_cells_come_from_the_shared_table_and_guard_set():
    assert rc.cell("owner", "data", "probed", True, False) == ("harden", None)
    assert tag_cell(finding(file="src/core/a.py", breaks="evidence")) == ("block", "guard-file")
    assert tag_cell(finding(breaks="evidence")) == ("harden", None)


def test_id_locator_reads_only_an_id():
    ident = rc.carried_id(finding(file="a:b.py", line=12))
    assert rc.id_locator(ident) == ("a:b.py", 12)
    for near in ("f.py:1", "f.py:0@" + "a" * 16, "f.py:1@" + "a" * 15, "f.py:1@" + "A" * 16,
                 "f .py:1@" + "a" * 16, None, 7):
        assert rc.id_locator(near) is None, near


# Diff hunks.

DIFF = """diff --git a/f.py b/f.py
index 1111111..2222222 100644
--- a/f.py
+++ b/f.py
@@ -10,2 +10,3 @@ def a():
-one
-two
+one
+two
+three
@@ -20 +21 @@
-x
\\ No newline at end of file
+y
\\ No newline at end of file
diff --git a/mode.sh b/mode.sh
old mode 100644
new mode 100755
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1 @@
+x
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-x
diff --git "a/t\\tb" "b/t\\tb"
index 1111111..2222222 100644
Binary files differ
diff --git a/x b/y.py
--- a/x
+++ b/x
@@ -1 +1 @@
-a
+b
"""


def test_parse_hunks_reads_git_unified_zero():
    assert rc.parse_hunks(DIFF) == {
        "f.py": [{"pre": (10, 2), "post": (10, 3), "context": "def a():"},
                 {"pre": (20, 1), "post": (21, 1), "context": ""}],
        "mode.sh": [],
        "new.py": [{"pre": (0, 0), "post": (1, 1), "context": ""}],
        "gone.py": [{"pre": (1, 1), "post": (0, 0), "context": ""}],
        "t\tb": [],
        "x": [{"pre": (1, 1), "post": (1, 1), "context": ""}],
    }
    assert rc.parse_hunks("") == {}


START = "diff --git a/f.py b/f.py\n"


@pytest.mark.parametrize("text,where", [
    ("@@ -1 +1 @@\n", "-"),
    ("diff --git a/x b/y\n@@ -1 +1 @@\n-a\n+b\n", "-"),
    (START + "similarity index 90%\n", "f.py"),
    (START + "--- x/f.py\n", "f.py"),
    (START + '--- "a/f\\q"\n', "f.py"),
    (START + "@@ -1 +1\n", "f.py"),
    (START + "@@ -1 +1 @@\n+b\n-a\n", "f.py"),
    (START + "@@ -1 +1 @@\n a\n", "f.py"),
    (START + "@@ -1,2 +1 @@\n-a\n+b\n", "f.py"),
    (START + "@@ -1 +1 @@\n-a\n", "f.py"),
    (START + "@@ -1 +1 @@\n-a\n+b\n+c\n", "f.py"),
    (START + "@@ -1 +1 @@\n-a\n+b\nindex 1..2\n", "f.py"),
])
def test_parse_hunks_refuses_a_near_miss(text, where):
    assert refused("reconcile_diff_unparseable", rc.parse_hunks, text) == where


def test_diff_path_reads_git_quoting():
    assert rc.diff_path("plain\\t") == "plain\\t"
    assert rc.diff_path('"a\\tb\\\\c\\"d"') == 'a\tb\\c"d'
    assert rc.diff_path('"caf\\303\\251"') == "café"
    for near in ('"', '"open', '"a"b"', '"a\\q"', '"a\\30"', '"\\377"'):
        assert rc.diff_path(near) is None, near


# Matching a finding to its earlier raise.

HUNKS = {"f.py": [
    {"pre": (10, 2), "post": (10, 5), "context": "def a():"},
    {"pre": (40, 1), "post": (43, 2), "context": "def a():"},
    {"pre": (60, 1), "post": (65, 1), "context": ""},
    {"pre": (80, 1), "post": (85, 1), "context": ""},
]}


def match(prior_line, line, hunks=HUNKS):
    return rc.reconcile_match(finding(line=prior_line), finding(line=line), hunks)


@pytest.mark.parametrize("line,expected", [
    (30, ("mapped-line", False)), (36, ("mapped-line", False)), (37, None), (29, None),
])
def test_untouched_line_matches_within_the_window_of_where_it_moved(line, expected):
    assert match(30, line) == expected


def test_mapped_line_counts_only_hunks_that_end_before_the_line():
    assert rc.mapped_line(11, HUNKS["f.py"]) == 11
    assert rc.mapped_line(12, HUNKS["f.py"]) == 15
    assert rc.mapped_line(50, HUNKS["f.py"]) == 54
    assert rc.mapped_line(6, [{"pre": (5, 0), "post": (6, 2)}]) == 8


@pytest.mark.parametrize("line,touched", [(6, False), (7, True), (14, True), (15, False)])
def test_touching_window_is_three_lines_each_side(line, touched):
    assert bool(rc.touching_hunks(line, HUNKS["f.py"][:1])) is touched


@pytest.mark.parametrize("prior,line,expected", [
    (11, 7, ("same-hunk", True)), (11, 17, ("same-hunk", True)), (11, 18, None), (11, 6, None),
    # Another hunk of the same function counts, without the window.
    (11, 43, ("same-context", True)), (11, 44, ("same-context", True)), (11, 42, None), (11, 45, None),
    # An empty context never joins two hunks.
    (60, 44, None), (60, 85, None), (80, 65, None),
])
def test_touched_line_matches_the_post_image(prior, line, expected):
    assert match(prior, line) == expected


def test_a_match_needs_one_file_and_a_locator():
    assert rc.reconcile_match(finding(line=30), finding(file="g.py", line=33), HUNKS) is None
    assert rc.reconcile_match(finding(file="a b.py", line=3), finding(file="a b.py", line=3), {}) is None
    for bad in (None, 0, True):
        assert rc.reconcile_match(finding(line=bad), finding(), {}) is None
        assert rc.reconcile_match(finding(), finding(line=bad), {}) is None


def test_description_tokens_drop_tags_locators_stopwords_and_short_words():
    text = "The probe at src/module.py:120-140 reads Stale head [reach: lane]."
    assert rc.description_tokens(text) == {"reads", "stale", "head"}
    assert rc.description_tokens(None) == set()
    assert rc.jaccard("alpha beta", "alpha gamma") == pytest.approx(1 / 3)
    assert rc.jaccard("", None) == 0.0


def test_reconcile_ranks_overlap_then_line_then_order():
    near = finding(line=31, description="delta epsilon zeta")
    words = finding(line=29, description="alpha beta gamma")
    new = finding(line=31, description="alpha beta gamma", residual_of="stale", if_minor_claimed=True,
                  residual_ambiguous=["stale"])
    out = rc.reconcile([near, words], [new], {})[0]
    assert (out["residual_of"], out["match"], out["touched"]) == (rc.carried_id(words), "mapped-line", False)
    assert out["residual_root"] == rc.root_of(words)
    assert out["residual_ambiguous"] == [rc.carried_id(near)]
    assert "if_minor_claimed" not in out and new["residual_of"] == "stale"
    far = finding(line=28, description="alpha beta gamma")
    assert rc.reconcile([far, words], [new], {})[0]["residual_of"] == rc.carried_id(words)
    twin = finding(line=33, description="alpha beta gamma")
    assert rc.reconcile([twin, words], [new], {})[0]["residual_of"] == rc.carried_id(twin)


def test_reconcile_without_a_candidate_clears_the_match_fields():
    out = rc.reconcile([], [finding(residual_of="x", match="same-hunk", residual_ambiguous=["x"])], {})[0]
    assert [out[k] for k in ("residual_of", "residual_root", "match", "touched")] == [None] * 4
    assert "residual_ambiguous" not in out


@pytest.mark.parametrize("new_cell,old_cell,kept", [
    ("block", "block", True), ("nit", "block", False), ("block", "harden", False),
])
def test_if_minor_claim_survives_only_block_on_block(new_cell, old_cell, kept):
    out = rc.reconcile([finding(cell=old_cell)], [finding(cell=new_cell, if_minor_ignored=True)], {})[0]
    assert ("if_minor_claimed" in out) is kept


# Follow-up answers: lane text with one accepted grammar.

def test_read_answer_accepts_the_two_forms():
    assert rc.read_answer("notes\nReconcile: same  \n\n", "Reconcile") == ("same", None, None)
    how = "it now also drops the index"
    assert rc.read_answer(f"Reconcile: worse — {how}", "Reconcile") == ("worse", how, None)


@pytest.mark.parametrize("text,reason", [
    (None, "no answer"), (" \n", "no answer"), ("fine", "0 Reconcile lines"),
    ("Reconcile: same\nReconcile: same", "2 Reconcile lines"),
    ("see reconcile: below\nReconcile: same", "2 Reconcile lines"),
    ("reconcile: same", "last line is not the answer"), ("Reconcile:  same", "last line is not the answer"),
    (" Reconcile: same", "last line is not the answer"), ("- Reconcile: same", "last line is not the answer"),
    ("Reconcile: same.", "last line is not the answer"), ("Reconcile: worse", "last line is not the answer"),
    ("```\nReconcile: same\n```", "last line is not the answer"),
    ("Reconcile: worse - " + "y" * 30, "last line is not the answer"),
    ("Reconcile: worse — short", "explanation under 20 characters"),
    ("Reconcile: worse —  " + "y" * 30, "explanation starts or ends with whitespace"),
    ("Reconcile: worse — ", "last line is not the answer"),
])
def test_read_answer_refuses_a_near_miss(text, reason):
    answer, how, why = rc.read_answer(text, "Reconcile")
    assert answer is None and how is None and why is not None and why.startswith(reason), why


def record(**changes):
    base = {"answer": "same", "prior": rc.carried_id(finding()), "requested_model": "m", "served_model": None}
    return dict(base, **changes)


def record_problem(value):
    return rc.answer_record_problem(value, rc.RECONCILE_ANSWERS, prior=True)


def test_answer_record_accepted_forms():
    assert record_problem(record()) is None
    assert record_problem(record(answer="worse", how="y" * 20)) is None
    assert record_problem(record(answer=None, reason="no call was made")) is None


@pytest.mark.parametrize("value,problem", [
    ([], "not an object"), (record(extra=1), "unknown key extra"),
    ({"answer": "same"}, "missing prior"), (record(answer="Same"), "answer='Same'"),
    (record(prior="x"), "prior='x'"), (record(served_model=" "), "served_model=' '"),
    (record(how="y" * 20), "how with answer='same'"), (record(answer="worse"), "how with answer='worse'"),
    (record(answer="worse", how="short"), "how: explanation under 20 characters"),
    (record(reason="r"), "reason with answer='same'"), (record(answer=None), "reason with answer=None"),
    (record(answer=None, reason=" "), "reason=' '"),
])
def test_answer_record_near_misses(value, problem):
    assert record_problem(value) == problem


# Carry.

def test_recoordinate_moves_a_carried_entry_and_keeps_its_root():
    old = finding(line=30, residual_of="x", match="same-hunk", touched=True, line_moved_from=3,
                  residual_ambiguous=["x"], if_minor_claimed=True)
    assert rc.recoordinate(old, HUNKS) == dict(finding(line=33), residual_root=rc.carried_id(old))
    touched = rc.recoordinate(finding(line=11), HUNKS)
    assert (touched["line"], touched["line_moved_from"]) == (10, 11)
    deleted = rc.recoordinate(finding(line=1), {"f.py": [{"pre": (1, 1), "post": (0, 0), "context": ""}]})
    assert deleted["line"] == 1
    unlocated = finding(file=None, line=None)
    assert rc.recoordinate(unlocated, HUNKS) == dict(unlocated, residual_root=None)


def raised(name, line, cell, **changes):
    return finding(line=line, cell=cell, description=name, **changes)


def again(source, cell, **changes):
    return dict(source, cell=cell, residual_of=rc.carried_id(source), residual_root=rc.root_of(source),
                match="mapped-line", touched=False, **changes)


def test_carry_forward_keeps_every_unmatched_block():
    consumed = raised("consumed", 10, "block")
    kept = raised("kept", 20, "block")
    old = raised("old", 5, "block", raised_round=1)
    previous = {"round": 2, "findings": [consumed, kept], "blocks_carried": [old, dict(kept)]}
    for weaker in ("nit", "harden"):
        out = rc.carry_forward(previous, [], [again(consumed, "block"), again(kept, weaker)], {})
        assert [(e["description"], e.get("raised_round")) for e in out["blocks_carried"]] == [
            ("kept", 2), ("old", 1)], weaker


def test_carry_forward_counts_nit_repeats_once_a_round():
    once = raised("once", 40, "nit")
    twice = raised("twice", 50, "nit")
    older = raised("older", 60, "nit", repeats=2, raised_round=1)
    fresh = raised("fresh", 70, "harden")
    weight = {"importance": "h", "effort": "l", "risk": "l"}
    previous = {"round": 2, "findings": [once, twice], "nits_carried": [older]}
    new = [again(twice, "nit", weight=weight), again(twice, "nit"), again(fresh, "nit")]
    out = {e["description"]: e for e in rc.carry_forward(previous, [], new, {})["nits_carried"]}
    assert {k: (e["repeats"], e.get("raised_round")) for k, e in out.items()} == {
        "once": (1, 2), "twice": (2, 2), "older": (2, 1), "fresh": (2, None)}
    assert out["twice"]["weight"] == weight
    assert "residual_of" not in out["fresh"]


def test_carry_forward_stamps_the_round_only_on_the_very_finding():
    own = raised("own", 3, "harden")
    copied = dict(own, description="own")
    legacy = raised("legacy", 4, "harden")
    out = rc.carry_forward({"round": 2, "findings": [own]}, [own, copied, legacy], [], {})
    assert [e.get("raised_round") for e in out["hardened_carried"]] == [2, None, None]
    assert rc.carry_forward({"round": 0, "findings": [own]}, [own], [], {})["hardened_carried"][0].get(
        "raised_round") is None


# Finding validation.

WEIGHT = {"importance": "h", "effort": "m", "risk": "l"}
UNTAGGED = dict(reach=None, breaks=None, evidence=None)


def test_finding_accepted_forms():
    ident = rc.carried_id(finding())
    for entry in (
        finding(), finding(file=None, line=None), finding(fix="local", weight=WEIGHT),
        finding(**UNTAGGED, cell_reason="untagged"),
        finding(**UNTAGGED, cell="nit", cell_reason="minor-note", weight=WEIGHT),
        finding(residual_of=ident, residual_root=ident, match="same-hunk", touched=True,
                residual_ambiguous=[ident], if_minor_claimed=True, line_moved_from=2, reconcile=record()),
    ):
        assert rc.finding_problem(entry) is None, entry


ID = "f.py:1@" + hashlib.sha256(b"x").hexdigest()[:16]


@pytest.mark.parametrize("changes,problem", [
    (dict(cell="harden", cell_reason="untagged", **UNTAGGED), "cell='harden' with cell_reason='untagged'"),
    (dict(cell="block", cell_reason="minor-note", **UNTAGGED), "cell='block' with cell_reason='minor-note'"),
    (dict(cell="nit", cell_reason="minor-note"), "tag words with cell_reason='minor-note'"),
    (dict(cell="Block"), "cell='Block'"), (dict(reach=None), "reach=None"),
    (dict(breaks="gates"), "breaks='gates'"), (dict(evidence="seen"), "evidence='seen'"),
    (dict(fix="Local"), "fix='Local'"), (dict(weight={"importance": "h"}), "weight="),
    (dict(weight=dict(WEIGHT, risk="x")), "weight="),
    (dict(cell_reason="tag_invalid", fix="local", **UNTAGGED), "fix='local' weight=None"),
    (dict(file=3), "file=3"), (dict(line=0), "line=0"), (dict(line="1"), "line='1'"),
    (dict(description=None), "description=None"), (dict(residual_of="x"), "residual_of='x'"),
    (dict(residual_root="x"), "residual_root='x'"), (dict(residual_ambiguous=[]), "residual_ambiguous=[]"),
    (dict(residual_ambiguous=["x"]), "residual_ambiguous="), (dict(match="same"), "match='same'"),
    (dict(touched=1), "touched=1"), (dict(match="same-hunk"), "residual_of=None match='same-hunk'"),
    (dict(residual_of=ID, match="same-hunk", touched=True), "residual_of="),
    (dict(if_minor_claimed=False), "if_minor_claimed=False"), (dict(line_moved_from=0), "line_moved_from=0"),
    (dict(reconcile=record(answer="no")), "reconcile answer='no'"),
])
def test_finding_near_misses(changes, problem):
    found = rc.finding_problem(finding(**changes))
    assert found is not None and found.startswith(problem), found


def test_finding_needs_an_object_with_a_file_key():
    assert rc.finding_problem([]) == "entry is not an object"
    entry = finding()
    del entry["file"]
    assert rc.finding_problem(entry) == "file=None"


def test_findings_lists_have_their_own_rules():
    nit = finding(cell="nit", breaks="docs", repeats=1, residual_root=rc.carried_id(finding()))
    assert rc.findings_problem([nit], "nits_carried") is None
    assert rc.findings_problem({}, "findings") == "findings is not a list"
    assert rc.findings_problem([dict(nit, repeats=0)], "nits_carried") == "nits_carried[0] repeats=0"
    assert rc.findings_problem([dict(nit, cell="harden")], "nits_carried") == "nits_carried[0] cell='harden'"
    assert rc.findings_problem([dict(nit, residual_root=None)], "nits_carried") == (
        "nits_carried[0] residual_root=None")
    assert rc.findings_problem([finding(cell="nit")], "blocks_carried") == "blocks_carried[0] cell='nit'"


@pytest.mark.parametrize("changes,problem", [
    (dict(reconcile_base="A" * 40, reconcile_diff_sha256="c" * 64), "reconcile_base="),
    (dict(reconcile_base=HEAD, reconcile_diff_sha256="c" * 63), "reconcile_diff_sha256="),
    (dict(reconcile_base=HEAD), "reconcile_base and reconcile_diff_sha256 go together"),
    (dict(blind_violated=[""]), "blind_violated="),
])
def test_reconcile_fields_near_misses(changes, problem):
    starts(rc.reconcile_fields_problem(changes), problem)
    assert rc.reconcile_fields_problem(
        {"reconcile_base": HEAD, "reconcile_diff_sha256": "c" * 64, "blind_violated": []}) is None


def test_rubric_harden_reads_a_legacy_receipt_as_none():
    assert rc.rubric_harden("r", {"verdict": "approved"}, 0) is None


@pytest.mark.parametrize("doc", [
    {"findings": []}, {"cells": {}}, {"hardened_carried": []},
    rubric(severity_rubric="v1"), rubric(severity_rubric=2),
])
def test_rubric_harden_refuses_an_unknown_rubric(doc):
    refused("receipt_rubric_unknown", rc.rubric_harden, "r", doc, 0)


BAD_ENTRY = finding(cell="harden", breaks="nope")


@pytest.mark.parametrize("changes", [
    dict(findings=[BAD_ENTRY]), dict(findings=None), dict(hardened_carried=[BAD_ENTRY]),
    dict(nits_carried=[finding()]), dict(blocks_carried=None), dict(reconcile_base=HEAD),
    dict(cells={"block": 0, "harden": 0}), dict(cells={"block": 0, "harden": 0, "nit": -1}),
])
def test_rubric_harden_refuses_unparseable_findings(changes):
    refused("receipt_findings_unparseable", rc.rubric_harden, "r", rubric() | changes, 0)


@pytest.mark.parametrize("doc,bugs", [
    (rubric([finding()], cells={"block": 0, "harden": 0, "nit": 0}), 0),
    (rubric(cells={"block": 0, "harden": 1, "nit": 0}), 0),
    (rubric([finding()]), 0),
    (rubric(blocks_carried=[finding()], cells={"block": 0, "harden": 0, "nit": 0}), 0),
])
def test_rubric_harden_refuses_counts_the_entries_do_not_give(doc, bugs):
    refused("receipt_contradictory", rc.rubric_harden, "r", doc, bugs)


def harden(name, line=1):
    return finding(cell="harden", breaks="avail", description=name, line=line)


def test_rubric_harden_lists_own_then_open_carried_findings():
    carried = [harden(name, n) for n, name in enumerate(("fixed", "stands", "unsaid", "plain"), 2)]
    doc = rubric([harden("own")], carried, resolved_carried=[carried[0], "junk"],
                 standing_carried=[carried[1]], unsettled_carried=[carried[2]])
    seen = rc.rubric_harden("r", doc, 0)
    assert [(e["description"], e["seen_state"]) for e in seen] == [
        ("own", "own"), ("stands", "standing"), ("unsaid", "unsettled"), ("plain", "carried")]
    assert {(e["seen_lane"], e["seen_round"], "seen_blind" in e) for e in seen} == {("sol", 2, False)}
    blind = rc.rubric_harden("r", dict(doc, reconcile_base=HEAD, reconcile_diff_sha256="c" * 64, round=0), 0)
    assert {(e["seen_round"], e.get("seen_blind")) for e in blind} == {(None, True)}


def test_malformed_settlement_lists_resolve_nothing():
    for value in (None, "x", [None], [{"file": "f.py", "line": 0, "description": "d"}],
                  [{"file": "f.py", "line": 1}]):
        assert rc.resolved_keys({"resolved_carried": value}) == set(), value
        assert rc.settlement_keys({"standing_carried": value}, "standing_carried") == set(), value


def test_entry_locator():
    assert rc.entry_locator(finding()) == "f.py:1"
    assert rc.entry_locator(None) == "-:-"


# Guard drift, supersession and repeats.

def drifted(name="missing test", line=1, **changes):
    return finding(file="src/core/a.py", line=line, description=name, breaks="evidence", cell="harden", **changes)


def test_guard_file_drift_is_only_a_plain_harden_that_now_blocks():
    assert guard_file_drift(drifted())
    assert not guard_file_drift(drifted(cell_reason="unprobed"))
    assert not guard_file_drift(dict(drifted(), cell="nit"))
    assert not guard_file_drift(dict(drifted(), file="f.py"))


def test_carry_guard_file_drift_projects_without_changing_the_receipt():
    fixed = drifted("fixed", 3)
    doc = rubric([drifted(), harden("plain")], [drifted("old", 2), fixed], resolved_carried=[fixed])
    before = copy.deepcopy(doc)
    out = carry_guard_file_drift(doc)
    assert doc == before
    assert [(e["cell"], e.get("cell_reason")) for e in out["findings"]] == [
        ("block", "guard-file"), ("harden", None)]
    assert out["hardened_carried"] == []
    assert [(e["description"], e["cell"]) for e in out["blocks_carried"]] == [("old", "block")]
    assert out["cells"] == {"block": 2, "harden": 1, "nit": 0}
    assert out["open_bugs"] == 2


def successor(**changes):
    return rubric(round=3, pr_repo="O/W") | changes


def superseded(peer, doc=None, lane="sol", **kwargs):
    return rc.receipt_superseded(rubric() if doc is None else doc, "sol", [(lane, peer)], **kwargs)


def test_a_completed_same_head_successor_supersedes():
    assert superseded(successor())


@pytest.mark.parametrize("changes", [
    {"reviewed_head": OTHER_HEAD}, {"verdict": "crashed"}, {"open_bugs": None},
    {"cells": {"block": 1, "harden": 0, "nit": 0}}, {"round": 2}, {"pr": 8}, {"pr": True},
    {"pr_repo": "o/other"},
])
def test_a_successor_that_is_stale_or_unreadable_does_not_supersede(changes):
    assert not superseded(successor(**changes))


def test_supersession_needs_the_same_lane_and_a_readable_target():
    assert not superseded(successor(), lane="claude")
    for changes in ({"pr": 0}, {"pr_repo": ""}, {"round": None}):
        assert not superseded(successor(**changes), doc=rubric(**changes) | {})
    assert not rc.receipt_superseded(rubric(), None, [(None, successor())])


def test_historical_supersession_counts_any_later_round():
    stale = successor(reviewed_head=OTHER_HEAD, verdict="crashed")
    assert superseded(stale, historical=True)
    assert not superseded(dict(stale, round=2), historical=True)


def repeat_case():
    # Tags that give a block, stored one cell lower by an earlier round.
    prior = finding(reach="owner", breaks="gate", cell="harden")
    ident = rc.carried_id(prior)
    entry = dict(prior, cell_reason="repeat_untouched", residual_of=ident, residual_root=ident,
                 reconcile={"answer": "same", "prior": ident})
    earlier = rubric([prior], round=1)
    doc = rubric([entry], reconcile_base=HEAD)
    return entry, doc, [("sol", earlier)]


def test_repeat_verifies_against_the_receipt_at_the_reconcile_base():
    entry, doc, peers = repeat_case()
    assert repeat_problem(entry, "findings", doc, "sol", peers) is None
    peers[0][1]["reviewed_head"] = OTHER_HEAD
    starts(repeat_problem(entry, "findings", doc, "sol", peers), "repeat_untouched unverifiable (no round 1")


def test_repeat_with_an_unknown_word_keeps_the_file_store_name():
    entry, doc, peers = repeat_case()
    entry["reach"] = "Owner"
    refused("cell_word_unknown", repeat_problem, entry, "findings", doc, "sol", peers)


def two_siblings():
    """Two receipts in one slot that the ledger's sibling rule would pick between."""
    entry, doc, peers = repeat_case()
    identity = {"pr_repo": "o/w", "pr": 7, "lane": "sol", "round": 1, "reviewed_head": HEAD}
    failed = dict(identity, verdict="crashed")
    final = dict(peers[0][1], **identity, rerun_of={"sha256": "a" * 64})
    events = [SimpleNamespace(id=1, payload={"doc_sha256": "a" * 64}),
              SimpleNamespace(id=2, payload={"doc_sha256": "b" * 64, "supersedes": 1})]
    by_id = {1: failed, 2: final}
    siblings = ReceiptPeers([("sol", failed), ("sol", final)], events, lambda event: by_id[event.id])
    assert siblings.effective_prior([failed, final]) == final
    return entry, doc, siblings


def test_file_store_never_picks_between_two_prior_receipts():
    entry, doc, siblings = two_siblings()
    assert rc.lane_receipt_before(doc, "sol", siblings) is None


def test_file_store_repeat_never_picks_between_two_prior_receipts():
    entry, doc, siblings = two_siblings()
    problem = repeat_problem(entry, "findings", doc, "sol", siblings)
    assert problem is not None and "no round 1 receipt" in problem, problem


@pytest.mark.parametrize("cell,breaks", [("block", "gate"), ("nit", "docs")])
def test_hardened_carried_holds_only_hardens(cell, breaks):
    entry = finding(cell=cell, breaks=breaks)
    # A confirmed fix is checked too: the list's cell is read before resolution.
    for doc in (rubric(hardened=[entry]), rubric(hardened=[entry], resolved_carried=[entry])):
        detail = refused("receipt_findings_unparseable", rc.rubric_harden, "r", doc, 0)
        assert detail == f"r hardened_carried[0] cell='{cell}'"


def carried_repeat_nit():
    """Tags that give a block, stored as a repeat nit, and the receipts that raised it."""
    prior = finding(cell="nit")
    ident = rc.carried_id(prior)
    entry = dict(prior, cell_reason="repeat_untouched", residual_of=ident, residual_root=ident,
                 reconcile={"answer": "same", "prior": ident, "requested_model": None, "served_model": None})
    carried = dict(rc.recoordinate(entry, {}), repeats=1)
    one = rubric([prior], round=1)
    two = rubric([entry], reconcile_base=HEAD, reviewed_head=OTHER_HEAD)
    three = rubric(nits_carried=[carried], round=3, reconcile_base=OTHER_HEAD, reconcile_diff_sha256="c" * 64)
    return three, [("sol", one), ("sol", two)]


def test_an_unverifiable_carried_nit_repeat_is_contradictory():
    doc, peers = carried_repeat_nit()
    assert rc.rubric_harden("r", doc, 0) == []  # the counts agree; only the cell check can refuse
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert detail.startswith("r nits_carried f.py:1 repeat_untouched unverifiable (no round 2"), detail
    contradictions("r", doc, "sol", peers)


def test_a_carried_nit_repeat_still_verifies_after_later_carries():
    doc, peers = carried_repeat_nit()
    for number, head in ((4, "d" * 40), (5, "e" * 40)):
        peers = peers + [("sol", doc)]
        doc = rubric(round=number, reviewed_head=head, reconcile_base=doc["reviewed_head"],
                     reconcile_diff_sha256="f" * 64, **rc.carry_forward(doc, [], [], {}))
        assert rc.rubric_harden("r", doc, 0) == []
        contradictions("r", doc, "sol", peers)
        # The chain is still traced back to its first raise.
        broken = [peer for peer in peers if peer[1]["round"] != 2]
        refused("receipt_contradictory", contradictions, "r", doc, "sol", broken)
        # LedgerRecords' rule, which does not set carried_nits, answers as it did.
        starts(receipt_cells.repeat_problem(doc["nits_carried"][0], "nits_carried", doc, "sol", peers,
                                            guard_patterns=GUARD_PATTERNS),
               "repeat_untouched unverifiable (round %d of lane sol raised no verified entry" % (number - 1))


def test_a_carried_harden_is_not_traced_through_carried_nits():
    three, peers = carried_repeat_nit()
    for stored in (*peers[0][1]["findings"], *peers[1][1]["findings"], *three["nits_carried"]):
        stored["cell"] = "harden"
    entry = three["nits_carried"][0]
    four = rubric(hardened=[entry], round=4, reviewed_head="d" * 40, reconcile_base=HEAD)
    starts(repeat_problem(entry, "hardened_carried", four, "sol", peers + [("sol", three)]),
           "repeat_untouched unverifiable (round 3 of lane sol raised no verified entry")


@pytest.mark.parametrize("breaks,computed", [("avail", "harden"), ("docs", "nit")])
def test_a_carried_repeat_whose_tags_give_no_block_is_contradictory(breaks, computed):
    entry = finding(cell="nit", breaks=breaks, cell_reason="repeat_untouched", repeats=1, residual_root=ID,
                    reconcile={"answer": "same", "prior": ID, "requested_model": None, "served_model": None})
    doc = rubric(nits_carried=[entry])
    assert rc.rubric_harden("r", doc, 0) == []
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert detail == f"r nits_carried f.py:1 repeat_untouched unverifiable (its tags give {computed}, not block)"


def test_a_carried_note_keeps_the_weight_a_later_repeat_gave():
    note = finding(**UNTAGGED, cell="nit", cell_reason="minor-note", weight=WEIGHT, repeats=2, residual_root=ID)
    contradictions("r", rubric(nits_carried=[note]), "sol", [])


def carried_nit(**changes):
    """A receipt carrying one nit; unchanged it has no `cell_reason` and its tags give a block."""
    entry = finding(**{"cell": "nit", "repeats": 1, "residual_root": ID, **changes})
    return entry, rubric(nits_carried=[entry])


@pytest.mark.parametrize("changes,computed", [
    ({}, None), ({"cell_reason": None}, None),
    ({"file": "src/core/a.py", "breaks": "evidence"}, "guard-file"),
    ({"file": None, "line": None, "breaks": "avail", "residual_root": None}, "unlocated"),
])
def test_a_reasonless_carried_nit_with_block_tags_is_contradictory(changes, computed):
    entry, doc = carried_nit(**changes)
    assert rc.rubric_harden("r", doc, 0) == []  # the shape is sound; only the cell check can refuse
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert detail == (f"r nits_carried {rc.entry_locator(entry)} cell=nit cell_reason=None, "
                      f"its tags give cell=block cell_reason={computed}")


@pytest.mark.parametrize("changes,computed", [
    ({"cell_reason": "unprobed"}, None),
    ({"cell_reason": "guard-file"}, None),
    ({"cell_reason": "later-word"}, None),
    ({"cell_reason": "guard-file", "file": "src/core/a.py", "breaks": "evidence"}, "guard-file"),
    ({"cell_reason": "unlocated", "file": None, "line": None, "breaks": "avail", "residual_root": None},
     "unlocated"),
    ({"cell_reason": "later-word", "file": None, "line": 3, "breaks": "avail", "residual_root": None},
     "unlocated"),
], ids=["unprobed", "guard-file-word", "unknown-word", "guard-file-block", "unlocated-block",
        "no-file-with-a-line"])
def test_no_reason_excuses_a_carried_nit_with_block_tags(changes, computed):
    entry, doc = carried_nit(**changes)
    assert rc.rubric_harden("r", doc, 0) == []  # the shape is sound; only the cell check can refuse
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert detail == (f"r nits_carried {rc.entry_locator(entry)} cell=nit cell_reason={changes['cell_reason']}, "
                      f"its tags give cell=block cell_reason={computed}")


def test_an_unlocated_carried_nit_with_a_bad_file_is_still_re_derived():
    _, doc = carried_nit(file=5, line=None)
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert detail == "r nits_carried 5:- cell=nit cell_reason=None, its tags give cell=block cell_reason=None"
    assert refused("receipt_findings_unparseable", rc.rubric_harden, "r", doc, 0) == "r nits_carried[0] file=5"


def test_a_carried_note_with_block_tags_is_refused_by_both_checks():
    _, doc = carried_nit(cell_reason="minor-note")
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert detail == "r nits_carried f.py:1 minor-note cell='nit' with tags"
    detail = refused("receipt_findings_unparseable", rc.rubric_harden, "r", doc, 0)
    assert detail == "r nits_carried[0] tag words with cell_reason='minor-note'"


@pytest.mark.parametrize("changes", [
    {"breaks": "docs"}, {"breaks": "avail"},
    {"breaks": "docs", "cell_reason": "later-word"}, {"evidence": "read", "cell_reason": "unprobed"},
], ids=["tags-give-nit", "tags-give-harden", "nit-with-a-reason", "harden-with-a-reason"])
def test_other_carried_nits_read_as_the_toolkit_reads_them(changes):
    _, doc = carried_nit(**changes)
    assert rc.rubric_harden("r", doc, 0) == []
    contradictions("r", doc, "sol", [])


@pytest.mark.parametrize("changes,fault", [
    ({"cell": "harden"}, "cell='harden'"), ({"reach": "Lane"}, "reach='Lane'"),
    ({"breaks": None}, "breaks=None"), ({"evidence": "[probed]"}, "evidence='[probed]'"),
    ({"cell_reason": "untagged"}, "cell='nit' with cell_reason='untagged'"),
    ({"cell_reason": "tag_invalid"}, "cell='nit' with cell_reason='tag_invalid'"),
    ({"file": 5, "cell_reason": "unprobed"}, "file=5"),
])
def test_a_misshapen_carried_nit_keeps_the_shape_refusal(changes, fault):
    _, doc = carried_nit(**changes)
    contradictions("r", doc, "sol", [])
    assert refused("receipt_findings_unparseable", rc.rubric_harden, "r", doc, 0) == f"r nits_carried[0] {fault}"


# Guard matching.

@pytest.mark.parametrize("pattern,path,matched", [
    ("a/**/./x.py", "a/x.py", True), ("a/**//x.py", "a/x.py", True), ("a/**/", "a/b", True),
    ("a/b/../**", "a/x.py", True), ("", "a/..", True), ("?", "a/..", False), (".*", "a/..", False),
    (".", "a/..", False), ("a/./x.py", "a/x.py", True), ("a/x.py", "./a//x.py", True),
    ("A/**", "a/b/C", True), ("x", "../../x", False), ("/a", "/../a", True), ("/a/b", "//a/./b", False),
])
def test_guard_matching_answers_as_the_file_store_does(pattern, path, matched):
    assert rc.guard_match(path, guard_patterns=(pattern,)) == ([pattern] if matched else [])


def test_the_file_store_cells_leave_the_records_matcher_alone():
    entry = finding(file="a/b", reach="owner", breaks="evidence", cell_reason="guard-file")
    patterns = ("a/**/",)
    assert receipt_cells.tag_cell(entry, guard_patterns=patterns) == ("block", "guard-file")
    assert rc.tag_cell(entry, guard_patterns=patterns) == ("block", "guard-file")
    refused("receipt_contradictory", rc.refuse_cell_contradictions, "r", rubric([entry]), "sol", [],
            guard_patterns=patterns)


def test_the_repeat_rule_matches_guard_files_the_same_way_at_every_depth():
    # Under the empty pattern "a/.." is a guard file only when read as empty. That reading verifies
    # at every depth, so what refuses is the `.` reading, at the top; under both patterns each verifies.
    prior = finding(file="a/..", breaks="evidence", cell="harden")
    ident = rc.carried_id(prior)
    entry = dict(prior, cell_reason="repeat_untouched", residual_of=ident, residual_root=ident,
                 reconcile={"answer": "same", "prior": ident})
    one = rubric([prior], round=1)
    two = rubric([entry], reconcile_base=HEAD, reviewed_head=OTHER_HEAD)
    three = rubric(hardened=[entry], round=3, reconcile_base=OTHER_HEAD)
    peers = [("sol", one), ("sol", two)]
    assert rc.repeat_problem(entry, "hardened_carried", three, "sol", peers, guard_patterns=("",)) == (
        "repeat_untouched unverifiable (its tags give harden, not block)")
    assert rc.repeat_problem(entry, "hardened_carried", three, "sol", peers, guard_patterns=("", ".")) is None


# Stored cells.

def test_cell_problem_rederives_each_kind_of_cell():
    doc = rubric()
    assert cell_problem(finding(), "findings", doc, "sol", []) is None
    starts(cell_problem(finding(cell="nit"), "findings", doc, "sol", []), "cell=nit cell_reason=None")
    assert cell_problem(finding(**UNTAGGED, cell_reason="untagged"), "findings", doc, "sol", []) is None
    note = finding(**UNTAGGED, cell="nit", cell_reason="minor-note", description="Clarify [weight: h/m/l]",
                   weight=WEIGHT)
    assert cell_problem(note, "findings", doc, "sol", []) is None
    starts(cell_problem(dict(note, reach="lane"), "findings", doc, "sol", []), "minor-note cell=")
    starts(cell_problem(dict(note, cell="harden"), "findings", doc, "sol", []), "minor-note cell=")
    starts(cell_problem(dict(note, weight=None), "findings", doc, "sol", []), "minor-note weight None")
    near = dict(note, description="Clarify [weight: h/m]", weight=None)
    assert "(the weight group" in cell_problem(near, "findings", doc, "sol", [])
    entry, doc, peers = repeat_case()
    assert cell_problem(entry, "findings", doc, "sol", peers) is None
    starts(cell_problem(entry, "findings", doc, "sol", []), "repeat_untouched unverifiable")


def test_consistent_receipt_is_not_contradictory():
    doc = rubric([finding()], [harden("old")], fixed_by_delta=[])
    contradictions("r", doc, "sol", [])
    contradictions("r", dict(doc, fixed_by_delta=None), "sol", [])
    contradictions("r", None, "sol", [])
    legacy = {"findings": [finding(cell="nit")], "round": 2}
    contradictions("r", legacy, "sol", [])


@pytest.mark.parametrize("name", ["findings", "hardened_carried", "blocks_carried"])
def test_a_stored_cell_the_tags_do_not_give_is_contradictory(name):
    doc = rubric() | {name: [finding(cell="nit")]}
    assert f"r {name} f.py:1 cell=nit" in refused("receipt_contradictory", contradictions, "r", doc, "sol", [])


@pytest.mark.parametrize("fixed", [[finding()], "x", {}])
def test_unsettled_fixed_by_delta_is_contradictory(fixed):
    doc = rubric(fixed_by_delta=fixed)
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    assert "no runner turn clears a carried block" in detail


def test_settled_sibling_entries_must_still_be_well_formed_blocks():
    moved = finding(settle={"kind": "quote"})
    contradictions("r", rubric(fixed_by_delta=[moved]), "sol", [], True)
    for bad in (dict(moved, cell="harden"), dict(moved, fix="x"), dict(moved, breaks="docs"), "x"):
        detail = refused("receipt_contradictory", contradictions, "r", rubric(fixed_by_delta=[bad]), "sol", [], True)
        assert detail.startswith("r fixed_by_delta "), detail


@pytest.mark.parametrize("name", rc.CARRIED_LISTS)
@pytest.mark.parametrize("value", [0, 2, "1", True])
def test_raised_round_is_a_round_below_the_receipt(name, value):
    entry = finding(raised_round=value)
    doc = {"round": 2, name: [entry]}
    settled = name == "fixed_by_delta"
    detail = refused("receipt_contradictory", contradictions, "r", doc, "sol", [], settled)
    assert "raised_round=" in detail
    contradictions("r", {"round": 2, name: [dict(entry, raised_round=1)]}, "sol", [], settled)


def test_only_guard_drift_is_excused_by_a_successor():
    doc = rubric([drifted()])
    refused("receipt_contradictory", contradictions, "r", doc, "sol", [])
    peers = [("sol", successor())]
    contradictions("r", doc, "sol", peers)
    wrong = rubric([drifted(), finding(cell="nit")])
    refused("receipt_contradictory", contradictions, "r", wrong, "sol", peers)
    refused("receipt_contradictory", contradictions, "r", doc, "sol", peers, superseding_peers=[])
    contradictions("r", doc, "sol", [], superseding_peers=peers)
    stale = [("sol", successor(reviewed_head=OTHER_HEAD))]
    refused("receipt_contradictory", contradictions, "r", doc, "sol", stale)
    contradictions("r", doc, "sol", stale, historical=True)


# Guard patterns are the caller's; absence is never an empty set.

@pytest.mark.parametrize("call", [
    lambda **kw: rc.tag_cell(finding(), **kw),
    lambda **kw: rc.guard_file_drift(finding(), **kw),
    lambda **kw: rc.carry_guard_file_drift(rubric(), **kw),
    lambda **kw: rc.repeat_problem({}, "findings", {}, "sol", [], **kw),
    lambda **kw: rc.cell_problem(finding(**UNTAGGED, cell_reason="untagged"), "findings", {}, "sol", [], **kw),
    lambda **kw: rc.refuse_cell_contradictions("r", {}, "sol", [], **kw),
], ids=["tag_cell", "guard_file_drift", "carry_guard_file_drift", "repeat_problem", "cell_problem",
        "refuse_cell_contradictions"])
def test_guard_patterns_are_required(call):
    refused("guard_set_missing", call)
    refused("guard_set_malformed", call, guard_patterns="docs/**")


# Globstar patterns that normalization changes. Every name here is invented.

RESPELLED = "./orchard/**"
IN_ORCHARD = "orchard/pear.py"


@pytest.mark.parametrize("pattern,path", [
    (RESPELLED, IN_ORCHARD), ("orchard//**", IN_ORCHARD), ("orchard/**/./pear.py", IN_ORCHARD),
    ("orchard/shed/../**", IN_ORCHARD), ("**/orchard/", "x/orchard"), ("Orchard/./**", "orchard/Pear.py"),
    ("/orchard/./**", "/orchard/pear.py"), ("../orchard//**", "../orchard/pear.py"),
])
def test_a_globstar_pattern_is_normalized_as_the_records_path_does(pattern, path):
    assert receipt_cells.guard_match(path, guard_patterns=(pattern,)) == [pattern]
    assert rc.guard_match(path, guard_patterns=(pattern,)) == [pattern]


@pytest.mark.parametrize("path", [IN_ORCHARD, "pear.py", "orchard/shed/pear.py"])
def test_no_parent_segment_cancels_a_globstar(path):
    patterns = ("orchard/**/../pear.py",)
    assert receipt_cells.guard_match(path, guard_patterns=patterns) == []
    assert rc.guard_match(path, guard_patterns=patterns) == []


INSTALLED_LIST_ENV = "REVIEW_GATE_TEST_GUARD_PATHS"


def _respellings(pattern):
    root = "/" if pattern.startswith("/") else ""
    rest = pattern[len(root):]
    return (root + "./" + rest, root + "gone/../" + rest,
            root + rest.replace("/", "//"), root + rest.replace("/", "/./"))


def _sample_paths(pattern):
    parts = [None if part == "**" else re.sub(r"[*?]", "x", part) for part in pattern.split("/")]
    for spread in ((), ("d1",), ("d1", "d2")):
        path = "/".join(piece for part in parts for piece in (spread if part is None else (part,)))
        if path:
            yield path


def test_both_matchers_name_the_same_installed_patterns():
    """Over the installed toolkit's guard list. A failure names entry positions, never entry text."""
    source = Path(os.environ.get(INSTALLED_LIST_ENV) or Path.home() / "claude-toolkit" / "guard-paths.json")
    if not source.is_file():
        pytest.skip(f"no installed guard list; {INSTALLED_LIST_ENV} gives the path of a guard-paths.json")
    patterns = receipt_cells.require_guard_patterns(json.loads(source.read_text(encoding="utf-8"))["patterns"])
    globbed = [position for position, pattern in enumerate(patterns) if "**" in pattern.split("/")]
    assert globbed, "the installed list has no pattern with a ** segment to respell"
    differing, unnamed = set(), set()
    for position, pattern in enumerate(patterns):
        for path in _sample_paths(pattern):
            if rc.guard_match(path, guard_patterns=patterns) != receipt_cells.guard_match(
                    path, guard_patterns=patterns):
                differing.add(position)
    # An entry already in normal form cannot show the difference, so each is also respelled.
    for position in globbed:
        for spelled in _respellings(patterns[position]):
            named = False
            for path in _sample_paths(patterns[position]):
                ledger = receipt_cells.guard_match(path, guard_patterns=(spelled,))
                named = named or bool(ledger)
                if rc.guard_match(path, guard_patterns=(spelled,)) != ledger:
                    differing.add(position)
            if not named:
                unnamed.add(position)
    differing, unnamed = sorted(differing), sorted(unnamed)
    assert not differing, "the two matchers differ at these entry positions"
    assert not unnamed, "no sample path is named for these entry positions"


# A stored cell stands only when the as-written and the normalized reading both give it.

def stored_harden(path):
    """A plain harden: the cell the tags give while no pattern covers `path`."""
    entry = finding(file=path, breaks="evidence", cell="harden")
    return entry, rubric([entry]), []


def stored_block(path):
    """A guard-file block: the cell the tags give once a pattern covers `path`."""
    entry = finding(file=path, breaks="evidence", cell="block", cell_reason="guard-file")
    return entry, rubric([entry]), []


def stored_repeat(path):
    """A repeat harden whose earlier receipt is in the store; its tags must give a block."""
    prior = finding(file=path, breaks="evidence", cell="harden")
    ident = rc.carried_id(prior)
    entry = dict(prior, cell_reason="repeat_untouched", residual_of=ident, residual_root=ident,
                 reconcile={"answer": "same", "prior": ident})
    return entry, rubric([entry], reconcile_base=HEAD), [("sol", rubric([prior], round=1))]


def store_answers(shape, path, pattern):
    """(cell_problem's answer, the refusal of refuse_cell_contradictions or None)."""
    entry, doc, peers = shape(path)
    problem = rc.cell_problem(entry, "findings", doc, "sol", peers, guard_patterns=(pattern,))
    try:
        rc.refuse_cell_contradictions("r", doc, "sol", peers, guard_patterns=(pattern,))
    except Refusal as exc:
        return problem, (exc.name, exc.detail)
    return problem, None


@pytest.mark.parametrize("shape,problem", [
    (stored_harden, "cell=harden cell_reason=None, its tags give cell=block cell_reason=guard-file"),
    (stored_block, "cell=block cell_reason=guard-file, its tags give cell=harden cell_reason=None"),
    (stored_repeat, "repeat_untouched unverifiable (its tags give harden, not block)"),
], ids=["plain-harden", "guard-file-block", "repeat-harden"])
def test_a_respelled_globstar_pattern_leaves_no_stored_cell_both_readings_give(shape, problem):
    assert store_answers(shape, IN_ORCHARD, RESPELLED) == (
        problem, ("receipt_contradictory", f"r findings {IN_ORCHARD}:1 {problem}"))


def test_the_repeat_rule_alone_reads_a_respelled_globstar_as_written():
    entry, doc, peers = stored_repeat(IN_ORCHARD)
    assert rc.repeat_problem(entry, "findings", doc, "sol", peers, guard_patterns=(RESPELLED,)) == (
        "repeat_untouched unverifiable (its tags give harden, not block)")


@pytest.mark.parametrize("shape,path,pattern", [
    (stored_block, IN_ORCHARD, "orchard/**"), (stored_repeat, IN_ORCHARD, "orchard/**"),
    # As written still folds case and still reads either spelling of the file.
    (stored_block, "./ORCHARD//pear.py", "Orchard/**"), (stored_repeat, "./ORCHARD//pear.py", "Orchard/**"),
    # A file neither reading covers keeps its plain harden.
    (stored_harden, "meadow/pear.py", RESPELLED),
])
def test_a_cell_both_readings_give_is_accepted(shape, path, pattern):
    assert store_answers(shape, path, pattern) == (None, None)


def test_drift_under_a_respelled_globstar_is_projected_and_still_excused():
    entry, doc, _ = stored_harden(IN_ORCHARD)
    patterns = (RESPELLED,)
    assert rc.guard_file_drift(entry, guard_patterns=patterns)
    assert rc.carry_guard_file_drift(doc, guard_patterns=patterns)["open_bugs"] == 1
    # A superseded round's plain harden is excused as guard drift, so it is not refused anew.
    rc.refuse_cell_contradictions("r", doc, "sol", [("sol", successor())], guard_patterns=patterns)


# A path that normalizes to nothing is read as empty and as `.`; a stored cell holds under both.

NOTHING = "a/.."


@pytest.mark.parametrize("shape,problem", [
    (stored_harden, "cell=harden cell_reason=None, its tags give cell=block cell_reason=guard-file"),
    (stored_block, "cell=block cell_reason=guard-file, its tags give cell=harden cell_reason=None"),
    (stored_repeat, "repeat_untouched unverifiable (its tags give harden, not block)"),
], ids=["plain-harden", "guard-file-block", "repeat-harden"])
# `**/` as written covers the empty reading alone; normalized, it covers both.
@pytest.mark.parametrize("pattern", ["", ".", "**/"], ids=["only-as-empty", "only-as-dot", "as-written-only-as-empty"])
def test_a_path_that_normalizes_to_nothing_has_no_cell_the_two_readings_disagree_on(shape, problem, pattern):
    assert store_answers(shape, NOTHING, pattern) == (
        problem, ("receipt_contradictory", f"r findings {NOTHING}:1 {problem}"))


@pytest.mark.parametrize("shape", [stored_block, stored_repeat], ids=["guard-file-block", "repeat-harden"])
def test_a_cell_both_readings_of_an_empty_path_give_is_accepted(shape):
    entry, doc, peers = shape(NOTHING)
    assert rc.cell_problem(entry, "findings", doc, "sol", peers, guard_patterns=("", ".")) is None


@pytest.mark.parametrize("pattern", ["", "."], ids=["only-as-empty", "only-as-dot"])
def test_a_carried_nit_that_either_reading_of_an_empty_path_blocks_is_rederived(pattern):
    _, doc = carried_nit(file=NOTHING, breaks="evidence")
    detail = refused("receipt_contradictory", rc.refuse_cell_contradictions, "r", doc, "sol", [],
                     guard_patterns=(pattern,))
    assert detail.startswith(f"r nits_carried {NOTHING}:1 cell=nit"), detail


@pytest.mark.parametrize("pattern", ["", "."], ids=["only-as-empty", "only-as-dot"])
def test_drift_under_one_reading_of_an_empty_path_is_not_excused(pattern):
    _, doc, _ = stored_harden(NOTHING)
    refused("receipt_contradictory", rc.refuse_cell_contradictions, "r", doc, "sol", [("sol", successor())],
            guard_patterns=(pattern,))


def test_drift_under_both_readings_of_an_empty_path_is_excused():
    _, doc, _ = stored_harden(NOTHING)
    rc.refuse_cell_contradictions("r", doc, "sol", [("sol", successor())], guard_patterns=("", "."))
