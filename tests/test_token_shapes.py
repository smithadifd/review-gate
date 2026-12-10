"""The records port's token shapes stay as released: an adapter unpacks them by position."""
import json

from rig import ITEM
from review_gate.records import merge_key


def identity(event):
    return (event.id, event.kind, event.payload_version, json.dumps(event.payload, sort_keys=True))


def test_records_token_shapes(ledger_rig):
    r = ledger_rig
    first = r.documented_receipt()
    second = r.documented_receipt("claude")
    counted = (identity(first), identity(second))
    assert r.port.receipts(r.subject, ITEM) == (counted, None, None)
    assert r.port.open_bugs(r.subject, ITEM) == (counted, ())
    assert r.port.hardening(r.subject, ITEM) == (counted, (), ((first.id, ()), (second.id, ())))
    assert r.port.round_cap(r.subject, ITEM) == (counted, ())
    assert r.port.merge_state(ITEM, merge_key(r.subject.repo, r.subject.number, r.subject.head)) == "absent"
