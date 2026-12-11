"""The file store's sibling receipts: adjudications, settlements and the two retired forms.

A sibling is a directory directly under the store, named for the receipt
directory it stands beside: ``<name>-adjudicated``, ``<name>-settled`` or
``<name>-reparsed``. A settlement settles the adjudication when there is one.
The document rules are ``settlement``'s and the cell rules ``reconcile``'s;
this module adds what a file store has and a ledger does not: where a sibling
sits, the bytes it names and the lane outputs archived beside it.

Every receipt in the store is checked, so one refused sibling refuses the whole
store: nothing falls back to its source or to an earlier round. Reparses and
group settlements are retired and refuse by name. It writes nothing, and
nothing on the merge path calls it.

Families come from ``served_model``, as in ``settlement``: a record's ``lane``
and ``launch_kind`` are not checked, and the toolkit does check them
(``docs/reader-name-map.md``).
"""
from __future__ import annotations

import hashlib
import os
import re
from types import SimpleNamespace
from typing import NamedTuple

from . import reconcile, settlement
from .receipt_cells import _normalized_pattern, require_guard_patterns
from .refusal import Refusal, refuse
from .store import _read_bytes

ADJUDICATED, SETTLED, REPARSED = "adjudicated", "settled", "reparsed"
# The order of one receipt's siblings after the receipt itself; the last one stands for it.
KINDS = (ADJUDICATED, REPARSED, SETTLED)
INVALID = {
    ADJUDICATED: settlement.ADJUDICATION,
    SETTLED: settlement.SETTLEMENT,
    REPARSED: "receipt_reparse_invalid",
}
# `<row>-r<N>`: the receipt directories of one row differ only in the round.
ROW = re.compile(r"(.+)-r([1-9][0-9]*)", re.DOTALL)


class Verified(NamedTuple):
    """What the siblings of a store say, as receipt paths."""

    adjudications: dict  # receipt -> its adjudication
    settlements: dict  # receipt -> its settled sibling
    replaced: set  # every path another one stands for


def require_reader_patterns(guard_patterns) -> tuple:
    """The caller's guard patterns, which here must name something.

    An empty list refuses as a missing one does. A pattern with a `**` segment
    must already be in its normal form, so that what is guarded is what the
    caller wrote.
    """
    patterns = tuple(require_guard_patterns(guard_patterns))
    if not patterns:
        refuse("guard_set_missing", "the caller supplied no guard patterns; an empty list is not nothing guarded")
    for pattern in patterns:
        if "**" in pattern.split("/"):
            normal = _normalized_pattern(pattern)
            if normal != pattern:
                refuse("guard_pattern_unnormalized", "%r has the normal form %r" % (pattern, normal))
    return patterns


def place(relative: str) -> tuple:
    """(receipt directory, sibling kind or None) for a store-relative receipt path."""
    directory = relative.rpartition("/")[0]
    if "/" not in directory:
        for kind in KINDS:
            suffix = "-" + kind
            if directory.endswith(suffix) and directory != suffix:
                return directory[: -len(suffix)], kind
    return directory, None


def _invalid(kind: str, receipt, why: str) -> None:
    refuse(INVALID[kind], "%s %s" % (receipt.path, why))


def _chain(slot: dict) -> list:
    """A receipt and its siblings, the one that stands for it last."""
    return [slot[kind] for kind in (None, *KINDS) if kind in slot]


def _check_marks(receipt) -> None:
    """A source marker and a sibling directory go together."""
    kind = place(receipt.relative)[1]
    doc = receipt.doc if isinstance(receipt.doc, dict) else {}
    if "settled_from" in doc and kind != SETTLED:
        _invalid(SETTLED, receipt, "directory (is not in a <receipt>-settled directory)")
    if "adjudicated_from" in doc and kind not in (ADJUDICATED, SETTLED):
        _invalid(ADJUDICATED, receipt, "directory (is not in a <receipt>-adjudicated directory)")
    # A marked reparse has already refused as retired.
    if kind == REPARSED:
        _invalid(REPARSED, receipt, "unmarked (names no reparsed_from)")
    if kind == ADJUDICATED and "adjudicated_from" not in doc:
        _invalid(ADJUDICATED, receipt, "unmarked (names no adjudicated_from)")
    if kind == SETTLED and "settled_from" not in doc:
        _invalid(SETTLED, receipt, "unmarked (names no settled_from)")


def _check_adjudication_link(slot: dict, guard_patterns: tuple) -> None:
    """An adjudication names the receipt it stands beside; ``check_slot`` checks the digest."""
    sibling = slot[ADJUDICATED]
    original = slot.get(None)
    if original is None:
        _invalid(ADJUDICATED, sibling, "unindexed")
    link = sibling.doc["adjudicated_from"]
    if not isinstance(link, dict) or link.get("receipt") != original.relative:
        _invalid(ADJUDICATED, sibling, "source")
    if sibling.doc.get("fixed_by_delta") not in (None, []):
        reconcile.refuse_cell_contradictions(
            sibling.path, sibling.doc, sibling.doc.get("lane"), [], guard_patterns=guard_patterns,
        )


def _check_settlement_link(base: str, slot: dict):
    """The receipt a settled sibling settles: the adjudication when there is one.

    ``check_slot`` checks the digest. A sibling of a sibling has no receipt in
    its slot and so refuses here too.
    """
    sibling = slot[SETTLED]
    link = sibling.doc["settled_from"]
    expected = "%s%s/review-run.json" % (base, "-" + ADJUDICATED if ADJUDICATED in slot else "")
    if not isinstance(link, dict) or set(link) != {"receipt", "sha256"} or link["receipt"] != expected:
        _invalid(SETTLED, sibling, "source")
    if None not in slot:
        _invalid(SETTLED, sibling, "unindexed")
    return slot.get(ADJUDICATED, slot[None])


def _earlier(base: str, receipts: list) -> list:
    """The documents of the same row's earlier rounds, where a settled finding was raised."""
    row = ROW.fullmatch(base)
    if row is None:
        return []
    found = []
    for receipt in receipts:
        other = ROW.fullmatch(place(receipt.relative)[0])
        if other and other[1] == row[1] and int(other[2]) < int(row[2]) and isinstance(receipt.doc, dict):
            found.append(receipt.doc)
    return found


def _check_grammar(members: list, earlier: list) -> None:
    """``settlement.check_slot`` over one receipt and its siblings, under the file store's names."""
    events = [
        SimpleNamespace(id=number, payload={"doc_sha256": member.digest,
                                            **({"supersedes": number - 1} if number > 1 else {})})
        for number, member in enumerate(members, 1)
    ]
    try:
        settlement.check_slot(events, {number: member.doc for number, member in enumerate(members, 1)}, earlier)
    except Refusal as exc:
        number, _, why = exc.detail.partition(" ")
        # The chain's own name belongs to the ledger-records path: here the sibling's kind names it.
        name = INVALID[place(members[-1].relative)[1]] if exc.name == settlement.CHAIN else exc.name
        refuse(name, "%s %s" % (members[int(number) - 1].path, why))


def _outputs(doc: dict, source: dict):
    """Each lane turn a verified settled sibling archived: (why, field, prior, suffix, record)."""
    inherited = len(source.get("resolved_carried", []))
    for entry in [*doc.get("fixed_by_delta", []), *doc.get("resolved_carried", [])[inherited:]]:
        settle = entry["settle"]
        if settle["kind"] != "lane-probe":
            continue
        turn = settle["lane_probe"]
        yield "lane_probe", "lane_probe", settle["prior"], ".raw", turn
        if "second" in turn:
            yield "lane_probe", "lane_probe.second", settle["prior"], ".second.raw", turn["second"]
    for record in doc.get("settle_open", []):
        yield "open", "settle_open", record["prior"], ".raw", record


def _replay_outputs(real: str, sibling, source) -> None:
    """Every archived output a settled sibling names is there, is that file and has its digest.

    The one path accepted is the sibling directory's own archive for the entry,
    so a record cannot name a file elsewhere. A symlink, a second hardlink and
    anything that is not a regular file refuse.
    """
    directory = sibling.relative.rpartition("/")[0]
    for why, field, prior, suffix, record in _outputs(sibling.doc, source.doc):
        stem = hashlib.sha256(prior.encode("utf-8")).hexdigest()[:16]
        expected = "%s/settle-%s%s" % (directory, stem, suffix)

        def invalid(detail: str) -> None:
            _invalid(SETTLED, sibling, "%s (%s)" % (why, detail))

        if record["output_path"] != expected:
            invalid("%s.output_path=%r, the archived output is %s" % (field, record["output_path"], expected))
        try:
            data = _read_bytes(os.path.join(real, expected), settlement.SETTLEMENT, single_link=True)
        except Refusal as exc:
            invalid("%s.output_path %s: %s" % (field, expected, exc.name))
        if hashlib.sha256(data).hexdigest() != record["output_sha256"]:
            invalid("%s.output_sha256 is not the sha256 of %s" % (field, expected))


def verify(real: str, receipts: list, *, guard_patterns=None) -> Verified:
    """Check every receipt of the resolved store ``real`` and say which stands for which.

    ``receipts`` is every receipt of the store, each with its path, its
    store-relative path, the digest of its bytes and its parsed document.
    The cells of a sibling's own findings are not re-derived here: call
    ``reconcile.refuse_cell_contradictions`` on each receipt that counts, with
    ``settled`` true for the settled siblings this returns.
    """
    patterns = require_reader_patterns(guard_patterns)
    slots = {}
    for receipt in receipts:
        base, kind = place(receipt.relative)
        slots.setdefault(base, {})[kind] = receipt
    peers = [(each.doc.get("lane"), each.doc) for each in receipts if isinstance(each.doc, dict)]
    adjudications, settlements, replaced = {}, {}, set()
    for base in sorted(slots):
        slot = slots[base]
        chain = _chain(slot)
        for receipt in chain:
            if isinstance(receipt.doc, dict):
                settlement.check_retired_forms(receipt.doc, SimpleNamespace(id=receipt.path))
        for receipt in chain:
            _check_marks(receipt)
        if ADJUDICATED in slot:
            _check_adjudication_link(slot, patterns)
        source = _check_settlement_link(base, slot) if SETTLED in slot else None
        if len(chain) < 2:
            continue
        _check_grammar(chain, _earlier(base, receipts))
        if ADJUDICATED in slot:
            adjudications[slot[None].path] = slot[ADJUDICATED].path
        if SETTLED in slot:
            sibling = slot[SETTLED]
            settlement.check_exact(sibling.doc, source.doc, SimpleNamespace(id=sibling.path))
            _replay_outputs(real, sibling, source)
            reconcile.refuse_moved_contradictions(
                sibling.path, sibling.doc, sibling.doc.get("lane"), peers, guard_patterns=patterns,
            )
            settlements[slot[None].path] = sibling.path
        replaced.update(member.path for member in chain[:-1])
    return Verified(adjudications, settlements, replaced)
