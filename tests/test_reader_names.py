"""The second column of docs/reader-name-map.md: what the ledger-records path already answers."""
import json

import pytest

from receipt_policy import derive_document
from review_gate import reconcile as rc
from review_gate.refusal import Refusal
from review_gate.settlement import check_slot
from test_receipt_document import finding, receipt


def answer(call, *args):
    try:
        call(*args)
    except Refusal as exc:
        return exc.name, exc.detail
    return None


def named(found):
    """The refusal name of an answer, or None when the call admitted the document."""
    return None if found is None else found[0]


def both(data):
    """(file-store answer, ledger-records answer) for one document."""
    doc = json.loads(data)
    return (answer(rc.rubric_harden, "r", doc, doc["open_bugs"]), answer(derive_document, data))


def test_unknown_cell_word():
    store, ledger = both(receipt(finding(reach="Lane")))
    assert (named(store), named(ledger)) == ("receipt_findings_unparseable", "receipt_contradictory")
    assert ledger[1].startswith("cell_word_unknown:"), ledger


def test_rubric_version():
    store, ledger = both(receipt(finding(), severity_rubric="v1"))
    assert (named(store), named(ledger)) == ("receipt_rubric_unknown", "receipt_document_shape")


def test_unknown_cell():
    store, ledger = both(receipt(finding(), findings=[finding(cell="settled")]))
    assert (named(store), named(ledger)) == ("receipt_findings_unparseable", "receipt_cell_unknown")


def test_counts_that_the_entries_do_not_give():
    store, ledger = both(receipt(finding(), open_bugs=0))
    assert (named(store), named(ledger)) == ("receipt_contradictory", "receipt_contradictory")


def test_fix_is_checked_on_the_file_store_only():
    store, ledger = both(receipt(finding(fix="other")))
    assert (named(store), named(ledger)) == ("receipt_findings_unparseable", None)


def test_raised_round_is_checked_on_the_file_store_only():
    carried = finding(cell="harden", breaks="avail", line=2, raised_round=9)
    data = receipt(finding(), round=2, prior_receipt={"sha256": "a" * 64}, hardened_carried=[carried])
    store = answer(lambda: rc.refuse_cell_contradictions("r", json.loads(data), "sol", [], guard_patterns=()))
    assert (named(store), named(answer(derive_document, data))) == ("receipt_contradictory", None)


@pytest.mark.parametrize("reason", [None, "unprobed", "guard-file", "later-word"])
def test_a_carried_nit_with_block_tags_is_refused_on_the_file_store_only(reason):
    carried = finding(cell="nit", line=2, repeats=1, cell_reason=reason)
    carried["residual_root"] = rc.carried_id(carried)
    data = receipt(finding(), round=2, prior_receipt={"sha256": "a" * 64}, nits_carried=[carried])
    store = answer(lambda: rc.refuse_cell_contradictions("r", json.loads(data), "sol", [], guard_patterns=()))
    assert (named(store), named(answer(derive_document, data))) == ("receipt_contradictory", None)


def test_fixed_by_delta_outside_a_settled_sibling():
    doc = json.loads(receipt(finding(), fixed_by_delta=[finding()]))
    store = answer(lambda: rc.refuse_cell_contradictions("r", doc, "sol", [], guard_patterns=()))

    class Event:
        id, payload = 1, {}

    ledger = answer(check_slot, [Event()], {1: doc})
    assert (named(store), named(ledger)) == ("receipt_contradictory", "receipt_settlement_invalid")
