"""Stage 11's retry, the gate's own squash line and the host's review decision: when a call is made, and which merge counts.

The gate's line carries a nonce made by the run that makes the call. The fake gh puts that run's nonce where a
test writes ``<NONCE>`` (the latest merge call's) or ``<NONCE:N>`` (the Nth call's), so a test can say which
merge commit GitHub made. A merge made by hand has no way to know it.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import re
from pathlib import Path

import pytest

import review_gate
from review_gate import merge, recovery
from review_gate.gate import Admission, Gate, admit, check
from review_gate.gh import GhResult
from review_gate.github import MERGED_QUERY, REVIEW_QUERY
from review_gate.grammar import parse_merge_args
from review_gate.merge import stage_merge
from review_gate.records import merge_key
from review_gate.refusal import Refusal

from rig import ITEM, LedgerRefusal, Result, fail, key as route, ok, oid

OPEN = {"state": "OPEN", "merged": False, "headRefOid": None, "mergeCommit": None}
HEX64 = re.compile(r"[0-9a-f]{64}")


def merged_with(message):
    return {"state": "MERGED", "merged": True, "headRefOid": None,
            "mergeCommit": {"oid": oid("merge"), "message": message}}


def hex64(label):
    """A well-formed nonce that no run generated."""
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def attempt(key, nonce):
    """What an exit-4 line shows: sha256(key NUL nonce), spelled out here, never imported from the package."""
    return hashlib.sha256(key.encode("utf-8") + b"\0" + nonce.encode("utf-8")).hexdigest()


def key_of(r):
    return merge_key("octo/widget", 7, r.repo.head)


def drive_gate(rig, gh=None):
    """Stage 11 alone, so no earlier stage can refuse first; the gate comes back with the result."""
    rig.fake.set_routes(rig.repo.routes())
    out, err = io.StringIO(), io.StringIO()
    gate = Gate(args=parse_merge_args(rig.repo.argv()), records=rig.port, gh=gh or rig.fake.transport(),
                store_check=rig.store.check, out=out, err=err, item=ITEM)
    try:
        code = stage_merge(gate)
    except Refusal as refusal:
        return Result(2, out.getvalue(), err.getvalue() + refusal.line() + "\n"), gate
    return Result(code, out.getvalue(), err.getvalue()), gate


def drive(rig):
    return drive_gate(rig)[0]


def recover(rig, gh=None):
    rig.fake.set_routes(rig.repo.routes())
    argv = rig.repo.argv()
    argv[0] = "recover"
    out, err = io.StringIO(), io.StringIO()
    code = recovery.run(argv, records=rig.port, gh=gh or rig.fake.transport(), store_check=rig.store.check,
                        out=out, err=err)
    return Result(code, out.getvalue(), err.getvalue())


def assert_nothing_finished(rig):
    assert "write_finished" not in rig.port.names()
    assert "close_items" not in rig.port.names()


def assert_exit4(r, result, nonce, name="merge_unconfirmed"):
    """An exit-4 line names its reason, ends with the attempt hash of this run's nonce and never shows the nonce."""
    assert result.code == 4, result.err
    assert result.reason == name, result.err
    assert result.err.endswith(f" attempt={attempt(key_of(r), nonce)}\n"), result.err
    assert result.err.count("\n") == 1, result.err
    assert nonce not in result.err and nonce not in result.out
    assert result.out == ""


# ---- the retry ------------------------------------------------------------

def test_a_started_intent_on_an_unmerged_read_asks_resume_then_calls_once_with_a_new_nonce_and_finishes(rig):
    rig.port.state = "started"
    rig.repo.merged_first = [OPEN]
    calls_at_resume = []
    resume = rig.port.resume_intent

    def watched(item, key):
        calls_at_resume.append(rig.merge_calls())
        resume(item, key)

    rig.port.resume_intent = watched
    result = rig.run()
    assert result.code == 0, result.err
    assert result.out == f"merged {rig.repo.url} head={rig.repo.head} merge_commit={oid('merge')}\n"
    assert calls_at_resume == [[]], "resume_intent is asked once, before the merge call"
    assert rig.merge_calls() == [rig.repo.merge_call]
    (nonce,) = rig.nonces()
    assert HEX64.fullmatch(nonce)
    (sent,) = [call for call in rig.fake.raw_calls() if call[:2] == ["pr", "merge"]]
    assert sent[-1] == rig.repo.line_with(nonce), "the body is the line with the nonce"
    key = merge_key("octo/widget", 7, rig.repo.head)
    assert rig.port.calls[-4:-2] == [("merge_state", ITEM, key), ("resume_intent", ITEM, key)]
    assert rig.port.names()[-2:] == ["write_finished", "close_items"]
    assert "write_intent" not in rig.port.names()


def test_a_second_run_after_a_lost_call_uses_a_new_nonce(rig):
    key = key_of(rig)
    # Run 1 reads OPEN after its call (it lost); run 2 reads OPEN before its call, then MERGED with its own line.
    rig.repo.extra[route(rig.repo.graphql_argv(MERGED_QUERY))] = [
        rig.repo.merged_answer(OPEN), rig.repo.merged_answer(OPEN), rig.repo.merged_answer(rig.repo.merged),
    ]
    first = rig.run()
    assert first.code == 4, first.err
    rig.port.state = "started"
    second = rig.run()
    assert second.code == 0, second.err
    n1, n2 = rig.nonces()
    assert n1 != n2 and HEX64.fullmatch(n1) and HEX64.fullmatch(n2)
    assert rig.port.calls.count(("resume_intent", ITEM, key)) == 1


@pytest.mark.parametrize("changed", [
    pytest.param({"state": "CLOSED"}, id="closed"),
    pytest.param({"headRefOid": oid("other")}, id="another-head"),
    pytest.param({"merged": True}, id="merged-true"),
    pytest.param({"merged": None}, id="merged-null"),
    pytest.param({"mergeCommit": {"oid": oid("stray")}}, id="commit-on-open"),
])
def test_a_retry_needs_every_field_of_an_unmerged_read(rig, changed):
    rig.port.state = "started"
    rig.repo.merged = {**OPEN, **changed}
    result = drive(rig)
    assert (result.code, result.reason) == (2, "merge_intent_unreconciled"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


@pytest.mark.parametrize("first", [
    pytest.param(fail(), id="gh-failed"),
    pytest.param(ok({"data": {"repository": {"pullRequest": {"state": "OPEN"}}}}), id="partial"),
    pytest.param(ok({"data": {"repository": {"pullRequest": {
        "state": "MERGED", "merged": True, "headRefOid": oid("head"), "mergeCommit": {"oid": oid("merge")},
    }}}}), id="commit-without-message-field"),
])
def test_an_unreadable_pre_call_read_makes_no_call(rig, first):
    rig.port.state = "started"
    rig.repo.extra[route(rig.repo.graphql_argv(MERGED_QUERY))] = [first, rig.repo.merged_answer(OPEN)]
    result = rig.run()
    assert (result.code, result.reason) == (2, "merge_unconfirmed"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


@pytest.mark.parametrize("error,reason", [
    pytest.param(Refusal("pending_unwritten", "the port refused"), "pending_unwritten", id="refusal"),
    pytest.param(OSError("disk full"), "records_read_failed", id="error"),
])
def test_a_refused_resume_exits_2_with_no_merge_call(rig, error, reason):
    rig.port.state = "started"
    rig.repo.merged = OPEN
    rig.port.resume_error = error
    result = rig.run()
    assert (result.code, result.reason) == (2, reason), result.err
    assert rig.merge_calls() == []
    assert "write_intent" not in rig.port.names()
    assert_nothing_finished(rig)


def test_a_failed_retry_is_unconfirmed_after_exactly_one_call(rig):
    rig.port.state = "started"
    rig.repo.merged = OPEN
    rig.repo.merge_answer = {"stdout": "", "stderr": "merge refused\n", "exit": 1}
    result = rig.run()
    assert (result.code, result.reason) == (4, "merge_unconfirmed"), result.err
    assert rig.merge_calls() == [rig.repo.merge_call]
    assert_exit4(rig, result, rig.nonces()[0])
    assert_nothing_finished(rig)


@pytest.mark.parametrize("state", ["absent", "started"])
@pytest.mark.parametrize("exit_code,lands,expected", [
    pytest.param(0, False, 4, id="exit-0-still-open"),
    pytest.param(1, True, 0, id="exit-1-but-merged"),
])
def test_the_merge_calls_exit_code_decides_nothing(rig, state, exit_code, lands, expected):
    rig.port.state = state
    rig.repo.merged_first = [OPEN] if state == "started" else []
    if not lands:
        rig.repo.merged = OPEN
    rig.repo.merge_answer = {"stdout": "", "exit": exit_code}
    result = rig.run()
    assert result.code == expected, result.err
    assert rig.merge_calls() == [rig.repo.merge_call]
    assert ("write_finished" in rig.port.names()) is lands


def test_a_retry_passes_the_gate_again_and_a_refused_stage_makes_no_call(rig):
    def open_bugs(subject, item):
        raise Refusal("open_bug", "found since the first attempt")

    rig.port.state = "started"
    rig.repo.merged = OPEN
    rig.port.open_bugs = open_bugs
    result = rig.run()
    assert (result.code, result.reason) == (2, "open_bug"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()


def test_a_started_intent_on_a_pull_request_already_merged_at_stage_2_refuses_there(rig):
    rig.port.state = "started"
    rig.repo.state1 = {"state": "MERGED"}
    result = rig.run()
    assert (result.code, result.reason) == (2, "pr_not_open"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


def test_recover_on_an_unmerged_read_makes_no_call(rig):
    rig.port.state = "started"
    rig.repo.merged = OPEN
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_intent_unreconciled"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


# ---- the nonce ------------------------------------------------------------

def test_the_merged_read_asks_for_the_merge_commit_message():
    assert MERGED_QUERY == (
        "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
        "{pullRequest(number:$number){state merged headRefOid mergeCommit{oid message}}}}"
    )


def test_each_merge_call_gets_a_fresh_nonce(rig):
    assert rig.run().code == 0
    assert rig.run().code == 0
    first, second = rig.nonces()
    assert HEX64.fullmatch(first) and HEX64.fullmatch(second)
    assert first != second


def boom(*args, **kwargs):
    raise OSError("no entropy")


@pytest.mark.parametrize("generator", [
    pytest.param(boom, id="raises"),
    pytest.param(lambda size: "abc", id="short"),
    pytest.param(lambda size: "A" * 64, id="upper-case"),
    pytest.param(lambda size: 7, id="not-text"),
])
def test_a_nonce_that_cannot_be_made_refuses_before_any_call(rig, monkeypatch, generator):
    monkeypatch.setattr(merge.secrets, "token_hex", generator)
    result, gate = drive_gate(rig)
    assert (result.code, result.reason) == (2, "merge_nonce_unavailable"), result.err
    assert gate.merge_called is False and gate.attempt is None
    assert "attempt=" not in result.err
    assert rig.merge_calls() == []
    assert "write_intent" in rig.port.names(), "the intent was written before the nonce was asked"
    assert_nothing_finished(rig)


def test_a_nonce_failure_on_a_full_run_is_exit_2_not_exit_4(rig, monkeypatch):
    monkeypatch.setattr(merge.secrets, "token_hex", boom)
    result = rig.run()
    assert (result.code, result.reason) == (2, "merge_nonce_unavailable"), result.err
    assert rig.merge_calls() == []
    assert_nothing_finished(rig)


def test_a_started_intent_with_a_nonce_failure_makes_no_call(rig, monkeypatch):
    monkeypatch.setattr(merge.secrets, "token_hex", boom)
    rig.port.state = "started"
    rig.repo.merged_first = [OPEN]
    result, gate = drive_gate(rig)
    assert (result.code, result.reason) == (2, "merge_nonce_unavailable"), result.err
    assert gate.merge_called is False
    assert rig.merge_calls() == []


def test_a_lagging_read_after_the_call_is_exit_4_with_the_attempt_hash(rig):
    rig.repo.merged = OPEN
    result = rig.run()
    (nonce,) = rig.nonces()
    assert_exit4(rig, result, nonce)
    assert "GitHub reads state='OPEN'" in result.err
    assert_nothing_finished(rig)


def test_an_unreadable_read_after_the_call_is_exit_4_with_the_attempt_hash(rig):
    rig.repo.extra[route(rig.repo.graphql_argv(MERGED_QUERY))] = [fail()]
    result = rig.run()
    (nonce,) = rig.nonces()
    assert_exit4(rig, result, nonce)
    assert_nothing_finished(rig)


# ---- the gate's own line --------------------------------------------------

# Each takes the run's line as a template (its nonce is written <NONCE>) and returns a merge commit message that
# must not count, however the commit came to be.
NOT_THE_GATES = {
    "null": lambda line: None,
    "empty": lambda line: "",
    "no-body": lambda line: "Add a widget (#7)",
    "old-line": lambda line: "Add a widget (#7)\n\n" + line.removesuffix(" <NONCE>"),
    "another-head": lambda line: "Add a widget (#7)\n\n" + line.replace(oid("head"), oid("other")),
    "another-pr": lambda line: "Add a widget (#7)\n\n" + line.replace("#7:", "#8:"),
    "another-repo": lambda line: "Add a widget (#7)\n\n" + line.replace("octo/widget", "octo/gadget"),
    "guessed-nonce": lambda line: "Add a widget (#7)\n\n" + line.replace("<NONCE>", hex64("guess")),
    "prefix-of-the-nonce": lambda line: "Add a widget (#7)\n\n" + line.replace("<NONCE>", "<NONCE_PREFIX>"),
    "short-nonce": lambda line: "Add a widget (#7)\n\n" + line.replace("<NONCE>", hex64("short")[:63]),
    "long-nonce": lambda line: "Add a widget (#7)\n\n" + line.replace("<NONCE>", "<NONCE>0"),
    "upper-case-nonce": lambda line: "Add a widget (#7)\n\n" + line.replace("<NONCE>", "<NONCE_UPPER>"),
    "subject-only": lambda line: f"{line}\n\nSome other body",
    "second-in-body": lambda line: f"Add a widget (#7)\n\nFirst line\n{line}",
    "second-paragraph": lambda line: f"Add a widget (#7)\n\nFirst line\n\n{line}",
    "long-title-displaced": lambda line: f"{'A' * 240}\n\nrest of the title (#7)\n{line}",
    "extra-text": lambda line: f"Add a widget (#7)\n\n{line} and more",
    "second-token": lambda line: f"Add a widget (#7)\n\n{line} 0",
    "trailing-space": lambda line: f"Add a widget (#7)\n\n{line} ",
    "trailing-cr": lambda line: f"Add a widget (#7)\n\n{line}\r",
    "leading-space": lambda line: f"Add a widget (#7)\n\n {line}",
    "double-space": lambda line: "Add a widget (#7)\n\n" + line.replace(": ", ":  "),
    "other-case": lambda line: "Add a widget (#7)\n\n" + line.replace("Review-Gate-Merge", "review-gate-merge"),
    "bullet": lambda line: f"Add a widget (#7)\n\n- {line}",
    "fence": lambda line: f"Add a widget (#7)\n\n```\n{line}\n```",
    "missing-key": lambda line: "Add a widget (#7)\n\nReview-Gate-Merge:",
    "no-blank-line": lambda line: f"Add a widget (#7)\n{line}",
    "two-blank-lines": lambda line: f"Add a widget (#7)\n\n\n{line}",
    "crlf": lambda line: f"Add a widget (#7)\r\n\r\n{line}",
    "merge-attempt": lambda line: "Add a widget (#7)\n\nMerge-Attempt: 0123456789abcdef0123456789abcdef",
}


@pytest.fixture(params=sorted(NOT_THE_GATES))
def foreign(rig, request):
    return merged_with(NOT_THE_GATES[request.param](rig.repo.gate_line))


@pytest.mark.parametrize("line", [
    pytest.param(lambda r: r.repo.line_with(hex64("seen")), id="well-formed-line"),
    pytest.param(lambda r: r.repo.old_line, id="old-line"),
    pytest.param(lambda r: "Merged by hand", id="no-line"),
])
def test_a_started_intent_refuses_every_merged_read_and_makes_no_call(rig, line):
    # The run never made a call, so it holds no nonce: whatever the commit says, it is not this run's.
    rig.port.state = "started"
    rig.repo.merged = merged_with(f"Add a widget (#7)\n\n{line(rig)}")
    result = drive(rig)
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert "Review-Gate-Merge" not in result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


def test_a_started_intent_never_finishes_a_merge_without_the_line(rig, foreign):
    rig.port.state = "started"
    rig.repo.merged = foreign
    result = drive(rig)
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


def test_a_started_intent_on_a_full_run_refuses_a_merge_landing_before_the_stage_11_read(rig):
    # Stages 2 and 10 read the pull request OPEN; the merge lands before stage 11's read.
    rig.port.state = "started"
    rig.repo.merged = merged_with(f"Add a widget (#7)\n\n{rig.repo.old_line}")
    result = rig.run()
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert rig.merge_calls() == []
    assert_nothing_finished(rig)


@pytest.mark.parametrize("state", ["absent", "started"])
def test_after_a_call_a_merge_without_this_runs_line_is_unconfirmed(rig, foreign, state):
    rig.port.state = state
    rig.repo.merged_first = [OPEN] if state == "started" else []
    rig.repo.merged = foreign
    result = rig.run()
    assert (result.code, result.reason) == (4, "merge_unconfirmed"), result.err
    assert "; merge_not_by_gate: " in result.err
    assert rig.merge_calls() == [rig.repo.merge_call]
    (nonce,) = rig.nonces()
    assert_exit4(rig, result, nonce)
    assert "Review-Gate-Merge" not in result.err, "the detail names neither marker line"
    assert_nothing_finished(rig)


def test_a_nonce_copied_from_another_gate_merge_does_not_confirm(rig):
    first = rig.run()
    assert first.code == 0, first.err
    rig.repo.merged = merged_with(f"Add a widget (#7)\n\n{rig.repo.old_line} <NONCE:1>")
    rig.port.calls.clear()
    second = rig.run()
    one, two = rig.nonces()
    assert one != two
    assert (second.code, second.reason) == (4, "merge_unconfirmed"), second.err
    assert "; merge_not_by_gate: " in second.err
    assert_exit4(rig, second, two)
    assert one not in second.err
    assert_nothing_finished(rig)


@pytest.mark.parametrize("tail", ["", "\n", "\n\nCo-authored-by: A <a@example.com>", "\nmore body"],
                         ids=["bare", "newline", "trailer", "second-line"])
@pytest.mark.parametrize("subject", [
    "Add a widget (#7)",
    "A" * 240,
    "部品を追加" * 48,
    "\n".join(("A" * 80, "B" * 80, "C" * 80)),
], ids=["short", "long-ascii", "multibyte", "multi-line"])
def test_the_line_first_in_the_body_is_the_gates_merge(rig, tail, subject):
    # Parser cases only: these constructed messages are not evidence about GitHub's squash formatting.
    rig.repo.merged = merged_with(f"{subject}\n\n{rig.repo.gate_line}{tail}")
    result = rig.run()
    assert result.code == 0, result.err
    (nonce,) = rig.nonces()
    assert nonce not in result.out and nonce not in result.err
    key = merge_key("octo/widget", 7, rig.repo.head)
    assert ("write_finished", ITEM, key, oid("merge")) in rig.port.calls


# ---- recover --------------------------------------------------------------

@pytest.mark.parametrize("line", [
    pytest.param(lambda r: r.repo.line_with(hex64("seen")), id="well-formed-line"),
    pytest.param(lambda r: r.repo.old_line, id="old-line"),
    pytest.param(lambda r: "Merged by hand", id="no-line"),
])
def test_recover_never_finishes_a_started_intent_from_a_merged_read(rig, line):
    rig.port.state = "started"
    rig.repo.merged = merged_with(f"Add a widget (#7)\n\n{line(rig)}")
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert "Review-Gate-Merge" not in result.err
    assert rig.merge_calls() == []
    assert_nothing_finished(rig)


def test_recover_refuses_a_started_intent_whatever_the_commit_says(rig, foreign):
    rig.port.state = "started"
    rig.repo.merged = foreign
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert rig.merge_calls() == []
    assert_nothing_finished(rig)


@pytest.mark.parametrize("message", [
    pytest.param(lambda r: f"Add a widget (#7)\n\n{r.repo.gate_line}", id="gate-line"),
    pytest.param(lambda r: None, id="no-message"),
])
def test_recover_on_a_finished_record_only_closes_the_items(rig, message):
    rig.port.state = "finished"
    rig.repo.merged = merged_with(message(rig))
    result = recover(rig)
    assert result.code == 0, result.err
    assert result.out == f"recovered {rig.repo.url} head={rig.repo.head} merge_commit={oid('merge')}\n"
    assert "write_finished" not in rig.port.names()
    assert rig.port.names()[-1] == "close_items"
    assert rig.merge_calls() == []


def test_recover_on_a_finished_record_needs_a_read_merged_at_the_head(rig):
    rig.port.state = "finished"
    rig.repo.merged = OPEN
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_intent_unreconciled"), result.err
    assert "close_items" not in rig.port.names()


def test_a_failed_close_is_retried_by_recover_without_a_second_finish(rig):
    rig.port.state = "finished"
    real = rig.port.close_items
    failures = [OSError("disk full")]

    def flaky(items, url, head):
        if failures:
            raise failures.pop()
        real(items, url, head)

    rig.port.close_items = flaky
    first = recover(rig)
    assert (first.code, first.reason) == (2, "records_read_failed"), first.err
    second = recover(rig)
    assert second.code == 0, second.err
    assert rig.port.names()[-1] == "close_items"
    assert "write_finished" not in rig.port.names()


def test_recover_on_an_absent_key_refuses_whatever_the_commit_says(rig, foreign):
    rig.port.state = "absent"
    rig.repo.merged = foreign
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_intent_missing"), result.err
    assert_nothing_finished(rig)


def test_recover_with_an_unreadable_merged_state_writes_nothing(rig):
    rig.port.state = "started"
    rig.repo.extra[route(rig.repo.graphql_argv(MERGED_QUERY))] = [fail()]
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_unconfirmed"), result.err
    assert "merge_state" not in rig.port.names()
    assert_nothing_finished(rig)


@pytest.mark.parametrize("error", [Refusal("records_locked", "locked"), OSError("disk full")],
                         ids=["refusal", "oserror"])
@pytest.mark.parametrize("one_shot", [False, True], ids=["persistent", "one-shot"])
def test_a_confirmed_merge_whose_finished_record_failed_stays_started_for_good(rig, error, one_shot):
    class FailingFinish:
        """Wrap the fake port with state transitions and a repairable finished writer."""

        def __init__(self, port):
            self.port = port
            self.healthy = False

        def __getattr__(self, name):
            return getattr(self.port, name)

        def write_intent(self, *args):
            self.port.write_intent(*args)
            self.port.state = "started"

        def write_finished(self, *args):
            self.port.finished_error = None if self.healthy else error
            if one_shot:
                self.healthy = True
            self.port.write_finished(*args)
            self.port.state = "finished"

    rig.port = FailingFinish(rig.port)
    first = rig.run()
    (nonce,) = rig.nonces()
    assert_exit4(rig, first, nonce, "merge_finish_unrecorded")
    assert rig.merge_calls() == [rig.repo.merge_call]
    assert rig.port.names().count("write_finished") == 1, "only one finished-write attempt, even for a one-shot failure"
    assert rig.port.state == "started"
    assert "close_items" not in rig.port.names()
    # The merge stands and the key is still started. Neither a rerun nor recover finishes it.
    rig.port.healthy = True
    rig.repo.state1 = {"state": "MERGED"}
    second = rig.run()
    assert (second.code, second.reason) == (2, "pr_not_open"), second.err
    retry = drive(rig)
    assert (retry.code, retry.reason) == (2, "merge_not_by_gate"), retry.err
    third = recover(rig)
    assert (third.code, third.reason) == (2, "merge_not_by_gate"), third.err
    assert len(rig.merge_calls()) == 1
    assert rig.port.names().count("write_finished") == 1, "only the failed first attempt"
    assert rig.port.state == "started"
    for result in (second, retry, third):
        assert result.out == ""
        assert nonce not in result.err
    assert "close_items" not in rig.port.names()


# ---- the one place a finished record is written ---------------------------

def calls_named(tree, name):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        by_name = (isinstance(func, ast.Attribute) and func.attr == name) or (
            isinstance(func, ast.Name) and func.id == name)
        by_port = any(isinstance(arg, ast.Constant) and arg.value == name for arg in node.args)
        if by_name or by_port:
            yield node


def test_exactly_one_call_site_writes_a_finished_record_and_one_caller_reaches_it():
    package = Path(review_gate.__file__).parent
    sites = []
    for path in sorted(package.rglob("*.py")):
        sites += [(path.name, node.lineno) for node in calls_named(ast.parse(path.read_text()), "write_finished")]
    assert [name for name, _ in sites] == ["merge.py"], sites
    tree = ast.parse((package / "merge.py").read_text())
    (finish,) = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "_finish"]
    (site,) = [node for node in calls_named(tree, "write_finished")]
    assert finish.lineno < site.lineno <= finish.end_lineno, "the one write is inside _finish"
    (caller,) = list(calls_named(tree, "_finish"))
    (stage,) = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "stage_merge"]
    assert stage.lineno < caller.lineno <= stage.end_lineno, "_finish is reached from stage_merge only"
    own = [node for node in calls_named(tree, "_own_commit") if stage.lineno < node.lineno <= stage.end_lineno]
    assert len(own) == 1 and own[0].lineno < caller.lineno, "only after the own-merge test"


# ---- over the real ledger -------------------------------------------------

def reviewed(r):
    r.documented_receipt()
    r.documented_receipt("claude")
    return merge_key(r.subject.repo, 7, r.subject.head)


def merge_records(r):
    from ledger import open_ledger
    with open_ledger(r.db, create=False) as lg:
        return [e.kind for e in lg.events() if e.kind.startswith("review.merge-")]


def test_ledger_resume_needs_a_started_intent_and_creates_nothing(ledger_rig):
    r = ledger_rig
    key = merge_key(r.subject.repo, 7, r.subject.head)
    with pytest.raises(Refusal) as absent:
        r.port.resume_intent(ITEM, key)
    assert absent.value.name == "merge_intent_unreconciled"
    assert merge_records(r) == []
    r.port.write_intent(ITEM, key)
    assert r.port.resume_intent(ITEM, key) is None
    assert merge_records(r) == ["review.merge-intent"]
    r.port.write_finished(ITEM, key, oid("merge"))
    with pytest.raises(Refusal) as finished:
        r.port.resume_intent(ITEM, key)
    assert finished.value.name == "merge_intent_unreconciled"
    assert merge_records(r) == ["review.merge-intent", "review.merge-done"]


def test_the_nonce_reaches_only_the_call_never_the_ledger_or_an_output(ledger_rig):
    r = ledger_rig
    reviewed(r)
    result = r.run()
    assert result.code == 0, result.err
    (nonce,) = r.fake.nonces()
    assert nonce not in result.out and nonce not in result.err
    scanned = [path for path in r.db.parent.rglob("*") if path.is_file()]
    assert r.db in scanned
    for path in scanned:
        assert nonce.encode() not in path.read_bytes(), path.name


class MergeCallHook:
    """The fake gh transport, with ``before`` run ahead of the first merge call; it keeps each merge argv it saw."""

    def __init__(self, transport, before):
        self.transport = transport
        self.before = before
        self.sent = []

    def run(self, args):
        if args[:2] == ["pr", "merge"]:
            self.sent.append(list(args))
            if self.before is not None:
                before, self.before = self.before, None
                before()
        return self.transport.run(args)


def test_a_lost_merge_call_is_retried_by_the_next_run_under_one_intent(ledger_rig):
    r = ledger_rig
    key = reviewed(r)

    def lost():
        raise Refusal("gh_timeout", "gh exceeded its deadline")

    r.repo.merged_first = [OPEN]
    hook = MergeCallHook(r.fake.transport(), lost)
    first = r.run(gh=hook)
    (sent,) = hook.sent
    lost_nonce = sent[-1].rsplit(" ", 1)[-1]
    assert HEX64.fullmatch(lost_nonce)
    assert (first.code, first.reason) == (4, "merge_unconfirmed"), first.err
    assert_exit4(r, first, lost_nonce)
    assert r.port.merge_state(ITEM, key) == "started"
    assert r.merge_calls() == []
    second = r.run()
    assert second.code == 0, second.err
    assert r.merge_calls() == [r.repo.merge_call]
    (new_nonce,) = r.fake.nonces()
    assert new_nonce != lost_nonce
    assert merge_records(r) == ["review.merge-intent", "review.merge-done"]


def test_a_manual_merge_between_the_resume_and_the_call_is_not_the_gates(ledger_rig):
    r = ledger_rig
    key = reviewed(r)
    r.port.write_intent(ITEM, key)
    r.repo.merged_first = [OPEN]
    r.repo.merged = merged_with(f"Add a widget (#7)\n\n{r.repo.old_line}")
    r.repo.merge_answer = {"stdout": "", "stderr": "already merged\n", "exit": 1}
    result = r.run()
    (nonce,) = r.fake.nonces()
    assert_exit4(r, result, nonce)
    assert "; merge_not_by_gate: " in result.err
    assert r.port.merge_state(ITEM, key) == "started"
    assert merge_records(r) == ["review.merge-intent"]


def test_two_runs_retrying_one_head_only_the_run_whose_call_merged_is_done(ledger_rig):
    from ledger import open_ledger
    r = ledger_rig
    key = reviewed(r)
    r.port.write_intent(ITEM, key)
    r.repo.merged_first = [OPEN, OPEN]
    # GitHub merges with the first call it gets, which is the inner run's: the outer run's call is the second.
    r.repo.merged = merged_with(f"Add a widget (#7)\n\n{r.repo.old_line} <NONCE:1>")
    other = []
    hook = MergeCallHook(r.fake.transport(), lambda: other.append(r.run()))
    outer = r.run(gh=hook)
    (inner,) = other
    inner_nonce, outer_nonce = r.fake.nonces()
    assert inner.code == 0, inner.err
    assert_exit4(r, outer, outer_nonce)
    assert "; merge_not_by_gate: " in outer.err
    assert inner_nonce not in outer.err
    assert len(r.merge_calls()) == 2
    assert merge_records(r) == ["review.merge-intent", "review.merge-done"]
    assert r.port.merge_state(ITEM, key) == "finished"
    with open_ledger(r.db, create=False) as lg:
        assert lg.item(ITEM)["status"] == "closed"
    third = r.run()
    assert (third.code, third.reason) == (2, "merge_already_finished"), third.err
    assert len(r.merge_calls()) == 2


# ---- the host's review decision -------------------------------------------

REFUSED_BY_HOST = "the base branch requires a review"


class ReviewGh:
    """The fake gh with the review read counted, watched and, for an answer no route can give, answered here."""

    def __init__(self, r, answer=None, watch=None):
        self.transport = r.fake.transport()
        self.argv = r.repo.graphql_argv(REVIEW_QUERY)
        self.answer = answer
        self.watch = watch
        self.asked = 0

    def run(self, args):
        if args == self.argv:
            self.asked += 1
            if self.watch is not None:
                self.watch()
            if isinstance(self.answer, Refusal):
                raise self.answer
            if isinstance(self.answer, bytes):
                return GhResult(0, self.answer, b"")
        return self.transport.run(args)


def decided(value):
    """An answer carrying ``value`` as the decision, at the pull request's head."""
    return lambda repo: repo.review_answer(value)


def without_the_field(repo):
    return ok({"data": {"repository": {"pullRequest": {"headRefOid": repo.head}}}})


def null_beside_errors(repo):
    return ok({
        "data": {"repository": {"pullRequest": {"headRefOid": repo.head, "reviewDecision": None}}},
        "errors": [{"message": "reviewDecision could not be read"}],
    })


# Each input state: what the review read answers, and how the refusal starts (None when the merge goes on).
REVIEWS = {
    "null": (decided(None), None),
    "approved": (decided("APPROVED"), None),
    "review-required": (decided("REVIEW_REQUIRED"), "host_review_missing: REVIEW_REQUIRED\n"),
    "changes-requested": (decided("CHANGES_REQUESTED"), "host_review_missing: CHANGES_REQUESTED\n"),
    "unknown-word": (decided("COMMENTED"), "host_review_unreadable: "),
    "wrong-case": (decided("approved"), "host_review_unreadable: "),
    "empty-string": (decided(""), "host_review_unreadable: "),
    "false": (decided(False), "host_review_unreadable: "),
    "zero": (decided(0), "host_review_unreadable: "),
    "empty-list": (decided([]), "host_review_unreadable: "),
    "empty-object": (decided({}), "host_review_unreadable: "),
    "true": (decided(True), "host_review_unreadable: "),
    "number": (decided(7), "host_review_unreadable: "),
    "approved-in-a-list": (decided(["APPROVED"]), "host_review_unreadable: "),
    "field-missing": (without_the_field, "host_review_unreadable: "),
    "null-beside-errors": (null_beside_errors, "host_review_unreadable: "),
    "repository-null": (lambda repo: ok({"data": {"repository": None}}), "host_review_unreadable: "),
    "pull-request-null": (lambda repo: ok({"data": {"repository": {"pullRequest": None}}}),
                          "host_review_unreadable: "),
    "document-a-list": (lambda repo: ok([]), "host_review_unreadable: "),
    "gh-failed": (lambda repo: fail(), "host_review_unreadable: "),
    "stdout-empty": (lambda repo: ok(""), "host_review_unreadable: "),
    "not-json": (lambda repo: ok("not json"), "host_review_unreadable: "),
    "not-utf-8": (lambda repo: b"\xff\xfe", "host_review_unreadable: "),
    "timeout": (lambda repo: Refusal("gh_timeout", "gh exceeded its deadline"), "gh_timeout: "),
    "cannot-start": (lambda repo: Refusal("gh_unavailable", "gh could not start"), "gh_unavailable: "),
    "another-head": (lambda repo: repo.review_answer("APPROVED", head=oid("other")), "head_mismatch: "),
}
# One of each kind of input, for the actions that must not read the decision at all.
ONE_OF_EACH = (
    "null", "approved", "review-required", "changes-requested", "unknown-word", "wrong-case", "empty-string",
    "true", "field-missing", "null-beside-errors", "repository-null", "gh-failed", "not-json", "timeout",
    "cannot-start", "another-head",
)


def review_gh(r, name, watch=None):
    answer = REVIEWS[name][0](r.repo)
    if isinstance(answer, dict):
        r.repo.reviews = [answer]
        answer = None
    return ReviewGh(r, answer, watch)


@pytest.fixture(params=["first", "retry"])
def action(rig, request):
    """The two ways a run reaches the merge call: no intent yet, or a started one on an open pull request."""
    if request.param == "retry":
        rig.port.state = "started"
        rig.repo.merged_first = [OPEN]
    return request.param


def assert_stops_before_the_call(rig, result):
    assert (result.code, result.out) == (2, ""), result.err
    assert result.err.count("\n") == 1 and "attempt=" not in result.err, result.err
    assert rig.merge_calls() == []
    assert not {"write_intent", "resume_intent"} & set(rig.port.names())
    assert_nothing_finished(rig)


def test_the_review_read_asks_for_the_head_and_the_decision():
    assert REVIEW_QUERY == (
        "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
        "{pullRequest(number:$number){headRefOid reviewDecision}}}"
    )


@pytest.mark.parametrize("name", [name for name, (_, refusal) in REVIEWS.items() if refusal is None])
def test_no_decision_or_an_approval_merges(rig, action, name):
    gh = review_gh(rig, name)
    result = rig.run(gh=gh)
    assert result.code == 0, result.err
    assert gh.asked == 1
    assert rig.merge_calls() == [rig.repo.merge_call]
    assert rig.port.names().count("resume_intent") == (action == "retry")
    assert rig.port.names().count("write_intent") == (action == "first")
    assert "write_finished" in rig.port.names()


@pytest.mark.parametrize("name", [name for name, (_, refusal) in REVIEWS.items() if refusal is not None])
def test_any_other_answer_stops_before_the_intent_the_resume_and_the_call(rig, action, name):
    gh = review_gh(rig, name)
    result = rig.run(gh=gh)
    assert result.err.startswith(REVIEWS[name][1]), result.err
    assert gh.asked == 1
    assert_stops_before_the_call(rig, result)


def test_an_unknown_decision_is_shown_cut_to_100_characters(rig):
    rig.repo.reviews = [rig.repo.review_answer("X" * 5000)]
    result = rig.run()
    assert result.err == "host_review_unreadable: reviewDecision is '" + "X" * 99 + "\n"
    assert_stops_before_the_call(rig, result)


@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_a_finished_key_refuses_without_the_review_read(rig, name):
    rig.port.state = "finished"
    gh = review_gh(rig, name)
    result = rig.run(gh=gh)
    assert result.reason == "merge_already_finished", result.err
    assert gh.asked == 0
    assert_stops_before_the_call(rig, result)


@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_check_does_not_read_the_review_decision(rig, name):
    gh = review_gh(rig, name)
    rig.fake.set_routes(rig.repo.routes())
    out, err = io.StringIO(), io.StringIO()
    code = check(["check", *rig.repo.argv()[1:]], records=rig.port, gh=gh, store_check=rig.store.check,
                 out=out, err=err)
    assert (code, err.getvalue()) == (0, "")
    assert out.getvalue() == f"would-merge {rig.repo.url} head={rig.repo.head}\n"
    assert gh.asked == 0


@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_admit_does_not_read_the_review_decision(rig, name):
    gh = review_gh(rig, name)
    rig.fake.set_routes(rig.repo.routes())
    err = io.StringIO()
    answer = admit(["check", *rig.repo.argv()[1:]], records=rig.port, gh=gh, store_check=rig.store.check, err=err)
    assert isinstance(answer, Admission), err.getvalue()
    assert gh.asked == 0


@pytest.mark.parametrize("state,reason", [
    ("finished", None), ("started", "merge_not_by_gate"), ("absent", "merge_intent_missing"),
])
@pytest.mark.parametrize("name", ONE_OF_EACH)
def test_recover_does_not_read_the_review_decision(rig, name, state, reason):
    rig.port.state = state
    gh = review_gh(rig, name)
    result = recover(rig, gh=gh)
    assert gh.asked == 0
    if reason is None:
        assert result.code == 0, result.err
        assert rig.port.names()[-1] == "close_items"
    else:
        assert (result.code, result.reason) == (2, reason), result.err
        assert_nothing_finished(rig)


def test_the_review_is_read_after_the_key_state_and_before_the_intent_or_the_resume(rig, action):
    seen = []

    def watch():
        merged_reads = rig.fake.raw_calls().count(rig.repo.graphql_argv(MERGED_QUERY))
        seen.append((rig.port.names(), merged_reads))

    result = rig.run(gh=review_gh(rig, "null", watch))
    assert result.code == 0, result.err
    ((names, merged_reads),) = seen
    assert names[-1] == "merge_state"
    assert merged_reads == (action == "retry"), "a retry reads the merged state first"
    assert rig.port.names()[len(names)] == ("resume_intent" if action == "retry" else "write_intent")


@pytest.mark.parametrize("merged,reason", [
    pytest.param(merged_with("Add a widget (#7)\n\nMerged by hand"), "merge_not_by_gate", id="merged"),
    pytest.param({**OPEN, "state": "CLOSED"}, "merge_intent_unreconciled", id="closed"),
])
def test_a_started_key_that_is_not_open_refuses_before_the_review_read(rig, merged, reason):
    rig.port.state = "started"
    rig.repo.merged = merged
    gh = review_gh(rig, "review-required")
    result, _ = drive_gate(rig, gh=gh)
    assert result.reason == reason, result.err
    assert gh.asked == 0
    assert_stops_before_the_call(rig, result)


def test_the_intent_the_resume_and_the_call_each_have_one_site_after_the_review_read():
    package = Path(review_gate.__file__).parent
    trees = {path.name: ast.parse(path.read_text(encoding="utf-8")) for path in sorted(package.rglob("*.py"))}
    (stage,) = [node for node in ast.walk(trees["merge.py"])
                if isinstance(node, ast.FunctionDef) and node.name == "stage_merge"]
    lines = {}
    for name in ("host_review_gate", "write_intent", "resume_intent", "merge_argv"):
        sites = [(file, node.lineno) for file, tree in trees.items() for node in calls_named(tree, name)]
        assert [file for file, _ in sites] == ["merge.py"], f"{name}: {sites}"
        lines[name] = sites[0][1]
        assert stage.lineno < lines[name] <= stage.end_lineno, name
    assert lines.pop("host_review_gate") < min(lines.values()), "the review is read before all three"
    spelled = [
        (file, node.lineno) for file, tree in trees.items() for node in ast.walk(tree)
        if isinstance(node, (ast.List, ast.Tuple))
        and [getattr(item, "value", None) for item in node.elts[:2]] == ["pr", "merge"]
    ]
    assert [file for file, _ in spelled] == ["merge.py"], f"only merge_argv spells the merge call: {spelled}"


# ---- what gh said about a refused call ------------------------------------

class CallSays:
    """The fake gh, with the merge call's stderr replaced by the bytes ``say`` makes from its arguments."""

    def __init__(self, r, say):
        self.transport = r.fake.transport()
        self.say = say

    def run(self, args):
        result = self.transport.run(args)
        return result._replace(stderr=self.say(args)) if args[:2] == ["pr", "merge"] else result


def refused_call(rig, say, *, merged=OPEN, exit_code=1):
    """One run whose merge call exits ``exit_code``, writes ``say`` and leaves GitHub reading ``merged``."""
    rig.repo.merged = merged
    rig.repo.merge_answer = {"stdout": "", "exit": exit_code}
    result = rig.run(gh=CallSays(rig, say if callable(say) else lambda args: say))
    assert rig.merge_calls() == [rig.repo.merge_call]
    return result


def shown(result):
    """The text of the line's gh_said field, which stands right before the attempt hash."""
    field = re.search(r' gh_said=("(?:[^"\\]|\\.)*") attempt=[0-9a-f]{64}\n\Z', result.err)
    assert field, result.err
    return json.loads(field.group(1))


def test_a_refused_call_says_why_before_the_attempt_hash(rig, action):
    result = refused_call(rig, REFUSED_BY_HOST.encode() + b"\n")
    (nonce,) = rig.nonces()
    assert_exit4(rig, result, nonce)
    assert result.err == (
        f"merge_unconfirmed: gh pr merge exited 1; GitHub reads state='OPEN' head='{rig.repo.head}' "
        f'gh_said="{REFUSED_BY_HOST}" attempt={attempt(key_of(rig), nonce)}\n'
    )
    assert_nothing_finished(rig)


@pytest.mark.parametrize("stderr,text", [
    pytest.param(b"first line\nsecond line\n", "first line", id="two-lines"),
    pytest.param(b"\n  \t\r\nthe reason\n", "the reason", id="blank-lines-first"),
    pytest.param("a\x1b[31mb\rc\x00d\u2028e\u202ef\n".encode("utf-8"), "a?[31mb?c?d?e?f", id="controls"),
    pytest.param(b"bad \xff\xfe bytes\n", "bad ?? bytes", id="not-utf-8"),
    pytest.param(b"x" * 5000, "x" * 200, id="long"),
    pytest.param(b'"no" \\ attempt=' + b"0" * 64 + b"\n", '"no" \\ attempt=' + "0" * 64, id="poses-as-the-attempt"),
])
def test_the_first_line_that_is_not_blank_is_shown_as_printable_ascii(rig, action, stderr, text):
    result = refused_call(rig, stderr)
    assert_exit4(rig, result, rig.nonces()[0])
    assert shown(result) == text


@pytest.mark.parametrize("stderr", [b"", b"\n \t\n"], ids=["empty", "blank"])
def test_a_refused_call_that_says_nothing_adds_no_field(rig, action, stderr):
    result = refused_call(rig, stderr)
    assert_exit4(rig, result, rig.nonces()[0])
    assert "gh_said" not in result.err


@pytest.mark.parametrize("say", [
    pytest.param(lambda args: " ".join(args).encode() + b"\n", id="first-line"),
    pytest.param(lambda args: b"refused\n" + " ".join(args).encode() + b"\n", id="later-line"),
    pytest.param(lambda args: b"x" * 180 + args[-1].rsplit(" ", 1)[-1].encode(), id="across-the-cut"),
])
def test_text_that_carries_the_nonce_is_withheld(rig, action, say):
    result = refused_call(rig, say)
    (nonce,) = rig.nonces()
    assert_exit4(rig, result, nonce)
    assert " gh_said=withheld attempt=" in result.err
    pieces = [nonce[start:start + 8] for start in range(len(nonce) - 7)]
    assert not [piece for piece in pieces if piece in result.err], "no part of the nonce is shown"


@pytest.mark.parametrize("merged,exit_code", [
    pytest.param(OPEN, 0, id="exit-0-still-open"),
    pytest.param({**OPEN, "state": "CLOSED"}, 1, id="closed"),
    pytest.param({**OPEN, "headRefOid": oid("other")}, 1, id="another-head"),
    pytest.param(merged_with("Add a widget (#7)\n\nMerged by hand"), 1, id="merged-by-hand"),
])
def test_no_other_exit_4_line_carries_what_gh_said(rig, action, merged, exit_code):
    result = refused_call(rig, REFUSED_BY_HOST.encode(), merged=merged, exit_code=exit_code)
    assert_exit4(rig, result, rig.nonces()[0])
    assert "gh_said" not in result.err and REFUSED_BY_HOST not in result.err
    assert ("; merge_not_by_gate: " in result.err) == (merged["state"] == "MERGED")


def test_a_failed_read_after_a_refused_call_does_not_carry_what_gh_said(rig, action):
    before = [rig.repo.merged_answer(OPEN)] if action == "retry" else []
    rig.repo.extra[route(rig.repo.graphql_argv(MERGED_QUERY))] = [*before, fail()]
    result = refused_call(rig, REFUSED_BY_HOST.encode())
    assert_exit4(rig, result, rig.nonces()[0])
    assert "gh_said" not in result.err and REFUSED_BY_HOST not in result.err


def test_what_gh_said_does_not_undo_a_confirmed_merge(rig, action):
    result = refused_call(rig, REFUSED_BY_HOST.encode(), merged=rig.repo.merged)
    assert (result.code, result.err) == (0, "")
    assert "write_finished" in rig.port.names()


# ---- the review decision over the real ledger -----------------------------

def test_a_missing_review_writes_no_intent_and_a_hand_merge_after_it_leaves_no_started_key(ledger_rig):
    r = ledger_rig
    key = reviewed(r)
    r.repo.reviews = [r.repo.review_answer("REVIEW_REQUIRED")]
    result = r.run()
    assert (result.code, result.err) == (2, "host_review_missing: REVIEW_REQUIRED\n")
    assert merge_records(r) == [] and r.merge_calls() == []
    assert r.port.merge_state(ITEM, key) == "absent"
    r.repo.merged = merged_with("Add a widget (#7)\n\nMerged by hand")
    after = r.run(recovery=True)
    assert (after.code, after.reason) == (2, "merge_intent_missing"), after.err
    assert merge_records(r) == []


def test_a_missing_review_on_a_retry_leaves_the_one_intent_started(ledger_rig):
    r = ledger_rig
    key = reviewed(r)
    r.port.write_intent(ITEM, key)
    r.repo.merged_first = [OPEN]
    r.repo.reviews = [r.repo.review_answer("REVIEW_REQUIRED")]
    result = r.run()
    assert (result.code, result.err) == (2, "host_review_missing: REVIEW_REQUIRED\n")
    assert merge_records(r) == ["review.merge-intent"] and r.merge_calls() == []
    assert r.port.merge_state(ITEM, key) == "started"


def test_an_approval_lost_after_the_read_is_refused_by_the_host_then_by_the_next_run_until_it_is_back(ledger_rig):
    r = ledger_rig
    key = reviewed(r)
    # The fake gh answers in order across runs: each run reads the decision once.
    r.repo.reviews = [r.repo.review_answer(value) for value in (None, "REVIEW_REQUIRED", "APPROVED")]
    # Run 1 reads OPEN after its call; runs 2 and 3 read OPEN before theirs.
    r.repo.merged_first = [OPEN, OPEN, OPEN]
    r.repo.merge_answer = {"stdout": "", "stderr": REFUSED_BY_HOST + "\n", "exit": 1}
    first = r.run()
    assert_exit4(r, first, r.fake.nonces()[0])
    assert shown(first) == REFUSED_BY_HOST
    assert r.port.merge_state(ITEM, key) == "started"
    second = r.run()
    assert (second.code, second.err) == (2, "host_review_missing: REVIEW_REQUIRED\n")
    assert r.port.merge_state(ITEM, key) == "started"
    assert len(r.merge_calls()) == 1
    r.repo.merge_answer = {"stdout": "", "exit": 0}
    third = r.run()
    assert third.code == 0, third.err
    one, two = r.fake.nonces()
    assert one != two
    assert merge_records(r) == ["review.merge-intent", "review.merge-done"]
