"""Stage 11: write-ahead, then the head-pinned merge call, then the finished record.

The write-ahead key is ``merge:<owner>/<repo>#<N>:<head>`` on the item
stage 3 resolved. The merge call is ``gh pr merge <URL> --squash
--match-head-commit <the argument sha> --body "Review-Gate-Merge: <key>"``,
with no subject. Whatever it exits, GitHub is read again.

The gate's merge. Only a read showing the pull request MERGED, at the pinned
head, with a merge commit whose first body line (the line after the message's
first blank line) is exactly ``Review-Gate-Merge: <key>`` counts. Then the
finished record (key, pull request and head) is written; the merge commit
remains on GitHub and stdout. Only then are the ``--items`` closed. One stdout
line, ``merged <URL> head=<sha> merge_commit=<oid>``, and exit 0. A read
showing it MERGED at the head without that line is ``merge_not_by_gate`` and
is never recorded as finished.

The key's state, read through the records port, is one of:

- ``absent``: the intent is written first; a failed intent write refuses
  and no merge call is made. Then the call.
- ``started``: an earlier run wrote the intent. GitHub is read first. The
  gate's merge writes the finished record, with no merge call. The call is
  retried only when the read shows ``state`` OPEN, ``merged`` false, the
  pinned head and no merge commit: the port's ``resume_intent`` is asked,
  its refusal meaning no call, then the call. Anything else makes no call and
  refuses ``merge_intent_unreconciled`` (``merge_not_by_gate`` when merged
  without the line, ``merge_unconfirmed`` when GitHub cannot be read).
- ``finished``: refuses ``merge_already_finished``.

A run makes at most one merge call; a retry is a later run, which passes
stages 1 to 10 again first.

Exit 4 means a merge call was made and its outcome is not confirmed in the
records (``merge_unconfirmed``, ``merge_finish_unrecorded``); exit 0 means
merged and recorded.
"""
from __future__ import annotations

from .github import OID, merged_state
from .records import MERGE_STATES, merge_key, port_call
from .refusal import Refusal, refuse

MERGED = 0
UNCONFIRMED = 4


def gate_line(key: str) -> str:
    """The squash body of the merge call; a merge commit without it first in its body is not the gate's."""
    return f"Review-Gate-Merge: {key}"


def merge_argv(url: str, sha: str, key: str) -> list:
    return ["pr", "merge", url, "--squash", "--match-head-commit", sha, "--body", gate_line(key)]


def _first_body_line(message) -> str | None:
    """The line after the first blank line of a commit message, else None."""
    if not isinstance(message, str):
        return None
    lines = message.split("\n")
    if "" not in lines:
        return None
    after = lines.index("") + 1
    return lines[after] if after < len(lines) else None


def _merged_at(read: dict, sha: str, key: str) -> str | None:
    """The merge commit of the gate's merge of ``key`` at ``sha``.

    None when the read does not show the pull request MERGED at ``sha`` with a
    merge commit. A read that does, without the gate's line, refuses
    ``merge_not_by_gate``.
    """
    commit = read.get("mergeCommit")
    if not (
        read.get("state") == "MERGED"
        and read.get("merged") is True
        and read.get("headRefOid") == sha
        and isinstance(commit, str)
        and OID.fullmatch(commit) is not None
    ):
        return None
    if _first_body_line(read.get("message")) != gate_line(key):
        refuse(
            "merge_not_by_gate",
            f"GitHub reads the pull request MERGED at {sha} as {commit}, whose first body line is not "
            f"'{gate_line(key)}'; it is not recorded as finished",
        )
    return commit


def _clean_open(read: dict, sha: str) -> bool:
    """Whether the read shows, on every field, that ``sha`` is still open and unmerged."""
    return (
        read.get("state") == "OPEN"
        and read.get("merged") is False
        and read.get("headRefOid") == sha
        and read.get("mergeCommit") is None
    )


def _finish(gate, key: str, commit: str) -> int:
    args = gate.args
    try:
        gate.records.write_finished(gate.item, key, commit)
    except Exception as exc:  # the merge stands; the record does not
        detail = exc.line() if isinstance(exc, Refusal) else type(exc).__name__
        gate.err.write(
            f"merge_finish_unrecorded: {args.url} merged at {commit} but the finished record was not written ({detail})\n"
        )
        return UNCONFIRMED
    try:
        gate.records.close_items(args.items, args.url, args.sha)
    except Exception as exc:  # a closure failure never changes the merge's outcome
        detail = exc.line() if isinstance(exc, Refusal) else type(exc).__name__
        gate.err.write(f"items_close_failed: {', '.join(args.items)} ({detail})\n")
    gate.out.write(f"merged {args.url} head={args.sha} merge_commit={commit}\n")
    return MERGED


def stage_merge(gate) -> int:
    args = gate.args
    pr = args.pr
    key = merge_key(pr.slug, pr.number, args.sha)
    state = port_call(gate.records, "merge_state", gate.item, key)
    if state not in MERGE_STATES:
        refuse("records_answer_invalid", f"the write-ahead state of {key} is {state!r}")
    if state == "finished":
        refuse("merge_already_finished", f"{key} is recorded as finished")
    if state == "started":
        read = merged_state(gate.gh, pr)
        commit = _merged_at(read, args.sha, key)
        if commit is not None:
            return _finish(gate, key, commit)
        if not _clean_open(read, args.sha):
            refuse(
                "merge_intent_unreconciled",
                f"an earlier run wrote the intent {key} and GitHub reads state={read.get('state')!r} "
                f"merged={read.get('merged')!r} head={read.get('headRefOid')!r} "
                f"merge_commit={read.get('mergeCommit')!r}; no merge call is made",
            )
        port_call(gate.records, "resume_intent", gate.item, key)
    else:
        try:
            gate.records.write_intent(gate.item, key)
        except Refusal:
            raise
        except Exception as exc:
            refuse("merge_intent_unwritten", f"{key}: {type(exc).__name__}")
    gate.merge_called = True
    result = gate.gh.run(merge_argv(args.url, args.sha, key))
    try:
        read = merged_state(gate.gh, pr)
        commit = _merged_at(read, args.sha, key)
    except Refusal as refusal:
        gate.err.write(f"merge_unconfirmed: gh pr merge exited {result.returncode}; {refusal.line()}\n")
        return UNCONFIRMED
    if commit is None:
        gate.err.write(
            f"merge_unconfirmed: gh pr merge exited {result.returncode}; GitHub reads state={read.get('state')!r} "
            f"head={read.get('headRefOid')!r}\n"
        )
        return UNCONFIRMED
    return _finish(gate, key, commit)
