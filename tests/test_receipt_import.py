"""Import preserves indexed bytes and writes no authority from document keys."""
from __future__ import annotations

import hashlib
import io
import json

import pytest

from rig import ITEM, key, ok
from test_receipt_writer import document
from review_gate.receipt_import import run


def store(r, documents, *, paths=None):
    directory = r.db.parent / "receipt-store"
    directory.mkdir(mode=0o700, exist_ok=True)
    lines = []
    for n, data in enumerate(documents):
        doc = json.loads(data)
        target = (f"pr-{doc['pr']}" if doc["pr"] is not None else "diff-design")
        relative = (paths[n] if paths is not None else
                    f"{target}-{doc['lane']}-r{doc['round']}-fixture-{n}/review-run.json")
        receipt = directory / relative
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_bytes(data)
        lines.append("\t".join([hashlib.sha256(data).hexdigest(), relative,
                               doc["reviewed_head"], doc["lane"], str(doc["round"]), str(doc["pr"]), "-"]))
    (directory / "review-run.index").write_text("\n".join(reversed(lines)) + "\n")
    return directory


def receipt_path(directory):
    return directory / (directory / "review-run.index").read_text().splitlines()[0].split("\t")[1]


def invoke(r, directory, *, resolved=True, heads=None):
    routes = r.repo.routes()
    for head in heads or [r.subject.head]:
        endpoint = f"repos/{r.repo.slug}/compare/main...{head}"
        routes[key(["api", endpoint])] = [ok({"merge_base_commit": {"sha": r.repo.base_oid}} if resolved else {})]
    r.fake.set_routes(routes)
    out, err = io.StringIO(), io.StringIO()
    code = run(["import", "--store", str(directory), "--pr", r.repo.url],
               records=r.port, gh=r.fake.transport(), store_check=r.store.check, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def events(r):
    from ledger.store import open_ledger_readonly
    with open_ledger_readonly(r.db) as lg:
        return lg.events()


def test_import_keeps_bytes_as_stored_and_retries_without_events(ledger_rig):
    r = ledger_rig
    data = document(r, round_grant={"chosen": "granted"}, waiver="not a record", hardening="not an item")
    directory = store(r, [data, document(r, lane="claude", served_model="claude-opus-x")])
    code, out, err = invoke(r, directory)
    assert code == 0, err
    receipts = [e for e in events(r) if e.kind == "review.receipt"]
    assert receipts[1].payload["doc_sha256"] == hashlib.sha256(data).hexdigest()
    assert all(e.payload["imported_from"]["store"] == str(directory) for e in receipts)
    assert all(e.payload["imported_from"]["sha256"] == e.payload["doc_sha256"] for e in receipts)
    assert {e.kind for e in events(r)} == {"item.created", "item.linked", "doc.attached", "review.receipt"}
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 0 and "written=0" in out, err
    assert len(events(r)) == before, "unchanged import wrote events"
    result = r.run()
    assert result.code == 0, result.err


def test_import_stamps_every_receipt(ledger_rig, monkeypatch):
    r = ledger_rig
    monkeypatch.setenv("LEDGER_OPERATOR", "operator")
    monkeypatch.setenv("LEDGER_AGENT", "agent")
    monkeypatch.setenv("LEDGER_SESSION", "import-session")
    monkeypatch.setenv("LEDGER_MODEL", "import-model")
    monkeypatch.setenv("LEDGER_HARNESS", "other")
    directory = store(r, [document(r), document(r, lane="claude", served_model="claude-opus-x")])
    code, out, err = invoke(r, directory)
    assert code == 0 and "written=2" in out, err
    receipts = [e for e in events(r) if e.kind == "review.receipt"]
    assert [(e.actor, e.session, e.model, e.harness) for e in receipts] == [
        ("operator/agent", "import-session", "import-model", "review-gate")] * 2


def test_import_keeps_the_initial_model_across_a_switch(ledger_rig, monkeypatch):
    from ledger import receipts
    from ledger.session_model import record_hook_model, stamp
    r = ledger_rig
    monkeypatch.setenv("LEDGER_SESSION", "import-session")
    monkeypatch.setenv("LEDGER_MODEL", "env-model")
    assert record_hook_model(r.db, "import-session", "model", "initial", "SessionStart", stamp())
    append = receipts.write_receipt

    def switch_after_first(*args, **kwargs):
        event = append(*args, **kwargs)
        if event.payload["lane"] == "claude":
            assert record_hook_model(r.db, "import-session", "model", "changed", "PostModelSwitch", stamp())
        return event

    monkeypatch.setattr(receipts, "write_receipt", switch_after_first)
    directory = store(r, [document(r), document(r, lane="claude", served_model="claude-opus-x")])
    code, _, err = invoke(r, directory)
    assert code == 0, err
    assert [(e.payload["lane"], e.model) for e in events(r) if e.kind == "review.receipt"] == [
        ("claude", "initial"), ("sol", "initial")]


def test_import_stops_when_a_file_differs_from_its_index_line(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r)])
    receipt_path(directory).write_bytes(document(r, verdict="changes_requested"))
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_index_digest_mismatch:"), err
    assert len(events(r)) == before


def test_import_does_not_follow_receipt_links(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r)])
    original = receipt_path(directory)
    original.rename(directory / "data.json")
    original.symlink_to(directory / "data.json")
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_file_unreadable:"), err
    assert len(events(r)) == before


def test_import_takes_only_this_repository_and_number(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r), document(r, pr_repo="other/widget"), document(r, pr=8)])
    code, out, err = invoke(r, directory)
    assert code == 0, err
    receipts = [e for e in events(r) if e.kind == "review.receipt"]
    assert len(receipts) == 1
    assert (receipts[0].payload["repo"], receipts[0].payload["pr"]) == (r.subject.repo, r.subject.number)


def test_import_orders_rounds_and_named_siblings(ledger_rig):
    r = ledger_rig
    first = document(r)
    digest = hashlib.sha256(first).hexdigest()
    sibling = document(r, settled_from={"sha256": digest})
    later = document(r, round=2, prior_receipt={"sha256": hashlib.sha256(sibling).hexdigest()})
    directory = store(r, [first, later, sibling])
    code, out, err = invoke(r, directory)
    assert code == 0, err
    receipts = [e for e in events(r) if e.kind == "review.receipt"]
    assert [e.payload["round"] for e in receipts] == [1, 1, 2]
    assert receipts[1].payload["supersedes"] == receipts[0].id
    assert receipts[2].payload["prior_receipt"] == receipts[1].id


@pytest.mark.parametrize("problem,reason", [
    ("oversize", "receipt_doc_too_large"), ("base", "import_base_unresolved"),
    ("repository", "receipt_repository_missing"), ("counts", "receipt_contradictory"),
    ("credentials", "doc_credential_shape")])
def test_import_checks_every_document_before_writing(ledger_rig, problem, reason):
    """The credential sample is assembled at run time for the ledger scan."""
    r = ledger_rig
    changes = {"lane": "third"}
    if problem == "oversize":
        changes["result_path"] = "x" * 65536
    if problem == "repository":
        changes["pr_repo"] = None
    if problem == "counts":
        changes["open_bugs"] = 1
    if problem == "credentials":
        changes["result_path"] = "gh" + "p_" + "a" * 36
    directory = store(r, [document(r), document(r, lane="claude", served_model="claude-opus-x"), document(r, **changes)])
    before = len(events(r))
    code, out, err = invoke(r, directory, resolved=problem != "base")
    assert code == 2 and err.startswith(reason + ":"), err
    assert len(events(r)) == before, "preflight refusal wrote some receipts"


@pytest.mark.parametrize("verb", ["Import", "imported", "import ", "import-extra"])
def test_import_verb_near_misses_read_nothing(ledger_rig, verb):
    from review_gate.grammar import parse_import_args
    from review_gate.refusal import Refusal
    with pytest.raises(Refusal) as exc:
        parse_import_args([verb, "--store", "/unused", "--pr", ledger_rig.repo.url])
    assert exc.value.name == "command_unknown"
    assert ledger_rig.fake.calls() == []


def test_import_rerun_over_a_shorter_index_keeps_recorded_receipts(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r), document(r, lane="claude", served_model="claude-opus-x")])
    assert invoke(r, directory)[0] == 0
    index = directory / "review-run.index"
    index.write_text(index.read_text().splitlines()[0] + "\n")
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 0 and "written=0" in out, err
    assert len(events(r)) == before


def test_import_admits_store_before_opening_index(ledger_rig):
    from test_store import settings
    r = ledger_rig
    directory = store(r, [document(r)])
    (directory / "review-run.index").write_text("not an index")
    settings(r.db.parent.parent, [directory])
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("receipt_store_lane_writable:"), err
    assert len(events(r)) == before
    assert r.fake.calls() == []


def test_import_index_number_must_agree_with_document(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r)])
    index = directory / "review-run.index"
    columns = index.read_text().strip().split("\t")
    columns[5] = "8"
    index.write_text("\t".join(columns) + "\n")
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_index_identity_mismatch:"), err
    assert len(events(r)) == before


def test_import_skips_design_pass_by_name(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r, pr=None, design_row="design"), document(r)])
    code, out, err = invoke(r, directory)
    assert code == 0 and "import_design_pass_skipped\n" in out, err
    assert len([e for e in events(r) if e.kind == "review.receipt"]) == 1


def test_import_resolves_base_once_per_distinct_head(ledger_rig):
    r = ledger_rig
    first = document(r, reviewed_head="e" * 40)
    later = document(r, round=2, prior_receipt={"sha256": hashlib.sha256(first).hexdigest()})
    directory = store(r, [first, later, document(r, lane="claude", served_model="claude-opus-x")])
    code, out, err = invoke(r, directory, heads=["e" * 40, r.subject.head])
    assert code == 0, err
    compares = [c for c in r.fake.calls() if c[0] == "api" and "/compare/" in c[1]]
    assert len(compares) == 2
    assert {c[1].rsplit("...", 1)[1] for c in compares} == {"e" * 40, r.subject.head}


def test_import_rerun_completes_after_interrupted_write(ledger_rig, monkeypatch):
    import review_gate.receipt_import as importing
    r = ledger_rig
    directory = store(r, [document(r), document(r, lane="claude", served_model="claude-opus-x")])
    append = importing.append_receipt
    calls = 0

    def interrupted(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("write interrupted")
        return append(*args)

    with monkeypatch.context() as patch:
        patch.setattr(importing, "append_receipt", interrupted)
        code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_partial:"), err
    assert len([e for e in events(r) if e.kind == "review.receipt"]) == 1
    code, out, err = invoke(r, directory)
    assert code == 0 and "written=1" in out, err
    assert len([e for e in events(r) if e.kind == "review.receipt"]) == 2


def test_import_changed_file_after_success_writes_nothing(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r)])
    assert invoke(r, directory)[0] == 0
    receipt_path(directory).write_bytes(document(r, result_path="different"))
    before = len(events(r))
    code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_index_digest_mismatch:"), err
    assert len(events(r)) == before

def test_import_third_oversize_document_leaves_all_three_unwritten(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r), document(r, lane="second"),
                          document(r, lane="third", result_path="x" * 65536)])
    index = directory / "review-run.index"
    index.write_text("\n".join(reversed(index.read_text().splitlines())) + "\n")
    before = events(r)
    code, out, err = invoke(r, directory)
    assert code == 2 and err.startswith("receipt_doc_too_large:"), err
    assert events(r) == before, "write-as-you-go import recorded receipts before the third-file refusal"


def test_I01_import_orders_rerun_before_next_round(ledger_rig):
    from test_receipt_writer import assert_inline, failed_document
    r = ledger_rig
    first_data = failed_document(r)
    first_digest = hashlib.sha256(first_data).hexdigest()
    for nonce in range(10000):
        rerun_data = document(r, rerun_of={"sha256": first_digest}, nonce=nonce)
        rerun_digest = hashlib.sha256(rerun_data).hexdigest()
        if rerun_digest < first_digest:
            break
    assert rerun_digest < first_digest, "fixture must require the immediate source dependency"
    next_data = document(r, round=2, prior_receipt={"sha256": rerun_digest})
    directory = store(r, [rerun_data, next_data, first_data])
    code, _, err = invoke(r, directory)
    assert code == 0, err
    receipts = [e for e in events(r) if e.kind == "review.receipt"]
    assert [e.payload["doc_sha256"] for e in receipts] == [
        first_digest, rerun_digest, hashlib.sha256(next_data).hexdigest()]
    assert receipts[1].payload["supersedes"] == receipts[0].id
    assert receipts[2].payload["prior_receipt"] == receipts[1].id
    for event, data in zip(receipts, [first_data, rerun_data, next_data]):
        assert_inline(r, event, data)


def test_I02_import_uses_recorded_source_and_retries(ledger_rig):
    from test_receipt_writer import assert_inline, failed_document, rerun_document, write
    r = ledger_rig
    first = write(r, failed_document(r))
    data = rerun_document(r, first)
    directory = store(r, [data])
    code, out, err = invoke(r, directory)
    assert code == 0 and "written=1" in out, err
    receipts = [e for e in events(r) if e.kind == "review.receipt"]
    assert len(receipts) == 2
    assert receipts[-1].payload["supersedes"] == first.id
    assert_inline(r, receipts[-1], data)
    before = events(r)
    code, out, err = invoke(r, directory)
    assert code == 0 and "written=0" in out, err
    assert events(r) == before, "retry changed receipts or attachments"


def test_I03_missing_source_preflight_writes_nothing(ledger_rig):
    r = ledger_rig
    independent = document(r, lane="a")
    missing = document(r, rerun_of={"sha256": "0" * 64})
    directory = store(r, [missing, independent])
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("receipt_supersedes_mismatch:"), err
    assert events(r) == before, "preflight appended an independent receipt or attachment"


def test_I04_import_cannot_replace_counted_attempt(ledger_rig):
    from test_receipt_writer import rerun_document, write
    r = ledger_rig
    first = write(r, document(r))
    directory = store(r, [rerun_document(r, first)])
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("receipt_rerun_verdict_forbidden:"), err
    assert events(r) == before, "refused rerun changed receipts or attachments"


def test_I05_old_unmarked_rerun_cannot_be_inferred(ledger_rig):
    from test_receipt_writer import failed_document, write
    r = ledger_rig
    write(r, failed_document(r))
    independent = document(r, lane="a")
    old_rerun = document(r)
    directory = store(r, [old_rerun, independent])
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("receipt_supersedes_required:"), err
    assert events(r) == before, "preflight appended an independent receipt or attachment"


def test_I06_repeated_canonical_path_is_not_repaired(ledger_rig):
    r = ledger_rig
    data = document(r)
    directory = store(r, [data])
    index = directory / "review-run.index"
    line = index.read_text()
    index.write_text(line + line)
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_index_invalid:"), err
    assert events(r) == before, "duplicate path changed receipts or attachments"


def test_I07_overwritten_canonical_bytes_refuse(ledger_rig):
    r = ledger_rig
    directory = store(r, [document(r)])
    receipt_path(directory).write_bytes(document(r, result_path="overwritten"))
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_index_digest_mismatch:"), err
    assert events(r) == before, "stale index changed receipts or attachments"


@pytest.mark.parametrize("number", [7, 8])
@pytest.mark.parametrize("relative", [
    "0/review-run.json", "PR-7-sol-r1/review-run.json",
    "pr-0-sol-r1/review-run.json", "pr-07-sol-r1/review-run.json",
    "pr-+7-sol-r1/review-run.json", "pr--7-sol-r1/review-run.json",
    "pr-seven-sol-r1/review-run.json", "pr-７-sol-r1/review-run.json",
    "pr-1７-sol-r1/review-run.json",
    "pr-7/review-run.json", "pr-7-sol-r1/nested/review-run.json",
    "pr-7-codex-r1/review-run.json/extra.json",
    "review-run.json", "pr-7-sol-r1/receipt.json",
])
def test_import_refuses_invalid_path_namespace_before_selection(ledger_rig, relative, number):
    r = ledger_rig
    directory = store(r, [document(r), document(r, pr=number, lane="codex")],
                      paths=["pr-7-subject-r1/review-run.json", relative])
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_path_identity_invalid:"), (
        f"expected import_path_identity_invalid, got code={code}, err={err!r}")
    assert events(r) == before, "namespace refusal changed receipts or attachments"


@pytest.mark.parametrize("number,path_number", [(7, 8), (8, 7), (8, 9)])
def test_import_path_must_match_document_even_when_foreign(ledger_rig, number, path_number):
    r = ledger_rig
    directory = store(r, [document(r), document(r, pr=number, lane="codex")],
                      paths=["pr-7-sol-r1/review-run.json",
                             f"pr-{path_number}-codex-r1/review-run.json"])
    # Visit the valid subject first: a later refusal must leave even it unwritten.
    index = directory / "review-run.index"
    index.write_text("\n".join(reversed(index.read_text().splitlines())) + "\n")
    before = events(r)
    code, _, err = invoke(r, directory)
    assert code == 2 and err.startswith("import_path_identity_mismatch:"), (
        f"expected import_path_identity_mismatch, got code={code}, err={err!r}")
    assert events(r) == before, "misfiled receipt changed receipts or attachments"


@pytest.mark.parametrize("suffix", ["", "-adjudicated", "-settled", "-reparsed"])
def test_import_path_does_not_bind_lane_or_suffix(ledger_rig, suffix):
    r = ledger_rig
    data = document(r, lane="codex")
    directory = store(r, [data], paths=[f"pr-7-sol-r1{suffix}/review-run.json"])
    code, _, err = invoke(r, directory)
    assert code == 0, err
    receipt = next(e for e in events(r) if e.kind == "review.receipt")
    assert receipt.payload["lane"] == "codex"
    from test_receipt_writer import assert_inline
    assert_inline(r, receipt, data)


def test_cli_import_refuses_foreign_misfiling_without_writes(ledger_rig, monkeypatch, capsys):
    from review_gate import cli
    r = ledger_rig
    directory = store(r, [document(r), document(r, lane="codex", pr=8)],
                      paths=["pr-7-sol-r1/review-run.json", "pr-7-codex-r1/review-run.json"])
    routes = r.repo.routes()
    routes[key(["api", f"repos/{r.repo.slug}/compare/main...{r.subject.head}"])] = [
        ok({"merge_base_commit": {"sha": r.repo.base_oid}})]
    r.fake.set_routes(routes)
    monkeypatch.setenv("LEDGER_DB", str(r.db))
    from functools import partial
    from review_gate.ledger_records import LedgerRecords
    policy = r.db.parent / "guards.json"
    policy.write_text(json.dumps({"version": 1, "patterns": list(r.port.guard_patterns)}))
    monkeypatch.setattr(cli, "LedgerRecords", partial(LedgerRecords, plugin_check=r.plugin_check))
    monkeypatch.setattr(cli, "GhTransport", lambda executable: r.fake.transport())
    monkeypatch.setattr(cli.StoreCheck, "shipped", lambda: r.store.check)
    before = events(r)
    code = cli.main(["import", "--store", str(directory), "--pr", r.repo.url,
                     "--guard-patterns", str(policy)])
    output = capsys.readouterr()
    assert code == 2 and output.err.startswith("import_path_identity_mismatch:"), (
        f"expected import_path_identity_mismatch, got code={code}, err={output.err!r}")
    assert events(r) == before, "CLI refusal changed receipts or attachments"
