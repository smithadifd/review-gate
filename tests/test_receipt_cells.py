"""Parity cases for the toolkit's cell, guard, weight and repeat rules."""
import hashlib
import json
from pathlib import Path

import pytest

from review_gate.receipt_cells import (
    carried_id, guard_match, minor_note_weight, pattern_match, repeat_problem, tag_cell,
)
from review_gate.receipt_document import derive_document
from test_receipt_document import assert_contradictory, finding, receipt


def test_guard_snapshot_is_pinned():
    data = Path(__file__).resolve().parents[1] / "review_gate/data/guard-paths.json"
    assert hashlib.sha256(data.read_bytes()).hexdigest() == "5970b2d892774c8836460bc3d13a1a123f1bea70c8d9d8da32ea6afe8ac37edc"


@pytest.mark.parametrize("pattern,path,expected", [
    ("**/CODEOWNERS", "CODEOWNERS", True),
    ("**/CODEOWNERS", "a/b/CODEOWNERS", True),
    ("scripts/lane_*.py", "scripts/lane_a.py", True),
    ("scripts/lane_*.py", "scripts/lane_a/b.py", False),
    ("hooks/**", "hooks", True),
    ("hooks/**", "hooks/a/b", True),
    ("hooks/**", "other/hooks/a", False),
])
def test_guard_pattern_segments(pattern, path, expected):
    assert pattern_match(pattern, path) is expected


def test_static_guard_floor_and_casefold():
    assert guard_match("SCRIPTS/REVIEW_RECEIPTS.PY") == ["scripts/review_receipts.py"]
    assert not guard_match("src/application.py")


@pytest.mark.parametrize("evidence,located,expected", [
    ("probed", True, ("block", "guard-file")),
    ("quoted", True, ("block", "guard-file")),
    ("read", True, ("harden", "unprobed")),
    ("probed", False, ("block", "unlocated")),
    ("read", False, ("block", "unlocated")),
])
def test_guard_adjustment_order(evidence, located, expected):
    entry = finding(file="scripts/merge-pr.sh", line=1 if located else None,
                    breaks="evidence", evidence=evidence)
    assert tag_cell(entry) == expected


@pytest.mark.parametrize("description", [
    "Clarify [weight: h / m / l]", "Clarify [weight: H/m/l]",
    "Clarify [weight:h/m/l]", "Clarify [weight: h/m]",
])
def test_near_miss_weight_refuses(description):
    weight, problem = minor_note_weight(description)
    assert weight is None and problem is not None
    assert_contradictory(derive_document, receipt(finding(
        reach=None, breaks=None, evidence=None, cell="nit", cell_reason="minor-note",
        description=description)))


@pytest.mark.parametrize("description", [
    "Clarify wording", "Clarify [weight: h/m/l] afterwards", "Clarify [weights: h/m/l]",
])
def test_nontrailing_weight_is_not_a_weight(description):
    assert minor_note_weight(description) == (None, None)


def repeat_case():
    prior_entry = finding(reach="owner", breaks="data", cell="harden")
    prior = json.loads(receipt(prior_entry))
    ident = carried_id(prior_entry)
    entry = finding(file=None, line=None, reach="owner", breaks="data", cell="harden",
                    cell_reason="repeat_untouched", residual_of=ident, residual_root=ident,
                    reconcile={"answer": "same", "prior": ident})
    doc = json.loads(receipt(entry, round=2, reconcile_base=prior["reviewed_head"],
                             prior_receipt={"sha256": "a" * 64}))
    return entry, doc, [(prior["lane"], prior)]


@pytest.mark.parametrize("change", [
    "answer", "cell", "tags", "missing", "duplicate", "lane", "head", "round",
    "residual", "identity", "unprobed", "breaks", "reach",
])
def test_repeat_prior_must_verify(change):
    entry, doc, peers = repeat_case()
    assert repeat_problem(entry, "findings", doc, doc["lane"], peers) is None
    prior_entry = peers[0][1]["findings"][0]
    if change == "answer":
        entry["reconcile"]["answer"] = "Same"
    elif change == "cell":
        entry["cell"] = "block"
    elif change == "tags":
        entry["breaks"] = "docs"
    elif change == "missing":
        peers.clear()
    elif change == "duplicate":
        peers.append(peers[0])
    elif change == "lane":
        peers[0] = ("other", peers[0][1])
    elif change == "head":
        doc["reconcile_base"] = "f" * 40
    elif change == "round":
        doc["round"] = 3
    elif change == "residual":
        entry["residual_of"] = "other"
    elif change == "identity":
        prior_entry["description"] = "Different finding"
    elif change == "unprobed":
        prior_entry["cell_reason"] = "unprobed"
    elif change == "breaks":
        prior_entry["breaks"] = "gate"
    elif change == "reach":
        entry["reach"] = "lane"
    problem = repeat_problem(entry, "findings", doc, doc["lane"], peers)
    assert problem is not None, f"unverified repeat admitted: {change}"


def test_carried_repeat_recurses_to_its_earlier_raise():
    entry, doc, peers = repeat_case()
    lane = doc["lane"]
    peers.append((lane, doc))
    carried_doc = dict(doc, round=3)
    assert repeat_problem(entry, "hardened_carried", carried_doc, lane, peers) is None
    peers.pop(0)
    assert repeat_problem(entry, "hardened_carried", carried_doc, lane, peers) is not None
