"""Pure sibling checks over verified, parsed receipt documents; no I/O.

Unlike the toolkit, families come from served_model, not lane names, and
output digests are shape-checked, not replayed. An adjudication may not resolve
carried findings; the toolkit honours resolved flags set by the seat. Group
settles and reparses refuse because their evidence is not in the ledger.
``check_slot`` never opens or compares path metadata; ``check_exact`` compares
it too, for the file store, which also replays the archived outputs.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
import hashlib
import json
import re

from . import ledger_records
from .diagnostics import Failure, Scope, UNKNOWN
from .refusal import refuse


SETTLEMENT = "receipt_settlement_invalid"
CHAIN = "receipt_sibling_chain_invalid"
ADJUDICATION = "receipt_adjudication_invalid"
SOURCES = {"settled_from", "adjudicated_from", "reparsed_from", "rerun_of"}
RECORD = {"settled_from", "settled_by", "settled_at", "settle_reason", "settle_open"}
CHANGED = {"fixed_by_delta", "resolved_carried", "blocks_carried", "hardened_carried", "cells", "open_bugs"}
PATHS = {"receipt", "output_path", "raw_path", "result_path"}
LISTS = ("findings", "blocks_carried", "hardened_carried", "nits_carried", "resolved_carried", "fixed_by_delta")
FORMS = {"probed": ("probe-run", "lane-probe"), "quoted": ("quote",), "read": ("quote",)}
TURN = {"lane", "launch_kind", "served_model", "command", "red", "green", "output_sha256", "output_path"}
OPEN = {"prior", "root", "answer", "lane", "launch_kind", "served_model", "why", "output_sha256", "output_path"}
OID = re.compile(r"[0-9a-f]{40}")
SHA = re.compile(r"[0-9a-f]{64}")
ROOT = re.compile(r"[^\s:#]+:[1-9][0-9]*@[0-9a-f]{16}")


@dataclass(frozen=True)
class Observation:
    """A file event carries its path and dependencies, never ledger authority."""
    id: int
    payload: dict
    path: str
    scope: Scope
    chain_name: str
    history: tuple = ()
    source_errors: tuple = ()


def _at(event, locator):
    if isinstance(event, Observation):
        return replace(event, scope=event.scope.at(locator))
    return event


def _need(condition, event, why, name=SETTLEMENT, *, site=None):
    if isinstance(event, Observation):
        failure = None if condition else Failure(event.chain_name if name == CHAIN else name,
                                                f"{event.path} {why}")
        event.scope.graph.record(event.scope.key(site or why), failure)
    elif not condition:
        refuse(name, f"{event.id} {why}")
    return bool(condition)


def _comparable(value, ignored):
    if isinstance(value, dict):
        return {key: _comparable(entry, ignored) for key, entry in value.items() if key not in ignored}
    if isinstance(value, list):
        return [_comparable(entry, ignored) for entry in value]
    return value


def _canonical(value, ignored=PATHS):
    return json.dumps(_comparable(value, ignored), sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def _same(left, right, ignored=PATHS):
    return _canonical(left, ignored) == _canonical(right, ignored)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _count(value):
    return type(value) is int and value >= 0


def _id(entry):
    if not isinstance(entry, dict):
        return None
    path, line, description = entry.get("file"), entry.get("line"), entry.get("description")
    if not (_text(path) and not any(c.isspace() for c in path)
            and _count(line) and line > 0 and isinstance(description, str)):
        return None
    return f"{path}:{line}@" + hashlib.sha256(description.encode("utf-8")).hexdigest()[:16]


def _root(entry):
    root = entry.get("residual_root")
    return root if _matches(ROOT, root) else _id(entry)


def _strip(entry):
    return {key: value for key, value in entry.items() if key != "settle"}


def _entries(doc, event):
    for key in LISTS:
        entries = doc.get(key, [])
        if entries is None:
            entries = []
        if not _need(isinstance(entries, list), _at(event, key), "entries"):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                yield entry


def _adjudication_carried(doc, source, event):
    keys = ("blocks_carried", "hardened_carried")
    if isinstance(event, Observation) and type(source.get("round")) not in (int, float, bool):
        event.scope.run("carried.round", lambda: source["round"] < 2)
    else:
        _need(source["round"] < 2 or all(key in source for key in keys),
              event, "carried", ADJUDICATION, site="carried.round")
    _need(all(_same(doc.get(key, []), source.get(key, [])) for key in keys)
          and _same(doc.get("resolved_carried", []), []), event, "carried", ADJUDICATION)


def _adjudication(doc, source, event):
    missing = isinstance(event, Observation) and event.source_errors
    if not missing:
        _need(source.get("verdict") == "unparseable", event, "source", ADJUDICATION)
    _need(doc.get("verdict") == "approved", event, "verdict", ADJUDICATION)
    _need(all(_text(doc.get(key)) for key in ("adjudicated_by", "adjudication_reason")),
          event, "record", ADJUDICATION)
    if missing:
        event.scope.block(["source", "copied", "carried.round", "carried"], missing)
        return
    required = ("lane", "pr_repo", "pr", "reviewed_head", "round", "served_model",
                "requested_model", "tier", "counts_toward_cap", "changed_files_sha256", "base")
    _need(all(key in doc and key in source and _same(doc[key], source[key]) for key in required)
          and _same(doc.get("prior_receipt"), source.get("prior_receipt"))
          and ledger_records.family(doc.get("served_model")) is not None,
          event, "copied", ADJUDICATION)
    _adjudication_carried(doc, source, event)


def _partition(doc, source, event, ignored=PATHS):
    errors = {}
    for owner, key in ((source, "blocks_carried"), (doc, "blocks_carried"), (doc, "fixed_by_delta"),
                       (source, "resolved_carried"), (doc, "resolved_carried"),
                       (source, "hardened_carried"), (doc, "hardened_carried")):
        label = ("source." if owner is source else "") + key
        part = _at(event, label)
        if owner is source and isinstance(event, Observation) and event.source_errors:
            part.scope.block(["partition.list"], event.source_errors)
        elif _need(isinstance(owner.get(key, []), list)
                   and all(isinstance(e, dict) for e in owner.get(key, [])), part, "partition",
                   site="partition.list"):
            continue
        errors[label] = part.scope.key("partition.list")
    if errors:
        event.scope.block(["partition"], errors.values())
    fixed = doc.get("fixed_by_delta", [])
    if "fixed_by_delta" not in errors:
        _need(all(isinstance(e.get("settle"), dict) for e in fixed), event, "partition", site="partition.fixed")
    if not errors.keys() & {"fixed_by_delta", "blocks_carried", "source.blocks_carried"}:
        moved = Counter(_canonical(_strip(e), ignored) for e in fixed)
        kept = Counter(_canonical(e, ignored) for e in doc.get("blocks_carried", []))
        _need(Counter(_canonical(e, ignored) for e in source.get("blocks_carried", [])) == kept + moved,
              event, "partition", site="partition.blocks")
    else:
        event.scope.block(["partition.blocks"], errors.values())
    if not errors.keys() & {"hardened_carried", "source.hardened_carried"}:
        _need(_same(doc.get("hardened_carried", []), source.get("hardened_carried", []), ignored),
              event, "partition", site="partition.hardened")
    else:
        event.scope.block(["partition.hardened"], errors.values())
    if errors.keys() & {"resolved_carried", "source.resolved_carried"}:
        event.scope.block(["partition.inherited"], errors.values())
        return None
    inherited = source.get("resolved_carried", [])
    resolved = doc.get("resolved_carried", [])
    _need(_same(resolved[:len(inherited)], inherited, ignored), event, "partition", site="partition.inherited")
    available = None if "source.hardened_carried" in errors else Counter(
        _canonical(e, ignored) for e in source.get("hardened_carried", []))
    taken = Counter(_canonical(_strip(e), ignored) for e in inherited)
    for i, entry in enumerate(resolved[len(inherited):], len(inherited)):
        part = _at(event, f"resolved_carried[{i}]")
        _need(isinstance(entry.get("settle"), dict), part, "partition", site="partition.settle")
        if available is None:
            part.scope.block(["partition.available"], [errors["source.hardened_carried"]])
            continue
        key = _canonical(_strip(entry), ignored)
        taken[key] += 1
        _need(taken[key] <= available[key], part, "partition", site="partition.available")
    if errors:
        return None
    return [(True, entry) for entry in fixed] + [(False, entry) for entry in resolved[len(inherited):]]


def _path(value):
    if not (_text(value) and not value.startswith("/") and "\0" not in value
            and all(part not in ("", ".", "..") for part in value.split("/"))):
        return False
    try:
        value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return False
    return True


def _selector(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return False
    kind, _, rest = value.partition(":")
    if kind == "test":
        path, separator, name = rest.partition("::")
        return _path(path) and (not separator or (bool(name) and "::" not in name))
    if kind == "probe":
        parts = rest.split("/")
        return rest.startswith("/") and "settle" in parts[1:-1] and ".." not in parts and "" not in parts[1:]
    return False


def _fix_at(value, entry):
    if value is None:
        return True
    if not isinstance(value, str) or "," in value or any(c.isspace() for c in value):
        return False
    kind, _, rest = value.partition(":")
    if kind == "fix":
        return _path(rest) and rest != entry.get("file")
    path, separator, name = rest.partition("::")
    return kind == "test" and _path(path) and bool(separator and name) and "::" not in name


def _turn(record, event, why):
    # Launch kind and path metadata are present by schema, but carry no authority.
    _need(_text(record.get("lane")) and _text(record.get("launch_kind"))
          and ledger_records.family(record.get("served_model")) is not None
          and _matches(SHA, record.get("output_sha256")), event, why, site="turn")


def _exits(record, event):
    command = record["command"]
    _need(_text(command) and command == command.strip() and "\n" not in command and "\r" not in command
          and type(record["red"]) is int and record["red"] != 0
          and type(record["green"]) is int and record["green"] == 0, event, "lane_probe", site="exits")


def _lane_probe(record, settle, doc, event, block):
    keys = TURN | ({"fix_at"} if "fix_at" in settle else set())
    shaped = _need(isinstance(record, dict) and set(record) == keys | ({"second"} if block else set()),
                   event, "lane_probe", site="turn.shape")
    if not shaped and not isinstance(record, dict):
        event.scope.block(["exits", "turn", "turn.family"], [event.scope.key("turn.shape")])
        return
    _need("fix_at" not in settle or ("fix_at" in record and _same(record["fix_at"], settle["fix_at"])),
          event, "lane_probe", site="turn.fix")
    if shaped or {"command", "red", "green"} <= record.keys():
        _exits(record, event)
    else:
        event.scope.block(["exits"], [event.scope.key("turn.shape")])
    _turn(record, event, "lane_probe")
    raising = ledger_records.family(doc.get("served_model"))
    first = ledger_records.family(record.get("served_model"))
    _need(raising is not None and (not block or first == raising), event, "lane_probe", site="turn.family")
    if block:
        second = record.get("second")
        part = _at(event, "second")
        if not _need(isinstance(second, dict) and set(second) == keys, part, "lane_probe", site="turn.shape"):
            if not isinstance(second, dict):
                part.scope.block(["exits", "turn", "turn.family"], [part.scope.key("turn.shape")])
                return
        _need("fix_at" not in settle or ("fix_at" in second and _same(second["fix_at"], settle["fix_at"])),
              part, "lane_probe", site="turn.fix")
        if {"command", "red", "green"} <= second.keys():
            _exits(second, part)
        else:
            part.scope.block(["exits"], [part.scope.key("turn.shape")])
        _turn(second, part, "lane_probe")
        _need(ledger_records.family(second.get("served_model")) != first, part, "lane_probe", site="turn.family")


def _probe(record, event):
    if not _need(isinstance(record, dict)
                 and set(record) == {"selector", "method", "unfixed_tree", "head_tree", "red", "green"},
                 event, "probe", site="probe.shape") and not isinstance(record, dict):
        event.scope.block(["probe"], [event.scope.key("probe.shape")])
        return
    _need(_selector(record.get("selector")) and record.get("method") in ("reverse-apply", "raised-head+tests")
          and all(_matches(OID, record.get(key)) for key in ("unfixed_tree", "head_tree")), event, "probe")
    for key in ("red", "green"):
        run = record.get(key)
        part = _at(event, key)
        if not _need(isinstance(run, dict) and {"exit", "output_sha256"} <= set(run) <= {"exit", "output_sha256", "head_of_output"},
                     part, "probe", site="run.shape"):
            part.scope.block(["run"], [part.scope.key("run.shape")])
            continue
        _need(type(run["exit"]) is int and (run["exit"] != 0 if key == "red" else run["exit"] == 0)
              and _matches(SHA, run["output_sha256"])
              and ("head_of_output" not in run or isinstance(run["head_of_output"], str)), part, "probe", site="run")


def _quote(record, entry, doc, event):
    if not _need(isinstance(record, dict)
                 and set(record) == {"prompt_sha256", "region", "quote", "answer", "requested_model", "served_model"},
                 event, "quote", site="quote.shape") and not isinstance(record, dict):
        event.scope.block(["quote"], [event.scope.key("quote.shape")])
        return
    _need(_matches(SHA, record.get("prompt_sha256")), event, "quote", site="quote.prompt")
    region = record.get("region")
    _need(isinstance(region, dict) and set(region) == {"file", "first", "last", "sha256"}
          and _same(region["file"], entry.get("file"))
          and _count(region["first"]) and region["first"] >= 1
          and _count(region["last"]) and region["last"] >= region["first"]
          and _matches(SHA, region["sha256"]), event, "quote", site="quote.region")
    text, answer = record.get("quote"), record.get("answer")
    _need(isinstance(text, str) and len(text) >= 20 and not text[:1].isspace()
          and isinstance(answer, str) and re.fullmatch(r"Settle: fixed — (\S.{18,}?)\s*", answer) is not None
          and text in answer and _text(record.get("requested_model")), event, "quote", site="quote.text")
    _need(ledger_records.family(record.get("served_model")) is not None
          and ledger_records.family(record.get("served_model")) == ledger_records.family(doc.get("served_model")),
          event, "quote", site="quote.family")


def _moved(entry, block, doc, earlier, event):
    settle = entry["settle"]
    bound = _need(_id(entry) is not None and _same(settle.get("prior"), _id(entry))
                  and _same(settle.get("root"), _root(entry)), event, "unbound")
    evidence = entry.get("evidence")
    _need(isinstance(evidence, str) and settle.get("kind") in FORMS.get(evidence, ()), event, "form")
    if isinstance(event, Observation) and (event.history or not bound):
        event.scope.block(["raised"], event.history if bound else [event.scope.key("unbound")])
    elif isinstance(event, Observation):
        if event.scope.run("raised.inputs", lambda: _raised(settle, doc, earlier, event)) is UNKNOWN:
            event.scope.block(["raised"], [event.scope.key("raised.inputs")])
    else:
        _raised(settle, doc, earlier, event)
    _evidence(settle, entry, block, doc, event)


def _raised(settle, doc, earlier, event):
    _need(_matches(OID, settle.get("raised_head")) and any(
        candidate.get("lane") == doc.get("lane")
        and type(candidate.get("round")) is int and candidate["round"] < doc["round"]
        and candidate.get("reviewed_head") == settle["raised_head"]
        and isinstance(candidate.get("findings", []), list)
        and any(_id(f) == settle["root"] for f in candidate.get("findings", []))
        for candidate in earlier), event, "raised")


def _evidence(settle, entry, block, doc, event):
    hunks = settle.get("touched_hunks")
    _need(isinstance(hunks, list) and bool(hunks) and all(
        isinstance(pair, list) and len(pair) == 2 and all(
            isinstance(side, list) and len(side) == 2 and all(_count(n) for n in side)
            for side in pair) for pair in hunks), event, "hunks")
    kind = settle.get("kind")
    if kind not in ("probe-run", "lane-probe", "quote"):
        event.scope.block(["evidence"], [event.scope.key("form")])
        return
    form = {"probe-run": "probe", "lane-probe": "lane_probe", "quote": "quote"}[kind]
    located = {"fix_at"} if kind == "lane-probe" and "fix_at" in settle else set()
    _need(set(settle) == {"kind", "prior", "root", "raised_head", "touched_hunks", form} | located,
          event, form, site="evidence.shape")
    _need(not located or _fix_at(settle["fix_at"], entry), event, "lane_probe", site="fix_at")
    if form not in settle:
        event.scope.block([form], [event.scope.key("evidence.shape")])
        return
    event = _at(event, form)
    if kind == "probe-run":
        _probe(settle["probe"], event)
    elif kind == "quote":
        _quote(settle["quote"], entry, doc, event)
    else:
        _lane_probe(settle["lane_probe"], settle, doc, event, block)


def _open(doc, moved, event, errors=()):
    if "settle_open" not in doc:
        return
    records = doc["settle_open"]
    if not _need(isinstance(records, list) and bool(records), event, "open", site="open.list"):
        event.scope.block(["open"], [event.scope.key("open.list")])
        return
    carried = [] if errors else _carried(doc)
    seen = set()
    for i, record in enumerate(records):
        _open_record(record, doc, moved, carried, seen, _at(event, f"settle_open[{i}]"), errors)


def _carried(doc):
    done = Counter(_canonical(_strip(e)) for e in doc.get("resolved_carried", []))
    carried = list(doc.get("blocks_carried", []))
    for entry in doc.get("hardened_carried", []):
        key = _canonical(entry)
        if done[key]:
            done[key] -= 1
        else:
            carried.append(entry)
    return carried


def _open_record(record, doc, moved, carried, seen, event, errors):
    if not _need(isinstance(record, dict) and set(record) == OPEN, event, "open", site="open.shape"):
        if not isinstance(record, dict):
            event.scope.block(["open"], [event.scope.key("open.shape")])
            return
    prior = record.get("prior")
    if errors:
        event.scope.block(["open.binding"], errors)
    else:
        held = next((entry for entry in carried if _same(_id(entry), prior)), None)
        _need(held is not None and isinstance(prior, str) and prior not in seen
              and prior not in moved and _same(record.get("root"), _root(held)), event, "open", site="open.binding")
    if isinstance(prior, str):
        seen.add(prior)
    _turn(record, event, "open")
    if not isinstance(doc.get("blocks_carried", []), list):
        event.scope.block(["open.answer"], errors)
    else:
        block = any(_same(_id(entry), prior) for entry in doc.get("blocks_carried", []))
        raising = ledger_records.family(doc.get("served_model"))
        answering = ledger_records.family(record.get("served_model"))
        _need(raising is not None and (
            (record.get("answer") == "open" and (not block or answering == raising))
            or (record.get("answer") == "disagree" and block and answering != raising)), event, "open", site="open.answer")
    why = record.get("why")
    _need(_text(why) and "\n" not in why and "\r" not in why, event, "open", site="open.why")


def _copies(doc, source, ignored):
    """Whether every field a settlement may not change is the source's."""
    return all((key in doc) == (key in source) and _same(doc.get(key), source.get(key), ignored)
               for key in (set(doc) | set(source)) - RECORD - CHANGED - ignored)


def check_exact(doc, source, event):
    """The copied and partition rules of a settlement with path metadata compared too.

    ``check_slot`` passes over a difference in a path key; call this after it,
    on the settled document and its source, where such a difference refuses.
    """
    _need(_copies(doc, source, frozenset()), event, "copied")
    _partition(doc, source, event, frozenset())


def _settlement(doc, source, earlier, event):
    missing = isinstance(event, Observation) and event.source_errors
    if missing:
        event.scope.block(["chained", "not_blind", "copied", "source", "cells"], missing)
    else:
        _need("settled_from" not in source and _same(source.get("fixed_by_delta", []), []),
              event, "chained")
        _need(("blind_violated" not in source or _same(source["blind_violated"], []))
              and _matches(OID, source.get("reconcile_base")), event, "not_blind")
    reason = doc.get("settle_reason")
    _need(all(_text(doc.get(key)) for key in ("settled_by", "settled_at"))
          and isinstance(reason, str) and len(reason) >= 20 and not reason[:1].isspace(), event, "record")
    if not missing:
        _need(ledger_records.family(source.get("served_model")) is not None
              and _copies(doc, source, PATHS), event, "copied")
        _need(source.get("verdict") in ("approved", "changes_requested"), event, "source")
    moved = _partition(doc, source, event)
    if isinstance(event, Observation):
        _observe_moves(doc, source, earlier, event, moved)
    else:
        for block, entry in moved:
            _moved(entry, block, doc, earlier, event)
        _open(doc, {entry["settle"]["prior"] for _, entry in moved}, event)
    if missing:
        return
    if isinstance(event, Observation):
        event.scope.run("cells.inputs", lambda: _cells(doc, source, event))
    else:
        _cells(doc, source, event)


def _cells(doc, source, event):
    cells, original = doc.get("cells"), source.get("cells")
    _need(isinstance(cells, dict) and isinstance(original, dict)
          and set(cells) == {"block", "harden", "nit"} and all(_count(n) for n in cells.values())
          and isinstance(doc.get("findings"), list)
          and _same(cells["block"], sum(e.get("cell") == "block" for e in doc["findings"])
                    + len(doc.get("blocks_carried", [])))
          and all(_same(cells[key], original.get(key)) for key in ("harden", "nit"))
          and _count(doc.get("open_bugs")) and _same(doc["open_bugs"], cells["block"]), event, "cells")


def _observe_moves(doc, source, earlier, event, moved):
    inherited = None if event.source_errors else source.get("resolved_carried", [])
    errors = [] if moved is not None else [event.scope.key("partition")]
    priors = set()
    for field in ("fixed_by_delta", "resolved_carried"):
        entries = doc.get(field, [])
        if not isinstance(entries, list) or (field == "resolved_carried" and not isinstance(inherited, list)):
            event.scope.at(field).block(["moved"], errors)
            continue
        start = 0 if field == "fixed_by_delta" else len(inherited)
        for i in range(start, len(entries)):
            entry = entries[i]
            part = _at(event, f"{field}[{i}]")
            if not isinstance(entry, dict) or not isinstance(entry.get("settle"), dict):
                blockers = errors or [event.scope.key("partition.fixed") if not start and field == "fixed_by_delta"
                                      else part.scope.key("partition.settle")]
                part.scope.block(["moved"], blockers)
                if blockers is not errors:
                    errors.extend(blockers)
                continue
            part.scope.run("moved.inputs", lambda: _moved(entry, field == "fixed_by_delta", doc, earlier, part))
            bound = part.scope.key("unbound")
            if bound in event.scope.graph.results and event.scope.graph.results[bound].status == "passed":
                priors.add(entry["settle"]["prior"])
            else:
                errors.append(bound if bound in event.scope.graph.results else part.scope.key("moved.inputs"))
    _open(doc, priors, event, errors)


def check_retired_forms(doc, event):
    """Refuse the two retired forms by name: a reparsed document, a group-settled entry."""
    _need("reparsed_from" not in doc, event, "reparse", "receipt_reparse_unsupported")
    _need(not any(isinstance(entry.get("settle"), dict)
                  and ("group" in entry["settle"] or entry["settle"].get("kind") == "group-member")
                  for entry in _entries(doc, event)),
          event, "group", "receipt_settlement_group_unsupported")


def check_slot(events, documents, earlier_documents=()):
    """Return the newest event, or raise Refusal with ``<id> <why>`` detail.

    ``events`` are one slot's receipt events in ascending id order, exposing
    ``id`` and ``payload`` (supersedes, doc_sha256, findings). ``documents``
    maps each event id to its verified parsed document. ``earlier_documents``
    contains earlier verified documents on the same item for raised-root lookup,
    where lane and round are checked again. Carried lists are checked only
    against the slot's source, not re-derived across rounds. The caller verifies
    document bytes and event/document findings consistency, not this check.

    Grammar: zero or more failed attempts linked by rerun_of, one last attempt,
    optionally adjudicated and then optionally settled. Only the correction tail
    (including its source attempt) is bounded to three events.
    The optional earlier iterable is consumed once; no input is modified.
    """
    events = tuple(events)
    if not events:
        refuse(CHAIN, "0 grammar")
    last = events[-1]
    state = "attempt"
    earlier = tuple(earlier_documents)
    previous = None
    attempt = None
    for event in events:
        if not _need(event.id in documents and isinstance(documents[event.id], dict), event, "document", CHAIN):
            event.scope.block(["grammar"], [event.scope.key("document")])
            if previous is None:
                attempt = event
            previous = event
            continue
        doc = documents[event.id]
        check_retired_forms(doc, event)
        sources = set(doc) & SOURCES
        corrections = sources - {"rerun_of"}
        kind = ("settled" if "settled_from" in sources else
                "adjudicated" if "adjudicated_from" in sources else
                "rerun" if "rerun_of" in sources else "plain")
        observing = isinstance(event, Observation)
        if observing and previous is None and event.source_errors:
            event.scope.block(["grammar", "digest"], event.source_errors)
            attempt = event
            if kind == "settled":
                _settlement(doc, None, earlier, event)
            elif kind == "adjudicated":
                _adjudication(doc, None, event)
        elif previous is None:
            _need("supersedes" not in event.payload and not sources, event, "grammar", CHAIN)
            attempt = event
        elif kind == "rerun" and observing and event.source_errors:
            event.scope.block(["grammar.rerun", "digest"], event.source_errors)
            attempt = event
        elif kind == "rerun":
            source = documents[previous.id]
            _need(source.get("verdict") in ("crashed", "unparseable"), event, "grammar", CHAIN, site="rerun.source")
            link = doc["rerun_of"]
            _need(type(event.payload.get("supersedes")) is int
                  and event.payload["supersedes"] == previous.id and event.id > previous.id
                  and isinstance(link, dict) and _matches(SHA, link.get("sha256"))
                  and _same(link["sha256"], previous.payload.get("doc_sha256")),
                  event, "grammar", CHAIN, site="rerun.digest")
            _need(all(key in doc and key in source and _same(doc[key], source[key])
                      for key in ("pr_repo", "pr", "lane", "round", "reviewed_head")),
                  event, "grammar", CHAIN, site="rerun.copied")
            attempt = event
        else:
            _need(corrections in ({"settled_from"}, {"adjudicated_from"},
                                  {"settled_from", "adjudicated_from"})
                  and type(event.payload.get("supersedes")) is int
                  and event.payload["supersedes"] == previous.id and event.id > previous.id,
                  event, "grammar", CHAIN, site="grammar.links")
            _need((kind == "adjudicated" and state == "attempt")
                  or (kind == "settled" and state in ("attempt", "adjudicated")),
                  event, "grammar", CHAIN, site="grammar.order")
            if observing and kind == "plain":
                event.scope.block(["digest"], [event.scope.key("grammar.links")])
                previous = event
                continue
            source_key = "settled_from" if kind == "settled" else "adjudicated_from"
            link = doc[source_key]
            if observing and event.source_errors:
                event.scope.block(["digest", "grammar.rerun"], event.source_errors)
                source = None
            else:
                digest_ok = _need(isinstance(link, dict) and _matches(SHA, link.get("sha256"))
                                  and _same(link["sha256"], previous.payload.get("doc_sha256")),
                                  event, "digest", CHAIN)
                source = documents[previous.id]
                if not digest_ok:
                    event = replace(event, source_errors=(event.scope.key("digest"),))
                    event.scope.block(["grammar.rerun"], event.source_errors)
                    source = None
                else:
                    _need(("rerun_of" in doc) == ("rerun_of" in source)
                          and _same(doc.get("rerun_of"), source.get("rerun_of")), event, "grammar", CHAIN,
                          site="grammar.rerun")
            if kind == "adjudicated":
                _adjudication(doc, source, event)
            else:
                if "adjudicated_from" in sources:
                    link = doc["adjudicated_from"]
                    _need(isinstance(link, dict) and _matches(SHA, link.get("sha256"))
                          and _same(link["sha256"], attempt.payload.get("doc_sha256")),
                          event, "digest", CHAIN, site="digest.attempt")
                _settlement(doc, source, earlier, event)
            state = kind
        previous = event
    for event in events:
        doc = documents[event.id]
        if isinstance(event, Observation) and not isinstance(doc, dict):
            event.scope.block(["unbound"], [event.scope.key("document")])
            continue
        _need("settled_from" in doc or (
            (doc.get("fixed_by_delta") is None or _same(doc["fixed_by_delta"], []))
            and not any("settle" in entry for entry in _entries(doc, event))), event, "unbound")
    return last
