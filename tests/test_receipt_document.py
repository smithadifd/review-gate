"""Cell and count admission from the exact receipt bytes."""
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from review_gate.github import files_digest
from review_gate.receipt_import import run as import_receipts
from receipt_policy import GUARD_PATTERNS, derive_document
from review_gate.receipt_writer import write_receipt
from review_gate.refusal import Refusal
from rig import ITEM, Repo, make_store
from test_receipt_import import store
from test_receipt_writer import document


def receipt(entry, **changes):
    repo = Repo()
    r = SimpleNamespace(repo=repo, subject=SimpleNamespace(
        repo=repo.slug, number=repo.number, head=repo.head, files_sha256=files_digest(["src/app.py"])))
    counts = dict.fromkeys(("block", "harden", "nit"), 0)
    counts[entry["cell"]] = 1
    fields = dict(findings=[entry], cells=counts, open_bugs=counts["block"])
    return document(r, **(fields | changes))


def finding(**changes):
    return dict(dict(file="f.py", line=1, description="The check admits a bad record",
                     reach="lane", breaks="gate", evidence="probed", cell="block"), **changes)


def assert_contradictory(check, data):
    try:
        check(data)
    except Refusal as exc:
        assert exc.name == "receipt_contradictory", exc.line()
    else:
        pytest.fail("expected receipt_contradictory, document was admitted")


def test_stored_nit_cannot_hide_a_derived_block():
    assert_contradictory(derive_document, receipt(finding(cell="nit")))


def test_native_writer_refuses_before_opening_store():
    data = receipt(finding(cell="nit"))
    policy = SimpleNamespace(guard_patterns=GUARD_PATTERNS)
    assert_contradictory(lambda data: write_receipt(data, records=policy, store_check=None), data)


def test_import_refuses_before_opening_store(tmp_path):
    disk = make_store(tmp_path)
    directory = store(SimpleNamespace(db=Path(disk.paths.database)), [receipt(finding(cell="nit"))])
    out, err = io.StringIO(), io.StringIO()
    code = import_receipts(["import", "--store", str(directory), "--pr", Repo().url],
                           records=SimpleNamespace(guard_patterns=GUARD_PATTERNS), gh=None,
                           store_check=disk.check, out=out, err=err)
    assert code == 2 and err.getvalue().startswith("receipt_contradictory:"), err.getvalue()


def test_records_refuse_a_ledger_written_nit_whose_tags_derive_block(ledger_rig):
    from ledger import open_ledger
    from ledger.receipts import write_receipt as ledger_write

    r = ledger_rig
    nit = finding(cell="nit", breaks="docs")
    counts = {"block": 0, "harden": 0, "nit": 1}
    valid = derive_document(document(r, findings=[nit], cells=counts))
    data = document(r, findings=[dict(nit, breaks="gate")], cells=counts)
    with open_ledger(r.db, create=False) as lg:
        ledger_write(lg, ITEM, dict(valid.fields, base=r.repo.base_oid), data)
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    assert_contradictory(lambda _: r.port.hardening(r.subject, ITEM), data)


@pytest.mark.parametrize("changes", [
    {"reach": "Lane"}, {"breaks": "gate "}, {"evidence": "[probed]"},
    {"evidence": None}, {"evidence": []}, {"cell_reason": "unlocated"},
    {"cell_reason": "repeat_untouched", "cell": "nit"},
    {"cell_reason": "tag_invalid", "cell": "nit", "reach": None, "breaks": None, "evidence": None},
    {"cell_reason": "untagged"},
    {"cell_reason": "minor-note", "reach": None, "breaks": None, "evidence": None},
    {"cell_reason": "minor-note", "cell": "nit"},
], ids=["reach-case", "breaks-space", "evidence-brackets", "missing-evidence", "nonword-evidence",
        "reason-only", "repeat-unverified", "invalid-tag-nit", "untagged-with-tags",
        "minor-note-not-nit", "minor-note-with-tags"])
def test_unverifiable_finding_refuses(changes):
    assert_contradictory(derive_document, receipt(finding(**changes)))


@pytest.mark.parametrize("changes", [
    {"breaks": "data", "reach": "owner", "cell": "harden"},
    {"breaks": "data", "reach": "concurrent", "cell": "block"},
    {"breaks": "avail", "reach": "user", "cell": "harden"},
    {"breaks": "docs", "line": None, "evidence": "read", "cell": "nit"},
    {"breaks": "evidence", "line": None, "cell_reason": "unlocated"},
    {"evidence": "read", "cell_reason": "unprobed", "cell": "harden"},
    {"evidence": "read", "line": None, "cell_reason": "unlocated"},
    {"evidence": "quoted"},
    {"cell_reason": "tag_invalid", "reach": None, "breaks": None, "evidence": None},
    {"cell_reason": "untagged", "reach": None, "breaks": None, "evidence": None},
    {"cell_reason": "minor-note", "reach": None, "breaks": None, "evidence": None, "cell": "nit",
     "description": "Clarify the docstring [weight: l/l/l]",
     "weight": {"importance": "l", "effort": "l", "risk": "l"}},
], ids=["owner-data", "concurrent-data", "user-avail", "unlocated-nit", "unlocated-evidence",
        "unprobed", "unprobed-then-unlocated", "quoted", "invalid-tag-block", "untagged-block", "minor-note"])
def test_admitted_finding_preserves_cell(changes):
    entry = finding(**changes)
    fields = derive_document(receipt(entry)).fields
    assert fields["findings"][0]["cell"] == entry["cell"]
    assert fields["open_bugs"] == (entry["cell"] == "block")


@pytest.mark.parametrize("target", ["block", "harden", "nit", "open_bugs"])
def test_counts_bind_to_own_findings_and_carried_blocks(target):
    entry = finding(breaks="docs", cell="nit")
    value = json.loads(receipt(entry, round=2, prior_receipt={"sha256": "a" * 64},
                               blocks_carried=[finding()], cells={"block": 1, "harden": 0, "nit": 1}, open_bugs=1))
    assert derive_document(json.dumps(value).encode()).fields["open_bugs"] == 1
    if target == "open_bugs":
        value[target] = 0
    else:
        value["cells"][target] += 1
    assert_contradictory(derive_document, json.dumps(value).encode())


def test_located_evidence_on_non_guard_is_accepted():
    fields = derive_document(receipt(finding(breaks="evidence", cell="harden"))).fields
    assert fields["findings"][0]["cell"] == "harden"


def test_guard_evidence_is_blocked_casefolded():
    entry = finding(file="SRC/CORE/CHECK.PY", breaks="evidence", cell_reason="guard-file")
    assert derive_document(receipt(entry)).fields["open_bugs"] == 1
    assert_contradictory(derive_document, receipt(dict(entry, cell="harden", cell_reason=None)))


@pytest.mark.parametrize("group", ["[weight: h/m/l]", "`[weight: h/m/l]`"])
def test_minor_note_weight_is_verified(group):
    entry = finding(reach=None, breaks=None, evidence=None, cell="nit", cell_reason="minor-note",
                    description=f"Clarify wording {group}",
                    weight={"importance": "h", "effort": "m", "risk": "l"})
    assert derive_document(receipt(entry)).fields["findings"][0]["cell"] == "nit"
    assert_contradictory(derive_document, receipt(dict(entry, weight=None)))


def test_repeat_untouched_requires_verified_prior():
    from review_gate.receipt_cells import carried_id

    prior = json.loads(receipt(finding(reach="owner", breaks="data", cell="harden")))
    ident = carried_id(prior["findings"][0])
    entry = finding(file=None, line=None, reach="owner", breaks="data", cell="harden",
                    cell_reason="repeat_untouched", residual_of=ident, residual_root=ident,
                    reconcile={"answer": "same", "prior": ident})
    data = receipt(entry, round=2, reconcile_base=prior["reviewed_head"],
                   prior_receipt={"sha256": "a" * 64})
    peers = [(prior["lane"], prior)]
    assert derive_document(data, peers=peers).fields["open_bugs"] == 0
    assert_contradictory(lambda data: derive_document(data, peers=[]), data)


@pytest.mark.parametrize("kind", ["evidence", "minor-note", "repeat"])
@pytest.mark.parametrize("route", ["native", "import", "import-after-native-prior"])
def test_writer_and_importer_admit_legacy_cells(ledger_rig, kind, route):
    import hashlib
    from test_receipt_import import invoke
    from test_receipt_cells import repeat_case

    r = ledger_rig
    if kind == "repeat":
        _, value, peers = repeat_case()
        prior = json.dumps(peers[0][1]).encode()
        value["prior_receipt"] = {"sha256": hashlib.sha256(prior).hexdigest()}
        data = json.dumps(value).encode()
        documents = [prior, data]
    elif kind == "evidence":
        data = receipt(finding(breaks="evidence", cell="harden"))
        documents = [data]
    else:
        data = receipt(finding(reach=None, breaks=None, evidence=None, cell="nit",
                               cell_reason="minor-note", description="Clarify [weight: h/m/l]",
                               weight={"importance": "h", "effort": "m", "risk": "l"}))
        documents = [data]
    if route == "native":
        for payload in documents:
            result = write_receipt(payload, records=r.port, store_check=r.store.check)
        assert result.event.payload["findings"][0]["cell"] == ("nit" if kind == "minor-note" else "harden")
        assert write_receipt(data, records=r.port, store_check=r.store.check).event.id == result.event.id
    else:
        if route == "import-after-native-prior" and kind == "repeat":
            write_receipt(documents.pop(0), records=r.port, store_check=r.store.check)
        directory = store(r, documents)
        code, _, err = invoke(r, directory)
        assert code == 0, err
        # The unchanged index is an idempotent retry, including peer deduplication.
        code, out, err = invoke(r, directory)
        assert code == 0 and "written=0" in out, err
    r.writer_receipt(lane="claude", served_model="claude-opus-x")
    if kind != "minor-note":
        from ledger import open_ledger
        with open_ledger(r.db, create=False) as lg:
            origins = []
            for event in lg.events(item_id=ITEM, kind="review.receipt"):
                for finding_row in event.payload.get("findings") or []:
                    if finding_row.get("cell") == "harden" and finding_row["id"] not in origins:
                        origins.append(finding_row["id"])
        for index, origin in enumerate(origins):
            r.followup(origin, item=f"it-fu{index}")
    evidence = r.port.hardening(r.subject, ITEM)
    assert bool(evidence[1]) is (kind != "minor-note")
