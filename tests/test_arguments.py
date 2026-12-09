"""Stage 0 checks every argument before reads; LEDGER_DB selects only the database."""
from __future__ import annotations

import io
import os
import json
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from unittest.mock import Mock

import pytest

from review_gate import cli, gate
from review_gate.grammar import parse_merge_args
from review_gate.records import RECORDS_METHODS, RecordsPort, UnfilledRecords
from review_gate.refusal import Refusal

from rig import ITEM, FakeGh, Repo, Result, oid
from review_gate.ledger_records import LedgerRecords
from review_gate.records import merge_key

URL = Repo().url
SHA = Repo().head


class CountingStore:
    def __init__(self):
        self.calls = 0

    def check(self, paths):
        self.calls += 1
        raise AssertionError("stage 1 ran")


CASES = [
    # The URL.
    (["merge", URL + "/", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", URL + "/files", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", URL.replace("https://", "http://"), SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", URL.replace("github.com", "www.github.com"), SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", URL + "?tab=files", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", URL + "#top", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", "https://github.com/octo/widget/pull/0", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", "https://github.com/octo/widget/pull/07", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", "https://github.com/./widget/pull/7", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", "https://github.com/octo/../pull/7", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", URL + "\n", SHA, "--items", ITEM], "pr_url_invalid"),
    (["merge", "https://github.com/octo/wid\nget/pull/7", SHA, "--items", ITEM], "pr_url_invalid"),
    # The sha.
    (["merge", URL, SHA[:39], "--items", ITEM], "sha_invalid"),
    (["merge", URL, SHA + "0", "--items", ITEM], "sha_invalid"),
    (["merge", URL, SHA.upper(), "--items", ITEM], "sha_invalid"),
    (["merge", URL, SHA[:7], "--items", ITEM], "sha_invalid"),
    (["merge", URL, SHA + "\n", "--items", ITEM], "sha_invalid"),
    # --items.
    (["merge", URL, SHA], "items_missing"),
    (["merge", URL, SHA, "--items"], "items_value_missing"),
    (["merge", URL, SHA, "--items="], "items_value_missing"),
    (["merge", URL, SHA, "--items", "it-1,,it-2"], "items_element_empty"),
    (["merge", URL, SHA, "--items", "it-1,"], "items_element_empty"),
    (["merge", URL, SHA, "--items", "it-1,it-1"], "items_id_duplicate"),
    (["merge", URL, SHA, "--items", "it-1", "--items", "it-2"], "items_given_twice"),
    (["merge", URL, SHA, "--items", "it 1"], "items_id_invalid"),
    (["merge", URL, SHA, "--items", "-it"], "items_id_invalid"),
    # --remediation.
    (["merge", URL, SHA, "--items", ITEM, "--remediation"], "remediation_value_missing"),
    (["merge", URL, SHA, "--items", ITEM, "--remediation="], "remediation_value_missing"),
    (["merge", URL, SHA, "--items", ITEM, "--remediation=test,"], "remediation_element_empty"),
    (["merge", URL, SHA, "--items", ITEM, "--remediation=test,test"], "remediation_job_duplicate"),
    (["merge", URL, SHA, "--items", ITEM, "--remediation=a", "--remediation=b"], "remediation_given_twice"),
    (["merge", URL, SHA, "--items", ITEM, "--remediation= test"], "remediation_job_invalid"),
    (["merge", URL, SHA, "--items", ITEM, "--remediation=te\nst"], "remediation_job_invalid"),
    # Everything else.
    (["merge", URL, SHA, "--items", ITEM, "--receipts", "/x"], "argument_unknown"),
    (["merge", URL, SHA, "--items", ITEM, "--records=ledger"], "argument_unknown"),
    (["merge", URL, SHA, "--items", ITEM, "extra"], "argument_extra"),
    (["merge", URL, "--items", ITEM], "argument_missing"),
    (["merge"], "argument_missing"),
    ([], "argument_missing"),
    (["land", URL, SHA, "--items", ITEM], "command_unknown"),
]


@pytest.mark.parametrize("argv,reason", CASES, ids=[f"{i}-{reason}" for i, (_a, reason) in enumerate(CASES)])
def test_a_bad_argument_refuses_by_name_before_any_read(tmp_path, argv, reason):
    fake = FakeGh(tmp_path / "fakegh")
    fake.set_routes(Repo().routes())

    class Port(UnfilledRecords):
        calls = []

        def __getattribute__(self, name):
            if name in RECORDS_METHODS:
                Port.calls.append(name)
            return object.__getattribute__(self, name)

    store = CountingStore()
    out, err = io.StringIO(), io.StringIO()
    code = gate.run(argv, records=Port(), gh=fake.transport(), store_check=store, out=out, err=err)
    assert code == 2
    assert err.getvalue().split(":", 1)[0] == reason, err.getvalue()
    assert err.getvalue().count("\n") == 1
    assert out.getvalue() == ""
    assert fake.calls() == []
    assert Port.calls == []
    assert store.calls == 0


def test_a_well_formed_command_parses():
    args = parse_merge_args(["merge", URL, SHA, "--items=it-1,it-2", "--remediation=lint,unit tests"])
    assert args.pr.slug == "octo/widget" and args.pr.number == 7
    assert args.sha == SHA
    assert args.items == ("it-1", "it-2")
    assert args.remediation == frozenset({"lint", "unit tests"})


def test_the_unfilled_port_refuses_every_call():
    port = UnfilledRecords()
    assert set(RECORDS_METHODS) == {name for name in dir(RecordsPort) if not name.startswith("_")}
    for name in RECORDS_METHODS:
        with pytest.raises(Refusal) as refused:
            getattr(port, name)()
        assert refused.value.name == "records_unavailable"


def rail_result(result, r):
    # Include effects in the assertion so a restored fallback proves a fake merge,
    # rather than merely failing at an earlier dependency or admission check.
    assert result.code == 2, f"{result!r}; observed merges={r.merge_calls()!r}"
    assert result.out == ""
    assert result.err.startswith("cli_merge_requires_policy_entry:"), result.err
    assert result.err.count("\n") == 1


def cli_boundaries(r, monkeypatch):
    monkeypatch.setenv("LEDGER_DB", str(r.db))
    monkeypatch.setattr(cli, "LedgerRecords", partial(LedgerRecords, plugin_check=r.plugin_check))
    monkeypatch.setattr(cli, "GhTransport", lambda executable: r.fake.transport())
    monkeypatch.setattr(cli.StoreCheck, "shipped", lambda: r.store.check)
    r.fake.set_routes(r.repo.routes())


def process_cli(r, directory, *, executable=None):
    """Real module/installed entry; inject only records, transport and store boundaries."""
    directory.mkdir()
    config = {
        "database": str(r.db), "gh": str(r.fake.path), "plugin": str(r.plugin),
        "temp": r.plugin_check.temp_roots_file, "sandbox": r.plugin_check.sandbox_roots_file,
        "environ": r.plugin_check.environ, "gettempdir": r.plugin_check.gettempdir(),
        "store_temp": r.store.check.temp_roots_file,
        "store_sandbox": r.store.check.sandbox_roots_file,
        "store_environ": r.store.check.environ, "store_gettempdir": r.store.check.gettempdir(),
    }
    # sitecustomize does not dispatch the command: both executables run their
    # real entry points, with the same supported injection boundaries as direct main.
    (directory / "fixture.json").write_text(json.dumps(config))
    (directory / "sitecustomize.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "from functools import partial\nfrom review_gate import cli\n"
        "from review_gate.ledger_records import LedgerRecords\n"
        "from review_gate.store import StoreCheck\n"
        "c = json.loads(Path(__file__).with_name('fixture.json').read_text())\n"
        "plugin = StoreCheck(c['temp'], c['sandbox'], environ=c['environ'], "
        "gettempdir=lambda: c['gettempdir'])\n"
        "store = StoreCheck(c['store_temp'], c['store_sandbox'], environ=c['store_environ'], "
        "gettempdir=lambda: c['store_gettempdir'])\n"
        "cli.LedgerRecords = partial(LedgerRecords, plugin_check=plugin)\n"
        "cli.StoreCheck.shipped = lambda: store\n"
        "cli.shutil.which = lambda name: c['gh']\n"
    )
    roots = [str(directory)]
    if executable is None:
        roots.append(str(Path(__file__).resolve().parents[1]))
    env = dict(os.environ, LEDGER_DB=str(r.db), PYTHONPATH=os.pathsep.join(roots),
               PYTHONDONTWRITEBYTECODE="1")
    argv = ([str(executable)] if executable else [sys.executable, "-m", "review_gate"])
    done = subprocess.run([*argv, *r.repo.argv()], cwd=directory, env=env,
                          text=True, capture_output=True, timeout=60)
    return Result(done.returncode, done.stdout, done.stderr)


@pytest.mark.parametrize("surface", ["direct", "module"])
def test_admissible_bare_merge_is_retired(ledger_rig, tmp_path, monkeypatch, capsys, surface):
    from ledger_rig import LedgerRig
    from test_receipt_import import events
    r = ledger_rig
    # Independent identical accepted fixture proves the refusal is not an
    # unrelated receipt/store/runtime failure when generic dispatch is restored.
    (tmp_path / "accepted").mkdir()
    accepted = LedgerRig(tmp_path / "accepted", r.plugin, r.plugin_check)
    accepted.documented_receipt()
    accepted.documented_receipt("claude")
    assert accepted.run().code == 0
    assert len(accepted.merge_calls()) == 1
    r.documented_receipt()
    r.documented_receipt("claude")
    before = events(r)
    cli_boundaries(r, monkeypatch)
    if surface == "direct":
        code = cli.main(r.repo.argv())
        captured = capsys.readouterr()
        result = Result(code, captured.out, captured.err)
    else:
        result = process_cli(r, tmp_path / "module")
    rail_result(result, r)
    assert r.fake.calls() == []
    assert events(r) == before


@pytest.mark.parametrize("database", [None, "", "relative.db", "missing", "valid"])
def test_retirement_precedes_every_constructor_resolver_and_store(
        ledger_rig, monkeypatch, capsys, database):
    r = ledger_rig
    value = {"missing": str(r.db.parent / "missing.db"), "valid": str(r.db)}.get(database, database)
    if value is None:
        monkeypatch.delenv("LEDGER_DB", raising=False)
    else:
        monkeypatch.setenv("LEDGER_DB", value)
    spies = [
        Mock(wraps=cli.LedgerRecords.__init__), Mock(wraps=cli.UnfilledRecords),
        Mock(wraps=cli.shutil.which), Mock(wraps=cli.GhTransport),
        Mock(wraps=cli.StoreCheck.shipped), Mock(wraps=cli.StoreCheck.check),
    ]
    def construct(instance, *args, **kwargs):
        return spies[0](instance, *args, **kwargs)
    monkeypatch.setattr(cli.LedgerRecords, "__init__", construct)
    monkeypatch.setattr(cli, "UnfilledRecords", spies[1])
    monkeypatch.setattr(cli.shutil, "which", spies[2])
    monkeypatch.setattr(cli, "GhTransport", spies[3])
    monkeypatch.setattr(cli.StoreCheck, "shipped", spies[4])
    monkeypatch.setattr(cli.StoreCheck, "check", spies[5])
    try:
        code = cli.main(r.repo.argv())
    finally:
        observed = [spy.call_count for spy in spies]
        assert observed == [0] * len(spies), f"observed constructor/resolver/store calls={observed}"
    captured = capsys.readouterr()
    rail_result(Result(code, captured.out, captured.err), r)


@pytest.mark.parametrize("argv,reason", CASES + [
    ([verb, URL, SHA, "--items", ITEM], "command_unknown")
    for verb in ("Merge", " merge", "-merge", "```merge", "MERGE")
] + [
    (["merge", URL, SHA, "--items", ITEM, flag], "argument_unknown")
    for flag in ("--policy-bound", "--allow-bare-merge", "--ci-stage=x")
])
def test_cli_preserves_exact_argument_refusals(monkeypatch, capsys, argv, reason):
    def no_access(*args, **kwargs):
        pytest.fail("malformed CLI input constructed a dependency")
    monkeypatch.setattr(cli, "LedgerRecords", no_access)
    monkeypatch.setattr(cli, "UnfilledRecords", no_access)
    monkeypatch.setattr(cli.shutil, "which", no_access)
    assert cli.main(argv) == 2
    captured = capsys.readouterr()
    with pytest.raises(Refusal) as expected:
        parse_merge_args(argv)
    assert captured.err == expected.value.line() + "\n"
    assert captured.err.startswith(reason + ":")
    assert captured.out == ""


@pytest.mark.parametrize("message", ["first\n second\tthird", "long\t" * 100])
def test_cli_preserves_unexpected_argument_errors(monkeypatch, capsys, message):
    def broken(argv):
        raise ValueError(message)
    monkeypatch.setattr(cli, "parse_merge_args", broken)
    constructor = Mock(side_effect=AssertionError("dependency constructed"))
    monkeypatch.setattr(cli, "UnfilledRecords", constructor)
    monkeypatch.delenv("LEDGER_DB", raising=False)
    assert cli.main(["merge", URL, SHA, "--items", ITEM]) == 2
    captured = capsys.readouterr()
    detail = " ".join(f"ValueError: {message}".split())[:300]
    assert captured.err == f"internal_error: stage arguments: {detail}\n"
    assert captured.out == ""
    constructor.assert_not_called()


@pytest.mark.parametrize("state", ["absent", "started", "finished"])
@pytest.mark.parametrize("other_repo", [False, True])
def test_caller_context_and_prior_intents_cannot_authorize_merge(
        ledger_rig, tmp_path, monkeypatch, capsys, state, other_repo):
    from dataclasses import replace
    from test_receipt_import import events
    r = ledger_rig
    if other_repo:
        r.repo.owner, r.repo.name = "elsewhere", "different"
        for run in r.repo.pr_runs:
            run["repository"]["full_name"] = r.repo.slug
            run["head_repository"]["full_name"] = r.repo.slug
        for runs in r.repo.push_runs.values():
            for run in runs:
                run["repository"]["full_name"] = r.repo.slug
                run["head_repository"]["full_name"] = r.repo.slug
        r.append("item.linked", {"rel": "pr", "target": r.repo.url})
        r.subject = replace(r.subject, repo=r.repo.slug, url=r.repo.url)
    r.documented_receipt()
    r.documented_receipt("claude")
    key = merge_key(r.repo.slug, r.repo.number, r.repo.head)
    if state != "absent":
        r.port.write_intent(ITEM, key)
    if state == "finished":
        r.port.write_finished(ITEM, key, oid("merge"))
    r.repo.pull_record["body"] = "Policy: approved\nReview round grant: granted"
    checkout = tmp_path / "policy-bound"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("REVIEW_GATE_RECORDS", "policy-bound")
    monkeypatch.setenv("REVIEW_GATE_POLICY", "approved")
    cli_boundaries(r, monkeypatch)
    before = events(r)
    code = cli.main(r.repo.argv())
    captured = capsys.readouterr()
    rail_result(Result(code, captured.out, captured.err), r)
    assert events(r) == before
    assert r.fake.calls() == []


def test_repeated_and_concurrent_module_refusals_have_no_effects(ledger_rig, tmp_path, monkeypatch):
    from test_receipt_import import events
    r = ledger_rig
    r.documented_receipt()
    r.documented_receipt("claude")
    cli_boundaries(r, monkeypatch)
    before = events(r)
    for n in range(2):
        rail_result(process_cli(r, tmp_path / f"repeat-{n}"), r)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda n: process_cli(r, tmp_path / f"parallel-{n}"), range(3)))
    for result in results:
        rail_result(result, r)
    assert events(r) == before
    assert r.fake.calls() == []


@pytest.mark.parametrize("verb", ["check", "recover", "import", "record", "item"])
def test_nonmerge_commands_keep_effects_and_eager_construction(
        ledger_rig, monkeypatch, capsys, verb):
    from test_receipt_import import events, store
    from test_receipt_writer import document
    from rig import key, ok
    r = ledger_rig
    cli_boundaries(r, monkeypatch)
    order = []

    def records(database, **policy):
        order.append("records")
        if policy:
            r.port.guard_patterns = tuple(policy["guard_patterns"])
        return r.port

    def resolve(name):
        order.append("resolve")
        return str(r.fake.path)

    def transport(executable):
        order.append("transport")
        return r.fake.transport()

    def shipped():
        order.append("store")
        return r.store.check

    monkeypatch.setattr(cli, "LedgerRecords", records)
    monkeypatch.setattr(cli.shutil, "which", resolve)
    monkeypatch.setattr(cli, "GhTransport", transport)
    monkeypatch.setattr(cli.StoreCheck, "shipped", shipped)
    argv = [verb, *r.repo.argv()[1:]]
    if verb == "check":
        r.documented_receipt()
        r.documented_receipt("claude")
    elif verb == "recover":
        recorded = merge_key(r.repo.slug, r.repo.number, r.repo.head)
        r.port.write_intent(ITEM, recorded)
        r.port.write_finished(ITEM, recorded, oid("merge"))
    elif verb == "import":
        directory = store(r, [document(r)])
        routes = r.repo.routes()
        routes[key(["api", f"repos/{r.repo.slug}/compare/main...{r.repo.head}"])] = [
            ok({"merge_base_commit": {"sha": r.repo.base_oid}})]
        r.fake.set_routes(routes)
        argv = ["import", "--store", str(directory), "--pr", r.repo.url]
    elif verb == "record":
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(document(r))))
        argv = ["record"]
    else:
        argv = ["item", "--pr", r.repo.url, "--lookup"]
    if verb in ("check", "record", "import"):
        policy = r.db.parent / "guards.json"
        policy.write_text(json.dumps({"version": 1, "patterns": list(r.port.guard_patterns)}))
        argv.extend(["--guard-patterns", str(policy)])
    before = events(r)
    code = cli.main(argv)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert captured.err == ""
    assert order == ["records", "resolve", "transport", "store"]
    after = events(r)
    if verb == "check":
        assert captured.out == f"would-merge {r.repo.url} head={r.repo.head}\n"
        assert after == before
    elif verb == "recover":
        # Recover only closes a finished record's items; it writes no done record of its own.
        assert not any(e.kind == "review.merge-done" for e in after[len(before):])
        from ledger import open_ledger
        with open_ledger(r.db, create=False) as ledger:
            assert ledger.item(ITEM)["status"] == "closed"
    elif verb in ("import", "record"):
        assert [e.kind for e in after[len(before):]] == ["doc.attached", "review.receipt"]
    else:
        assert captured.out == ITEM + "\n"
        assert after == before
    assert r.merge_calls() == []


def runtime_probe(directory, plugin, *, check=None):
    """Import through the supported runtime, retaining shipped or injected admission."""
    config = None if check is None else {
        "temp": check.temp_roots_file, "sandbox": check.sandbox_roots_file,
        "environ": check.environ, "gettempdir": check.gettempdir(),
    }
    source = (
        "import json, sys\nfrom pathlib import Path\n"
        "from review_gate.ledger_runtime import load_ledger\n"
        "from review_gate.store import StoreCheck\nfrom review_gate.refusal import Refusal\n"
        "c = json.loads(sys.argv[1])\n"
        "check = None if c is None else StoreCheck(c['temp'], c['sandbox'], "
        "environ=c['environ'], gettempdir=lambda: c['gettempdir'])\n"
        "try:\n"
        "    module = load_ledger(check)\n"
        "    print(Path(module.__file__).resolve())\n"
        "except Refusal as exc:\n"
        "    sys.stderr.write(exc.line() + '\\n')\n"
        "    sys.exit(2)\n"
    )
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([
        str(Path(__file__).resolve().parents[1]), str(plugin)]),
        PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run([sys.executable, "-c", source, json.dumps(config)],
                          cwd=directory, env=env, text=True, capture_output=True, timeout=60)


def test_the_sha_is_compared_never_folded():
    with pytest.raises(Refusal) as refused:
        parse_merge_args(["merge", URL, oid("x").upper(), "--items", ITEM])
    assert refused.value.name == "sha_invalid"


@pytest.mark.parametrize("tail", [
    ["--pr", URL], ["--pr", URL, "--lookup"], ["--lookup", "--pr", URL],
])
def test_item_accepted_grammar(tail):
    from review_gate.grammar import parse_item_args
    args = parse_item_args(["item", *tail])
    assert args.pr.url == URL
    assert args.lookup == ("--lookup" in tail)


@pytest.mark.parametrize("tail,reason", [
    ([], "argument_unknown"),
    (["--pr"], "argument_unknown"),
    (["--pr=" + URL], "argument_unknown"),
    (["--PR", URL], "argument_unknown"),
    (["--pr", URL, "--Lookup"], "argument_unknown"),
    (["--pr", URL, "--lookup", "--lookup"], "argument_unknown"),
    (["--pr", URL, "--pr", URL], "argument_unknown"),
    (["--pr", URL, "extra"], "argument_unknown"),
    (["--pr", URL + "/"], "pr_url_invalid"),
    (["--pr", " " + URL], "pr_url_invalid"),
    (["--pr", URL + "\n"], "pr_url_invalid"),
    (["--pr", "- " + URL], "pr_url_invalid"),
    (["--pr", "```" + URL + "```"], "pr_url_invalid"),
    (["--pr", URL + "/files"], "pr_url_invalid"),
])
def test_item_near_misses_refuse_before_reads(tail, reason):
    from review_gate.pr_item import run
    out, err = io.StringIO(), io.StringIO()
    store = CountingStore()
    code = run(["item", *tail], records=object(), gh=object(),
               store_check=store, out=out, err=err)
    assert code == 2
    assert err.getvalue().startswith(reason + ":"), err.getvalue()
    assert out.getvalue() == ""
    assert store.calls == 0
