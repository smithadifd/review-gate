"""Toolkit cell rules, ported from review_receipts.py at 17b7485e.

The guard table is a bundled snapshot of that revision's guard-paths.json;
its exact bytes are pinned by the parity tests. Refresh both together.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
from pathlib import Path
import re

from .refusal import refuse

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
_STATIC_GUARD_PATTERNS = (
    "scripts/review", "scripts/review_receipts.py", "guard-paths.json", "guard-path-examples.json",
)
# Package-owned data, not receipt-supplied policy. Missing or damaged data cannot
# silently narrow the guard set: loading fails before any receipt is admitted.
GUARD_PATTERNS = _STATIC_GUARD_PATTERNS + tuple(
    json.loads((Path(__file__).parent / "data" / "guard-paths.json").read_bytes())["patterns"]
)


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


def guard_match(path: str) -> list:
    folded = path.casefold()
    return [pattern for pattern in GUARD_PATTERNS if pattern_match(pattern.casefold(), folded)]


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


def tag_cell(entry: dict) -> tuple:
    file, line = entry.get("file"), entry.get("line")
    located = file is not None and line is not None
    guard = located and bool(guard_match(file))
    return cell(entry.get("reach"), entry.get("breaks"), entry.get("evidence"), located, guard)


def lane_receipt_before(doc: dict, lane, peers):
    round_number, base = doc.get("round"), doc.get("reconcile_base")
    if not is_count(round_number) or round_number < 2 or not isinstance(base, str) or OID.fullmatch(base) is None:
        return None
    earlier = [
        prior for prior_lane, prior in peers
        if prior_lane == lane and isinstance(prior, dict)
        and prior.get("round") == round_number - 1 and prior.get("reviewed_head") == base
    ]
    return earlier[0] if len(earlier) == 1 else None


def repeat_problem(entry: dict, name: str, doc: dict, lane, peers):
    record = entry.get("reconcile")
    if not isinstance(record, dict) or record.get("answer") != "same":
        return "repeat_untouched unverifiable (no recorded Reconcile: same answer)"
    if entry.get("cell") not in ("harden", "nit"):
        return "repeat_untouched unverifiable (cell %r is not harden or nit)" % (entry.get("cell"),)
    if tag_cell(entry)[0] != "block":
        return "repeat_untouched unverifiable (its tags give %s, not block)" % tag_cell(entry)[0]
    earlier = lane_receipt_before(doc, lane, peers)
    if earlier is None:
        return "repeat_untouched unverifiable (no round %s receipt of lane %s at reconcile_base %s)" % (
            doc.get("round") - 1 if is_count(doc.get("round")) else "N-1", lane, doc.get("reconcile_base"),
        )
    if name != "findings":
        root = root_of(entry)
        for earlier_name in ("findings", "hardened_carried"):
            for candidate in earlier.get(earlier_name) or []:
                if (
                    isinstance(candidate, dict) and root is not None
                    and root_of(candidate) == root
                    and candidate.get("cell_reason") == "repeat_untouched"
                    and candidate.get("cell") == entry.get("cell")
                    and candidate.get("reconcile") == record
                    and repeat_problem(candidate, earlier_name, earlier, lane, peers) is None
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
