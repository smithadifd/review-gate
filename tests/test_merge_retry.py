"""Stage 11's retry and the gate's own squash line: when a call is made again, and which merge counts."""
from __future__ import annotations

import io

import pytest

from review_gate import recovery
from review_gate.gate import Gate
from review_gate.github import MERGED_QUERY
from review_gate.grammar import parse_merge_args
from review_gate.merge import stage_merge
from review_gate.records import merge_key
from review_gate.refusal import Refusal

from rig import ITEM, Result, fail, key as route, ok, oid

OPEN = {"state": "OPEN", "merged": False, "headRefOid": None, "mergeCommit": None}


def merged_with(message):
    return {"state": "MERGED", "merged": True, "headRefOid": None,
            "mergeCommit": {"oid": oid("merge"), "message": message}}


def drive(rig):
    """Stage 11 alone, so no earlier stage can refuse first."""
    rig.fake.set_routes(rig.repo.routes())
    out, err = io.StringIO(), io.StringIO()
    gate = Gate(args=parse_merge_args(rig.repo.argv()), records=rig.port, gh=rig.fake.transport(),
                store_check=rig.store.check, out=out, err=err, item=ITEM)
    try:
        code = stage_merge(gate)
    except Refusal as refusal:
        return Result(2, out.getvalue(), err.getvalue() + refusal.line() + "\n")
    return Result(code, out.getvalue(), err.getvalue())


def recover(rig):
    rig.fake.set_routes(rig.repo.routes())
    argv = rig.repo.argv()
    argv[0] = "recover"
    out, err = io.StringIO(), io.StringIO()
    code = recovery.run(argv, records=rig.port, gh=rig.fake.transport(), store_check=rig.store.check,
                        out=out, err=err)
    return Result(code, out.getvalue(), err.getvalue())


def assert_nothing_finished(rig):
    assert "write_finished" not in rig.port.names()
    assert "close_items" not in rig.port.names()


# ---- the retry ------------------------------------------------------------

def test_a_started_intent_on_an_unmerged_read_asks_resume_then_calls_once_and_finishes(rig):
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
    key = merge_key("octo/widget", 7, rig.repo.head)
    assert rig.port.calls[-4:-2] == [("merge_state", ITEM, key), ("resume_intent", ITEM, key)]
    assert rig.port.names()[-2:] == ["write_finished", "close_items"]
    assert "write_intent" not in rig.port.names()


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


def test_recover_on_an_unmerged_read_makes_no_call(rig):
    rig.port.state = "started"
    rig.repo.merged = OPEN
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_intent_unreconciled"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


# ---- the gate's own line --------------------------------------------------

def test_the_merged_read_asks_for_the_merge_commit_message():
    assert MERGED_QUERY == (
        "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
        "{pullRequest(number:$number){state merged headRefOid mergeCommit{oid message}}}}"
    )


# Each takes the gate's exact line and returns a merge commit message that must not count.
NOT_THE_GATES = {
    "null": lambda line: None,
    "empty": lambda line: "",
    "no-body": lambda line: "Add a widget (#7)",
    "another-head": lambda line: f"Add a widget (#7)\n\n{line[:-40]}{oid('other')}",
    "another-pr": lambda line: "Add a widget (#7)\n\n" + line.replace("#7:", "#8:"),
    "subject-only": lambda line: f"{line}\n\nSome other body",
    "second-in-body": lambda line: f"Add a widget (#7)\n\nFirst line\n{line}",
    "second-paragraph": lambda line: f"Add a widget (#7)\n\nFirst line\n\n{line}",
    "extra-text": lambda line: f"Add a widget (#7)\n\n{line} and more",
    "trailing-space": lambda line: f"Add a widget (#7)\n\n{line} ",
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


def test_a_started_intent_never_finishes_a_merge_without_the_line(rig, foreign):
    rig.port.state = "started"
    rig.repo.merged = foreign
    result = drive(rig)
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert rig.merge_calls() == []
    assert "resume_intent" not in rig.port.names()
    assert_nothing_finished(rig)


@pytest.mark.parametrize("state", ["absent", "started"])
def test_after_a_call_a_merge_without_the_line_is_unconfirmed(rig, foreign, state):
    rig.port.state = state
    rig.repo.merged_first = [OPEN] if state == "started" else []
    rig.repo.merged = foreign
    result = rig.run()
    assert (result.code, result.reason) == (4, "merge_unconfirmed"), result.err
    assert "; merge_not_by_gate: " in result.err
    assert result.out == ""
    assert rig.merge_calls() == [rig.repo.merge_call]
    assert_nothing_finished(rig)


@pytest.mark.parametrize("state", ["started", "finished"])
def test_recover_refuses_a_merge_without_the_line(rig, foreign, state):
    rig.port.state = state
    rig.repo.merged = foreign
    result = recover(rig)
    assert (result.code, result.reason) == (2, "merge_not_by_gate"), result.err
    assert rig.merge_calls() == []
    assert_nothing_finished(rig)


@pytest.mark.parametrize("tail", ["", "\n", "\n\nCo-authored-by: A <a@example.com>", "\nmore body"],
                         ids=["bare", "newline", "trailer", "second-line"])
def test_the_line_first_in_the_body_is_the_gates_merge(rig, tail):
    rig.port.state = "started"
    rig.repo.merged = merged_with(f"Add a widget (#7)\n\n{rig.repo.gate_line}{tail}")
    result = drive(rig)
    assert result.code == 0, result.err
    assert rig.merge_calls() == []
    key = merge_key("octo/widget", 7, rig.repo.head)
    assert ("write_finished", ITEM, key, oid("merge")) in rig.port.calls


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


class MergeCallHook:
    """The fake gh transport, with ``before`` run ahead of the first merge call."""

    def __init__(self, transport, before):
        self.transport = transport
        self.before = before

    def run(self, args):
        if args[:2] == ["pr", "merge"] and self.before is not None:
            before, self.before = self.before, None
            before()
        return self.transport.run(args)


def test_a_lost_merge_call_is_retried_by_the_next_run_under_one_intent(ledger_rig):
    r = ledger_rig
    key = reviewed(r)

    def lost():
        raise Refusal("gh_timeout", "gh exceeded its deadline")

    r.repo.merged_first = [OPEN]
    first = r.run(gh=MergeCallHook(r.fake.transport(), lost))
    assert (first.code, first.reason) == (4, "merge_unconfirmed"), first.err
    assert r.port.merge_state(ITEM, key) == "started"
    assert r.merge_calls() == []
    second = r.run()
    assert second.code == 0, second.err
    assert r.merge_calls() == [r.repo.merge_call]
    assert merge_records(r) == ["review.merge-intent", "review.merge-done"]


def test_two_runs_retrying_one_head_both_succeed_with_one_done_record(ledger_rig):
    from ledger import open_ledger
    r = ledger_rig
    key = reviewed(r)
    r.port.write_intent(ITEM, key)
    r.repo.merged_first = [OPEN, OPEN]
    other = []
    first = r.run(gh=MergeCallHook(r.fake.transport(), lambda: other.append(r.run())))
    (second,) = other
    assert second.code == 0, second.err
    assert first.code == 0, first.err
    assert len(r.merge_calls()) == 2
    assert merge_records(r) == ["review.merge-intent", "review.merge-done"]
    assert r.port.merge_state(ITEM, key) == "finished"
    with open_ledger(r.db, create=False) as lg:
        assert lg.item(ITEM)["status"] == "closed"
