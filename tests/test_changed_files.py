"""The complete file list above GitHub's 300-file cap: one proof, or a refusal by name.

Everything runs on local repositories with a fake ``gh`` and a ``git`` that
stands in for the https remote. No real 300-entry listing is compared.
"""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from review_gate import changed_files, gate
from review_gate.changed_files import checked_remote, parse_name_status, resolve_files
from review_gate.gh import GhTransport
from review_gate.github import STATE_QUERY, compare_file_paths, files_digest
from review_gate.grammar import PullRequest
from review_gate.refusal import Refusal

from git_rig import STEPS, URL, FakeGit, gitlink, lines, listing, regular, symlink, write_history
from rig import FakeGh, Repo, Rig, key, ok, oid, run_doc

ROOT = Path(__file__).resolve().parents[1]
GUARDS = ("guard/**",)
PR = PullRequest("octo", "widget", 7)
CANARY = "canary-value-for-the-token-test"
GUARD_TEXT = (
    " is a guard-matched file that this change deletes or renames away, and the change is over GitHub's 300-file "
    "list. This is a deliberate rule for large changes, not the old file cap: this change stays a hand merge."
)


# ---- the histories ---------------------------------------------------------

BASE = {
    "README.md": regular(lines("readme")),
    ".gitmodules": regular(b'[submodule "sub"]\n\tpath = z/sub\n\turl = https://github.com/octo/widget.git\n'),
    "a/0old.txt": regular(lines("early")),
    "a/1near-a": regular(lines("near", 40)),
    "a/1near-b": regular(lines("near", 40, "only in b")),
    "guard/keep.py": regular(lines("keep")),
    "guard/move.py": regular(lines("move")),
    "y/gone.txt": regular(lines("gone")),
    "y/kind": regular(lines("kind")),
    "y/old.txt": regular(lines("late")),
    "z/sub": gitlink("1"),
}


def change(total: int, *variants) -> tuple:
    """``(head files, entries)``: BASE with ``total`` changed files, among them one of each kind of record."""
    files = dict(BASE)
    entries = []

    def move(old, new, content):
        del files[old]
        files[new] = regular(content)
        entries.append((new, old))

    def drop(path):
        del files[path]
        entries.append((path, None))

    move("a/0old.txt", "a/0renamed.txt", lines("early", change="edited"))
    move("y/old.txt", "y/renamed.txt", lines("late", change="edited"))
    drop("y/gone.txt")
    files["y/kind"] = symlink("renamed.txt")
    files["z/sub"] = gitlink("2")
    entries += [("y/kind", None), ("z/sub", None)]
    if "near" in variants:
        # Git pairs the new file with 1near-a, which it equals; 1near-b differs by one line.
        drop("a/1near-b")
        move("a/1near-a", "a/1new", lines("near", 40))
    if "guard-deleted" in variants:
        drop("guard/keep.py")
    if "guard-out" in variants:
        move("guard/move.py", "h/move.py", lines("move"))
    if "guard-inside" in variants:
        move("guard/move.py", "guard/moved.py", lines("move"))
    for number in range(total - len(entries)):
        path = f"a/f{number:03d}.txt"
        files[path] = regular(lines(path, 3))
        entries.append((path, None))
    assert len(entries) == total
    return files, sorted(entries)


HEADS = {
    "head300": (300,), "head514": (514,), "near": (514, "near"), "guard-deleted": (514, "guard-deleted"),
    "guard-out": (514, "guard-out"), "guard-inside": (514, "guard-inside"),
}


@pytest.fixture(scope="session")
def history(tmp_path_factory):
    """One source repository; ``base`` is behind ``main`` and ahead of the merge base."""
    ahead = dict(BASE, **{"main-only.txt": regular(b"one\n")})
    commits = {
        "fork": ((), BASE),
        "base": (("fork",), ahead),
        "main": (("base",), dict(ahead, **{"later.txt": regular(b"two\n")})),
        "left": (("fork",), dict(BASE, left=regular(b"left\n"))),
        "right": (("fork",), dict(BASE, right=regular(b"right\n"))),
        "cross1": (("left", "right"), dict(BASE, left=regular(b"left\n"), right=regular(b"right\n"))),
        "cross2": (("right", "left"), dict(BASE, left=regular(b"left\n"), right=regular(b"right\n"), both=regular(b"2\n"))),
        "alone": ((), {"alone.txt": regular(b"alone\n")}),
    }
    for name, arguments in HEADS.items():
        commits[name] = (("fork",), change(*arguments)[0])
    repository = tmp_path_factory.mktemp("source") / "widget.git"
    return repository, write_history(repository, commits)


class Case:
    """One call of ``resolve_files``: 514 changed files, 300 of them listed, unless a test says otherwise."""

    def __init__(self, tmp_path, monkeypatch, history) -> None:
        self.source, self.ids = history
        self.monkeypatch = monkeypatch
        self.tools = tmp_path / "tools"
        self.gh = FakeGh(self.tools)
        self.git = FakeGit(self.tools, self.source)
        self.temporary = tmp_path / "temporary"
        self.temporary.mkdir()
        self.user_folder = tmp_path / "home"
        self.user_folder.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(self.temporary))
        monkeypatch.setenv("PATH", f"{self.tools}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("HOME", str(self.user_folder))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        self.pr = PR
        self.patterns = GUARDS
        self.second = {}
        self.transport = None
        self.use("head514")

    def use(self, name: str) -> None:
        self.base, self.head = self.ids["base"], self.ids[name]
        self.entries = change(*HEADS[name])[1]
        self.count = len(self.entries)
        self.listed = self.entries[:300]

    def state(self, **overrides) -> dict:
        repo = Repo()
        repo.base_oid, repo.head = self.base, self.head
        return repo.state_doc({"changedFiles": self.count, **overrides})

    def routes(self, **overrides) -> dict:
        return {key(Repo().graphql_argv(STATE_QUERY)): [ok(self.state(**overrides))]}

    def run(self) -> tuple:
        if not self.gh.routes:
            self.gh.set_routes(self.routes(**self.second))
        try:
            return resolve_files(self.transport or self.gh.transport(), self.pr, self.base, self.head, self.count,
                                 listing(self.listed), self.patterns)
        finally:
            assert os.listdir(self.temporary) == [], "the temporary folder is still there"

    def refused(self) -> Refusal:
        with pytest.raises(Refusal) as refused:
            self.run()
        return refused.value

    def assert_complete(self, entries=None) -> None:
        entries = self.entries if entries is None else entries
        proof, given, paths = self.run()
        assert proof == "local-diff"
        assert given == listing(entries)
        assert paths == list(dict.fromkeys(name for path, old in entries for name in (old, path) if name is not None))


@pytest.fixture
def case(tmp_path, monkeypatch, history):
    return Case(tmp_path, monkeypatch, history)


def gone(pids) -> bool:
    """Whether every process of ``pids`` ends within five seconds."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        left = []
        for pid in pids:
            try:
                os.kill(pid, 0)
                left.append(pid)
            except ProcessLookupError:
                pass
        if not left:
            return True
        time.sleep(0.05)
    return False


def record(status: str, *paths) -> bytes:
    return b"".join(word.encode("utf-8") + b"\0" for word in (status, *paths))


def records(entries) -> bytes:
    """Name-status output that names exactly ``entries``."""
    return b"".join(record("M", path) if old is None else record("R090", old, path) for path, old in entries)


@pytest.mark.parametrize("address", ["https://example.invalid/octo/widget.git", "ssh://example.invalid/octo/widget.git"])
def test_the_rig_refuses_an_address_that_is_not_local(case, address):
    """Git refuses the protocol itself, before it connects; a mutated remote cannot reach a network."""
    done = subprocess.run([str(case.git.path), f"--git-dir={case.source}", "fetch", address, "main"],
                          capture_output=True, text=True, env=dict(os.environ, GIT_ALLOW_PROTOCOL="https:ssh"))
    assert done.returncode == 128
    assert f"transport '{address.partition(':')[0]}' not allowed" in done.stderr


# ---- which path runs ---------------------------------------------------------

def test_299_files_run_no_git_and_no_second_read(case):
    case.entries = case.listed = [(f"src/f{number}.py", None) for number in range(299)]
    case.count, case.patterns = 299, None
    proof, given, paths = case.run()
    assert (proof, given) == ("listing", listing(case.listed))
    assert paths == [path for path, _ in case.listed]
    assert case.git.calls() == [] and case.gh.calls() == []


def test_exactly_300_files_are_proved_by_the_local_diff(case):
    case.use("head300")
    assert len(case.listed) == case.count == 300
    case.assert_complete()


def test_514_files_are_listed_whole(case):
    assert case.count == 514
    case.assert_complete()
    assert case.git.steps() == list(STEPS)


@pytest.mark.parametrize("count", [300, 514])
def test_a_list_at_the_cap_alone_still_refuses(case, count):
    """300 listed with changedFiles 300 is otherwise valid, so only the cap can refuse it."""
    with pytest.raises(Refusal) as refused:
        compare_file_paths(listing(case.listed), count)
    assert refused.value.name == "compare_files_capped"


@pytest.mark.parametrize("missing", ["changed_files", "listing", "guard_patterns"])
def test_no_input_has_a_default(case, missing):
    given = {"changed_files": case.count, "listing": listing(case.listed), "guard_patterns": GUARDS}
    del given[missing]
    with pytest.raises(TypeError):
        resolve_files(case.gh.transport(), PR, case.base, case.head, **given)
    assert case.git.calls() == []


@pytest.mark.parametrize("count,given", [
    (None, "listed"), (True, "listed"), (-1, "listed"), ("514", "listed"), (514, None), (514, "text"),
])
def test_an_input_of_the_wrong_kind_refuses(case, count, given):
    given = listing(case.listed) if given == "listed" else given
    with pytest.raises(Refusal) as refused:
        resolve_files(case.gh.transport(), PR, case.base, case.head, count, given, GUARDS)
    assert refused.value.name == "pr_files_unresolved"
    assert case.git.calls() == []


@pytest.mark.parametrize("side", ["base", "head"])
def test_a_side_that_is_no_full_commit_id_refuses_before_git(case, side):
    setattr(case, side, "main")
    assert case.refused().name == "pr_files_unresolved"
    assert case.git.calls() == []


def test_301_listed_files_refuse(case):
    case.listed = case.entries[:301]
    assert case.refused().name == "changed_files_listing_over_cap"
    assert case.git.calls() == []


def test_the_cap_needs_a_guard_set(case):
    case.patterns = None
    assert case.refused().name == "guard_set_missing"
    assert case.git.calls() == []


# ---- the git steps -----------------------------------------------------------

@pytest.mark.parametrize("step,name", [
    ("init", "changed_files_fetch_failed"),
    ("fetch", "changed_files_fetch_failed"),
    ("rev-parse base", "changed_files_fetch_failed"),
    ("rev-parse head", "changed_files_fetch_failed"),
    ("rev-parse shallow", "changed_files_fetch_failed"),
    ("merge-base", "changed_files_fetch_failed"),
    ("diff", "changed_files_diff_failed"),
])
def test_a_failed_step_refuses_with_its_name_and_exit_code_only(case, step, name):
    """The step does its work and then exits 128, so only the exit code can refuse."""
    case.git.rule(step, run=True, exit=128)
    refusal = case.refused()
    assert (refusal.name, refusal.detail) == (name, f"step {step}: git exited 128")
    assert case.git.steps()[-1] == step


def test_a_git_that_cannot_start_refuses(case):
    case.monkeypatch.setenv("PATH", str(case.user_folder))
    refusal = case.refused()
    assert (refusal.name, refusal.detail) == ("changed_files_fetch_failed", "step init: git could not start")


@pytest.mark.parametrize("side", ["base", "head"])
def test_a_fetched_commit_with_another_id_refuses(case, side):
    wanted = case.ids["base"] if side == "base" else case.head
    # Both ids are there; only the ref names the wrong one.
    case.git.rule("fetch", swap=[(f"+{wanted}:refs/review-gate/{side}", f"+{case.ids['main']}:refs/review-gate/{side}")])
    refusal = case.refused()
    assert (refusal.name, refusal.detail) == ("changed_files_fetch_mismatch", f"the fetched {side} is not {wanted}")


def test_a_shallow_repository_refuses(case):
    case.git.rule("fetch", extra=["--depth=1"])
    assert case.refused().name == "changed_files_shallow"


@pytest.mark.parametrize("base,head,count", [("cross1", "cross2", 2), ("alone", "head514", 0)])
def test_a_merge_base_that_is_not_single_refuses(case, base, head, count):
    case.base, case.head = case.ids[base], case.ids[head]
    refusal = case.refused()
    assert refusal.name == "changed_files_merge_base"
    assert refusal.detail.endswith(f"have {count} merge bases, not one")


@pytest.mark.parametrize("cut", [
    lambda whole: whole[:-1],
    lambda whole: whole + record("R090", "y/zz"),
    lambda whole: whole + record("X", "y/zz"),
    lambda whole: whole + record("C100", "y/zz", "y/zzz"),
    lambda whole: whole + record("R9", "y/zz", "y/zzz"),
    lambda whole: whole + record("A", ""),
    lambda whole: b"",
], ids=["last-nul", "rename-without-second-path", "unknown-letter", "copy", "short-score", "empty-path", "nothing"])
def test_output_outside_the_grammar_refuses(case, cut):
    case.git.rule("diff", stdout=cut(records(case.entries)))
    assert case.refused().name == "changed_files_diff_unparseable"


def test_the_name_status_grammar():
    data = record("A", "a") + record("M", "m") + record("D", "d") + record("T", "t") + record("R051", "old", "new")
    assert parse_name_status(data) == [("A", "a", None), ("M", "m", None), ("D", "d", None), ("T", "t", None),
                                       ("R", "new", "old")]


@pytest.mark.parametrize("entries", [
    lambda entries: entries[:-1],
    lambda entries: entries + [("zz/extra.txt", None)],
], ids=["513", "515"])
def test_a_count_that_is_not_changed_files_refuses(case, entries):
    """Every listed entry is there, so only the count can refuse; 513 is a cut on a record boundary."""
    case.git.rule("diff", stdout=records(entries(case.entries)))
    assert case.refused().name == "changed_files_count_mismatch"


def test_a_listed_file_that_git_does_not_list_refuses(case):
    case.listed = case.listed[:-1] + [("a/not-in-git.txt", None)]
    assert case.refused().name == "changed_files_listing_mismatch"


def test_a_rename_github_pairs_differently_refuses(case):
    case.use("near")
    case.assert_complete()
    assert ("a/1new", "a/1near-a") in case.listed
    other = {("a/1new", "a/1near-a"): ("a/1new", "a/1near-b"), ("a/1near-b", None): ("a/1near-a", None)}
    case.listed = [other.get(entry, entry) for entry in case.listed]
    refusal = case.refused()
    assert refusal.name == "changed_files_listing_mismatch"
    assert "'a/1new' with previous name 'a/1near-b'" in refusal.detail or "'a/1near-a'" in refusal.detail


def test_the_previous_name_alone_can_refuse(case):
    """Same file names on both sides; only the rename's previous name differs."""
    case.listed = [(path, "a/other.txt" if old == "a/0old.txt" else old) for path, old in case.listed]
    refusal = case.refused()
    assert refusal.name == "changed_files_listing_mismatch"
    assert "'a/0renamed.txt' with previous name 'a/other.txt'" in refusal.detail


@pytest.mark.parametrize("raw", ["a/../b", "/etc/x", "a//b"])
def test_a_path_outside_the_path_grammar_refuses(case, raw):
    case.git.rule("diff", stdout=records(case.entries[:-1]) + record("A", raw))
    assert case.refused().name == "pr_files_unresolved"


def test_a_path_that_is_not_utf8_refuses(case):
    case.git.rule("diff", stdout=records(case.entries[:-1]) + b"A\0z/\xff\0")
    assert case.refused().name == "changed_files_diff_unparseable"


# ---- the guard set -------------------------------------------------------------

@pytest.mark.parametrize("variant,path", [("guard-deleted", "guard/keep.py"), ("guard-out", "guard/move.py")])
def test_a_guard_file_deleted_or_renamed_away_above_the_cap_refuses(case, variant, path):
    case.use(variant)
    assert path not in [name for entry in case.listed for name in entry]
    refusal = case.refused()
    assert refusal.line() == f"changed_files_guard_removed_over_cap: {path}{GUARD_TEXT}"


def test_a_guard_file_renamed_inside_the_guard_set_passes(case):
    case.use("guard-inside")
    assert ("guard/moved.py", "guard/move.py") in case.entries[300:]
    case.assert_complete()


# ---- the second state read ------------------------------------------------------

@pytest.mark.parametrize("second", [
    {"baseRefOid": oid("another base")}, {"headRefOid": oid("another head")}, {"changedFiles": 515},
], ids=["base", "head", "count"])
def test_a_state_that_moved_refuses(case, second):
    case.second = second
    refusal = case.refused()
    assert refusal.name == "changed_files_moved_during_read"
    assert refusal.detail.startswith(next(iter(second)))


def test_the_second_read_comes_after_the_diff(case):
    moved = json.dumps(case.routes(headRefOid=oid("another head")))
    case.git.rule("diff", write=[str(case.gh.routes_path), moved])
    assert case.refused().name == "changed_files_moved_during_read"


def test_main_moving_changes_nothing(case):
    """``main`` is one commit past the base id the state read gave."""
    assert case.ids["main"] != case.base
    case.assert_complete()


# ---- the remote -------------------------------------------------------------------

@pytest.mark.parametrize("owner,name", [("oc to", "widget"), ("octo", "wid/get"), ("..", "widget"), ("octo", ""),
                                        ("octo@example.invalid", "widget"), ("octo", "widget\n")])
def test_a_repository_outside_the_url_grammar_refuses_before_git(case, owner, name):
    case.pr = PullRequest(owner, name, 7)
    assert case.refused().name == "changed_files_remote_refused"
    assert case.git.calls() == []


@pytest.mark.parametrize("remote", [
    "git@github.com:octo/widget.git", "ssh://git@github.com/octo/widget.git", "http://github.com/octo/widget.git",
    "https://example.invalid/octo/widget.git", "https://github.com/octo/other.git",
    "https://user@github.com/octo/widget.git", "file:///octo/widget.git", "https://github.com/octo/widget",
])
def test_a_remote_other_than_the_repositorys_https_address_refuses(remote):
    with pytest.raises(Refusal) as refused:
        checked_remote(PR, remote)
    assert refused.value.name == "changed_files_remote_refused"


def test_only_the_repositorys_https_address_and_the_two_ids_are_fetched(case):
    case.run()
    fetches = [call["argv"] for call in case.git.calls() if call["step"] == "fetch"]
    assert len(fetches) == 1
    assert fetches[0][fetches[0].index("fetch") + 1:] == [
        "--quiet", "--no-tags", "--no-recurse-submodules", URL,
        f"+{case.base}:refs/review-gate/base", f"+{case.head}:refs/review-gate/head",
    ]
    assert checked_remote(PR, URL) == URL


# ---- time limits ---------------------------------------------------------------------

@pytest.mark.parametrize("step", ["fetch", "merge-base", "diff"])
def test_a_stalled_step_refuses_and_leaves_no_process(case, step):
    """The stalled git has a child that holds its output open."""
    case.monkeypatch.setattr(changed_files, "FETCH_SECONDS" if step == "fetch" else "STEP_SECONDS", 3)
    case.git.rule(step, stall=True)
    started = time.monotonic()
    refusal = case.refused()
    assert (refusal.name, refusal.detail) == (
        "changed_files_timeout", f"step {step}: git exceeded its 3-second limit")
    assert time.monotonic() - started < 15
    assert len(case.git.pids()) == 2 and gone(case.git.pids())


def test_the_shipped_limits():
    assert (changed_files.FETCH_SECONDS, changed_files.STEP_SECONDS) == (300, 120)


def test_a_stalled_second_read_refuses(case, tmp_path):
    stalled = tmp_path / "stalled-gh"
    stalled.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(20)\n", encoding="utf-8")
    stalled.chmod(0o755)
    case.transport = GhTransport(str(stalled), timeout=0.5)
    assert case.refused().name == "changed_files_timeout"


# ---- the user's settings ----------------------------------------------------------------

def hostile_diff_settings(tmp_path) -> str:
    order = tmp_path / "order"
    order.write_text("z/*\ny/*\n", encoding="utf-8")
    return (f"[diff]\n\trenames = false\n\trenameLimit = 1\n\tignoreSubmodules = all\n\torderFile = {order}\n"
            f"\texternal = /usr/bin/false\n\trelative = true\n")


def test_a_late_rename_and_gitlink_survive_the_users_settings(case, tmp_path):
    """The user's config also sends the repository's address to another repository."""
    other = tmp_path / "other.git"
    write_history(other, {"main": ((), {"other.txt": regular(b"other\n")})})
    (case.user_folder / ".gitconfig").write_text(
        hostile_diff_settings(tmp_path) + f'[url "file://{other}"]\n\tinsteadOf = {URL}\n', encoding="utf-8")
    assert {("y/renamed.txt", "y/old.txt"), ("z/sub", None)} <= set(case.entries[300:])
    case.assert_complete()


def test_the_diff_flags_beat_the_repositorys_own_settings(case, tmp_path):
    case.git.rule("init", config=hostile_diff_settings(tmp_path))
    case.assert_complete()
    for call in case.git.calls():
        settings = [call["argv"][at + 1] for at, word in enumerate(call["argv"]) if word == "-c"]
        assert settings == ["core.hooksPath=/dev/null", "core.attributesFile=/dev/null",
                            "http.followRedirects=false", "gc.auto=0", "maintenance.auto=false"]
        assert call["settings"] == {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https",
            "GIT_TEMPLATE_DIR": None,
        }
    diff = case.git.calls()[-1]["argv"]
    assert diff[diff.index("diff") + 1:] == [
        "--name-status", "-z", "--find-renames", "-l0", "--ignore-submodules=none", "--no-relative", "--no-ext-diff",
        "--no-textconv", "-O/dev/null", case.ids["fork"], case.head,
    ]


def test_more_renames_than_gits_own_limit_are_all_paired(case, tmp_path):
    count = 1001  # git's default limit is 1000
    before = {f"r/old{number:04d}": regular(lines(f"r{number}", 4)) for number in range(count)}
    after = {f"r/new{number:04d}": regular(lines(f"r{number}", 4, "edited")) for number in range(count)}
    source = tmp_path / "renames.git"
    ids = write_history(source, {"base": ((), before), "head": (("base",), after)})
    case.git = FakeGit(case.tools, source)
    case.base, case.head, case.count = ids["base"], ids["head"], count
    case.entries = [(f"r/new{number:04d}", f"r/old{number:04d}") for number in range(count)]
    case.listed = case.entries[:300]
    case.assert_complete()


def test_a_replaced_commit_is_not_followed(case):
    case.git.rule("fetch", replace=[case.head, case.ids["guard-inside"]])
    case.assert_complete()


def test_no_template_reaches_the_repository(case, tmp_path):
    template = tmp_path / "template"
    (template / "hooks").mkdir(parents=True)
    (template / "hooks" / "reference-transaction").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    case.monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    case.git.rule("fetch", exit=128)
    case.refused()
    held = case.git.calls()[-1]["held"]
    assert "HEAD" in held
    assert [name for name in held if name.startswith(("hooks", "info"))] == []


def test_no_hook_runs(case, tmp_path):
    ran = tmp_path / "hook-ran"
    script = f"#!/bin/sh\necho ran >> '{ran}'\n"
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "reference-transaction").write_text(script, encoding="utf-8")
    (hooks / "reference-transaction").chmod(0o755)
    (case.user_folder / ".gitconfig").write_text(f"[core]\n\thooksPath = {hooks}\n", encoding="utf-8")
    case.git.rule("init", hook=script)
    case.assert_complete()
    assert not ran.exists()


def test_a_submodule_is_not_fetched(case):
    """The head's submodule names a reachable address: the repository's own."""
    case.assert_complete()
    fetches = [call for call in case.git.calls() if call["step"] == "fetch"]
    assert len(fetches) == 1 and "--no-recurse-submodules" in fetches[0]["argv"]
    assert not any(name.startswith("modules") for name in case.git.calls()[-1]["held"])


# ---- credentials -----------------------------------------------------------------------

def test_only_the_gh_helper_is_asked_for_credentials(case, tmp_path):
    planted, answer = tmp_path / "planted-ran", tmp_path / "answer"
    helper = f'!echo ran >> "{planted}"; echo username=planted; echo password=planted'
    quoted = helper.replace("\\", "\\\\").replace('"', '\\"')
    case.git.rule("init", config=f'[credential]\n\thelper = "{quoted}"\n[credential "https://github.com"]\n\thelper = "{quoted}"\n')
    case.git.rule("fetch", credentials=str(answer), expect=CANARY)
    routes = case.routes()
    routes[key(["auth", "git-credential", "get"])] = [ok(f"username=x\npassword={CANARY}\n")]
    case.gh.set_routes(routes)
    case.assert_complete()
    assert json.loads(answer.read_text()) == {"exit": 0, "from_gh": True}
    assert not planted.exists()
    assert ["auth", "git-credential", "get"] in case.gh.calls()


@pytest.mark.parametrize("step", [None, *STEPS, "second read"])
def test_a_token_is_in_no_argument_output_or_refusal(case, tmp_path, capfd, step):
    case.monkeypatch.setenv("GH_TOKEN", CANARY)
    case.git.stderr = f"fatal: {CANARY}\n"
    case.git.save()
    case.git.rule("fetch", credentials=str(tmp_path / "answer"), expect=CANARY)
    routes = case.routes()
    routes[key(["auth", "git-credential", "get"])] = [ok(f"username=x\npassword={CANARY}\n")]
    if step == "second read":
        routes[key(Repo().graphql_argv(STATE_QUERY))] = [{"stdout": "", "stderr": f"{CANARY}\n", "exit": 4}]
    elif step is not None:
        case.git.rule(step, exit=9)
    case.gh.set_routes(routes)
    if step is None:
        said = repr(case.run())
    else:
        refusal = case.refused()
        said = refusal.line() + repr(refusal.args)
        assert "exited 9" in said or "exited 4" in said
    written = capfd.readouterr()
    argv = json.dumps([call["argv"] for call in case.git.calls()]) + json.dumps(case.gh.calls())
    assert CANARY not in said + written.out + written.err + argv


# ---- cleanup -----------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["success", "refusal", "git error", "timeout"])
def test_the_folder_is_gone(case, how):
    """``Case.run`` asserts the empty folder after every call; here each ending is named."""
    if how == "success":
        case.run()
        return
    if how == "refusal":
        case.git.rule("fetch", extra=["--depth=1"])
    elif how == "git error":
        case.git.rule("diff", exit=128)
    else:
        case.monkeypatch.setattr(changed_files, "FETCH_SECONDS", 2)
        case.git.rule("fetch", stall=True)
    case.refused()
    assert gone(case.git.pids())


PROBE = """
import json, signal, sys, tempfile
given = json.loads(sys.argv[1])
sys.path.insert(0, given["root"])
tempfile.tempdir = given["temporary"]
from review_gate.changed_files import resolve_files
from review_gate.gh import GhTransport
from review_gate.grammar import PullRequest
from review_gate.refusal import Refusal
signum = given["signal"]
signal.signal(signum, signal.default_int_handler if signum == signal.SIGINT else signal.SIG_DFL)
if given["earlier"] == "ignore":
    signal.signal(signum, signal.SIG_IGN)
elif given["earlier"]:
    def earlier(number, frame):
        with open(given["earlier"], "w") as handle:
            handle.write(str(number))
        if given["then_dies"]:
            signal.signal(number, signal.SIG_DFL)
            signal.raise_signal(number)
    signal.signal(signum, earlier)
try:
    resolve_files(GhTransport(given["gh"]), PullRequest("octo", "widget", 7), given["base"], given["head"],
                  given["count"], given["listing"].encode("ascii"), given["patterns"])
except Refusal as refusal:
    print(refusal.line())
    sys.exit(7)
sys.exit(0)
"""


def stopped_run(case, signum, earlier=None, then_dies=True):
    """Run the function in a child process and send ``signum`` while its fetch stalls."""
    case.git.rule("fetch", stall=True)
    given = {"root": str(ROOT), "temporary": str(case.temporary), "signal": int(signum), "earlier": earlier,
             "then_dies": then_dies, "gh": str(case.gh.path), "base": case.base, "head": case.head,
             "count": case.count, "listing": listing(case.listed).decode("ascii"), "patterns": list(GUARDS)}
    process = subprocess.Popen([sys.executable, "-B", "-c", PROBE, json.dumps(given)], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 15
        while not case.git.pids_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert case.git.pids(), "the fetch did not start"
        assert os.listdir(case.temporary) != []
        process.send_signal(signum)
        out, _ = process.communicate(timeout=15)
    finally:
        process.kill()
        process.wait()
    return process.returncode, out


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_stop_signal_removes_the_folder_and_ends_the_process_by_that_signal(case, signum):
    code, _ = stopped_run(case, signum)
    assert os.listdir(case.temporary) == [], "the temporary folder is still there"
    assert gone(case.git.pids())
    assert code == -signum


def test_an_earlier_handler_still_runs(case, tmp_path):
    marker = tmp_path / "earlier-ran"
    code, _ = stopped_run(case, signal.SIGTERM, earlier=str(marker))
    assert os.listdir(case.temporary) == []
    assert (code, marker.read_text()) == (-signal.SIGTERM, str(int(signal.SIGTERM)))


def test_an_earlier_handler_that_returns_leaves_a_refusal(case, tmp_path):
    marker = tmp_path / "earlier-ran"
    code, out = stopped_run(case, signal.SIGTERM, earlier=str(marker), then_dies=False)
    assert os.listdir(case.temporary) == [] and marker.exists()
    assert (code, out) == (7, f"changed_files_fetch_failed: step fetch: stopped by signal {int(signal.SIGTERM)}\n")


def test_a_signal_the_caller_ignores_stays_ignored(case):
    """Nothing is stopped by it: the read goes on until something else ends it."""
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    seen = []

    def fetch_and_hang_up(*args, **keywords):
        seen.append(signal.getsignal(signal.SIGHUP))
        return real(*args, **keywords)

    real = changed_files._diff_in
    case.monkeypatch.setattr(changed_files, "_diff_in", fetch_and_hang_up)
    try:
        case.assert_complete()
        assert seen == [signal.SIG_IGN] == [signal.getsignal(signal.SIGHUP)]
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_the_earlier_handlers_are_back_after_a_read(case):
    before = [signal.getsignal(signum) for signum in changed_files.STOP_SIGNALS]
    case.assert_complete()
    assert [signal.getsignal(signum) for signum in changed_files.STOP_SIGNALS] == before


def test_a_signal_during_the_cleanup_waits_for_it(case):
    """No git runs then; the earlier handler returns, so the read still refuses."""
    seen = []
    real = changed_files.shutil.rmtree

    def interrupted(folder, **keywords):
        signal.raise_signal(signal.SIGTERM)
        assert seen == [] and os.path.isdir(folder)
        real(folder, **keywords)

    case.monkeypatch.setattr(changed_files.shutil, "rmtree", interrupted)
    previous = signal.signal(signal.SIGTERM, lambda number, frame: seen.append(number))
    try:
        refusal = case.refused()
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert seen == [signal.SIGTERM]
    assert (refusal.name, refusal.detail) == (
        "changed_files_fetch_failed", f"step signals: stopped by signal {int(signal.SIGTERM)}")


def test_a_handler_python_cannot_restore_refuses(case):
    case.monkeypatch.setattr(changed_files.signal, "getsignal", lambda signum: None)
    refusal = case.refused()
    assert refusal.name == "changed_files_fetch_failed" and refusal.detail.startswith("step signals:")
    assert case.git.calls() == []


def test_a_folder_that_cannot_be_made_refuses(case):
    case.monkeypatch.setattr(tempfile, "tempdir", str(case.user_folder / "missing"))
    refusal = case.refused()
    assert (refusal.name, refusal.detail) == (
        "changed_files_fetch_failed", "step folder: the temporary folder could not be made")


def test_a_folder_that_cannot_be_removed_refuses(case):
    case.gh.set_routes(case.routes())
    with case.monkeypatch.context() as patch:
        patch.setattr(changed_files.shutil, "rmtree", lambda folder, **keywords: None)
        with pytest.raises(Refusal) as refused:
            resolve_files(case.gh.transport(), PR, case.base, case.head, case.count, listing(case.listed), GUARDS)
    assert (refused.value.name, refused.value.detail) == (
        "changed_files_fetch_failed", "step cleanup: the temporary folder could not be removed")


def test_another_thread_refuses_before_the_folder(case):
    seen = []
    thread = threading.Thread(target=lambda: seen.append(case.refused()))
    thread.start()
    thread.join()
    assert (seen[0].name, seen[0].detail) == ("changed_files_fetch_failed", "step signals: not on the main thread")
    assert case.git.calls() == []


def test_a_failed_proof_has_no_fallback(case):
    case.git.rule("diff", stdout=records(case.entries[:-1]))
    assert case.refused().name == "changed_files_count_mismatch"
    case.second = {"changedFiles": 515}
    case.gh.routes = {}
    case.git.rules = {}
    case.git.save()
    assert case.refused().name == "changed_files_moved_during_read"
    assert case.gh.calls() == [Repo().graphql_argv(STATE_QUERY)]


# ---- the gate -------------------------------------------------------------------------------

def gate_rig(tmp_path, case, patterns=GUARDS) -> Rig:
    rig = Rig(tmp_path / "gate")
    repo = rig.repo
    repo.head, repo.base_oid, repo.tip = case.head, case.base, case.base
    repo.files = [list(entry) for entry in case.listed]
    repo.state1 = {"changedFiles": case.count}
    repo.pr_runs = [run_doc(101, ".github/workflows/ci.yml", head_sha=repo.head)]
    repo.push_runs = {"ci.yml": [run_doc(201, ".github/workflows/ci.yml", event="push", head_sha=repo.tip,
                                         head_branch="main")]}
    if patterns is not None:
        rig.port.guard_patterns = patterns
    rig.fake.set_routes(repo.routes())
    return rig


def checked(rig, call, **keywords):
    out, err = io.StringIO(), io.StringIO()
    if call == "admit":
        answer = gate.admit(["check", *rig.repo.argv()[1:]], records=rig.port, gh=rig.fake.transport(),
                            store_check=rig.store.check, err=err)
    else:
        answer = gate.check(["check", *rig.repo.argv()[1:]], records=rig.port, gh=rig.fake.transport(),
                            store_check=rig.store.check, out=out, err=err, **keywords)
    return answer, out.getvalue(), err.getvalue()


def test_check_passes_514_files_with_one_digest(tmp_path, case):
    rig = gate_rig(tmp_path, case)
    code, out, err = checked(rig, "check")
    assert (code, err) == (0, "")
    assert out == f"would-merge {rig.repo.url} head={rig.repo.head}\n"
    expected = files_digest([name for entry in case.entries for name in entry if name is not None])
    assert {subject.files_sha256 for subject in rig.port.subjects} == {expected}
    assert case.git.steps() == [*STEPS, *STEPS], "both gate reads make their own proof"


def test_check_without_a_guard_set_refuses_at_the_cap(tmp_path, case):
    code, _, err = checked(gate_rig(tmp_path, case, patterns=None), "check")
    assert code == 2 and err.startswith("guard_set_missing:"), err
    assert case.git.calls() == []


def test_a_train_keeps_refusing_a_list_at_the_cap(tmp_path, case):
    from review_gate.main_green import TrainMain

    case.use("head300")
    answer, _, err = checked(gate_rig(tmp_path / "admit", case), "admit")
    assert answer is None and err.startswith("compare_files_capped:"), err
    train = TrainMain(base=case.base, prefix=(), workflows=(".github/workflows/ci.yml",), baseline={})
    code, _, err = checked(gate_rig(tmp_path / "check", case), "check", train_main=train)
    assert code == 2 and err.startswith("compare_files_capped:"), err
    assert case.git.calls() == []
