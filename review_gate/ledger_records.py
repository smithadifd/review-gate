"""The records port for the accepted ledger versions (ledger_runtime.SUPPORTED_VERSIONS). Each call opens a fresh connection; no gate snapshot.

Receipt authority is the reserved event, except merge harden ids come from its
verified document through the writer's derivation.
Verified sibling documents supply settlement authority; their projections bind
to each event. Earlier slots on a lane's prior_receipt chain pass the sibling
grammar only. Stage tokens retain event identities and grant elections.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit

from .carried_root import carried_origin
from .receipt_cells import ReceiptPeers, require_guard_patterns
from .ledger_runtime import load_ledger, ledger_module
from .records import DatabasePaths, ask_grant, exception_grant_id, merge_key, review_round_grant_id, waiver_grant_id
from .refusal import Refusal, refuse

# Anchored provider/model forms, not substrings; unknown models have no family.
FAMILY_MODELS = (
    (re.compile(r"(?:anthropic/)?claude-[a-z0-9][a-z0-9._-]*"), "anthropic"),
    (re.compile(r"(?:openai(?:-codex)?/)?(?:gpt-[a-z0-9][a-z0-9._-]*|o[1-9](?:-[a-z0-9._-]+)?)"), "openai"),
    (re.compile(r"(?:google(?:-gemini-cli)?/)?gemini-[a-z0-9][a-z0-9._-]*"), "google"),
)

# The writer's locators for a finding with no file, or with a file and no line. The
# namespace is reserved: a literal path under it counts as unlocated too.
UNLOCATED = ("/unlocated:", "/unlocated/")


def family(model):
    for pattern, value in FAMILY_MODELS:
        if isinstance(model, str) and pattern.fullmatch(model):
            return value
    return None


def _identity(event):
    # IDs identify immutable evidence; payload equality also detects an edited DB.
    return (event.id, event.kind, event.payload_version, json.dumps(event.payload, sort_keys=True))


class LedgerRecords:
    def __init__(self, database, *, plugin_check=None, guard_patterns=None):
        # plugin_check: the StoreCheck the plugin root must pass; None is the shipped one.
        self.given = database
        self.plugin_check = plugin_check
        # Policy comes from the library caller, never receipt bytes or a bundled file.
        self.guard_patterns = (None if guard_patterns is None
                               else tuple(require_guard_patterns(guard_patterns)))
        self.paths = None
        self.ledger = None

    def database_paths(self):
        if self.paths is None:
            if not isinstance(self.given, str) or not Path(self.given).is_absolute():
                refuse("ledger_db_relative", "LEDGER_DB must name an absolute database file")
            self.ledger = load_ledger(self.plugin_check)
            try:
                database = self.ledger.resolve_db_path(self.given)
            except Exception as exc:
                refuse("ledger_db_invalid", type(exc).__name__)
            self.root = ledger_module("verbs.doc").document_root(database)
            self.paths = DatabasePaths(str(database), self.root.path)
        return self.paths

    @contextmanager
    def _open(self, *, write=False):
        paths = self.database_paths()
        try:
            store = ledger_module("store")
            with (store.open_ledger(paths.database, create=False) if write
                  else store.open_ledger_readonly(paths.database)) as lg:
                yield lg
        except ledger_module("verbs").CliError as exc:
            refuse(exc.code, str(exc))

    @staticmethod
    def _parent(lg, item):
        links = [e for e in lg.events(item_id=item, kind="item.linked")
                 if e.payload["rel"] == "child-of"]
        return links[-1].payload["target"] if links else None

    def item(self, subject):
        with self._open() as lg:
            item = ledger_module("receipts").pr_item(lg, subject.url)
            for closing in subject.items:
                if lg.item(closing) is None:
                    refuse("close_item_missing", closing)
            if item not in subject.items and self._parent(lg, item) not in subject.items:
                refuse("pr_item_not_in_items", item)
            return item

    def standing(self, grant_id):
        # Keep CliError's code for ask_grant, which maps non-standing answers.
        self.database_paths()
        with ledger_module("store").open_ledger_readonly(self.paths.database) as lg:
            return ledger_module("verbs.grants").standing(lg, grant_id)

    def _second_family(self):
        path = Path(self.paths.database).parent / "config.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError:
            refuse("second_family_config_unreadable", "config.json cannot be opened without following a symlink")
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                refuse("second_family_config_unreadable", "config.json is not a regular file")
            with os.fdopen(fd, encoding="utf-8") as handle:
                fd = None
                value = json.load(handle)
        except (OSError, ValueError, UnicodeError):
            refuse("second_family_config_invalid", "config.json must be a JSON object")
        finally:
            if fd is not None:
                os.close(fd)
        if not isinstance(value, dict):
            refuse("second_family_config_invalid", "config.json must be a JSON object")
        if "review_second_family" not in value:
            return None
        required = value["review_second_family"]
        if required not in ("anthropic", "openai", "google"):
            refuse("second_family_config_invalid", "review_second_family must name a known model family")
        return required

    def _events(self, lg, subject, item, *, current=True, verified_documents=None):
        result = []
        doc = ledger_module("verbs.doc")
        documents = None
        for event in lg.events(item_id=item):
            if event.kind != "review.receipt":
                continue
            p = event.payload
            if (p.get("repo"), p.get("pr")) != (subject.repo, subject.number):
                continue
            if current and p.get("head") != subject.head:
                continue
            if event.payload_version != 1:
                refuse("receipt_version_unsupported", str(event.id))
            # Future or damaged settlement shapes never silently become approvals.
            if (p.get("verdict") in ("settled", "adjudicated")
                    or p.get("settled") or p.get("adjudicated")
                    or any(f.get("cell") == "settled" for f in p.get("findings", ()))):
                refuse("receipt_settlement_unsupported", str(event.id))
            try:
                ledger_module("schema").validate_payload(event.kind, p, payload_version=event.payload_version)
            except self.ledger.ValidationError:
                refuse("receipt_shape_invalid", str(event.id))
            if documents is None:
                documents = doc.item_documents(lg, item)
            matches = [d for d in documents if d.payload.get("role") == "review-receipt"
                       and d.payload.get("sha256") == p["doc_sha256"]]
            if not matches:
                refuse("receipt_doc_missing", str(event.id))
            document = matches[-1]
            if "path" in document.payload:
                refuse("receipt_doc_not_inline", str(event.id))
            try:
                content = doc.verified_content(document, self.root)
            except ledger_module("verbs").CliError:
                refuse("receipt_doc_altered", str(event.id))
            if verified_documents is not None:
                verified_documents[event.id] = content
            derived = family(p.get("served_model"))
            if derived is not None and p.get("family") != derived:
                refuse("receipt_family_mismatch", str(event.id))
            result.append(event)
        return result

    def _deciding(self, lg, subject, item, *, verified_documents=None):
        """Validate settlement siblings without granting rerun-chain authority."""
        from .receipt_document import derive_document, has_repeats, parse_document
        from .receipt_writer import VerifiedHistory
        from .settlement import check_slot
        if verified_documents is None:
            verified_documents = {}
        events = self._events(lg, subject, item, verified_documents=verified_documents)
        if not events:
            refuse("receipts_missing", subject.url)
        documents = {e.id: parse_document(verified_documents[e.id]) for e in events}
        peers = [(doc.get("lane"), doc) for doc in documents.values()]
        peer_events = events
        if any(has_repeats(doc) for doc in documents.values()):
            history_documents = {}
            all_events = self._events(lg, subject, item, current=False,
                                      verified_documents=history_documents)
            peers = [(e.payload["lane"], parse_document(history_documents[e.id])) for e in all_events]
            verified_documents.update(history_documents)
            peer_events = all_events
        peers = ReceiptPeers(peers, peer_events,
                             lambda event: parse_document(verified_documents[event.id]))
        slots = {}
        for event in events:
            if "rerun_of" in documents[event.id]:
                refuse("receipt_settlement_unsupported", str(event.id))
            p = event.payload
            slots.setdefault((p["lane"], p["round"], p["head"]), []).append(event)
        history = None
        historical_documents = {}
        context = None

        def provenance():
            nonlocal history, context
            if history is None:
                history = self._events(lg, subject, item, current=False,
                                       verified_documents=verified_documents)
            if context is None:
                context = VerifiedHistory(history, verified_documents, guard_patterns=self.guard_patterns)
            return context

        lanes = {}
        for slot, slot_events in slots.items():
            slot_events.sort(key=lambda e: e.id)
            sibling = len(slot_events) > 1 or any(
                "supersedes" in e.payload
                or any(key in documents[e.id] for key in
                       ("settled_from", "adjudicated_from", "reparsed_from", "settle_open"))
                or documents[e.id].get("fixed_by_delta")
                or any("settle" in f for key in
                       ("findings", "blocks_carried", "hardened_carried", "nits_carried", "resolved_carried")
                       if isinstance(documents[e.id].get(key), list)
                       for f in documents[e.id].get(key, ()))
                for e in slot_events)
            earlier = []
            earlier_events = []
            if sibling:
                if history is None:
                    history = self._events(lg, subject, item, current=False,
                                           verified_documents=verified_documents)
                earlier_events = [e for e in history if e.payload["round"] < slot[1]]
                for event in earlier_events:
                    if event.id not in historical_documents:
                        historical_documents[event.id] = parse_document(verified_documents[event.id])
                    earlier.append(historical_documents[event.id])
            # Grammar refusals precede projection binding, retaining their names.
            event = check_slot(slot_events, documents, earlier)
            if sibling:
                for evidence in (*slot_events, *earlier_events):
                    provenance().bind((evidence,))
            lane = event.payload["lane"]
            if lane not in lanes or event.payload["round"] > lanes[lane].payload["round"]:
                lanes[lane] = event
        for event in lanes.values():
            derive_document(verified_documents[event.id], peers=peers, guard_patterns=self.guard_patterns)
            p = event.payload
            if p["changed_files_sha256"] != subject.files_sha256:
                refuse("receipt_files_mismatch", str(event.id))
            if p["verdict"] == "changes_requested" and not p["findings"]:
                refuse("receipt_changes_requested_empty", str(event.id))
            document = documents[event.id]
            if (any("carried_from" in f for f in p.get("findings", ()))
                    or any(document.get(key) for key in
                           ("blocks_carried", "hardened_carried", "nits_carried"))
                    or any(isinstance(f, dict) and f.get("residual_of") is not None
                           for f in document.get("findings") or ())):
                provenance().bind((event,))
        self._check_prior_chains(lg, subject, item, lanes.values(), documents)
        counted = tuple(e for e in lanes.values() if e.payload["verdict"] in ("approved", "changes_requested"))
        if len(counted) < 2:
            refuse("receipts_insufficient", "two distinct deciding lanes are required")
        return counted

    def _check_prior_chains(self, lg, subject, item, newest, newest_documents):
        """Apply the sibling grammar to every slot on each lane's prior_receipt chain.

        A link resolves as the writer resolves it: the verified document's digest names
        exactly one earlier event, of the same lane at the round below, and the naming
        event's payload agrees. History is neither bound nor derived.
        """
        from .receipt_document import parse_document
        from .settlement import check_slot
        history = None
        # Kept apart from verified_documents: hardening parses every entry of that one.
        contents = {}
        for event in newest:
            document = newest_documents[event.id]
            while event.payload["round"] >= 2:
                if history is None:
                    history = self._events(lg, subject, item, current=False, verified_documents=contents)
                lane, below = event.payload["lane"], event.payload["round"] - 1
                link = document.get("prior_receipt")
                digest = link.get("sha256") if isinstance(link, dict) else None
                found = [e for e in history if e.id < event.id and e.payload["doc_sha256"] == digest]
                if (len(found) != 1
                        or (found[0].payload["lane"], found[0].payload["round"]) != (lane, below)
                        or event.payload.get("prior_receipt") != found[0].id):
                    refuse("receipt_prior_mismatch", str(event.id))
                event = found[0]
                # The whole slot, including siblings recorded after the round that named it.
                wanted = tuple(event.payload[key] for key in ("lane", "round", "head"))
                slot = sorted((e for e in history
                               if (e.payload["lane"], e.payload["round"], e.payload["head"]) == wanted),
                              key=lambda e: e.id)
                documents = {e.id: parse_document(contents[e.id]) for e in slot}
                earlier = []
                if any("settled_from" in doc for doc in documents.values()):
                    earlier = [parse_document(contents[e.id]) for e in history
                               if e.payload["lane"] == wanted[0] and e.payload["round"] < wanted[1]]
                check_slot(slot, documents, earlier)
                document = documents[event.id]

    def receipts(self, subject, item):
        with self._open() as lg:
            counted = self._deciding(lg, subject, item)
            required = self._second_family()
            proof = None
            if required is not None and required not in {family(e.payload.get("served_model")) for e in counted}:
                proof = ask_grant(self, exception_grant_id(subject.repo, subject.number, subject.head),
                                  "second_family_missing", "receipts")
            return (tuple(_identity(e) for e in counted), required, proof)

    def _root_finding(self, lg, subject, item, event, finding):
        # The origin id (the waiver id and the hardening source) and the events walked to it.
        if "carried_from" not in finding:
            return finding["id"], ()
        origin, visited = carried_origin(finding, self._events(lg, subject, item, current=False))
        return origin, tuple(_identity(e) for e in visited)

    def open_bugs(self, subject, item):
        with self._open() as lg:
            counted = self._deciding(lg, subject, item)
            blocks = []
            # Judge every block before asking for any waiver, so a located block never
            # hides one that no waiver can clear.
            for event in counted:
                for finding in event.payload["findings"]:
                    if finding["cell"] != "block":
                        continue
                    if finding["id"].startswith(UNLOCATED):
                        refuse("open_bug_unlocated", f"{finding['id']}: a block with no location "
                               "cannot be waived; it needs the owner's disposition")
                    finding_id, history = self._root_finding(lg, subject, item, event, finding)
                    if finding_id.startswith(UNLOCATED):
                        refuse("open_bug_unlocated", f"{finding['id']}: a block first raised with no "
                               f"location ({finding_id}) cannot be waived; it needs the owner's disposition")
                    blocks.append((finding_id, history))
            proofs = []
            for finding_id, history in blocks:
                proof = ask_grant(self, waiver_grant_id(subject.repo, subject.number, finding_id),
                                  "open_bug_unwaived", finding_id)
                proofs.append((finding_id, history, proof))
            return (tuple(_identity(e) for e in counted), tuple(proofs))

    def hardening(self, subject, item):
        # Local import: document derivation also uses this module's model family rule.
        from .receipt_document import derive_document, has_repeats, parse_document
        from .receipt_writer import stored_peers
        with self._open() as lg:
            pull_request = ledger_module("receipts")._pull_request
            schema = ledger_module("schema")
            repo_parts = subject.repo.casefold().split("/")
            if len(repo_parts) != 2:
                refuse("hardening_missing", "subject repository must name owner/repo")
            wanted = (*repo_parts, subject.number)
            # Conservatively identify the same PR beyond the receipts' exact
            # grammar, without treating unrelated unparseable links as identity.
            ambiguous_pr = re.compile(
                rf"(?:#?|{re.escape(subject.repo.casefold())}#)0*{subject.number}"
            )
            ports = {"": (None, 80, 443), "http": (None, 80), "https": (None, 443)}
            unreserved = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~"

            def identifies_pr(target):
                target = target.strip().casefold()
                if pull_request(target) == wanted or ambiguous_pr.fullmatch(target) is not None:
                    return True
                try:
                    has_scheme = re.match(r"[a-z][a-z0-9+.-]*://", target) is not None
                    url = urlsplit(target if has_scheme or target.startswith("//") else "//" + target)
                    if url.port not in ports.get(url.scheme, ()):
                        return False
                except ValueError:
                    return False
                host = (url.hostname or "").removesuffix(".").removeprefix("www.")
                # Decode unreserved path escapes once; encoded separators stay encoded.
                path = re.sub(
                    r"%([0-9a-f]{2})",
                    lambda match: decoded if (decoded := chr(int(match[1], 16))) in unreserved else match[0],
                    url.path,
                ).casefold().split("/")[1:]
                if host == "api.github.com" and path[:1] == ["repos"]:
                    path = path[1:]
                elif host != "github.com":
                    return False
                if (len(path) < 4 or tuple(path[:2]) != wanted[:2]
                        or path[2] not in ("pull", "pulls")):
                    return False
                # Extensions, suffix segments, queries and fragments do not
                # change the PR number; only the scheme's default ports count.
                number = path[3].partition(".")[0]
                return number.lstrip("0") == str(subject.number)

            verified_documents = {}
            counted = self._deciding(lg, subject, item, verified_documents=verified_documents)
            evidence = []
            document_ids = []
            documents = [parse_document(data) for data in verified_documents.values()]
            peers = [(doc.get("lane"), doc) for doc in documents]
            if any(has_repeats(doc) for doc in documents):
                peers = stored_peers(lg, self, item, {"repo": subject.repo, "pr": subject.number,
                                                     "head": subject.head})
            for event in counted:
                harden_ids = derive_document(verified_documents[event.id], peers=peers,
                                             guard_patterns=self.guard_patterns).harden_ids
                event_hardens = {f["id"] for f in event.payload["findings"] if f["cell"] == "harden"}
                event_blocks = {f["id"] for f in event.payload["findings"] if f["cell"] == "block"}
                if not event_hardens <= harden_ids <= event_hardens | event_blocks:
                    refuse("receipt_document_inconsistent", str(event.id))
                document_ids.append((event.id, tuple(sorted(harden_ids))))
                for finding in event.payload["findings"]:
                    if finding["id"] not in harden_ids:
                        continue
                    finding_id, history = self._root_finding(lg, subject, item, event, finding)
                    source = f"{item}:harden:{finding_id}"
                    matches = []
                    for row in lg.items():
                        child = row["item_id"]
                        if child == item or child in subject.items:
                            continue
                        created = lg.events(item_id=child, kind="item.created")[0]
                        if created.payload.get("source") == source:
                            try:
                                links = lg.events(item_id=child, kind="item.linked")
                                for link in links:
                                    schema.validate_payload(link.kind, link.payload, link.payload_version)
                            except (ValueError, ledger_module("store").ChainBroken):
                                # A damaged link cannot prove a separate follow-up.
                                continue
                            if any(
                                # An item link can repeat the parent, but only child-of
                                # establishes the current parent below.
                                link.payload["rel"] != "child-of"
                                and ((link.payload["target"] == item and link.payload["rel"] != "item")
                                     or identifies_pr(link.payload["target"]))
                                for link in links
                            ):
                                continue
                            parent = next((link.payload["target"] for link in reversed(links)
                                           if link.payload["rel"] == "child-of"), None)
                            if parent == item:
                                matches.append((child, tuple(_identity(e) for e in lg.events(item_id=child))))
                    if not matches:
                        refuse("hardening_missing", finding_id)
                    evidence.append((finding_id, history, tuple(matches)))
            return (tuple(_identity(e) for e in counted), tuple(evidence), tuple(document_ids))

    def round_cap(self, subject, item):
        with self._open() as lg:
            events = self._events(lg, subject, item, current=False)
            rounds = sorted({e.payload["round"] for e in events if e.payload["counts_toward_cap"]
                             and e.payload["verdict"] in ("approved", "changes_requested") and e.payload["round"] > 3})
            evidence = []
            elections = lg.events(kind="decision.elected")
            cites = lg.events(item_id=item, kind="review.grant-cite")
            for round_ in rounds:
                candidates = {round_}
                for election in elections:
                    grant_id = election.payload.get("question_id", "")
                    match = re.fullmatch(r"grant:review-round:([a-z0-9_.-]+/[a-z0-9_.-]+)#([1-9][0-9]*):r([1-9][0-9]*)", grant_id)
                    if match and (match[1], int(match[2])) == (subject.repo, subject.number) and int(match[3]) >= round_:
                        candidates.add(int(match[3]))
                proof = None
                for candidate in sorted(candidates):
                    try:
                        proof = ask_grant(self, review_round_grant_id(subject.repo, subject.number, candidate),
                                          "review_round_not_granted", str(round_))
                        break
                    except Refusal as exc:
                        if exc.name != "review_round_not_granted":
                            raise
                if proof is not None:
                    evidence.append((round_, proof))
                    continue
                matches = [e for e in cites if (e.payload.get("repo"), e.payload.get("pr"), e.payload.get("round"))
                           == (subject.repo, subject.number, round_)]
                if not matches:
                    refuse("review_round_not_granted", str(round_))
                proof = ask_grant(self, ledger_module("verbs.grants").REVIEW_ROUND_GRANT_ID,
                                  "review_round_not_granted", str(round_))
                valid = [e for e in matches if e.payload.get("grant_id") == proof.grant_id
                         and e.payload.get("grant_event_id") == proof.deciding_event_id and e.payload_version == 1]
                if not valid:
                    refuse("review_round_cite_stale", str(round_))
                evidence.append((round_, _identity(valid[-1]), proof))
            return (tuple(_identity(e) for e in events), tuple(evidence))

    def _merge_fields(self, key):
        pattern = ledger_module("schema")._MERGE_FIELDS["key"]["pattern"]
        if not isinstance(key, str) or re.fullmatch(pattern, key) is None:
            refuse("merge_key_invalid", "expected a full merge key")
        target, head = key[len("merge:"):].rsplit(":", 1)
        repo, number = target.rsplit("#", 1)
        if merge_key(repo, int(number), head) != key:
            refuse("merge_key_invalid", "noncanonical merge key")
        return {"key": key, "pr": ledger_module("receipts").pr_url(repo, int(number)), "head": head}

    def merge_state(self, item, key):
        self.database_paths()
        fields = self._merge_fields(key)
        with self._open() as lg:
            state = "absent"
            for event in lg.events(item_id=item):
                if event.kind not in ("review.merge-intent", "review.merge-done") or event.payload.get("key") != key:
                    continue
                if event.payload_version != 1 or event.payload != fields:
                    refuse("merge_record_invalid", key)
                if event.kind == "review.merge-intent" and state == "absent":
                    state = "started"
                elif event.kind == "review.merge-done" and state == "started":
                    state = "finished"
                else:
                    refuse("merge_record_invalid", key)
            return state

    def write_intent(self, item, key):
        with self._open(write=True) as lg:
            result = ledger_module("receipts").write_merge_intent(lg, item, self._merge_fields(key), harness="review-gate")
            if not result.created or result.state != "started":
                refuse("merge_intent_unreconciled", key)

    def resume_intent(self, item, key):
        # A retry reads the record and writes nothing; write_intent stays the only creator.
        if self.merge_state(item, key) != "started":
            refuse("merge_intent_unreconciled", key)

    def write_finished(self, item, key, merge_commit):
        # Every accepted ledger version stores only key/pr/head; GitHub and stdout retain the merge commit.
        with self._open(write=True) as lg:
            result = ledger_module("receipts").write_merge_done(lg, item, self._merge_fields(key), harness="review-gate")
            if result.state != "finished":
                refuse("merge_finish_unrecorded", key)

    def close_items(self, items, url, head):
        with self._open(write=True) as lg:
            for item in items:
                row = lg.item(item)
                if row is None:
                    refuse("close_item_missing", item)
                if row["status"] != "closed":
                    lg.append(kind="item.state", item_id=item, payload={"status": "closed"},
                              idempotency_key=f"review-gate:close:{item}:{url}:{head}", harness="review-gate")
