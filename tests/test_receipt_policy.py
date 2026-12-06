"""Caller-owned guard policy across every receipt admission boundary."""
import io

import pytest

from review_gate import receipt_document, receipt_record
from review_gate.receipt_cells import guard_match, tag_cell
from review_gate.receipt_writer import write_receipt
from review_gate.refusal import Refusal
from rig import ITEM
from test_receipt_document import finding, receipt
from test_receipt_import import events, invoke, store
from test_receipt_writer import document


@pytest.mark.parametrize("patterns,path,expected", [
    (("docs/**", "src/core/*.py"), "SRC/CORE/CHECK.PY", ("block", "guard-file")),
    (("docs/**", "src/core/*.py"), "src/other/check.py", ("harden", None)),
    (("docs/**",), "docs/nested/page.md", ("block", "guard-file")),
    ((), "src/core/check.py", ("harden", None)),
])
def test_caller_patterns_determine_cell(patterns, path, expected):
    assert tag_cell(finding(file=path, breaks="evidence"), guard_patterns=patterns) == expected


def test_missing_guard_set_cannot_be_a_silent_empty_set():
    with pytest.raises(Refusal, match="guard_set_missing"):
        guard_match("src/core/check.py")
    with pytest.raises(Refusal, match="guard_set_missing"):
        receipt_document.derive_document(receipt(finding(file=None, line=None)))


@pytest.mark.parametrize("route", ["native", "import", "record"])
@pytest.mark.parametrize("guarded", [False, True])
def test_writer_routes_use_caller_policy(ledger_rig, route, guarded):
    r = ledger_rig
    r.port.guard_patterns = ("src/core/*.py",) if guarded else ("docs/**",)
    entry = finding(file="SRC/CORE/CHECK.PY", breaks="evidence",
                    cell="block" if guarded else "harden",
                    cell_reason="guard-file" if guarded else None)
    data = document(r, findings=[entry], open_bugs=int(guarded),
                    cells={"block": int(guarded), "harden": int(not guarded), "nit": 0})
    if route == "native":
        event = write_receipt(data, records=r.port, store_check=r.store.check).event
    elif route == "import":
        code, _, err = invoke(r, store(r, [data]))
        assert code == 0, err
        event = next(e for e in events(r) if e.kind == "review.receipt")
    else:
        out, err = io.StringIO(), io.StringIO()
        code = receipt_record.run(["record"], records=r.port, gh=None, store_check=r.store.check,
                                  out=out, err=err, stdin=io.BytesIO(data))
        assert code == 0, err.getvalue()
        event = next(e for e in events(r) if e.kind == "review.receipt")
    assert event.payload["findings"][0]["cell"] == entry["cell"]
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    if not guarded:
        r.followup(event.payload["findings"][0]["id"])
    r.port.receipts(r.subject, ITEM)
    assert bool(r.port.hardening(r.subject, ITEM)[1]) is (not guarded)
    # Policy is read at use time, not stored in a receipt or cached admission.
    r.port.guard_patterns = ("docs/**",) if guarded else ("src/core/*.py",)
    for read in (r.port.receipts, r.port.hardening):
        with pytest.raises(Refusal, match="receipt_contradictory"):
            read(r.subject, ITEM)


@pytest.mark.parametrize("route", ["native", "import", "record", "records", "hardening"])
def test_entry_points_without_caller_set_refuse(ledger_rig, route):
    r = ledger_rig
    data = document(r)
    r.writer_receipt()
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    before = events(r)
    r.port.guard_patterns = None
    if route == "import":
        code, _, err = invoke(r, store(r, [data]))
        assert code == 2 and err.startswith("guard_set_missing:"), err
    elif route == "record":
        out, err = io.StringIO(), io.StringIO()
        code = receipt_record.run(["record"], records=r.port, gh=None, store_check=r.store.check,
                                  out=out, err=err, stdin=io.BytesIO(data))
        assert code == 2 and err.getvalue().startswith("guard_set_missing:"), err.getvalue()
    else:
        with pytest.raises(Refusal, match="guard_set_missing"):
            if route == "native":
                write_receipt(data, records=r.port, store_check=r.store.check)
            else:
                getattr(r.port, "receipts" if route == "records" else "hardening")(r.subject, ITEM)
    assert events(r) == before


def test_record_repeat_rechecks_verified_prior_on_exact_retry(ledger_rig):
    import hashlib
    import json
    from test_receipt_cells import repeat_case

    r = ledger_rig
    _, current, peers = repeat_case()
    prior = json.dumps(peers[0][1]).encode()
    write_receipt(prior, records=r.port, store_check=r.store.check)
    current["prior_receipt"] = {"sha256": hashlib.sha256(prior).hexdigest()}
    data = json.dumps(current).encode()
    for state in ("written", "already_recorded"):
        out, err = io.StringIO(), io.StringIO()
        code = receipt_record.run(["record"], records=r.port, gh=None, store_check=r.store.check,
                                  out=out, err=err, stdin=io.BytesIO(data))
        assert code == 0, err.getvalue()
        assert out.getvalue().startswith(state + " "), out.getvalue()
