"""The file-store reader's pure rules: cells, finding ids, hunks, reconcile, carry and validation.

Ported from the toolkit's receipt reader. The cell table, the finding id, the
minor-note weight and the repeat rule are the ones in ``receipt_cells``; this
module adds what the file store reads beyond them and keeps the toolkit's
refusal names byte for byte (``docs/reader-name-map.md``). Guard matching in
the file store (``guard_match`` here) normalizes every pattern as the
ledger-records path does. A stored cell must also hold with a pattern that has
a `**` segment read only as written, so normalizing such a pattern refuses more
receipts and admits none; there this module may refuse a receipt the toolkit
accepts. In the same way a stored cell on a path that normalizes to nothing must
hold with that path read as empty and as `.` (``EMPTY_PATH_READINGS``). No I/O.
Nothing on the merge path calls it, so ``LedgerRecords`` answers are what they
were.

Guard patterns come from the caller on every call that can need them. Absence
refuses ``guard_set_missing``; it is never read as an empty set.
"""
from __future__ import annotations

from functools import partial
import re

from . import receipt_cells
from .receipt_cells import (
    BREAKS, EVIDENCE, FINDING_ID, OID, REACH, WEIGHT_KEYS, _normalized_pattern, carried_id,
    is_count, minor_note_weight, pattern_match, require_guard_patterns, root_of,
)
from .receipt_document import CELLS, DIGEST
from .refusal import Refusal, refuse
from .settlement import _strip

SEVERITY_RUBRIC = "v2"
# A block finding's optional fix clause and the words of its weight. Neither
# changes the cell.
FIX = ("local", "structural")
WEIGHT_WORDS = ("h", "m", "l")
# How a round 2 or later finding was matched to its lane's previous receipt.
MATCH_REASONS = ("mapped-line", "same-hunk", "same-context")
# The lines on each side of a hunk's range that still count as that hunk.
RECONCILE_WINDOW = 3
# Words left out of the description overlap that ranks two matches; text never
# matches on its own.
RECONCILE_STOPWORDS = frozenset(
    "the and that with this for from not are was its into has have any all one two when "
    "then than out over only line lines file files code round finding findings probe "
    "probed".split()
)
UNPARSEABLE_REASONS = ("untagged", "tag_invalid")
MINOR_NOTE_REASON = "minor-note"
REPEAT_REASON = "repeat_untouched"
RECONCILE_ANSWERS = ("same", "worse")
# The one line a follow-up answers with, as its output's last non-blank line.
ANSWER_LINES = {
    "Reconcile": re.compile(r"Reconcile: (?:(?P<bare>same)|(?P<explained>worse) — (?P<how>.*))"),
}
ANSWER_HOW_MIN = 20
# The lists whose entries a later round carried, and so may record `raised_round`.
CARRIED_LISTS = ("hardened_carried", "blocks_carried", "nits_carried", "fixed_by_delta", "resolved_carried")
# The per-round match fields a carried copy does not keep: they described the
# round that raised it, not the carry.
ROUND_MATCH_FIELDS = ("residual_of", "residual_ambiguous", "match", "touched", "if_minor_claimed")

# The hunk header of `git diff --unified=0`: `@@ -a[,n] +b[,m] @@[ <context>]`.
RECONCILE_HUNK = re.compile(r"@@ -([0-9]+)(?:,([0-9]+))? \+([0-9]+)(?:,([0-9]+))? @@(?: (.*))?")
# The lines git may write between `diff --git` and the first hunk of a file.
RECONCILE_HEADER_LINES = (
    "index ", "new file mode ", "deleted file mode ", "old mode ", "new mode ", "Binary files ",
)
RECONCILE_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
# What a path that normalizes to nothing is read as: empty by the file store,
# `.` by the ledger-records matcher. A stored cell must hold under each.
EMPTY_PATH_READINGS = ("", ".")


def _file_store_names(call, *args, **kwargs):
    """Run a shared cell rule and answer an unknown word under the file store's name.

    ``receipt_cells.cell`` refuses it as ``receipt_contradictory`` for the
    ledger-records path; the file store's name is ``cell_word_unknown``.
    """
    try:
        return call(*args, **kwargs)
    except Refusal as exc:
        name, separator, detail = exc.detail.partition(": ")
        if exc.name == "receipt_contradictory" and separator and name == "cell_word_unknown":
            refuse("cell_word_unknown", detail)
        raise


def cell(reach, breaks, evidence, located, guard) -> tuple:
    """The (cell, reason) of one tagged BUG; an unknown word refuses ``cell_word_unknown``."""
    return _file_store_names(receipt_cells.cell, reach, breaks, evidence, located, guard)


def _guard_normalize(path: str) -> str:
    """POSIX lexical normalization, with an empty relative result left empty."""
    root = ""
    if path.startswith("/"):
        root = "//" if path.startswith("//") and not path.startswith("///") else "/"
    parts = []
    for segment in path.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if parts and parts[-1] != "..":
                parts.pop()
                continue
            if root:
                continue
        parts.append(segment)
    return root + "/".join(parts)


def guard_match(path: str, *, guard_patterns=None, empty: str = "") -> list:
    """The patterns covering either spelling of `path`, as the file store reads them.

    Patterns are normalized by the function ``receipt_cells.guard_match`` uses
    on the ledger-records path: a `**` segment stays, and no `..` cancels it.
    `empty` is what a path that normalizes to nothing is read as; with the
    default that matcher answers otherwise, since it reads such a path as `.`.
    """
    patterns = require_guard_patterns(guard_patterns)
    folded = path.casefold()
    normalized = _guard_normalize(folded) or empty
    matches = []
    for pattern in patterns:
        written = pattern.casefold()
        canonical = _normalized_pattern(written)
        if any(pattern_match(spelling, candidate)
               for spelling in (written, canonical) for candidate in (folded, normalized)):
            matches.append(pattern)
    return matches


def _guard_match_as_written(path: str, *, guard_patterns=None, empty: str = "") -> list:
    """``guard_match`` with a pattern that has a `**` segment read only as written."""
    matched = guard_match(path, guard_patterns=guard_patterns, empty=empty)
    folded = path.casefold()
    spellings = (folded, _guard_normalize(folded) or empty)
    return [
        pattern for pattern in matched
        if "**" not in pattern.casefold().split("/")
        or any(pattern_match(pattern.casefold(), spelling) for spelling in spellings)
    ]


def tag_cell(entry: dict, *, guard_patterns=None, empty: str = "") -> tuple:
    """The (cell, reason) a tagged entry's own file and line give; `empty` as in ``guard_match``."""
    return _file_store_names(receipt_cells.tag_cell, entry, guard_patterns=guard_patterns,
                             match=partial(guard_match, empty=empty))


def id_locator(ident):
    """The (path, line) an id names, or None when it is not an id."""
    if not isinstance(ident, str) or FINDING_ID.fullmatch(ident) is None:
        return None
    located, _, _ = ident.rpartition("@")
    path, _, line = located.rpartition(":")
    return path, int(line)


def diff_path(spelled: str):
    """A path as git spells it in a diff header, or None when it does not read as one.

    git quotes a path with special characters C-style (`"a\\tb"`, octal for
    each byte outside ASCII); a plain path is taken as written.
    """
    if not spelled.startswith('"'):
        return spelled
    if len(spelled) < 2 or not spelled.endswith('"'):
        return None
    body = spelled[1:-1]
    out = bytearray()
    index = 0
    while index < len(body):
        character = body[index]
        if character != "\\":
            if character == '"':
                return None
            out.extend(character.encode("utf-8"))
            index += 1
            continue
        following = body[index + 1:index + 2]
        if following in RECONCILE_ESCAPES:
            out.append(RECONCILE_ESCAPES[following])
            index += 2
        elif re.fullmatch(r"[0-7]{3}", body[index + 1:index + 4]):
            out.append(int(body[index + 1:index + 4], 8))
            index += 4
        else:
            return None
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def parse_hunks(text: str) -> dict:
    """The hunks of a `git diff --no-renames --unified=0` text, by file.

    Each hunk is `{"pre": (a, n), "post": (b, m), "context": <str>}` from its
    header (a missing count is 1, a missing context ""). A file the diff
    changes with no hunk (a mode change, a binary file) maps to []. The text
    must follow the diff's grammar exactly: each file opens with `diff --git`,
    its header lines are git's own, each hunk has exactly the `-` and `+` lines
    its header counts (`-` before `+`), and `\\ No newline at end of file` may
    follow either. Anything else refuses `reconcile_diff_unparseable`, its
    detail the file the bad line sits in (`-` before any file).
    """
    files = {}
    current = None
    names = {}
    state = "none"  # none | header | hunk | after
    minus = plus = hunk_plus = 0

    def unparseable():
        refuse("reconcile_diff_unparseable", "-" if current is None else current)

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        if state == "hunk":
            if line.startswith("-") and minus > 0 and plus == hunk_plus:
                minus -= 1
            elif line.startswith("+") and plus > 0 and minus == 0:
                plus -= 1
            elif line.startswith("\\ "):
                pass
            else:
                unparseable()
            if minus == 0 and plus == 0:
                state = "after"
            continue
        if line.startswith("diff --git "):
            spelled = line[len("diff --git "):]
            current = None
            half = (len(spelled) - len("a/ b/")) // 2
            if spelled.startswith("a/") and spelled == "a/%s b/%s" % (spelled[2:2 + half], spelled[2:2 + half]):
                current = spelled[2:2 + half]
            elif spelled.startswith('"'):
                end = spelled.find('" ', 1)
                while end != -1 and spelled[end - 1] == "\\":
                    end = spelled.find('" ', end + 1)
                if end != -1:
                    old = diff_path(spelled[:end + 1])
                    if old is not None and old.startswith("a/"):
                        current = old[2:]
            names = {}
            if current is not None:
                files.setdefault(current, [])
            state = "header"
            continue
        if state == "none":
            unparseable()
        if line.startswith("\\ ") and state == "after":
            continue
        if state == "header" and line.startswith(("--- ", "+++ ")):
            side, spelled = line[:3], diff_path(line[4:])
            if spelled is None:
                unparseable()
            if spelled != "/dev/null":
                prefix = "a/" if side == "---" else "b/"
                if not spelled.startswith(prefix):
                    unparseable()
                names[side] = spelled[2:]
                named = names.get("+++") or names.get("---")
                if named is not None and named != current:
                    if current is not None and not files.get(current):
                        files.pop(current, None)
                    current = named
                    files.setdefault(current, [])
            continue
        if state == "header" and line.startswith(RECONCILE_HEADER_LINES):
            continue
        if line.startswith("@@") and state in ("header", "after"):
            if current is None:
                unparseable()
            header = RECONCILE_HUNK.fullmatch(line)
            if header is None:
                unparseable()
            a, n, b, m, context = header.groups()
            n = 1 if n is None else int(n)
            m = 1 if m is None else int(m)
            files[current].append(
                {"pre": (int(a), n), "post": (int(b), m), "context": (context or "").strip()}
            )
            minus, plus, hunk_plus = n, m, m
            state = "hunk" if n or m else "after"
            continue
        unparseable()
    if state == "hunk":
        unparseable()
    return files


def _span(start: int, count: int) -> tuple:
    """A hunk side's lines; a zero-count side is its insertion point."""
    return start, start + max(count, 1) - 1


def touching_hunks(line, hunks: list) -> list:
    """The hunks whose pre-image, widened by RECONCILE_WINDOW, holds `line`."""
    found = []
    for hunk in hunks:
        low, high = _span(*hunk["pre"])
        if low - RECONCILE_WINDOW <= line <= high + RECONCILE_WINDOW:
            found.append(hunk)
    return found


def mapped_line(line: int, hunks: list) -> int:
    """`line` moved past every hunk whose pre-image ends before it."""
    shift = 0
    for hunk in hunks:
        if _span(*hunk["pre"])[1] < line:
            shift += hunk["post"][1] - hunk["pre"][1]
    return line + shift


def reconcile_match(prior: dict, finding: dict, hunks: dict):
    """How `finding` matches the earlier `prior` entry, as (reason, touched), or None.

    Same file, and either the earlier line is not touched by the delta and the
    finding sits within RECONCILE_WINDOW of where that line moved
    (`mapped-line`), or it is touched and the finding sits in the post-image of
    a touching hunk widened by RECONCILE_WINDOW (`same-hunk`) or in the
    post-image of another hunk whose non-empty function context equals a
    touching hunk's (`same-context`). Text never matches.
    """
    file, line = prior.get("file"), prior.get("line")
    if not isinstance(file, str) or not is_count(line) or line < 1 or carried_id(prior) is None:
        return None
    if finding.get("file") != file or not is_count(finding.get("line")) or finding["line"] < 1:
        return None
    target = finding["line"]
    in_file = hunks.get(file, [])
    touching = touching_hunks(line, in_file)
    if not touching:
        if abs(target - mapped_line(line, in_file)) <= RECONCILE_WINDOW:
            return "mapped-line", False
        return None
    for hunk in touching:
        low, high = _span(*hunk["post"])
        if low - RECONCILE_WINDOW <= target <= high + RECONCILE_WINDOW:
            return "same-hunk", True
    contexts = {hunk["context"] for hunk in touching if hunk["context"]}
    for hunk in in_file:
        if hunk["context"] and hunk["context"] in contexts:
            low, high = _span(*hunk["post"])
            if low <= target <= high:
                return "same-context", True
    return None


def description_tokens(description) -> set:
    """The words two descriptions are ranked by: the tag group and locators left out,
    lowercase, three or more characters, no RECONCILE_STOPWORDS."""
    text = description if isinstance(description, str) else ""
    text = re.sub(r"\[\s*(?:reach|weight)\s*:[^\]]*\]\s*\.?\s*$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\S+:[0-9]+(?:-[0-9]+)?", " ", text)
    return {
        word
        for word in re.split(r"[^a-z0-9]+", text.lower())
        if len(word) >= 3 and word not in RECONCILE_STOPWORDS
    }


def jaccard(first, second) -> float:
    """The token overlap of two descriptions, 0 to 1; it ranks matches and never makes one."""
    a, b = description_tokens(first), description_tokens(second)
    return len(a & b) / len(a | b) if a | b else 0.0


def answer_how_problem(how):
    """Why an answer's explanation is not one, or None: text of at least
    ANSWER_HOW_MIN characters on one line, its first and last not whitespace."""
    if not isinstance(how, str) or not how:
        return "no explanation"
    if how[0].isspace() or how[-1].isspace():
        return "explanation starts or ends with whitespace"
    if len(how.splitlines()) != 1:
        return "explanation spans lines"
    if len(how) < ANSWER_HOW_MIN:
        return "explanation under %d characters" % ANSWER_HOW_MIN
    return None


def read_answer(text, word: str) -> tuple:
    """A follow-up's answer, as (answer, how, reason).

    `word` is `Reconcile`, the one key of ANSWER_LINES. The answer is the
    output's last non-blank line, less trailing whitespace, and no other line
    may name `<word>:` in any case. On success `reason` is None and `how` the
    explanation (None for the bare answer); otherwise the answer and `how` are
    None and `reason` names the near miss.
    """
    if not isinstance(text, str):
        return None, None, "no answer"
    lines = text.splitlines()
    nonblank = [line for line in lines if line.strip()]
    if not nonblank:
        return None, None, "no answer"
    marker = word.casefold() + ":"
    named = sum(1 for line in lines if marker in line.casefold())
    if named != 1:
        return None, None, "%d %s lines" % (named, word)
    last = nonblank[-1].rstrip()
    matched = ANSWER_LINES[word].fullmatch(last)
    if matched is None:
        return None, None, "last line is not the answer: %r" % last[:80]
    if matched.group("bare") is not None:
        return matched.group("bare"), None, None
    how = matched.group("how")
    problem = answer_how_problem(how)
    if problem is not None:
        return None, None, problem
    return matched.group("explained"), how, None


def answer_record_problem(value, answers: tuple, *, prior: bool):
    """Why a finding's `reconcile` record (prior=True) is malformed, or None.

    {answer, prior?, how?, reason?, requested_model, served_model}: the answer
    is one of `answers` or null; `how` goes with the second answer (the one
    that is explained) and `reason` with null, each only there; the models are
    text or null (no call was made).
    """
    if not isinstance(value, dict):
        return "not an object"
    required = {"answer", "requested_model", "served_model"} | ({"prior"} if prior else set())
    unknown = set(value) - required - {"how", "reason"}
    if unknown:
        return "unknown key %s" % sorted(unknown)[0]
    if not required <= set(value):
        return "missing %s" % sorted(required - set(value))[0]
    answer = value["answer"]
    if answer is not None and (not isinstance(answer, str) or answer not in answers):
        return "answer=%r" % (answer,)
    if prior and (not isinstance(value["prior"], str) or FINDING_ID.fullmatch(value["prior"]) is None):
        return "prior=%r" % (value["prior"],)
    for key in ("requested_model", "served_model"):
        model = value[key]
        if model is not None and (not isinstance(model, str) or not model.strip()):
            return "%s=%r" % (key, model)
    explained = answer is not None and answer == answers[1]
    if explained != ("how" in value):
        return "how with answer=%r" % (answer,)
    if explained and answer_how_problem(value["how"]) is not None:
        return "how: %s" % answer_how_problem(value["how"])
    if (answer is None) != ("reason" in value):
        return "reason with answer=%r" % (answer,)
    if answer is None and (not isinstance(value["reason"], str) or not value["reason"].strip()):
        return "reason=%r" % (value["reason"],)
    return None


def reconcile(prior: list, findings: list, hunks: dict) -> list:
    """Every finding annotated with the earlier entry it repeats, by position in the diff.

    `prior` is the lane's previous receipt's `findings`, `hardened_carried`,
    `nits_carried` and `blocks_carried`, in that order; `hunks` is parse_hunks
    of `git diff --no-renames --unified=0 <base> <head>`. Each returned entry
    is a copy with `residual_of` (the matched entry's id, or None),
    `residual_root` (the id of that entry's first raise, or None), `match` (a
    MATCH_REASONS word or None) and `touched` (whether the delta touched the
    matched entry's line, or None). With several candidates the one whose
    description overlaps most is chosen (ties to the nearer line, then the
    earlier in `prior`), and the others are listed in `residual_ambiguous`. A
    block finding matched to a block entry keeps an `if-minor` claim it carried
    as `if_minor_claimed`.
    """
    out = []
    for finding in findings:
        entry = dict(finding)
        for key in ("residual_of", "residual_root", "residual_ambiguous", "match", "touched", "if_minor_claimed"):
            entry.pop(key, None)
        candidates = []
        for position, earlier in enumerate(prior):
            matched = reconcile_match(earlier, finding, hunks)
            if matched is None:
                continue
            reason, touched = matched
            place = earlier["line"] if touched else mapped_line(earlier["line"], hunks.get(earlier["file"], []))
            rank = (-jaccard(earlier.get("description"), finding.get("description")),
                    abs(finding["line"] - place), position)
            candidates.append((rank, earlier, reason, touched))
        if not candidates:
            entry.update({"residual_of": None, "residual_root": None, "match": None, "touched": None})
            out.append(entry)
            continue
        candidates.sort(key=lambda candidate: candidate[0])
        _, chosen, reason, touched = candidates[0]
        entry.update({
            "residual_of": carried_id(chosen),
            "residual_root": root_of(chosen),
            "match": reason,
            "touched": touched,
        })
        if len(candidates) > 1:
            entry["residual_ambiguous"] = [carried_id(candidate[1]) for candidate in candidates[1:]]
        if finding.get("cell") == "block" and chosen.get("cell") == "block" and finding.get("if_minor_ignored"):
            entry["if_minor_claimed"] = True
        out.append(entry)
    return out


def recoordinate(entry: dict, hunks: dict) -> dict:
    """A carried entry moved into the head's coordinates, its root kept.

    An untouched line moves to mapped_line; a touched one moves to the first
    line of its first touching hunk's post-image and records the old line as
    `line_moved_from`. `residual_root` keeps the id of the first raise. An
    entry with no locator is copied with its root (None).
    """
    carried = {key: value for key, value in entry.items() if key not in ROUND_MATCH_FIELDS}
    carried.pop("line_moved_from", None)
    carried["residual_root"] = root_of(entry)
    file, line = entry.get("file"), entry.get("line")
    if carried["residual_root"] is None or not isinstance(file, str) or not is_count(line) or line < 1:
        return carried
    in_file = hunks.get(file, [])
    touching = touching_hunks(line, in_file)
    if touching:
        carried["line"] = max(touching[0]["post"][0], 1)
        carried["line_moved_from"] = line
    else:
        carried["line"] = mapped_line(line, in_file)
    return carried


def carry_key(entry: dict):
    """What a carried list deduplicates on: the root, else (file, line, description)."""
    root = root_of(entry)
    if root is not None:
        return root
    return (entry.get("file"), entry.get("line"), entry.get("description"))


def carry_forward(previous: dict, hardened: list, findings: list, hunks: dict) -> dict:
    """The carried lists of a round 2 or later receipt.

    `previous` is the lane's previous receipt; `hardened` the harden findings
    that stay carried from it; `findings` this round's findings after
    reconcile(). Every carried entry is recoordinated.

    - `hardened_carried`: every entry of `hardened`.
    - `blocks_carried`: every block entry of the previous receipt (its block
      findings and its own `blocks_carried`) that no block finding of this
      round names as `residual_of`, touched or not. Each is an open BUG of this
      receipt. Only a block-cell re-raise consumes a carried block: a nit or
      harden finding matched to it keeps its `residual_of` and root for the
      record, and the block stays carried.
    - `nits_carried`: the previous `nits_carried` and the previous round's nit
      findings, one entry per root, each with `repeats`, the number of rounds
      that raised its root (1 for a nit raised once). A nit of this round that
      repeats an earlier entry adds one to its root's count once per round,
      and keeps its weight when it gives one; a repeat of a root not yet
      carried starts at 2. A nit with no locator is carried under its
      description and never matched.

    Every carried entry records `raised_round`, the round that raised it: an
    entry taken from the previous receipt's `findings` gets that receipt's
    round; one taken from a previous carried list keeps its own; a legacy
    carried entry without one gets none. A nit of this round that starts a
    root's count keeps none either. A `hardened` entry counts as one of the
    previous findings only when it is that very object, so an equal carried
    copy never takes the later round.
    """
    previous_round = previous.get("round")
    raised = previous_round if is_count(previous_round) and previous_round >= 1 else None
    previous_findings = previous.get("findings") or []

    def carry(entry: dict, own: bool) -> dict:
        carried = recoordinate(entry, hunks)
        if own:
            carried.pop("raised_round", None)
            if raised is not None:
                carried["raised_round"] = raised
        return carried

    hardened_carried = [
        carry(entry, "raised_round" not in entry and any(entry is finding for finding in previous_findings))
        for entry in hardened
    ]
    matched = {
        entry.get("residual_of")
        for entry in findings
        if entry.get("cell") == "block" and entry.get("residual_of")
    }
    blocks = []
    seen_blocks = set()
    for entry, own in [
        *((finding, True) for finding in previous_findings if finding.get("cell") == "block"),
        *((entry, False) for entry in previous.get("blocks_carried") or []),
    ]:
        ident = carried_id(entry)
        if ident is not None and ident in matched:
            continue
        key = carry_key(entry)
        if key in seen_blocks:
            continue
        seen_blocks.add(key)
        blocks.append(carry(entry, own))
    nits = {}
    for entry in previous.get("nits_carried") or []:
        carried = carry(entry, False)
        nits.setdefault(carry_key(entry), carried)
    for entry in previous_findings:
        if entry.get("cell") != "nit":
            continue
        key = carry_key(entry)
        if key not in nits:
            carried = carry(entry, True)
            carried["repeats"] = 1
            nits[key] = carried
    repeated = set()
    for entry in findings:
        root = entry.get("residual_root")
        if entry.get("cell") != "nit" or not entry.get("residual_of") or root in repeated:
            continue
        repeated.add(root)
        if root in nits:
            nits[root]["repeats"] = nits[root].get("repeats", 1) + 1
            if entry.get("weight") is not None:
                nits[root]["weight"] = entry["weight"]
        else:
            carried = {key: value for key, value in entry.items() if key not in ROUND_MATCH_FIELDS}
            carried["residual_root"] = root
            carried["repeats"] = 2
            nits[root] = carried
    return {
        "hardened_carried": hardened_carried,
        "blocks_carried": blocks,
        "nits_carried": list(nits.values()),
    }


def weight_problem(weight):
    """Why a finding's `weight` is malformed, or None: null, or an object with
    exactly WEIGHT_KEYS, each one of WEIGHT_WORDS."""
    if weight is None:
        return None
    if not isinstance(weight, dict) or set(weight) != set(WEIGHT_KEYS):
        return "weight=%r" % (weight,)
    for key in WEIGHT_KEYS:
        if not isinstance(weight[key], str) or weight[key] not in WEIGHT_WORDS:
            return "weight=%r" % (weight,)
    return None


def finding_problem(entry):
    """Why one `findings` or `hardened_carried` entry is malformed, or None.

    `fix` is null or one of FIX and `weight` null or a well-formed triple
    (weight_problem); both are null on an unreadable BUG. A receipt written
    before the two clauses has neither key, which reads as null.
    """
    if not isinstance(entry, dict):
        return "entry is not an object"
    unparseable = entry.get("cell_reason") in UNPARSEABLE_REASONS
    if unparseable and entry.get("cell") != "block":
        return "cell=%r with cell_reason=%r" % (entry.get("cell"), entry.get("cell_reason"))
    note = entry.get("cell_reason") == MINOR_NOTE_REASON
    if note and entry.get("cell") != "nit":
        return "cell=%r with cell_reason=%r" % (entry.get("cell"), entry.get("cell_reason"))
    if note and any(entry.get(key) is not None for key in ("reach", "breaks", "evidence", "fix")):
        return "tag words with cell_reason=%r" % (entry.get("cell_reason"),)
    for key, words in (("cell", CELLS), ("reach", REACH), ("breaks", BREAKS), ("evidence", EVIDENCE)):
        value = entry.get(key)
        if (unparseable or note) and key != "cell" and value is None:
            continue
        if not isinstance(value, str) or value not in words:
            return "%s=%r" % (key, value)
    fix = entry.get("fix")
    if fix is not None and (not isinstance(fix, str) or fix not in FIX):
        return "fix=%r" % (fix,)
    problem = weight_problem(entry.get("weight"))
    if problem is not None:
        return problem
    if unparseable and (fix is not None or entry.get("weight") is not None):
        return "fix=%r weight=%r with cell_reason=%r" % (fix, entry.get("weight"), entry.get("cell_reason"))
    if "file" not in entry or not (entry["file"] is None or isinstance(entry["file"], str)):
        return "file=%r" % (entry.get("file"),)
    line = entry.get("line", 0)
    if not (line is None or (is_count(line) and line > 0)):
        return "line=%r" % (line,)
    if not isinstance(entry.get("description"), str):
        return "description=%r" % (entry.get("description"),)
    for key in ("residual_of", "residual_root"):
        value = entry.get(key)
        if value is not None and (not isinstance(value, str) or FINDING_ID.fullmatch(value) is None):
            return "%s=%r" % (key, value)
    if "residual_ambiguous" in entry:
        value = entry["residual_ambiguous"]
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(ident, str) and FINDING_ID.fullmatch(ident) for ident in value)
        ):
            return "residual_ambiguous=%r" % (value,)
    match = entry.get("match")
    if match is not None and match not in MATCH_REASONS:
        return "match=%r" % (match,)
    touched = entry.get("touched")
    if touched is not None and not isinstance(touched, bool):
        return "touched=%r" % (touched,)
    present = [entry.get("residual_of") is not None, match is not None, touched is not None]
    if any(present) and not all(present):
        return "residual_of=%r match=%r touched=%r" % (entry.get("residual_of"), match, touched)
    if entry.get("residual_of") is not None and entry.get("residual_root") is None:
        return "residual_of=%r with no residual_root" % (entry.get("residual_of"),)
    if "if_minor_claimed" in entry and entry["if_minor_claimed"] is not True:
        return "if_minor_claimed=%r" % (entry["if_minor_claimed"],)
    if "line_moved_from" in entry and not (is_count(entry["line_moved_from"]) and entry["line_moved_from"] > 0):
        return "line_moved_from=%r" % (entry["line_moved_from"],)
    if "reconcile" in entry:
        problem = answer_record_problem(entry["reconcile"], RECONCILE_ANSWERS, prior=True)
        if problem is not None:
            return "reconcile %s" % problem
    return None


def findings_problem(value, name: str):
    """Why a receipt's `findings` or carried list is malformed, or None.

    `nits_carried` entries are nit entries that also need `repeats`, the number
    of rounds that raised the root (a whole number of at least 1), and
    `residual_root`, the root's id (None only for an entry with no locator).
    `blocks_carried` entries are block entries and `hardened_carried` entries
    harden entries, whether or not `resolved_carried` names them.
    """
    if not isinstance(value, list):
        return "%s is not a list" % name
    for position, entry in enumerate(value):
        problem = finding_problem(entry)
        if problem is None and name == "nits_carried":
            repeats = entry.get("repeats")
            if not (is_count(repeats) and repeats >= 1):
                problem = "repeats=%r" % (repeats,)
            elif entry.get("cell") != "nit":
                problem = "cell=%r" % (entry.get("cell"),)
            elif entry.get("residual_root") is None and carried_id(entry) is not None:
                problem = "residual_root=None"
        if problem is None and name == "hardened_carried" and entry.get("cell") != "harden":
            problem = "cell=%r" % (entry.get("cell"),)
        if problem is None and name == "blocks_carried" and entry.get("cell") != "block":
            problem = "cell=%r" % (entry.get("cell"),)
        if problem is not None:
            return "%s[%d] %s" % (name, position, problem)
    return None


def _located_keys(value) -> set:
    """The (file, line, description) of every well-formed entry of a list."""
    if not isinstance(value, list):
        return set()
    keys = set()
    for entry in value:
        if not isinstance(entry, dict):
            continue
        file, line, description = entry.get("file"), entry.get("line"), entry.get("description")
        if isinstance(file, str) and is_count(line) and line > 0 and isinstance(description, str):
            keys.add((file, line, description))
    return keys


def resolved_keys(doc: dict) -> set:
    """The (file, line, description) of every carried finding `doc` confirms fixed.

    A missing or malformed `resolved_carried`, and any malformed entry in it,
    resolves nothing and never refuses: dropping nothing keeps every carried
    finding open. Matching is exact; an entry that names no carried finding
    drops nothing.
    """
    return _located_keys(doc.get("resolved_carried"))


def settlement_keys(doc: dict, name: str) -> set:
    """The (file, line, description) of every well-formed entry of `doc[name]`.

    `name` is `standing_carried` or `unsettled_carried`: records of how a round
    2 or later lane answered its carried findings. They never drop a finding
    and never refuse.
    """
    return _located_keys(doc.get(name))


def carried_open(doc: dict) -> list:
    """`doc`'s `hardened_carried` entries that its `resolved_carried` does not name."""
    resolved = resolved_keys(doc)
    return [
        entry
        for entry in doc["hardened_carried"]
        if (entry["file"], entry["line"], entry["description"]) not in resolved
    ]


def reconcile_fields_problem(doc: dict):
    """Why a receipt's reconcile record is malformed, or None.

    `reconcile_base` is the round's base (40 hex), `reconcile_diff_sha256` the
    sha256 of the diff text the matches were computed over, and
    `blind_violated` the earlier outputs or receipts the lane's tool calls
    named (a list of strings). Each is optional.
    """
    base = doc.get("reconcile_base")
    if "reconcile_base" in doc and (not isinstance(base, str) or OID.fullmatch(base) is None):
        return "reconcile_base=%r" % (base,)
    digest = doc.get("reconcile_diff_sha256")
    if "reconcile_diff_sha256" in doc and (not isinstance(digest, str) or DIGEST.fullmatch(digest) is None):
        return "reconcile_diff_sha256=%r" % (digest,)
    if ("reconcile_base" in doc) != ("reconcile_diff_sha256" in doc):
        return "reconcile_base and reconcile_diff_sha256 go together"
    violated = doc.get("blind_violated")
    if "blind_violated" in doc and (
        not isinstance(violated, list) or not all(isinstance(path, str) and path for path in violated)
    ):
        return "blind_violated=%r" % (violated,)
    return None


def rubric_harden(path: str, doc: dict, bugs: int):
    """A current receipt's harden entries, or None for a legacy receipt.

    A receipt with no `severity_rubric` is legacy: it may carry none of the
    rubric fields. A rubric receipt must be v2, its `findings`, `cells` and
    `hardened_carried` well formed, every cell count equal to its entries and
    `cells.block` equal to `open_bugs`. Its harden entries are this round's
    harden findings, then the carried ones its lane did not confirm fixed.

    Each entry is a copy annotated with where it was seen: `seen_lane`,
    `seen_round` (None when the round is not a positive count) and
    `seen_state`: `own`, `standing`, `unsettled` or `carried`.
    """
    if "severity_rubric" not in doc:
        if any(key in doc for key in ("findings", "cells", "hardened_carried")):
            refuse("receipt_rubric_unknown", "%s (findings without severity_rubric)" % path)
        return None
    version = doc["severity_rubric"]
    if not isinstance(version, str) or version != SEVERITY_RUBRIC:
        refuse("receipt_rubric_unknown", "%s severity_rubric=%r" % (path, version))
    for name in ("findings", "hardened_carried"):
        problem = findings_problem(doc.get(name), name)
        if problem is not None:
            refuse("receipt_findings_unparseable", "%s %s" % (path, problem))
    # A receipt written before the carries has neither list: both read as [].
    for name in ("nits_carried", "blocks_carried"):
        if name in doc:
            problem = findings_problem(doc[name], name)
            if problem is not None:
                refuse("receipt_findings_unparseable", "%s %s" % (path, problem))
    problem = reconcile_fields_problem(doc)
    if problem is not None:
        refuse("receipt_findings_unparseable", "%s %s" % (path, problem))
    cells = doc.get("cells")
    if not (isinstance(cells, dict) and set(cells) == set(CELLS) and all(is_count(cells[name]) for name in CELLS)):
        refuse("receipt_findings_unparseable", "%s cells=%r" % (path, cells))
    findings = doc["findings"]
    # Every unmatched earlier block finding is carried as an open BUG of this
    # receipt: it counts in cells.block and open_bugs with this round's own.
    carried_blocks = len(doc.get("blocks_carried") or [])
    for name in CELLS:
        entries = sum(1 for entry in findings if entry["cell"] == name)
        if name == "block":
            entries += carried_blocks
        if cells[name] != entries:
            refuse("receipt_contradictory", "%s (cells.%s %d, %d findings)" % (path, name, cells[name], entries))
    if cells["block"] != bugs:
        refuse("receipt_contradictory", "%s (cells.block %d, open_bugs %d)" % (path, cells["block"], bugs))
    round_number = doc.get("round")
    seen_round = round_number if is_count(round_number) and round_number > 0 else None
    standing = settlement_keys(doc, "standing_carried")
    unsettled = settlement_keys(doc, "unsettled_carried")
    # A blind round (one that records its reconcile) writes no settlement, so
    # `carried` there is the normal state.
    blind = "reconcile_base" in doc

    def seen(entry: dict, state: str) -> dict:
        annotated = dict(entry)
        annotated.update({"seen_lane": doc.get("lane"), "seen_round": seen_round, "seen_state": state})
        if blind:
            annotated["seen_blind"] = True
        return annotated

    harden = [seen(entry, "own") for entry in findings if entry["cell"] == "harden"]
    for entry in carried_open(doc):
        key = (entry["file"], entry["line"], entry["description"])
        state = "unsettled" if key in unsettled else "standing" if key in standing else "carried"
        harden.append(seen(entry, state))
    return harden


def entry_locator(entry) -> str:
    """A receipt entry's `file:line`, with `-` for a missing part."""
    file = entry.get("file") if isinstance(entry, dict) else None
    line = entry.get("line") if isinstance(entry, dict) else None
    return "%s:%s" % ("-" if file is None else file, "-" if line is None else line)


def guard_file_drift(entry: dict, *, guard_patterns=None, empty: str = "") -> bool:
    """Only a plain harden whose tags now compute a guard-file block."""
    require_guard_patterns(guard_patterns)
    return (
        entry.get("cell") == "harden"
        and entry.get("cell_reason") is None
        and tag_cell(entry, guard_patterns=guard_patterns, empty=empty) == ("block", "guard-file")
    )


def carry_guard_file_drift(doc: dict, *, guard_patterns=None) -> dict:
    """Project only guard-list drift for the next round, without changing stored bytes."""
    require_guard_patterns(guard_patterns)

    def drift(entry):
        return guard_file_drift(entry, guard_patterns=guard_patterns)

    projected = dict(doc)
    projected["findings"] = [
        {**entry, "cell": "block", "cell_reason": "guard-file"} if drift(entry) else entry
        for entry in doc["findings"]
    ]
    projected["hardened_carried"] = [entry for entry in doc["hardened_carried"] if not drift(entry)]
    projected["blocks_carried"] = [
        *doc.get("blocks_carried", []),
        *({**entry, "cell": "block", "cell_reason": "guard-file"} for entry in carried_open(doc) if drift(entry)),
    ]
    promoted = sum(drift(entry) for entry in doc["findings"])
    added_blocks = promoted + len(projected["blocks_carried"]) - len(doc.get("blocks_carried", []))
    projected["cells"] = {
        **doc["cells"],
        "harden": doc["cells"]["harden"] - promoted,
        "block": doc["cells"]["block"] + added_blocks,
    }
    projected["open_bugs"] = doc["open_bugs"] + added_blocks
    return projected


def _is_pr(value, number: int) -> bool:
    """Whether a receipt's `pr` field is exactly the integer `number`."""
    return isinstance(value, int) and not isinstance(value, bool) and value == number


def receipt_superseded(doc: dict, lane, peers: list, *, historical: bool = False) -> bool:
    """Whether a later round of this lane replaces `doc`'s guard-list reading.

    Only a readable completed successor at the same head counts. `historical`
    is for a caller reading round history, where any later round counts.
    """
    number, repository, round_number = doc.get("pr"), doc.get("pr_repo"), doc.get("round")
    if (
        not isinstance(lane, str)
        or not is_count(number) or number < 1
        or not isinstance(repository, str) or not repository
        or not is_count(round_number) or round_number < 1
    ):
        return False
    for peer_lane, peer in peers:
        if not (
            peer_lane == lane
            and isinstance(peer, dict)
            and _is_pr(peer.get("pr"), number)
            and isinstance(peer.get("pr_repo"), str)
            and peer["pr_repo"].casefold() == repository.casefold()
            and is_count(peer.get("round"))
            and peer["round"] > round_number
        ):
            continue
        if historical:
            return True
        if (
            peer.get("reviewed_head") != doc.get("reviewed_head")
            or peer.get("verdict") not in ("approved", "changes_requested")
            or not is_count(peer.get("open_bugs"))
        ):
            continue
        try:
            # A crashed or unreadable peer cannot relax another receipt's cells.
            rubric_harden("superseding receipt", peer, peer["open_bugs"])
        except Refusal:
            continue
        return True
    return False


def lane_receipt_before(doc: dict, lane, peers: list):
    """The one receipt of `lane` at `doc`'s round minus one whose reviewed head is
    `doc`'s reconcile_base, or None when there is not exactly one."""
    # A plain list: the ledger's sibling choice never picks among two here.
    return receipt_cells.lane_receipt_before(doc, lane, list(peers))


def repeat_problem(entry: dict, name: str, doc: dict, lane, peers: list, *, guard_patterns=None):
    """Why `entry`'s `repeat_untouched` cell is not re-derivable from the store, or None."""
    require_guard_patterns(guard_patterns)
    # A plain list, as in lane_receipt_before. carry_forward takes a carried nit from nits_carried too.
    # A repeat needs tags that give a block, and normalizing a pattern only adds matches, so what
    # verifies as written verifies under `guard_match` too: for patterns this one reading is both.
    # Neither reading of an empty path contains the other, so each is verified.
    for empty in EMPTY_PATH_READINGS:
        problem = _file_store_names(receipt_cells.repeat_problem, entry, name, doc, lane, list(peers),
                                    guard_patterns=guard_patterns,
                                    match=partial(_guard_match_as_written, empty=empty),
                                    carried_nits=name == "nits_carried")
        if problem is not None:
            return problem
    return None


def cell_problem(entry: dict, name: str, doc: dict, lane, peers: list, *, guard_patterns=None):
    """Why one stored entry's cell is not the one its tags give, or None.

    An unreadable BUG has no tags to compute from. A Minor note must have no
    tags, the nit cell and the weight its description gives. A tagged entry's
    (cell, cell_reason) must be tag_cell()'s, except a `repeat_untouched` one,
    which repeat_problem verifies.
    """
    require_guard_patterns(guard_patterns)
    reason = entry.get("cell_reason")
    if reason in UNPARSEABLE_REASONS:
        return None
    if reason == MINOR_NOTE_REASON:
        if entry.get("cell") != "nit" or any(entry.get(key) is not None for key in ("reach", "breaks", "evidence")):
            return "minor-note cell=%r with tags" % (entry.get("cell"),)
        weight, problem = minor_note_weight(entry.get("description"))
        if problem is not None or weight != entry.get("weight"):
            return "minor-note weight %r, its description gives %r%s" % (
                entry.get("weight"), weight, "" if problem is None else " (%s)" % problem,
            )
        return None
    if reason == REPEAT_REASON:
        return repeat_problem(entry, name, doc, lane, peers, guard_patterns=guard_patterns)
    # Every reading must give the stored cell, so a second reading can refuse more and never admits.
    for empty in EMPTY_PATH_READINGS:
        for match in (_guard_match_as_written, guard_match):
            computed = _file_store_names(receipt_cells.tag_cell, entry, guard_patterns=guard_patterns,
                                         match=partial(match, empty=empty))
            if (entry.get("cell"), reason) != computed:
                return "cell=%s cell_reason=%s, its tags give cell=%s cell_reason=%s" % (
                    entry.get("cell"), reason, computed[0], computed[1],
                )
    return None


def _nit_gives_block(entry: dict, *, guard_patterns) -> bool:
    """Whether `entry` is stored `nit` while its tags give a block.

    Another cell, an unknown tag word, or a located entry whose file is not text
    (matching it against the guard patterns would raise) is not read here:
    findings_problem refuses those under its own name.
    """
    words = (("reach", REACH), ("breaks", BREAKS), ("evidence", EVIDENCE))
    return (
        entry.get("cell") == "nit"
        and (entry.get("line") is None or isinstance(entry.get("file"), (str, type(None))))
        and all(entry.get(key) in known for key, known in words)
        and any(tag_cell(entry, guard_patterns=guard_patterns, empty=empty)[0] == "block"
                for empty in EMPTY_PATH_READINGS)
    )


def refuse_moved_contradictions(path: str, doc: dict, lane, peers: list, *, guard_patterns=None) -> None:
    """Refuse a verified settled sibling whose `fixed_by_delta` entry has another cell.

    Each entry, its `settle` record set aside, must be a well-formed block entry
    whose cell cell_problem re-derives. Refuses `receipt_contradictory`.
    """
    require_guard_patterns(guard_patterns)
    for entry in doc.get("fixed_by_delta") or []:
        check_moved_entry(path, entry, doc, lane, peers, guard_patterns=guard_patterns)


def check_moved_entry(path, entry, doc, lane, peers, *, guard_patterns):
    carried = _strip(entry) if isinstance(entry, dict) else entry
    problem = findings_problem([carried], "blocks_carried")
    if problem is None:
        problem = cell_problem(carried, "blocks_carried", doc, lane, peers, guard_patterns=guard_patterns)
    if problem is not None:
        refuse("receipt_contradictory", "%s fixed_by_delta %s %s" % (path, entry_locator(entry), problem))


def refuse_cell_contradictions(
    path: str, doc: dict, lane, peers: list, settled: bool = False, *,
    historical: bool = False, superseding_peers: list | None = None, guard_patterns=None,
) -> None:
    """Refuse a receipt whose stored cells its entries do not give.

    No runner turn removes a carried block, so any receipt that carries a
    `fixed_by_delta` entry refuses unless `settled` says the caller verified it
    as a settled sibling; each of that sibling's `fixed_by_delta` entries, its
    `settle` record set aside, must then be a well-formed block entry whose
    cell cell_problem re-derives. Every rubric receipt's `findings`,
    `hardened_carried` and `blocks_carried` entry goes through cell_problem. Of
    `nits_carried` so do the `repeat_untouched` entries, and every other entry
    stored `nit` whose tags give a block, whatever its `cell_reason` (an
    unreadable BUG's reason passes here and fails findings_problem). A carried entry's
    `raised_round`, when present, is a whole round from 1 below the receipt's
    own. Refuses `receipt_contradictory`. The runner's `touched`
    is trusted: no diff is recomputed. A legacy receipt (no severity_rubric)
    has no cells to re-derive.
    """
    require_guard_patterns(guard_patterns)
    if not isinstance(doc, dict):
        return
    fixed = doc.get("fixed_by_delta")
    if settled:
        refuse_moved_contradictions(path, doc, lane, peers, guard_patterns=guard_patterns)
    elif fixed is not None and fixed != []:
        entry = fixed[0] if isinstance(fixed, list) else fixed
        refuse(
            "receipt_contradictory",
            "%s fixed_by_delta %s (no runner turn clears a carried block)" % (path, entry_locator(entry)),
        )
    round_number = doc.get("round")
    for name in CARRIED_LISTS:
        value = doc.get(name)
        for entry in value if isinstance(value, list) else []:
            if not isinstance(entry, dict) or "raised_round" not in entry:
                continue
            raised = entry["raised_round"]
            if not (is_count(raised) and raised >= 1 and is_count(round_number) and raised < round_number):
                refuse(
                    "receipt_contradictory",
                    "%s %s %s raised_round=%r (not a round from 1 below round %r)"
                    % (path, name, entry_locator(entry), raised, round_number),
                )
    if "severity_rubric" not in doc:
        return
    # The latest counted receipt stays strict; an earlier one that a completed
    # successor replaces may differ only by guard-list drift.
    superseded = receipt_superseded(
        doc, lane, peers if superseding_peers is None else superseding_peers,
        historical=historical,
    )
    for name in ("findings", "hardened_carried", "blocks_carried", "nits_carried"):
        for entry in doc.get(name) or []:
            # Two kinds of carried nit are re-derived: a repeat, and any other
            # whose tags give a block. A Minor note has no tags, so it is not: a
            # later repeat may have replaced its weight.
            if (name == "nits_carried" and entry.get("cell_reason") != REPEAT_REASON
                    and not _nit_gives_block(entry, guard_patterns=guard_patterns)):
                continue
            problem = cell_problem(entry, name, doc, lane, peers, guard_patterns=guard_patterns)
            if problem is not None and superseded and all(
                    guard_file_drift(entry, guard_patterns=guard_patterns, empty=empty)
                    for empty in EMPTY_PATH_READINGS):
                continue
            if problem is not None:
                refuse("receipt_contradictory", "%s %s %s %s" % (path, name, entry_locator(entry), problem))
