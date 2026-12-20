"""Write document-derived receipts on an existing pull request item."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from typing import Any, NamedTuple

from .carried_root import carried_origin, root_of
from .ledger_runtime import ledger_module
from .receipt_document import COMMIT, has_repeats, parse_document, project_document, verify_repeats
from .receipt_cells import ReceiptPeers, require_guard_patterns
from .records import Subject
from .refusal import refuse


@contextmanager
def admitted_writer(records, store_check):
    """Admission precedes every open; concurrent review-gate writers serialize."""
    paths = records.database_paths()
    store_check.check(paths)
    descriptor = os.open(os.path.dirname(paths.database),
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            with records._open(write=True) as lg:
                yield lg
        except ledger_module("store").LedgerError:
            if not os.path.exists(paths.database):
                refuse("receipt_store_database_missing", "database disappeared after admission")
            raise
    finally:
        os.close(descriptor)


def receipt_key(fields, digest=None):
    """Exact document in its PR slot, independent of provenance, base and attribution."""
    return (fields["repo"], fields["pr"], fields["lane"], fields["round"], fields["head"],
            fields["doc_sha256"] if digest is None else digest)


def recorded_receipt(events, fields, digest):
    key = receipt_key(fields, digest)
    return next((event for event in events if receipt_key(event.payload) == key), None)


def _verified_peers(events, documents):
    parsed = {event.id: parse_document(documents[event.id]) for event in events}
    return ReceiptPeers([(event.payload["lane"], parsed[event.id]) for event in events],
                        events, lambda event: parsed[event.id])


def stored_peers(lg, records, item, fields):
    """Read item-local documents through the records port's digest verification."""
    subject = Subject("", fields["repo"], fields["pr"], fields["head"], "", "", (item,))
    documents = {}
    events = records._events(lg, subject, item, current=False, verified_documents=documents)
    return _verified_peers(events, documents)


class VerifiedHistory:
    """Operation-local indexes and binding cache over item-local, verified bytes."""

    def __init__(self, events, documents, *, guard_patterns=None):
        self.guard_patterns = require_guard_patterns(guard_patterns)
        self.events = tuple(events)
        self.documents = documents
        self.by_id = {e.id: e for e in events}
        self.digests = {}
        self.slots = {}
        self.roots = {}
        for event in events:
            p = event.payload
            self.digests.setdefault((p["repo"], p["pr"], p["doc_sha256"]), []).append(event)
            self.slots.setdefault(self.slot(event), []).append(event)
            for finding in p.get("findings", ()):
                self.roots.setdefault((event.id, root_of(finding["id"])), []).append(finding)
        self.parsed = {}
        self.derived = {}
        self.bound = set()
        self.checked_slots = set()
        self.walks = {}

    @staticmethod
    def slot(event):
        p = event.payload
        return p["repo"], p["pr"], p["lane"], p["round"], p["head"]

    def document(self, event):
        if event.id not in self.parsed:
            data = self.documents.get(event.id)
            if data is None:
                refuse("receipt_doc_missing", str(event.id))
            if hashlib.sha256(data).hexdigest() != event.payload["doc_sha256"]:
                refuse("receipt_doc_altered", str(event.id))
            self.parsed[event.id] = parse_document(data)
        return self.parsed[event.id]

    def derive(self, event):
        if event.id not in self.derived:
            self.document(event)
            self.derived[event.id] = project_document(self.documents[event.id],
                                                    guard_patterns=self.guard_patterns)
        return self.derived[event.id]

    def lookup(self, digest, fields, horizon, name):
        found = [e for e in self.digests.get((fields["repo"], fields["pr"], digest), ())
                 if horizon is None or e.id < horizon]
        if len(found) != 1:
            refuse(name, "document digest must resolve exactly once on this item")
        return found[0]

    def check_slot(self, event):
        from .settlement import check_slot
        if event.id in self.checked_slots:
            return
        slot = sorted((e for e in self.slots[self.slot(event)] if e.id <= event.id),
                      key=lambda e: e.id)
        documents = {e.id: self.document(e) for e in slot}
        earlier = []
        if any("settled_from" in doc for doc in documents.values()):
            p = event.payload
            earlier = [self.document(e) for e in self.events if e.id < event.id
                       and (e.payload["repo"], e.payload["pr"], e.payload["lane"])
                       == (p["repo"], p["pr"], p["lane"])
                       and e.payload["round"] < p["round"]]
        check_slot(slot, documents, earlier)
        self.checked_slots.add(event.id)

    def walk(self, finding, history):
        key = finding["carried_from"], root_of(finding["id"])
        if key not in self.walks:
            self.walks[key] = carried_origin(finding, history)
        return self.walks[key][1]

    def bind(self, dependencies):
        # An explicit stack keeps long valid histories independent of Python's
        # recursion limit. All dependencies must be strictly earlier receipts.
        active = set()
        stack = [(e, False) for e in dependencies]
        expected = {}
        while stack:
            event, finishing = stack.pop()
            if event.id in self.bound:
                continue
            if finishing:
                fields = expected.pop(event.id)
                keys = set(fields) | {"served_model", "family", "findings", "open_bugs",
                                      "prior_receipt", "supersedes"}
                actual = {key: event.payload[key] for key in keys if key in event.payload}
                if fields != actual:
                    refuse("receipt_document_inconsistent", str(event.id))
                active.remove(event.id)
                self.bound.add(event.id)
                continue
            if event.id in active:
                refuse("receipt_carried_root_missing", "carried finding cycle")
            active.add(event.id)
            derived = self.derive(event)
            self.check_slot(event)
            base = event.payload["base"] if "imported_from" in event.payload else derived.document.get("base")
            fields, needed = _prepare_receipt(
                derived, self.documents[event.id], self, base=base,
                imported_from=event.payload.get("imported_from"), horizon=event.id)
            if any(e.id >= event.id for e in needed):
                refuse("receipt_carried_root_missing", "nondecreasing receipt dependency")
            expected[event.id] = fields
            stack.append((event, True))
            stack.extend((e, False) for e in needed if e.id not in self.bound)


def resolve_carried_sources(derived, prior, history, context):
    """Select only active prior roots or the canonical settlement's exact source."""
    from .settlement import _id, _root
    sources = {}
    dependencies = {prior.id: prior}
    for position in derived.carried:
        finding = derived.fields["findings"][position]
        root = root_of(finding["id"])
        source = prior
        if not context.roots.get((prior.id, root)):
            requests = derived.carried_requests[position]
            if not requests or any(key != "findings" or entry.get("cell") != "block"
                                   or entry.get("residual_of") is None
                                   or entry.get("residual_root") is None for key, entry in requests):
                refuse("receipt_carried_root_missing", "fixed source requires an own residual block")
            selectors = {(entry["residual_of"], entry["residual_root"]) for _, entry in requests}
            if len(selectors) != 1:
                refuse("receipt_carried_root_missing", "merged source requests disagree")
            residual, full_root = next(iter(selectors))
            document = context.document(prior)
            digest = document.get("settled_from", {}).get("sha256")
            source = context.lookup(digest, prior.payload, prior.id, "receipt_carried_root_missing")
            if source.id != prior.payload.get("supersedes"):
                context.check_slot(prior)
            if context.slot(source) != context.slot(prior):
                refuse("receipt_carried_root_missing", "settlement source is not in the prior slot")
            # Grammar (partition, settle.root, raised witness and correction tail)
            # precedes fixed-witness selection and projection comparisons.
            context.check_slot(prior)
            witnesses = [entry for entry in document.get("fixed_by_delta", ())
                         if _id(entry) == residual and _root(entry) == full_root
                         and entry.get("settle", {}).get("root") == full_root]
            if len(witnesses) != 1:
                refuse("receipt_carried_root_missing", "fixed root must have exactly one witness")
            if not context.roots.get((source.id, root)):
                refuse("receipt_carried_root_missing", "fixed source has no active root")
        carried = dict(finding, carried_from=source.id)
        for event in context.walk(carried, history):
            if event.payload["lane"] != prior.payload["lane"]:
                refuse("receipt_carried_root_missing", "foreign carried lane")
            dependencies[event.id] = event
        sources[position] = source.id
    return sources, tuple(dependencies.values())


def prepare_receipt(derived, data, events, *, base, imported_from=None, verified_documents=None, peers=(),
                    guard_patterns=None):
    context = VerifiedHistory(events, {} if verified_documents is None else verified_documents,
                              guard_patterns=guard_patterns)
    context.peers = peers
    fields, dependencies = _prepare_receipt(derived, data, context, base=base,
                                           imported_from=imported_from)
    context.bind(dependencies)
    return fields


def _prepare_receipt(derived, data, context, *, base, imported_from=None, horizon=None):
    """Resolve only item-local document digests; never take event ids from JSON."""
    peers = list(getattr(context, "peers", ()))
    if has_repeats(derived.document):
        peers.extend((event.payload["lane"], context.document(event)) for event in context.events
                     if not any(doc == context.document(event) for _, doc in peers))
    peers = ReceiptPeers(peers, context.events, context.document)
    verify_repeats(derived.document, peers, guard_patterns=context.guard_patterns)
    fields = dict(derived.fields)
    fields["findings"] = [dict(f) for f in fields.get("findings", [])]
    if derived.fields["verdict"] not in ("approved", "changes_requested"):
        fields.pop("findings")
    if type(base) is not str or COMMIT.fullmatch(base) is None:
        refuse("receipt_document_shape", "base")
    fields["base"] = base
    if imported_from is not None:
        fields["imported_from"] = imported_from
    digest = hashlib.sha256(data).hexdigest()
    relevant = [e for e in context.events if (e.payload["repo"], e.payload["pr"])
                == (fields["repo"], fields["pr"])]
    same = [e for e in relevant if (e.payload["lane"], e.payload["round"], e.payload["head"])
            == (fields["lane"], fields["round"], fields["head"])]
    retry = next((e for e in same if e.payload["doc_sha256"] == digest), None)
    if horizon is None and retry is not None:
        horizon = retry.id
    history = [e for e in relevant if horizon is None or e.id < horizon]
    dependencies = ()

    def by_digest(wanted, name):
        return context.lookup(wanted, fields, horizon, name)

    if derived.prior is not None:
        prior = by_digest(derived.prior, "receipt_prior_mismatch")
        if (prior.payload["lane"], prior.payload["round"]) != (fields["lane"], fields["round"] - 1):
            refuse("receipt_prior_mismatch", "prior document is not the lane's previous round")
        fields["prior_receipt"] = prior.id
        if derived.carried:
            sources, dependencies = resolve_carried_sources(derived, prior, history, context)
            for position, source in sources.items():
                fields["findings"][position]["carried_from"] = source
    if derived.source is not None:
        source = by_digest(derived.source, "receipt_supersedes_mismatch")
        older = [e for e in same if retry is None or e.id < retry.id]
        if not older or source.id != max(e.id for e in older):
            refuse("receipt_supersedes_mismatch", "source is not the newest document in this slot")
        if (derived.source_kind == "rerun_of"
                and source.payload["verdict"] not in ("crashed", "unparseable")):
            refuse("receipt_rerun_verdict_forbidden", "only a failed attempt may be rerun in this slot")
        if derived.adjudicated is not None:
            # A settled sibling of an adjudication: adjudicated_from must name the
            # event its source (the adjudication) supersedes.
            adjudicated = by_digest(derived.adjudicated, "receipt_supersedes_mismatch")
            if source.payload.get("supersedes") != adjudicated.id:
                refuse("receipt_supersedes_mismatch", "adjudicated_from is not the event the source supersedes")
        fields["supersedes"] = source.id
    if (fields["round"] == 1 and retry is None and not same and derived.source is None
            and any(e.payload["lane"] == fields["lane"] for e in relevant)):
        refuse("receipt_round_restart", "this lane already has a receipt for this pull request")
    if same and retry is None and derived.source is None:
        refuse("receipt_supersedes_required", "another document already records this slot")
    schema = ledger_module("schema")
    try:
        schema.validate_payload("review.receipt", dict(fields, doc_sha256=digest))
    except ledger_module("schema").ValidationError:
        refuse("receipt_document_shape", "derived fields do not fit the receipt schema")
    if ledger_module("credscan").scan(data):
        refuse("doc_credential_shape", "the document holds a credential shape; text is not shown")
    return fields, dependencies


def _env(name):
    return os.environ.get(name) or None


def append_receipt(lg, item, fields, data, stamps):
    """Resolve attribution at the first append and keep it for this command only."""
    if not stamps:
        session = _env("LEDGER_SESSION")
        stamps.update(
            actor=ledger_module("verbs").compose_actor(_env("LEDGER_OPERATOR"), _env("LEDGER_AGENT")),
            session=session,
            model=ledger_module("session_model").resolve_model(lg.path, session, _env("LEDGER_MODEL")),
        )
    try:
        return ledger_module("receipts").write_receipt(lg, item, fields, data, harness="review-gate", **stamps)
    except ledger_module("store").IdempotencyConflict:
        refuse("receipt_idempotency_conflict", "an existing receipt has different fields or attribution")


class Written(NamedTuple):
    """The receipt event, and whether this call appended it (decided under the writer's lock)."""
    event: Any
    appended: bool


def write_receipt(document, *, records, store_check):
    """Take bytes, never a path or caller-supplied decided fields."""
    guard_patterns = getattr(records, "guard_patterns", None)
    derived = project_document(document, guard_patterns=guard_patterns)
    with admitted_writer(records, store_check) as lg:
        p = derived.fields
        url = f"https://github.com/{p['repo']}/pull/{p['pr']}"
        item = ledger_module("receipts").pr_item(lg, url)
        subject = Subject(url, p["repo"], p["pr"], p["head"], "", p["changed_files_sha256"], (item,))
        documents = {}
        events = records._events(lg, subject, item, current=False, verified_documents=documents)
        # An import or another record can land after record's read-only check.
        known = recorded_receipt(events, p, hashlib.sha256(document).hexdigest())
        if known is not None:
            if has_repeats(derived.document):
                verify_repeats(derived.document, _verified_peers(events, documents),
                               guard_patterns=guard_patterns)
            return Written(known, appended=False)
        fields = prepare_receipt(derived, document, events, base=derived.document.get("base"),
                                 verified_documents=documents, guard_patterns=guard_patterns)
        event = append_receipt(lg, item, fields, document, {})
        return Written(event, appended=True)
