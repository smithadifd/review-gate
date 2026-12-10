"""Toolkit cell rules with guard patterns supplied by the policy caller."""
from __future__ import annotations

import fnmatch
import hashlib
import posixpath
import re

from .refusal import Refusal, refuse

REACH = ("lane", "concurrent", "user", "owner")
BREAKS = ("gate", "data", "avail", "docs", "evidence")
EVIDENCE = ("probed", "quoted", "read")
REACH_RANK = {"owner": 0, "lane": 1, "user": 2, "concurrent": 2}
WEIGHT_KEYS = ("importance", "effort", "risk")
FINDING_ID = re.compile(r"\S+:[1-9][0-9]*@[0-9a-f]{16}")
OID = re.compile(r"[0-9a-f]{40}")
NOTE_WEIGHT_CANDIDATE = re.compile(r"\[weight:[^\[\]]*\]")
NOTE_WEIGHT_EXACT = re.compile(r"\[weight: ([hml])/([hml])/([hml])\]")
NOTE_WEIGHT_WRAPPED = re.compile(r"(?<!`)`(\[weight: [hml]/[hml]/[hml]\])`\Z")
CELL_TABLE = {
    "lane": {"gate": "block", "data": "block", "avail": "harden", "docs": "nit", "evidence": "harden"},
    "concurrent": {"gate": "block", "data": "block", "avail": "harden", "docs": "nit", "evidence": "harden"},
    "user": {"gate": "block", "data": "block", "avail": "harden", "docs": "nit", "evidence": "harden"},
    "owner": {"gate": "block", "data": "harden", "avail": "harden", "docs": "nit", "evidence": "harden"},
}


def require_guard_patterns(guard_patterns):
    """An explicit empty set is valid; absence is never an empty policy."""
    if guard_patterns is None:
        refuse("guard_set_missing", "the caller must supply guard patterns")
    if not isinstance(guard_patterns, (list, tuple)) or not all(isinstance(p, str) for p in guard_patterns):
        refuse("guard_set_malformed", "guard patterns must be a list or tuple of strings")
    return guard_patterns


def pattern_match(pattern: str, path: str) -> bool:
    """Segment matching: ** spans zero or more segments; * never spans /."""
    parts = path.split("/")
    reached = [True] + [False] * len(parts)
    for segment in pattern.split("/"):
        if segment == "**":
            seen = False
            spread = []
            for value in reached:
                seen = seen or value
                spread.append(seen)
            reached = spread
        else:
            reached = [False] + [
                reached[j] and fnmatch.fnmatchcase(parts[j], segment) for j in range(len(parts))
            ]
    return reached[len(parts)]


def _normalized_pattern(pattern: str) -> str:
    """POSIX normalization, with ** retained as an uncancellable segment."""
    segments = []
    absolute = pattern.startswith("/")
    for segment in pattern.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if segments and segments[-1] not in ("..", "**"):
                segments.pop()
                continue
            if absolute and not segments:
                continue
        segments.append(segment)
    prefix = ("//" if pattern.startswith("//") and not pattern.startswith("///")
              else "/" if absolute else "")
    return prefix + "/".join(segments) or pattern


def guard_match(path: str, *, guard_patterns=None) -> list:
    patterns = require_guard_patterns(guard_patterns)
    folded = path.casefold()
    normalized = posixpath.normpath(folded)
    paths = (folded,) if folded == normalized else (folded, normalized)
    matches = []
    for pattern in patterns:
        written = pattern.casefold()
        normalized_pattern = _normalized_pattern(written)
        spellings = (written,) if written == normalized_pattern else (written, normalized_pattern)
        if any(pattern_match(spelling, candidate) for spelling in spellings for candidate in paths):
            matches.append(pattern)
    return matches


def cell(reach, breaks, evidence, located, guard) -> tuple:
    for key, value, words in (("reach", reach, REACH), ("breaks", breaks, BREAKS), ("evidence", evidence, EVIDENCE)):
        if not isinstance(value, str) or value not in words:
            refuse("receipt_contradictory", "cell_word_unknown: %s=%r" % (key, value))
    result = CELL_TABLE[reach][breaks]
    reason = None
    if breaks == "evidence" and guard:
        result, reason = "block", "guard-file"
    if evidence == "read" and result == "block":
        result, reason = "harden", "unprobed"
    if not located and result == "harden":
        result, reason = "block", "unlocated"
    return result, reason


def is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def carried_id(entry):
    if not isinstance(entry, dict):
        return None
    file = entry.get("file")
    line = entry.get("line")
    description = entry.get("description")
    if not isinstance(file, str) or not file or not is_count(line) or line < 1:
        return None
    if not isinstance(description, str) or any(character.isspace() for character in file):
        return None
    digest = hashlib.sha256(description.encode("utf-8")).hexdigest()[:16]
    return "%s:%d@%s" % (file, line, digest)


def root_of(entry):
    root = entry.get("residual_root") if isinstance(entry, dict) else None
    if isinstance(root, str) and FINDING_ID.fullmatch(root):
        return root
    return carried_id(entry)


def minor_note_weight(description) -> tuple:
    if not isinstance(description, str):
        return None, "description is not text"
    rstripped = description.rstrip()
    wrapped = NOTE_WEIGHT_WRAPPED.search(rstripped)
    if wrapped is not None:
        rstripped = rstripped[: wrapped.start()] + wrapped.group(1)
    if not rstripped.endswith("]"):
        return None, None
    start = rstripped.rfind("[")
    if start < 0 or NOTE_WEIGHT_CANDIDATE.fullmatch(rstripped, start) is None:
        return None, None
    exact = NOTE_WEIGHT_EXACT.fullmatch(rstripped, start)
    if exact is None:
        return None, "the weight group is not [weight: <h|m|l>/<h|m|l>/<h|m|l>]"
    return dict(zip(WEIGHT_KEYS, exact.groups())), None


def tag_cell(entry: dict, *, guard_patterns=None, match=guard_match) -> tuple:
    """`match` is the file store's own matcher there; the records path takes the default."""
    require_guard_patterns(guard_patterns)
    file, line = entry.get("file"), entry.get("line")
    located = file is not None and line is not None
    guard = located and bool(match(file, guard_patterns=guard_patterns))
    return cell(entry.get("reach"), entry.get("breaks"), entry.get("evidence"), located, guard)


class ReceiptPeers(list):
    """Parsed peers with immutable event bindings for canonical slot selection."""

    def __init__(self, peers, events, document):
        super().__init__(peers)
        self.events = events
        self.document = document

    def effective_prior(self, earlier):
        from .settlement import check_slot

        events = sorted((event for event in self.events if self.document(event) in earlier),
                        key=lambda event: event.id)
        documents = {event.id: self.document(event) for event in events}
        # Unbound indexed documents cannot settle competing stored siblings.
        if any(doc not in documents.values() for doc in earlier):
            return None
        try:
            canonical = check_slot(events, documents, (doc for _, doc in self))
        except Refusal:
            return None
        return documents[canonical.id]


def lane_receipt_before(doc: dict, lane, peers):
    round_number, base = doc.get("round"), doc.get("reconcile_base")
    if not is_count(round_number) or round_number < 2 or not isinstance(base, str) or OID.fullmatch(base) is None:
        return None
    earlier = [
        prior for prior_lane, prior in peers
        if prior_lane == lane and isinstance(prior, dict)
        and prior.get("round") == round_number - 1 and prior.get("reviewed_head") == base
    ]
    if len(earlier) == 1:
        return earlier[0]
    return peers.effective_prior(earlier) if isinstance(peers, ReceiptPeers) else None


def repeat_problem(entry: dict, name: str, doc: dict, lane, peers, *, guard_patterns=None, match=guard_match,
                   carried_nits=False):
    """`carried_nits` also traces a root through earlier `nits_carried`; only the file store sets it."""
    record = entry.get("reconcile")
    if not isinstance(record, dict) or record.get("answer") != "same":
        return "repeat_untouched unverifiable (no recorded Reconcile: same answer)"
    if entry.get("cell") not in ("harden", "nit"):
        return "repeat_untouched unverifiable (cell %r is not harden or nit)" % (entry.get("cell"),)
    derived_cell = tag_cell(entry, guard_patterns=guard_patterns, match=match)[0]
    if derived_cell != "block":
        return "repeat_untouched unverifiable (its tags give %s, not block)" % derived_cell
    earlier = lane_receipt_before(doc, lane, peers)
    if earlier is None:
        return "repeat_untouched unverifiable (no round %s receipt of lane %s at reconcile_base %s)" % (
            doc.get("round") - 1 if is_count(doc.get("round")) else "N-1", lane, doc.get("reconcile_base"),
        )
    if name != "findings":
        root = root_of(entry)
        for earlier_name in ("findings", "hardened_carried", *(("nits_carried",) if carried_nits else ())):
            for candidate in earlier.get(earlier_name) or []:
                if (
                    isinstance(candidate, dict) and root is not None
                    and root_of(candidate) == root
                    and candidate.get("cell_reason") == "repeat_untouched"
                    and candidate.get("cell") == entry.get("cell")
                    and candidate.get("reconcile") == record
                    and repeat_problem(candidate, earlier_name, earlier, lane, peers, guard_patterns=guard_patterns,
                                       match=match, carried_nits=carried_nits) is None
                ):
                    return None
        return "repeat_untouched unverifiable (round %s of lane %s raised no verified entry with root %s)" % (
            earlier.get("round"), lane, root,
        )
    prior_id = record.get("prior")
    if entry.get("residual_of") != prior_id:
        return "repeat_untouched unverifiable (reconcile.prior %s is not residual_of %s)" % (
            prior_id, entry.get("residual_of"),
        )
    priors = [
        candidate for candidate in [
            *(earlier.get("findings") or []), *(earlier.get("hardened_carried") or []),
            *(earlier.get("nits_carried") or []),
        ]
        if isinstance(candidate, dict) and carried_id(candidate) == prior_id and candidate.get("cell") == entry["cell"]
    ]
    if not priors:
        return "repeat_untouched unverifiable (round %s of lane %s names no %s entry %s)" % (
            earlier.get("round"), lane, entry["cell"], prior_id,
        )
    prior = priors[0]
    if prior.get("cell_reason") == "unprobed":
        return "repeat_untouched unverifiable (prior %s is unprobed)" % prior_id
    if prior.get("breaks") != entry.get("breaks"):
        return "repeat_untouched unverifiable (breaks %s, prior %s)" % (entry.get("breaks"), prior.get("breaks"))
    rank, prior_rank = REACH_RANK.get(entry.get("reach")), REACH_RANK.get(prior.get("reach"))
    if rank is None or prior_rank is None or rank > prior_rank:
        return "repeat_untouched unverifiable (reach %s above prior %s)" % (entry.get("reach"), prior.get("reach"))
    return None
