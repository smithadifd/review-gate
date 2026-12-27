"""The complete file list of a pull request, also above GitHub's 300-file comparison cap.

GitHub lists at most 300 files for a comparison and does not say when it cut
the list. ``resolve_files`` is the only code that yields more than 299 files.
It returns ``(proof, lines, paths)``: the name of the proof, the list in the
``COMPARE_FILES_JQ`` line form (``[filename, previous_filename]``) and the
paths ``files_digest`` takes. There are two proofs:

- ``listing``: GitHub listed fewer than 300 files and their number equals
  changedFiles. No git process runs and nothing more is read.
- ``local-diff``: GitHub listed exactly 300. Both commit ids of the caller's
  state read are fetched by id into a temporary bare repository and diffed
  from their single merge base. The diff must parse whole, have changedFiles
  entries and hold each of the 300 listed entries with the same previous
  name. A last state read must then show the same base, head and changedFiles.

A list of more than 300 entries refuses, and nothing is tried after a proof
that failed. No argument can say that a list is complete. Above the cap a
file the caller's guard patterns match may not be deleted, nor renamed to a
path they do not match.

Refusals (one for a failed command names the step and the exit code, never
git's or gh's error text): ``changed_files_listing_over_cap``, ``changed_files_remote_refused``,
``changed_files_fetch_failed`` (any failing step before the diff),
``changed_files_fetch_mismatch``, ``changed_files_shallow``,
``changed_files_merge_base``, ``changed_files_diff_failed``,
``changed_files_diff_unparseable``, ``changed_files_count_mismatch``,
``changed_files_listing_mismatch``, ``changed_files_guard_removed_over_cap``,
``changed_files_moved_during_read`` and ``changed_files_timeout``. An absent
guard set refuses ``guard_set_missing``, a path outside the path grammar
``pr_files_unresolved``.

Git runs with the user's and the system's configuration, attributes, hooks,
templates and replace refs off, and may only use https. Its one remote is the
pull request's repository on github.com and its one credential source is
``gh auth git-credential``. Each git process leads its own process group, so
a stop reaches the transport and credential helpers too. SIGTERM, SIGINT and
SIGHUP are held while the temporary folder exists; when it is gone the
earlier handlers are restored and the signal is sent again. Handlers can only
be set on the main thread: on another one the function refuses.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from .gh import GhResult
from .github import (
    COMPARE_FILES_CAP, OID, compare_file_paths, entry_paths, file_entries, is_count, listed_count, read_state,
)
from .grammar import parse_pr_url
from .receipt_cells import guard_match, require_guard_patterns
from .refusal import Refusal, refuse

LISTING = "listing"
LOCAL_DIFF = "local-diff"
FETCH_SECONDS = 300
STEP_SECONDS = 120
POLL_SECONDS = 0.1
KILL_WAIT_SECONDS = 5
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
BASE_REF = "refs/review-gate/base"
HEAD_REF = "refs/review-gate/head"
GIT_SETTINGS = (
    "core.hooksPath=/dev/null",
    "core.attributesFile=/dev/null",
    "http.followRedirects=false",
    "gc.auto=0",
    "maintenance.auto=false",
)
DIFF = (
    "diff", "--name-status", "-z", "--find-renames", "-l0", "--ignore-submodules=none", "--no-relative",
    "--no-ext-diff", "--no-textconv", "-O/dev/null",
)
ONE_PATH = (b"A", b"M", b"D", b"T")
RENAME = re.compile(rb"R[0-9]{3}")


def resolve_files(gh, pr, base, head, changed_files, listing, guard_patterns) -> tuple:
    """``(proof, lines, paths)`` of the change from ``base`` to ``head``, or a refusal.

    ``base``, ``head`` and ``changed_files`` come from one state read and
    ``listing`` is the ``COMPARE_FILES_JQ`` output for those two commits.
    """
    if not is_count(changed_files):
        refuse("pr_files_unresolved", f"changedFiles={changed_files!r} is not a file count")
    if not isinstance(listing, bytes):
        refuse("pr_files_unresolved", "GitHub's file list is missing")
    listed = listed_count(listing)
    if listed < COMPARE_FILES_CAP:
        return LISTING, listing, compare_file_paths(listing, changed_files)
    if listed != COMPARE_FILES_CAP:
        refuse("changed_files_listing_over_cap", f"GitHub listed {listed} files, more than its cap of {COMPARE_FILES_CAP}")
    patterns = require_guard_patterns(guard_patterns)
    for name, value in (("base", base), ("head", head)):
        if not isinstance(value, str) or OID.fullmatch(value) is None:
            refuse("pr_files_unresolved", f"the {name} is not a full commit id")
    remote = checked_remote(pr, f"https://github.com/{pr.owner}/{pr.repo}.git")
    listed_entries = file_entries(listing)
    changes = parse_name_status(_local_diff(remote, base, head))
    lines = b"".join(json.dumps([path, previous]).encode("ascii") + b"\n" for _, path, previous in changes)
    entries = file_entries(lines)
    if len(entries) != changed_files:
        refuse(
            "changed_files_count_mismatch",
            f"git lists {len(entries)} file(s), the pull request reports changedFiles={changed_files}",
        )
    known = set(entries)
    for path, previous in listed_entries:
        if (path, previous) not in known:
            refuse(
                "changed_files_listing_mismatch",
                f"GitHub lists {path!r} with previous name {previous!r}; git's list does not",
            )
    _refuse_guard_removal(changes, patterns)
    _refuse_moved(gh, pr, base, head, changed_files)
    return LOCAL_DIFF, lines, entry_paths(entries)


def checked_remote(pr, remote: str) -> str:
    """``remote`` when it is the https github.com address of the pull request's repository."""
    try:
        named = parse_pr_url(f"https://github.com/{pr.owner}/{pr.repo}/pull/{pr.number}")
    except Refusal:
        refuse("changed_files_remote_refused", "the pull request's owner or repository is outside the URL grammar")
    if remote != f"https://github.com/{named.owner}/{named.repo}.git":
        refuse("changed_files_remote_refused", "the remote is not the pull request's repository on github.com over https")
    return remote


def parse_name_status(data: bytes) -> list:
    """``(status letter, path, previous path or None)`` of each ``--name-status -z`` record.

    A record is ``A``, ``M``, ``D`` or ``T`` and one path, or ``R`` with a
    three-digit score and two paths, each field NUL-terminated.
    """
    name = "changed_files_diff_unparseable"
    if not data.endswith(b"\0"):
        refuse(name, "the output does not end with a NUL")
    fields = data[:-1].split(b"\0")
    changes = []
    at = 0
    while at < len(fields):
        status = fields[at]
        if status in ONE_PATH:
            count = 1
        elif RENAME.fullmatch(status):
            count = 2
        else:
            refuse(name, f"record {len(changes) + 1} has an unknown status")
        raw = fields[at + 1:at + 1 + count]
        if len(raw) != count or b"" in raw:
            refuse(name, f"record {len(changes) + 1} lacks a path")
        try:
            paths = [path.decode("utf-8") for path in raw]
        except UnicodeDecodeError:
            refuse(name, f"record {len(changes) + 1} has a path that is not UTF-8")
        changes.append((status[:1].decode("ascii"), paths[-1], paths[0] if count == 2 else None))
        at += 1 + count
    return changes


def _refuse_guard_removal(changes, patterns) -> None:
    for status, path, previous in changes:
        if status == "D":
            gone = path if guard_match(path, guard_patterns=patterns) else None
        elif status == "R":
            gone = previous if (guard_match(previous, guard_patterns=patterns)
                                and not guard_match(path, guard_patterns=patterns)) else None
        else:
            gone = None
        if gone is not None:
            refuse(
                "changed_files_guard_removed_over_cap",
                f"{gone} is a guard-matched file that this change deletes or renames away, and the change is over "
                "GitHub's 300-file list. This is a deliberate rule for large changes, not the old file cap: this "
                "change stays a hand merge.",
            )


class _QuietGh:
    """The caller's transport without gh's error text; its own time limit refuses ``changed_files_timeout``."""

    def __init__(self, gh) -> None:
        self.gh = gh

    def run(self, args: list) -> GhResult:
        try:
            result = self.gh.run(args)
        except Refusal as refusal:
            if refusal.name != "gh_timeout":
                raise
            refuse("changed_files_timeout", "step second state read: gh exceeded its time limit")
        return GhResult(result.returncode, result.stdout, b"")


def _refuse_moved(gh, pr, base, head, changed_files) -> None:
    again = read_state(_QuietGh(gh), pr)
    for field, first in (("baseRefOid", base), ("headRefOid", head), ("changedFiles", changed_files)):
        if again[field] != first:
            refuse("changed_files_moved_during_read", f"{field} {first!r} -> {again[field]!r}")


# ---- git -------------------------------------------------------------------

def _git_environment() -> dict:
    """The caller's environment without its git settings; credentials come only from gh."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_") and key != "SSH_ASKPASS"}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https",
        # The empty first entry drops every helper configured before it.
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
    })
    return env


class _HeldSignals:
    """STOP_SIGNALS noted instead of acted on, from ``hold`` to ``release``."""

    def __init__(self) -> None:
        self.caught = None
        self.previous = {}

    def hold(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            refuse("changed_files_fetch_failed", "step signals: not on the main thread")
        earlier = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
        if None in earlier.values():
            refuse("changed_files_fetch_failed", "step signals: a handler set outside Python cannot be restored")
        for signum, handler in earlier.items():
            if handler != signal.SIG_IGN:  # an ignored signal stays ignored
                self.previous[signum] = handler
                signal.signal(signum, self._note)

    def _note(self, signum, _frame) -> None:
        if self.caught is None:
            self.caught = signum

    def release(self) -> None:
        """Restore the earlier handlers and send a noted signal again."""
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)
        if self.caught is not None:
            signal.raise_signal(self.caught)

    def refuse_caught(self, step: str) -> None:
        if self.caught is not None:
            refuse("changed_files_fetch_failed", f"step {step}: stopped by signal {int(self.caught)}")


def _local_diff(remote: str, base: str, head: str) -> bytes:
    """The name-status output from the merge base of the two commits to ``head``. The function tries to remove the temporary folder. Cleanup failure can trigger a refusal, but an earlier diff failure takes precedence."""
    signals = _HeldSignals()
    signals.hold()
    try:
        try:
            folder = tempfile.mkdtemp(prefix="review-gate-files-")
        except OSError:
            refuse("changed_files_fetch_failed", "step folder: the temporary folder could not be made")
        try:
            output = _diff_in(folder, signals, remote, base, head)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        if os.path.lexists(folder):
            refuse("changed_files_fetch_failed", "step cleanup: the temporary folder could not be removed")
    finally:
        signals.release()
    signals.refuse_caught("signals")
    return output


def _diff_in(folder: str, signals: _HeldSignals, remote: str, base: str, head: str) -> bytes:
    env = _git_environment()
    git_dir = os.path.join(folder, "files.git")

    def git(step: str, *args, seconds=None, failed="changed_files_fetch_failed", accepted=(0,)) -> tuple:
        code, output = _run_git(step, args, folder, env, signals, STEP_SECONDS if seconds is None else seconds)
        if code not in accepted:
            refuse(failed, f"step {step}: git exited {code}")
        return code, output

    git("init", "init", "--quiet", "--bare", "--template=", git_dir)
    at = f"--git-dir={git_dir}"
    git(
        "fetch", at, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", remote,
        f"+{base}:{BASE_REF}", f"+{head}:{HEAD_REF}", seconds=FETCH_SECONDS,
    )
    for name, ref, wanted in (("base", BASE_REF, base), ("head", HEAD_REF, head)):
        _, fetched = git(f"rev-parse {name}", at, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if fetched != wanted.encode("ascii") + b"\n":
            refuse("changed_files_fetch_mismatch", f"the fetched {name} is not {wanted}")
    _, shallow = git("rev-parse shallow", at, "rev-parse", "--is-shallow-repository")
    if shallow != b"false\n":
        refuse("changed_files_shallow", "the fetched history is not complete")
    # Exit 1 is git's answer for two commits with no common ancestor.
    code, output = git("merge-base", at, "merge-base", "--all", base, head, accepted=(0, 1))
    bases = output.decode("ascii", "replace").splitlines()
    if code != 0 or len(bases) != 1 or OID.fullmatch(bases[0]) is None:
        refuse("changed_files_merge_base", f"{base} and {head} have {len(bases)} merge bases, not one")
    return git("diff", at, *DIFF, bases[0], head, failed="changed_files_diff_failed")[1]


def _run_git(step: str, args, folder: str, env: dict, signals: _HeldSignals, seconds: float) -> tuple:
    """``(exit code, stdout)`` of one git process; its error text is never read."""
    settings = [word for setting in GIT_SETTINGS for word in ("-c", setting)]
    deadline = time.monotonic() + seconds
    try:
        process = subprocess.Popen(
            ["git", *settings, *args], cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        refuse("changed_files_fetch_failed", f"step {step}: git could not start")
    try:
        while True:
            signals.refuse_caught(step)
            left = deadline - time.monotonic()
            if left <= 0:
                refuse("changed_files_timeout", f"step {step}: git exceeded its {seconds:g}-second limit")
            try:
                output, _ = process.communicate(timeout=min(left, POLL_SECONDS))
            except subprocess.TimeoutExpired:
                continue
            return process.returncode, output
    except BaseException:
        _kill_group(process)
        raise


def _kill_group(process) -> None:
    """Kill git and every helper it started, and wait until none can write to the folder."""
    _signal_group(process.pid, signal.SIGKILL)
    process.stdout.close()
    process.wait()
    deadline = time.monotonic() + KILL_WAIT_SECONDS
    while _signal_group(process.pid, 0) and time.monotonic() < deadline:
        time.sleep(0.01)


def _signal_group(group: int, signum: int) -> bool:
    """Whether the group still had a process to signal (macOS answers EPERM when only zombies are left)."""
    try:
        os.killpg(group, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True
