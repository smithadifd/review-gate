"""Local git fixtures for the complete file list: small histories and a ``git`` that stands in for the https remote.

``FakeGit`` is an executable named ``git``. It records each call and runs the
real git, with GitHub's address of the test repository rewritten to a local
one. A rule per step (``init``, ``fetch``, ``rev-parse base``, ``rev-parse
head``, ``rev-parse shallow``, ``merge-base``, ``diff``) can change the
arguments, the output or the exit code, stall, or change the temporary
repository after the step. Every git it runs may use the ``file`` protocol
only, so an address that is not rewritten fails before any connection.
"""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
from pathlib import Path

URL = "https://github.com/octo/widget.git"
REAL_GIT = shutil.which("git")  # read before a test puts its own git on PATH
STEPS = ("init", "fetch", "rev-parse base", "rev-parse head", "rev-parse shallow", "merge-base", "diff")

FAKE_GIT = """#!{python}
import base64, json, os, subprocess, sys, time
REAL, SOURCE, URL, PLAN, LOG, PIDS = {real!r}, {source!r}, {url!r}, {plan!r}, {log!r}, {pids!r}
NAMES = ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_ATTR_NOSYSTEM", "GIT_NO_REPLACE_OBJECTS",
         "GIT_TERMINAL_PROMPT", "GIT_ALLOW_PROTOCOL", "GIT_TEMPLATE_DIR")
argv = sys.argv[1:]
verb = next(word for word in argv if word in ("init", "fetch", "rev-parse", "merge-base", "diff"))
step = verb
if verb == "rev-parse":
    step += " shallow" if "--is-shallow-repository" in argv else " base" if "/base" in argv[-1] else " head"
git_dir = next((word.partition("=")[2] for word in argv if word.startswith("--git-dir=")), argv[-1])
held = []
for folder, _, files in os.walk(git_dir):
    held += [os.path.relpath(os.path.join(folder, name), git_dir) for name in files]
with open(LOG, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"step": step, "argv": argv, "held": sorted(held),
                             "settings": {{name: os.environ.get(name) for name in NAMES}}}}) + "\\n")
with open(PLAN, encoding="utf-8") as handle:
    plan = json.load(handle)
rule = plan["rules"].get(step, {{}})
sys.stderr.write(plan["stderr"])
sys.stderr.flush()
if rule.get("stall"):
    child = subprocess.Popen(["sleep", "20"])
    with open(PIDS + ".new", "w", encoding="utf-8") as handle:
        json.dump([os.getpid(), child.pid], handle)
    os.rename(PIDS + ".new", PIDS)
    time.sleep(20)
    sys.exit(0)
if rule.get("credentials"):
    asked = subprocess.run([REAL, "--git-dir", git_dir, "credential", "fill"],
                           input=b"protocol=https\\nhost=github.com\\n\\n", stdout=subprocess.PIPE)
    with open(rule["credentials"], "w", encoding="utf-8") as handle:
        json.dump({{"exit": asked.returncode, "from_gh": rule["expect"].encode() in asked.stdout}}, handle)
if "stdout" in rule:
    sys.stdout.buffer.write(base64.b64decode(rule["stdout"]))
    sys.stdout.flush()
    sys.exit(rule.get("exit", 0))
if rule.get("exit") and not rule.get("run"):
    sys.exit(rule["exit"])
env = dict(os.environ, GIT_ALLOW_PROTOCOL="file")
if verb == "fetch":
    for old, new in rule.get("swap", []):
        argv = [word.replace(old, new) for word in argv]
    argv[argv.index("fetch") + 1:argv.index("fetch") + 1] = rule.get("extra", [])
    argv = ["-c", "url.file://" + SOURCE + ".insteadOf=" + URL] + argv
done = subprocess.run([REAL] + argv, env=env)
code = rule.get("exit") or done.returncode
clean = dict(env, GIT_CONFIG_GLOBAL="/dev/null")
if "config" in rule:
    with open(os.path.join(git_dir, "config"), "a", encoding="utf-8") as handle:
        handle.write(rule["config"])
if "hook" in rule:
    os.makedirs(os.path.join(git_dir, "hooks"), exist_ok=True)
    path = os.path.join(git_dir, "hooks", "reference-transaction")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(rule["hook"])
    os.chmod(path, 0o755)
if "replace" in rule:
    old, new = rule["replace"]
    subprocess.run([REAL, "--git-dir", git_dir, "fetch", "-q", "file://" + SOURCE, new], env=clean, check=True)
    subprocess.run([REAL, "--git-dir", git_dir, "update-ref", "refs/replace/" + old, new], env=clean, check=True)
if "write" in rule:
    with open(rule["write"][0], "w", encoding="utf-8") as handle:
        handle.write(rule["write"][1])
sys.exit(code)
"""


def lines(label: str, count: int = 20, change: str = "") -> bytes:
    """A text of its own for ``label``; ``change`` adds a line, for a rename with an edit."""
    text = "".join(f"{label} line {number}\n" for number in range(count))
    return (text + (f"{change}\n" if change else "")).encode("ascii")


def regular(data: bytes) -> tuple:
    return "100644", data


def symlink(target: str) -> tuple:
    return "120000", target.encode("ascii")


def gitlink(digit: str) -> tuple:
    return "160000", digit * 40


def real_git(repository: Path, *args, data: bytes | None = None) -> bytes:
    env = {"PATH": str(Path(REAL_GIT).parent), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    done = subprocess.run([REAL_GIT, "--git-dir", str(repository), *args], input=data, capture_output=True, env=env,
                          check=True)
    return done.stdout


def write_history(repository: Path, commits: dict) -> dict:
    """``{name: commit id}`` of ``commits``: ``{name: (parent names, {path: (mode, content)})}``, each a full tree."""
    real_git(repository, "init", "-q", "--bare", "--template=", str(repository))
    real_git(repository, "config", "uploadpack.allowAnySHA1InWant", "true")
    stream = []
    for mark, (name, (parents, files)) in enumerate(commits.items(), 1):
        stream.append(f"reset refs/heads/{name}\ncommit refs/heads/{name}\nmark :{mark}\n".encode())
        stream.append(b"committer Fixture <fixture@example.invalid> 1700000000 +0000\ndata 0\n")
        for at, parent in enumerate(parents):
            stream.append(f"{'merge' if at else 'from'} refs/heads/{parent}\n".encode())
        stream.append(b"deleteall\n")
        for path, (mode, content) in files.items():
            if mode == "160000":
                stream.append(f"M {mode} {content} {path}\n".encode())
            else:
                stream.append(f"M {mode} inline {path}\ndata {len(content)}\n".encode() + content + b"\n")
    real_git(repository, "fast-import", "--quiet", data=b"".join(stream))
    named = real_git(repository, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)").decode().split("\n")
    return dict(line.split(" ") for line in named if line)


def listing(entries) -> bytes:
    """``entries`` as GitHub's list prints them, spelled out here and not built by the package."""
    return b"".join(json.dumps(list(entry)).encode("ascii") + b"\n" for entry in entries)


class FakeGit:
    def __init__(self, directory: Path, source: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        self.plan_path = directory / "plan.json"
        self.log_path = directory / "git-calls.jsonl"
        self.pids_path = directory / "pids.json"
        self.path = directory / "git"
        self.path.write_text(FAKE_GIT.format(
            python=sys.executable, real=REAL_GIT, source=str(source), url=URL, plan=str(self.plan_path),
            log=str(self.log_path), pids=str(self.pids_path),
        ), encoding="utf-8")
        self.path.chmod(0o755)
        self.rules = {}
        self.stderr = "fake git\n"
        self.save()

    def save(self) -> None:
        self.plan_path.write_text(json.dumps({"rules": self.rules, "stderr": self.stderr}), encoding="utf-8")

    def rule(self, step: str, **keys) -> None:
        assert step in STEPS, step
        if isinstance(keys.get("stdout"), bytes):
            keys["stdout"] = base64.b64encode(keys["stdout"]).decode("ascii")
        self.rules[step] = keys
        self.save()

    def calls(self) -> list:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def steps(self) -> list:
        return [call["step"] for call in self.calls()]

    def pids(self) -> list:
        return json.loads(self.pids_path.read_text(encoding="utf-8")) if self.pids_path.exists() else []
