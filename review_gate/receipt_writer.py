"""Write document-derived receipts on an existing pull request item."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from typing import Any, NamedTuple

from .carried_root import carried_origin, entries_on_root, root_of
from .ledger_runtime import ledger_module
from .receipt_document import COMMIT, has_repeats, parse_document, project_document, verify_repeats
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


def stored_peers(lg, records, item, fields):
    """Read item-local documents through the records port's digest verification."""
    subject = Subject("", fields["repo"], fields["pr"], fields["head"], "", "", (item,))
    documents = {}
    events = records._events(lg, subject, item, current=False, verified_documents=documents)
    return [(event.payload["lane"], parse_document(documents[event.id])) for event in events]


def prepare_receipt(derived, data, events, *, base, imported_from=None, peers=()):
    """Resolve only item-local document digests; never take event ids from JSON."""
    verify_repeats(derived.document, peers)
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
    relevant = [e for e in events if (e.payload["repo"], e.payload["pr"])
                == (fields["repo"], fields["pr"])]
    same = [e for e in relevant if (e.payload["lane"], e.payload["round"], e.payload["head"])
            == (fields["lane"], fields["round"], fields["head"])]
    retry = next((e for e in same if e.payload["doc_sha256"] == digest), None)
    history = [e for e in relevant if retry is None or e.id < retry.id]

    def by_digest(wanted, name):
        found = [e for e in history if e.payload["doc_sha256"] == wanted]
        if len(found) != 1:
            refuse(name, "document digest must resolve exactly once on this item")
        return found[0]

    if derived.prior is not None:
        prior = by_digest(derived.prior, "receipt_prior_mismatch")
        if (prior.payload["lane"], prior.payload["round"]) != (fields["lane"], fields["round"] - 1):
            refuse("receipt_prior_mismatch", "prior document is not the lane's previous round")
        fields["prior_receipt"] = prior.id
        for position in derived.carried:
            finding = fields["findings"][position]
            finding["carried_from"] = prior.id
            # One entry on the root links as before. None, or several that do not
            # all reach one origin, refuses receipt_carried_root_missing.
            if len(entries_on_root(prior, root_of(finding["id"]))) != 1:
                carried_origin(finding, history)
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
    return fields


def append_receipt(lg, item, fields, data):
    try:
        return ledger_module("receipts").write_receipt(lg, item, fields, data, harness="review-gate")
    except ledger_module("store").IdempotencyConflict:
        refuse("receipt_idempotency_conflict", "an existing receipt has different fields or attribution")


class Written(NamedTuple):
    """The receipt event, and whether this call appended it (decided under the writer's lock)."""
    event: Any
    appended: bool


def write_receipt(document, *, records, store_check):
    """Take bytes, never a path or caller-supplied decided fields."""
    derived = project_document(document)
    with admitted_writer(records, store_check) as lg:
        p = derived.fields
        url = f"https://github.com/{p['repo']}/pull/{p['pr']}"
        item = ledger_module("receipts").pr_item(lg, url)
        events = lg.events(item_id=item, kind="review.receipt")
        peers = stored_peers(lg, records, item, p) if has_repeats(derived.document) else ()
        fields = prepare_receipt(derived, document, events, base=derived.document.get("base"), peers=peers)
        subject = Subject(url, p["repo"], p["pr"], p["head"], "", p["changed_files_sha256"], (item,))
        for finding in fields.get("findings", []):
            if "carried_from" in finding:
                records._root_finding(lg, subject, item, None, finding)
        recorded = {e.id for e in events}
        event = append_receipt(lg, item, fields, document)
        return Written(event, event.id not in recorded)
