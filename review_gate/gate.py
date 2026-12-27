"""The merge and read-only check commands' shared stage sequencer.

Stages run in ``STAGE_ORDER``; check stops after recheck, merge runs every
stage, and any refusal stops the run before the next:

0. arguments (``grammar``), before any read of GitHub, the records port or
   the filesystem;
1. store (``store``): the database the records port names is not where a
   lane can write;
2. state read 1 and the file list (``github``; ``changed_files`` above
   GitHub's 300-file cap, never for a train);
3. item, 4. receipts, 5. open bugs, 6. hardening, 7. round cap: calls on the
   records port, each answering a token;
8. CI at job grain (``ci``);
9. main is green (``main_green``);
10. recheck: the file list and the state read again, equal to the first on
    every field; stages 3 to 7 and every grant used asked again, each
    answer equal to the first; then the base is in the head, compared
    against the tip stage 9 judged;
11. write-ahead and the merge (``merge``).

Output: exit 0 with one stdout line on a confirmed, recorded merge; exit 2
with one stderr line starting with the refusal's name when this run merged
nothing; exit 4 when a merge call was made and its outcome is not confirmed (every such line ends with
``attempt=<hash>``, set on the gate in the step that sets ``merge_called``).
Check exits 0 with ``would-merge <URL> head=<sha>`` after stage 10, or 2
on refusal; it never enters stage 11.
Any error that escapes a stage is reported as a named refusal
(``internal_error``), never a traceback.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .ci import stage_ci
from .github import (
    base_in_head, compare_file_paths, compare_state, files_digest, read_files, read_listing, read_state, state_gate,
)
from .grammar import ITEM_ID, MergeArgs, parse_check_args, parse_merge_args
from .main_green import TrainMain, stage_main_green, validate_train
from .merge import UNCONFIRMED, stage_merge
from .records import GrantProof, Subject, ask_grant, port_call
from .refusal import Refusal, refuse

REFUSED = 2
RECORDS_STAGES = ("receipts", "open_bugs", "hardening", "round_cap")


@dataclass(frozen=True)
class Admission:
    url: str
    item: str
    head: str
    base: str
    files_sha256: str
    items: tuple
    tokens: tuple


@dataclass
class Gate:
    args: MergeArgs
    records: object
    gh: object
    store_check: object
    out: object
    err: object
    stage: str = "arguments"
    store: str | None = None
    state: dict | None = None
    paths: list | None = None
    digest: str | None = None
    subject: Subject | None = None
    item: str | None = None
    tokens: dict = field(default_factory=dict)
    expected: dict = field(default_factory=dict)
    no_ci_grant: GrantProof | None = None
    remediation_grant: GrantProof | None = None
    tip: str | None = None
    merge_called: bool = False
    attempt: str | None = None  # sha256(key NUL nonce), set with merge_called; never the nonce
    train_main: TrainMain | None = None
    member: bool = False  # a train member admission


def _changed_paths(gate: Gate) -> list:
    """The complete changed paths; a train keeps refusing a list at GitHub's cap."""
    if gate.member or gate.train_main is not None:
        return compare_file_paths(read_listing(gate.gh, gate.args.pr, gate.state), gate.state["changedFiles"])
    return read_files(gate.gh, gate.args.pr, gate.state, getattr(gate.records, "guard_patterns", None))


def stage_store(gate: Gate) -> None:
    paths = port_call(gate.records, "database_paths")
    gate.store = gate.store_check.check(paths)


def stage_state_read(gate: Gate) -> None:
    args = gate.args
    gate.state = read_state(gate.gh, args.pr)
    state_gate(gate.state, args.pr, args.sha)
    gate.paths = _changed_paths(gate)
    gate.digest = files_digest(gate.paths)
    gate.subject = Subject(
        url=args.url,
        repo=args.pr.key,
        number=args.pr.number,
        head=args.sha,
        base=gate.state["default"],
        files_sha256=gate.digest,
        items=args.items,
    )


def _item(gate: Gate) -> str:
    item = port_call(gate.records, "item", gate.subject)
    if not isinstance(item, str) or ITEM_ID.fullmatch(item) is None:
        refuse("records_answer_invalid", f"the records port's item for {gate.args.url} is {item!r}")
    return item


def _token(gate: Gate, stage: str):
    token = port_call(gate.records, stage, gate.subject, gate.item)
    if token is None:
        refuse("records_answer_invalid", f"the records port answered nothing for stage {stage}")
    return token


def stage_item(gate: Gate) -> None:
    gate.item = _item(gate)


def _records_stage(stage: str):
    def run(gate: Gate) -> None:
        gate.tokens[stage] = _token(gate, stage)

    run.__name__ = f"stage_{stage}"
    return run


def _same_grant(gate: Gate, proof: GrantProof | None, refusal: str) -> None:
    if proof is None:
        return
    again = ask_grant(gate.records, proof.grant_id, refusal, "recheck")
    if again != proof:
        refuse(
            "grant_moved_before_merge",
            f"{proof.grant_id} was decided by event {proof.deciding_event_id}, now {again.deciding_event_id}",
        )


def _check_snapshot(gate: Gate) -> None:
    args = gate.args
    paths = _changed_paths(gate)
    final = read_state(gate.gh, args.pr)
    compare_state(gate.state, final)
    state_gate(final, args.pr, args.sha)
    digest = files_digest(paths)
    if digest != gate.digest:
        refuse("pr_files_moved_before_merge", f"files_sha256 {gate.digest} -> {digest}")


def stage_recheck(gate: Gate) -> None:
    _check_snapshot(gate)
    args = gate.args
    item = _item(gate)
    if item != gate.item:
        refuse("records_moved_before_merge", f"item {gate.item} -> {item}")
    for stage in RECORDS_STAGES:
        if _token(gate, stage) != gate.tokens[stage]:
            refuse("records_moved_before_merge", f"the records port's answer for stage {stage} changed")
    _same_grant(gate, gate.no_ci_grant, "unchecked_head")
    _same_grant(gate, gate.remediation_grant, "remediation_not_granted")
    tip = base_in_head(gate.gh, args.pr, args.sha, gate.state["default"])
    if tip != gate.tip:
        refuse(
            "main_moved_during_gate",
            f"stage 9 judged the default branch at {gate.tip}; the base check read it at {tip}",
        )


def _ci_selection(gate: Gate) -> None:
    """Require exactly one of the two selections stage 9 knows how to read."""
    expected, grant = gate.expected, gate.no_ci_grant
    problem = None
    if not isinstance(expected, dict):
        problem = "malformed expected: require a dict"
    elif grant is not None and not isinstance(grant, GrantProof):
        problem = "malformed no_ci_grant: require a GrantProof or None"
    elif grant is not None and expected:
        problem = "both: expected workflows and no_ci_grant are set"
    elif grant is None and not expected:
        problem = "none: require expected workflows or no_ci_grant"
    elif any(not isinstance(key, str) or not key or not isinstance(value, str) or not value
             for key, value in expected.items()):
        problem = "malformed expected: workflow keys and values must be non-empty str"
    if problem is not None:
        refuse("ci_stage_selection_invalid", problem)


# The stage order, fixed: (name, function). Stage 0 runs before this list.
STAGES = (
    ("store", stage_store),
    ("state_read", stage_state_read),
    ("item", stage_item),
    *((stage, _records_stage(stage)) for stage in RECORDS_STAGES),
    ("ci", stage_ci),
    ("main_green", stage_main_green),
    ("recheck", stage_recheck),
    ("merge", stage_merge),
)
STAGE_ORDER = ("arguments",) + tuple(name for name, _ in STAGES)


def _no_remediation(args: MergeArgs) -> None:
    if args.remediation is not None:
        refuse("train_remediation_refused", "a train cannot use remediation")


def admit(argv, *, records, gh, store_check, err) -> Admission | None:
    """Bind stages 0 through 7 to one stable pull request snapshot, without writes."""
    name = "arguments"
    try:
        args = parse_check_args(argv)
        _no_remediation(args)
        gate = Gate(args, records, gh, store_check, None, err, member=True)
        for name, stage in STAGES[:STAGE_ORDER.index("round_cap")]:
            gate.stage = name
            stage(gate)
        name = "state_read"
        _check_snapshot(gate)
        return Admission(args.url, gate.item, args.sha, gate.subject.base, gate.digest,
                         args.items, tuple(gate.tokens[key] for key in RECORDS_STAGES))
    except Refusal as refusal:
        err.write(refusal.line() + "\n")
    except Exception as exc:
        detail = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        err.write(f"internal_error: stage {name}: {detail}\n")
    return None


def run(argv, *, records, gh, store_check, out, err, ci_stage=stage_ci, train_main=None) -> int:
    """Run ``argv`` without the program name; only library callers may replace stage 8.

    ``ci_stage(gate)`` must leave a non-empty workflow-path/name dict and no grant,
    or a ``GrantProof`` in ``no_ci_grant`` and an empty ``expected`` dict.
    The sequencer checks that shape before stage 9; return the command's exit code.
    """
    return _run(argv, records=records, gh=gh, store_check=store_check, out=out, err=err,
                ci_stage=ci_stage, train_main=train_main, parse_args=parse_merge_args)


def check(argv, *, records, gh, store_check, out, err, ci_stage=stage_ci, train_main=None) -> int:
    """Run stages 0 to 10 without merging; stage 8 has ``run``'s contract.

    With an empty train prefix, stage 9 calls the caller's ``on_baseline``
    if supplied. That callback may persist evidence before stage 10.
    """
    return _run(argv, records=records, gh=gh, store_check=store_check, out=out, err=err,
                ci_stage=ci_stage, train_main=train_main, parse_args=parse_check_args, stop_after="recheck")


def _run(argv, *, records, gh, store_check, out, err, ci_stage, train_main, parse_args, stop_after=None) -> int:
    gate = None
    try:
        args = parse_args(argv)
        gate = Gate(args=args, records=records, gh=gh, store_check=store_check, out=out, err=err)
        if train_main is not None:
            _no_remediation(args)
            gate.train_main = validate_train(train_main)
        result = None
        for name, stage in STAGES:
            gate.stage = name
            result = (ci_stage if name == "ci" else stage)(gate)
            if name == "ci":
                _ci_selection(gate)
            if name == stop_after:
                out.write(f"would-merge {args.url} head={args.sha}\n")
                return 0
        return result
    except Refusal as refusal:
        if stop_after is None and gate is not None and gate.merge_called:
            err.write(f"merge_unconfirmed: {refusal.line()} attempt={gate.attempt}\n")
            return UNCONFIRMED
        err.write(refusal.line() + "\n")
        return REFUSED
    except Exception as exc:  # never a traceback
        stage = gate.stage if gate is not None else "arguments"
        detail = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
        if stop_after is None and gate is not None and gate.merge_called:
            err.write(f"merge_unconfirmed: internal error at stage {stage}: {detail} attempt={gate.attempt}\n")
            return UNCONFIRMED
        err.write(f"internal_error: stage {stage}: {detail}\n")
        return REFUSED
