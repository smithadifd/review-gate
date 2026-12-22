"""Stage 11: write-ahead, then the head-pinned merge call, then the finished record.

The write-ahead key is ``merge:<owner>/<repo>#<N>:<head>`` on the item
stage 3 resolved. The merge call is ``gh pr merge <URL> --squash
--match-head-commit <the argument sha> --body "Review-Gate-Merge: <key>
<nonce>"``, with no subject. The nonce is 64 lowercase hex characters (256
bits) made by this run right before the call; it lives only in this process
and in that one argument, and is never written to the records, stdout, stderr
or a log. Whatever the call exits, GitHub is read again.

The gate's merge. Only the run that made the call, and only a read showing
the pull request MERGED at the pinned head, with a merge commit whose first
body line (the line after the message's first blank line) is exactly
``Review-Gate-Merge: <key> <this run's nonce>``, counts. Then the finished
record (key, pull request and head) is written; the merge commit remains on
GitHub and stdout. Only then are the ``--items`` closed. One stdout line,
``merged <URL> head=<sha> merge_commit=<oid>``, and exit 0. A read showing it
MERGED at the head without that line is ``merge_not_by_gate`` and is never
recorded as finished.

The key's state, read through the records port, is one of:

- ``absent``: the host's review decision is read, then the intent is
  written; a failed intent write refuses and no merge call is made. Then the
  nonce, then the call.
- ``started``: an earlier run wrote the intent. GitHub is read first. A read
  showing the pull request MERGED at the head refuses ``merge_not_by_gate``
  with no call: no run finishes a started intent from a merged read, because
  only the run that made a call holds its nonce. The call is retried only when
  the read shows ``state`` OPEN, ``merged`` false, the pinned head and no
  merge commit: the host's review decision is read, then the port's
  ``resume_intent`` is asked, its refusal meaning no call, then a new nonce
  and the call. Anything else makes no call and refuses
  ``merge_intent_unreconciled`` (``merge_unconfirmed`` when GitHub cannot be
  read).
- ``finished``: refuses ``merge_already_finished``.

The review decision is read once, at one place for both states
(``github.host_review_gate``). Unless GitHub answers null or ``APPROVED`` at
the pinned head the run refuses with no intent, no resume, no nonce and no
call, and the key's state stays as it was.

A run makes at most one merge call; a retry is a later run, which passes
stages 1 to 10 again first. A nonce that cannot be generated refuses
``merge_nonce_unavailable`` before any call.

Exit 4 means a merge call was made and its outcome is not confirmed in the
records (``merge_unconfirmed``, ``merge_finish_unrecorded``); every such line
ends with ``attempt=<sha256 of the key, a NUL and the nonce>``, which a person
can match to a merge commit's nonce and which the gate never reads back.
When the call exited non-zero and GitHub still reads the head open and
unmerged, the line also carries ``gh_said=``, the first line ``gh`` wrote to
stderr that is not blank. It is for people and decides nothing.
Exit 0 means merged and recorded.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets

from .github import OID, host_review_gate, merged_state
from .records import MERGE_STATES, merge_key, port_call
from .refusal import Refusal, refuse

MERGED = 0
UNCONFIRMED = 4

_NONCE = re.compile(r"[0-9a-f]{64}")
_GATE_LINE = re.compile(
    r"Review-Gate-Merge: (merge:[a-z0-9_.-]+/[a-z0-9_.-]+#[1-9][0-9]*:[0-9a-f]{40}) ([0-9a-f]{64})"
)
_NOT_PRINTABLE_ASCII = re.compile(r"[^\x20-\x7e]")
_SAID_CAP = 200


def gate_line(key: str, nonce: str) -> str:
    """The squash body of the merge call; a merge commit without this run's line first in its body is not the gate's."""
    return f"Review-Gate-Merge: {key} {nonce}"


def merge_argv(url: str, sha: str, key: str, nonce: str) -> list:
    return ["pr", "merge", url, "--squash", "--match-head-commit", sha, "--body", gate_line(key, nonce)]


def attempt_hash(key: str, nonce: str) -> str:
    """The evidence a person may check against a merge commit's nonce; never the nonce itself."""
    return hashlib.sha256(key.encode("utf-8") + b"\0" + nonce.encode("ascii")).hexdigest()


def _new_nonce(key: str) -> str:
    """A fresh 256-bit nonce, or the refusal ``merge_nonce_unavailable`` (no call has been made)."""
    try:
        nonce = secrets.token_hex(32)
    except Exception as exc:
        refuse("merge_nonce_unavailable", f"{key}: {type(exc).__name__}")
    if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
        refuse("merge_nonce_unavailable", f"{key}: the generator did not return 64 lowercase hex characters")
    return nonce


def _first_body_line(message) -> str | None:
    """The line after the first blank line of a commit message, else None."""
    if not isinstance(message, str):
        return None
    lines = message.split("\n")
    if "" not in lines:
        return None
    after = lines.index("") + 1
    return lines[after] if after < len(lines) else None


def merged_at_head(read: dict, sha: str) -> str | None:
    """The merge commit when the read shows the pull request MERGED at ``sha``, else None.

    This says nothing about who merged it; only ``_own_commit`` confirms the gate's own merge.
    """
    commit = read.get("mergeCommit")
    if (
        read.get("state") == "MERGED"
        and read.get("merged") is True
        and read.get("headRefOid") == sha
        and isinstance(commit, str)
        and OID.fullmatch(commit) is not None
    ):
        return commit
    return None


def _confirms(message, key: str, nonce: str) -> bool:
    """Whether the message's first body line is exactly this run's line for ``key``."""
    line = _first_body_line(message)
    if line is None:
        return False
    parts = _GATE_LINE.fullmatch(line)
    if parts is None:
        return False
    return parts.group(1) == key and hmac.compare_digest(parts.group(2).encode("ascii"), nonce.encode("ascii"))


def _own_commit(read: dict, sha: str, key: str, nonce: str) -> str | None:
    """The merge commit of this run's own merge of ``key`` at ``sha``.

    None when the read does not show the pull request MERGED at ``sha`` with a
    merge commit. A read that does, without this run's line, refuses
    ``merge_not_by_gate``; the detail names neither the expected line nor the
    commit's, since either can carry the nonce.
    """
    commit = merged_at_head(read, sha)
    if commit is None:
        return None
    if not _confirms(read.get("message"), key, nonce):
        refuse(
            "merge_not_by_gate",
            f"GitHub reads the pull request MERGED at {sha} as {commit} for {key}, and that merge commit "
            "does not carry this run's attempt; it is not recorded as finished",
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


def _gh_said(stderr: bytes, nonce: str) -> str:
    """The exit-4 line's ``gh_said`` field, with its leading space, or "" when gh wrote no text.

    gh gets the nonce in its arguments and could echo them, so text that
    carries it anywhere is withheld whole. That test comes before the cut,
    which could otherwise leave part of a nonce behind.
    """
    text = stderr.decode("utf-8", "replace")
    if nonce in text:
        return " gh_said=withheld"
    for line in text.split("\n"):
        if line.strip():
            return f" gh_said={json.dumps(_NOT_PRINTABLE_ASCII.sub('?', line)[:_SAID_CAP])}"
    return ""


def _finish(gate, key: str, commit: str) -> int:
    args = gate.args
    try:
        gate.records.write_finished(gate.item, key, commit)
    except Exception as exc:  # the merge stands; the record does not
        detail = exc.line() if isinstance(exc, Refusal) else type(exc).__name__
        gate.err.write(
            f"merge_finish_unrecorded: {args.url} merged at {commit} but the finished record was not written "
            f"({detail}) attempt={gate.attempt}\n"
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
        commit = merged_at_head(read, args.sha)
        if commit is not None:
            refuse(
                "merge_not_by_gate",
                f"{key} is started and GitHub reads the pull request MERGED at {args.sha} as {commit}; "
                "this run made no call, so it does not record that merge as finished",
            )
        if not _clean_open(read, args.sha):
            refuse(
                "merge_intent_unreconciled",
                f"an earlier run wrote the intent {key} and GitHub reads state={read.get('state')!r} "
                f"merged={read.get('merged')!r} head={read.get('headRefOid')!r} "
                f"merge_commit={read.get('mergeCommit')!r}; no merge call is made",
            )
    # The one review read, for a first attempt and a retry alike, before either touches the records.
    host_review_gate(gate.gh, pr, args.sha)
    if state == "started":
        port_call(gate.records, "resume_intent", gate.item, key)
    else:
        try:
            gate.records.write_intent(gate.item, key)
        except Refusal:
            raise
        except Exception as exc:
            refuse("merge_intent_unwritten", f"{key}: {type(exc).__name__}")
    nonce = _new_nonce(key)
    gate.attempt = attempt_hash(key, nonce)
    gate.merge_called = True
    result = gate.gh.run(merge_argv(args.url, args.sha, key, nonce))
    try:
        read = merged_state(gate.gh, pr)
        commit = _own_commit(read, args.sha, key, nonce)
    except Refusal as refusal:
        gate.err.write(
            f"merge_unconfirmed: gh pr merge exited {result.returncode}; {refusal.line()} attempt={gate.attempt}\n"
        )
        return UNCONFIRMED
    if commit is None:
        refused = result.returncode != 0 and _clean_open(read, args.sha)
        said = _gh_said(result.stderr, nonce) if refused else ""
        gate.err.write(
            f"merge_unconfirmed: gh pr merge exited {result.returncode}; GitHub reads state={read.get('state')!r} "
            f"head={read.get('headRefOid')!r}{said} attempt={gate.attempt}\n"
        )
        return UNCONFIRMED
    return _finish(gate, key, commit)
