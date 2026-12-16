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

Families come from ``served_model``, as in ``settlement``, and here the lane
words count too. Each lane turn a settlement records names a review lane, that
lane's launch kind and a model of its family, and a block is also held to the
family of the lane its receipt names. A Sol row's round 2 that ran on the
fallback lane can be settled in one shape (``_on_fallback``). The words are
spelled below and nowhere else in the package (``docs/reader-name-map.md``).
"""
from __future__ import annotations

import hashlib
import os
import re
from types import SimpleNamespace
from typing import NamedTuple

from . import ledger_records, reconcile, settlement
from .diagnostics import Scope, UNKNOWN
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
# The lane words this reader knows.
SOL_LANE, CLAUDE_LANE, FALLBACK_LANE = "sol", "claude-empirical", "codex"
# The review lanes a settle record may name, each with its launch kind.
REVIEW_LANE_KINDS = {SOL_LANE: "lane-launch", CLAUDE_LANE: "claude-p"}
# Every lane word with the model family it runs, in ``ledger_records.family``'s words.
LANE_FAMILIES = {SOL_LANE: "openai", CLAUDE_LANE: "anthropic", FALLBACK_LANE: "openai"}
# The review lane whose rows the fallback lane stands in for, and how a block may be settled there.
FALLBACK_FOR = SOL_LANE
FALLBACK_FORMS = ("probe-run", "lane-probe")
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
    patterns = _patterns(guard_patterns)
    for pattern in patterns:
        _normal(pattern)
    return patterns


def _patterns(guard_patterns):
    patterns = tuple(require_guard_patterns(guard_patterns))
    if not patterns:
        refuse("guard_set_missing", "the caller supplied no guard patterns; an empty list is not nothing guarded")
    return patterns


def _normal(pattern):
    if "**" in pattern.split("/"):
        normal = _normalized_pattern(pattern)
        if normal != pattern:
            refuse("guard_pattern_unnormalized", "%r has the normal form %r" % (pattern, normal))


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


def _check_marks(receipt, scope=Scope()) -> None:
    """A source marker and a sibling directory go together."""
    kind = place(receipt.relative)[1]
    doc = receipt.doc if isinstance(receipt.doc, dict) else {}
    if "settled_from" in doc and kind != SETTLED:
        scope.run("directory.settled", lambda: _invalid(SETTLED, receipt, "directory (is not in a <receipt>-settled directory)"))
    if "adjudicated_from" in doc and kind not in (ADJUDICATED, SETTLED):
        scope.run("directory.adjudicated", lambda: _invalid(ADJUDICATED, receipt, "directory (is not in a <receipt>-adjudicated directory)"))
    # A marked reparse has already refused as retired.
    if kind == REPARSED and "reparsed_from" not in doc:
        scope.run("mark", lambda: _invalid(REPARSED, receipt, "unmarked (names no reparsed_from)"))
    if kind == ADJUDICATED and "adjudicated_from" not in doc:
        scope.run("mark", lambda: _invalid(ADJUDICATED, receipt, "unmarked (names no adjudicated_from)"))
    if kind == SETTLED and "settled_from" not in doc:
        scope.run("mark", lambda: _invalid(SETTLED, receipt, "unmarked (names no settled_from)"))


def _original(slot, kind):
    if None not in slot:
        _invalid(kind, slot[kind], "unindexed")
    return slot[None]


def _adjudication_path(sibling, original):
    link = sibling.doc["adjudicated_from"]
    if not isinstance(link, dict) or link.get("receipt") != original.relative:
        _invalid(ADJUDICATED, sibling, "source")


def _check_adjudication_link(slot: dict, guard_patterns: tuple) -> None:
    """An adjudication names the receipt it stands beside; ``check_slot`` checks the digest."""
    sibling = slot[ADJUDICATED]
    _adjudication_path(sibling, _original(slot, ADJUDICATED))
    if sibling.doc.get("fixed_by_delta") not in (None, []):
        reconcile.refuse_cell_contradictions(
            sibling.path, sibling.doc, sibling.doc.get("lane"), [], guard_patterns=guard_patterns,
        )


def _settlement_path(base, slot):
    sibling = slot[SETTLED]
    link = sibling.doc["settled_from"]
    expected = "%s%s/review-run.json" % (base, "-" + ADJUDICATED if ADJUDICATED in slot else "")
    if not isinstance(link, dict) or set(link) != {"receipt", "sha256"} or link["receipt"] != expected:
        _invalid(SETTLED, sibling, "source")


def _check_settlement_link(base: str, slot: dict):
    """The receipt a settled sibling settles: the adjudication when there is one.

    ``check_slot`` checks the digest. A sibling of a sibling has no receipt in
    its slot and so refuses here too.
    """
    _settlement_path(base, slot)
    return slot.get(ADJUDICATED, _original(slot, SETTLED))


def _on_fallback(base: str, slot: dict) -> bool:
    """Whether this slot is the one fallback-lane settlement the reader takes.

    A Sol row's round 2 ran on the fallback lane, and its settled sibling, with
    no adjudication between, moves carried blocks and no harden, each by a probe
    run or by a lane's turns. Every other shape is read with its lanes as written.
    """
    row = ROW.fullmatch(base)
    # A slot with two members and no adjudication has a settled one: a reparse has refused by now.
    if row is None or not row[1].endswith("-" + FALLBACK_FOR) or ADJUDICATED in slot:
        return False
    doc, source = slot[SETTLED].doc, slot[None].doc
    moved = doc.get("fixed_by_delta")
    return (
        doc.get("lane") == FALLBACK_LANE
        and type(doc.get("round")) is int and doc["round"] == 2
        and ledger_records.family(doc.get("served_model")) == LANE_FAMILIES[FALLBACK_LANE]
        and isinstance(source, dict) and doc.get("resolved_carried") == source.get("resolved_carried")
        and isinstance(moved, list)
        and all(isinstance(entry, dict) and isinstance(entry.get("settle"), dict)
                and entry["settle"].get("kind") in FALLBACK_FORMS for entry in moved)
    )


def _prior_round(row, relative):
    other = ROW.fullmatch(place(relative)[0])
    return other and other[1] == row[1] and int(other[2]) < int(row[2])


def _earlier(base: str, receipts: list, fallback: bool) -> list:
    """The documents of the same row's earlier rounds, where a settled finding was raised.

    With ``fallback``, a round of the lane the fallback stands in for is read as
    a round of the fallback lane.
    """
    row = ROW.fullmatch(base)
    if row is None:
        return []
    found = []
    for receipt in receipts:
        if _prior_round(row, receipt.relative) and isinstance(receipt.doc, dict):
            doc = receipt.doc
            if fallback and doc.get("lane") == FALLBACK_FOR:
                doc = {**doc, "lane": FALLBACK_LANE}
            found.append(doc)
    return found


def _events(members):
    return [
        SimpleNamespace(id=number, payload={"doc_sha256": member.digest,
                                            **({"supersedes": number - 1} if number > 1 else {})})
        for number, member in enumerate(members, 1)
    ]


def _check_grammar(members: list, earlier: list) -> None:
    """``settlement.check_slot`` over one receipt and its siblings, under the file store's names."""
    events = _events(members)
    try:
        settlement.check_slot(events, {number: member.doc for number, member in enumerate(members, 1)}, earlier)
    except Refusal as exc:
        number, _, why = exc.detail.partition(" ")
        # The chain's own name belongs to the ledger-records path: here the sibling's kind names it.
        name = INVALID[place(members[-1].relative)[1]] if exc.name == settlement.CHAIN else exc.name
        refuse(name, "%s %s" % (members[int(number) - 1].path, why))


def _outputs(doc, source, scope=Scope()):
    """Turns in strict replay order, with a stable locator even for a broken turn."""
    inherited = source.get("resolved_carried", []) if isinstance(source, dict) else None
    for key in ("fixed_by_delta", "resolved_carried"):
        entries = doc.get(key, [])
        if not isinstance(entries, list) or (key == "resolved_carried" and not isinstance(inherited, list)):
            continue
        for i in range(0 if key == "fixed_by_delta" else len(inherited), len(entries)):
            entry = entries[i]
            settle = entry.get("settle") if isinstance(entry, dict) else None
            if not isinstance(settle, dict) or settle.get("kind") != "lane-probe":
                continue
            turn = settle.get("lane_probe")
            part = scope.at(f"{key}[{i}]").at("lane_probe")
            yield part, "lane_probe", "lane_probe", settle.get("prior"), ".raw", turn
            if isinstance(turn, dict) and ("second" in turn or key == "fixed_by_delta"):
                yield part.at("second"), "lane_probe", "lane_probe.second", settle.get("prior"), ".second.raw", turn.get("second")
    records = doc.get("settle_open", [])
    if isinstance(records, list):
        for i, record in enumerate(records):
            prior = record.get("prior") if isinstance(record, dict) else None
            yield scope.at(f"settle_open[{i}]"), "open", "settle_open", prior, ".raw", record


def _turn_error(sibling, why, detail):
    _invalid(SETTLED, sibling, "%s (%s)" % (why, detail))


def _lane(sibling, why, field, record, part):
    lane, kind, model = record.get("lane"), record.get("launch_kind"), record.get("served_model")
    def known():
        if not isinstance(lane, str) or lane not in REVIEW_LANE_KINDS:
            _turn_error(sibling, why, "%s.lane=%r is not a review lane" % (field, lane))

    def launch():
        if kind != REVIEW_LANE_KINDS[lane]:
            _turn_error(sibling, why, "%s.launch_kind=%r is not lane %s's" % (field, kind, lane))

    def family():
        if ledger_records.family(model) != LANE_FAMILIES[lane]:
            _turn_error(sibling, why, "%s.served_model=%r is not of lane %s's family" % (field, model, lane))

    if part.run("lane", known) is UNKNOWN:
        part.block(["lane.launch", "lane.family"], [part.key("lane")])
        return
    for key, site, call in (("launch_kind", "lane.launch", launch), ("served_model", "lane.family", family)):
        part.run(site, call, () if key in record else _shape_errors(part, why))


def _check_lanes(sibling, source, scope=Scope()) -> None:
    """The words a settled sibling's lane turns name, and who answers for a block.

    Each turn names a review lane, that lane's launch kind and a served model of
    its family. A block's first turn and its open answer are also of the family
    of the lane its receipt names, and a disagreement is not; an unknown lane has
    no family. A harden, a quote and a probe run are not held to the lane. Call it
    after ``_check_grammar``, which fixes the records' shapes.
    """
    doc = sibling.doc

    def invalid(why: str, detail: str) -> None:
        _invalid(SETTLED, sibling, "%s (%s)" % (why, detail))

    for part, why, field, _, _, record in _outputs(doc, source.doc if source else None, scope):
        if isinstance(record, dict):
            _lane(sibling, why, field, record, part)
        else:
            part.block(["lane", "lane.launch", "lane.family"], _shape_errors(part, why))
    named = doc.get("lane")
    raising = LANE_FAMILIES.get(named) if isinstance(named, str) or not scope.graph else None
    fixed = doc.get("fixed_by_delta", [])
    for i, entry in enumerate(fixed if isinstance(fixed, list) else []):
        settle = entry.get("settle") if isinstance(entry, dict) else None
        if (isinstance(settle, dict) and settle.get("kind") == "lane-probe"
                and isinstance(settle.get("lane_probe"), dict)
                and ledger_records.family(settle["lane_probe"].get("served_model")) != raising):
            scope.at(f"fixed_by_delta[{i}]").run("lane.block", lambda: invalid(
                "lane_probe", "a block settles only on the family of its receipt's lane %r" % (named,)))
    entries = doc.get("blocks_carried", [])
    records = doc.get("settle_open", [])
    if not isinstance(entries, list) or not isinstance(records, list):
        return
    blocks = scope.run("lane.blocks", lambda: {settlement._id(entry) for entry in entries})
    if blocks is UNKNOWN:
        scope.block(["lane.answer"], [scope.key("lane.blocks")])
        return
    for i, record in enumerate(records):
        if not isinstance(record, dict) or not isinstance(record.get("prior"), str):
            continue
        same = ledger_records.family(record.get("served_model")) == raising
        if record["prior"] in blocks and same != (record.get("answer") == "open"):
            scope.at(f"settle_open[{i}]").run("lane.answer", lambda: invalid(
                "open", "settle_open.answer=%r on a block does not pair with its receipt's lane %r"
                % (record.get("answer"), named)))


def _shape_errors(part, why):
    """A malformed turn can also lack a parent evidence record."""
    for kind in ("turn.shape", "open.shape", why):
        result = part.graph.results.get(part.key(kind))
        if result and result.status != "passed":
            return [result.id]
    parent = part.locator.partition(".")[0]
    return [key for key, value in part.graph.results.items()
            if key[0] == part.path and key[2] in ("", parent) and value.status != "passed"]


def _archive(real, expected, field, invalid):
    try:
        return _read_bytes(os.path.join(real, expected), settlement.SETTLEMENT, single_link=True)
    except Refusal as exc:
        invalid("%s.output_path %s: %s" % (field, expected, exc.name))


def _replay_outputs(real: str, sibling, source, scope=Scope()) -> None:
    """Every archived output a settled sibling names is there, is that file and has its digest.

    The one path accepted is the sibling directory's own archive for the entry,
    so a record cannot name a file elsewhere. A symlink, a second hardlink and
    anything that is not a regular file refuse.
    """
    directory = sibling.relative.rpartition("/")[0]
    for part, why, field, prior, suffix, record in _outputs(sibling.doc, source.doc if source else None, scope):
        if not isinstance(record, dict) or not isinstance(prior, str):
            part.block(["archive.path", "archive.read", "archive.digest"], _shape_errors(part, why))
            continue
        stem = part.run("archive.stem", lambda: hashlib.sha256(prior.encode("utf-8")).hexdigest()[:16])
        if stem is UNKNOWN:
            part.block(["archive.path", "archive.read", "archive.digest"], [part.key("archive.stem")])
            continue
        expected = "%s/settle-%s%s" % (directory, stem, suffix)

        def invalid(detail: str) -> None:
            _invalid(SETTLED, sibling, "%s (%s)" % (why, detail))

        def path():
            if record.get("output_path") != expected:
                invalid("%s.output_path=%r, the archived output is %s" % (field, record.get("output_path"), expected))

        if part.run("archive.path", path, () if "output_path" in record else _shape_errors(part, why)) is UNKNOWN:
            part.block(["archive.read", "archive.digest"], [part.key("archive.path")])
            continue
        data = part.run("archive.read", lambda: _archive(real, expected, field, invalid))
        if data is UNKNOWN:
            part.block(["archive.digest"], [part.key("archive.read")])
            continue
        def digest():
            if hashlib.sha256(data).hexdigest() != record.get("output_sha256"):
                invalid("%s.output_sha256 is not the sha256 of %s" % (field, expected))

        part.run("archive.digest", digest, () if "output_sha256" in record else _shape_errors(part, why))


def diagnose(real, receipts, guard_patterns, graph, incomplete):
    """Keep the complete chain, including unknown members, throughout observation."""
    root = Scope(graph)
    patterns = root.run("guards", lambda: _patterns(guard_patterns))
    guards = []
    if patterns is UNKNOWN:
        guards.append(root.key("guards"))
    else:
        for i, pattern in enumerate(patterns):
            part = root.at(f"guard_patterns[{i}]")
            if part.run("guard.normal", lambda: _normal(pattern)) is UNKNOWN:
                guards.append(part.key("guard.normal"))
    slots = {}
    peers = []
    for receipt in receipts:
        base, kind = place(receipt.relative)
        slots.setdefault(base, {})[kind] = receipt
        if isinstance(receipt.doc, dict):
            peers.append((receipt.doc.get("lane"), receipt.doc))
        elif receipt.doc is UNKNOWN:
            Scope(graph, receipt.relative).block(["document", "marks", "retired"], [(receipt.relative, "json", "")])

    context = [c.id for c in graph.results.values()
               if c.status != "passed" and c.id[1] in ("membership", "json", "presence")]
    for base, slot in sorted(slots.items()):
        row = ROW.fullmatch(base)
        history = list(incomplete)
        if row:
            history.extend(key for key in context if _prior_round(row, key[0]))
        chain = _chain(slot)
        events = []
        documents = {}
        for member, raw in zip(chain, _events(chain)):
            scope = Scope(graph, member.relative)
            kind = place(member.relative)[1]
            errors = []
            absent = (f"{base}-{ADJUDICATED}/review-run.json", "presence", "")
            missing_adjudication = kind == SETTLED and ADJUDICATED not in slot and absent in context
            if missing_adjudication:
                errors.append(absent)
            if member.doc is not UNKNOWN:
                _check_marks(member, scope)
            if kind in (ADJUDICATED, SETTLED):
                original = scope.run("source.exists", lambda: _original(slot, kind))
                if original is UNKNOWN:
                    errors.append(scope.key("source.exists"))
                source = slot.get(ADJUDICATED) if kind == SETTLED and ADJUDICATED in slot else slot.get(None)
                if source and not isinstance(source.doc, dict):
                    errors.append((source.relative, "document", ""))
                if isinstance(member.doc, dict):
                    marker = kind + "_from"
                    if marker not in member.doc:
                        errors.append(scope.key("mark"))
                    elif kind == SETTLED:
                        if scope.run("source.path", lambda: _settlement_path(base, slot),
                                     [absent] if missing_adjudication else ()) is UNKNOWN:
                            errors.append(scope.key("source.path"))
                    elif scope.run("source.path", lambda: _adjudication_path(member, original), errors) is UNKNOWN:
                        errors.append(scope.key("source.path"))
                    if kind == ADJUDICATED and member.doc.get("fixed_by_delta") not in (None, []):
                        scope.run("adjudication.cells", lambda: reconcile.refuse_cell_contradictions(
                            member.path, member.doc, member.doc.get("lane"), [], guard_patterns=patterns), guards)
            if events and place(chain[raw.id - 2].relative)[1] == REPARSED:
                previous = events[-1].scope
                if previous.key("mark") in graph.results:
                    errors.append(previous.key("mark"))
                elif previous.key("reparse") in graph.results:
                    errors.append(previous.key("reparse"))
                else:
                    errors.append(previous.key("json"))
            if raw.id > 1 and not isinstance(chain[raw.id - 2].doc, dict):
                errors.append(events[-1].scope.key("document"))
            event = settlement.Observation(raw.id, raw.payload, member.path, scope,
                                           INVALID.get(place(chain[-1].relative)[1], settlement.CHAIN),
                                           tuple(history), tuple(errors))
            documents[raw.id] = member.doc
            events.append(event)
            if isinstance(member.doc, dict):
                settlement.check_retired_forms(member.doc, event)
        if len(chain) == 1 and not (ADJUDICATED in slot or SETTLED in slot):
            continue
        fallback = (SETTLED in slot and None in slot and isinstance(slot[SETTLED].doc, dict)
                    and _on_fallback(base, slot))
        earlier = _earlier(base, receipts, fallback)
        settlement.check_slot(events, documents, earlier)
        sibling = slot.get(SETTLED)
        if not sibling or not isinstance(sibling.doc, dict):
            continue
        event = events[-1]
        scope = event.scope
        source = slot.get(ADJUDICATED, slot.get(None))
        digest = graph.results.get(scope.key("digest"))
        if digest and digest.status == "passed" and not event.source_errors:
            settlement.check_exact(sibling.doc, source.doc, settlement._at(event, "exact"))
        else:
            scope.block(["exact"], event.source_errors or [scope.key("digest")])
            source = None
        _check_lanes(sibling, source, scope)
        _replay_outputs(real, sibling, source, scope)
        fixed = sibling.doc.get("fixed_by_delta", [])
        if isinstance(fixed, list):
            for i, entry in enumerate(fixed):
                repeat = isinstance(entry, dict) and entry.get("cell_reason") == reconcile.REPEAT_REASON
                blockers = guards + (incomplete + context if repeat else [])
                scope.at(f"fixed_by_delta[{i}]").run("moved.cell", lambda: reconcile.check_moved_entry(
                    sibling.path, entry, sibling.doc, sibling.doc.get("lane"), peers, guard_patterns=patterns),
                    blockers)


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
        _check_grammar(chain, _earlier(base, receipts, _on_fallback(base, slot)))
        if ADJUDICATED in slot:
            adjudications[slot[None].path] = slot[ADJUDICATED].path
        if SETTLED in slot:
            sibling = slot[SETTLED]
            settlement.check_exact(sibling.doc, source.doc, SimpleNamespace(id=sibling.path))
            _check_lanes(sibling, source)
            _replay_outputs(real, sibling, source)
            reconcile.refuse_moved_contradictions(
                sibling.path, sibling.doc, sibling.doc.get("lane"), peers, guard_patterns=patterns,
            )
            settlements[slot[None].path] = sibling.path
        replaced.update(member.path for member in chain[:-1])
    return Verified(adjudications, settlements, replaced)
