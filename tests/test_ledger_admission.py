"""Plugin admission must leave only accepted imports available to later commands."""
import io
import json
import sys
from types import ModuleType

import pytest

from ledger_rig import plugin_check_for
from receipt_policy import GUARD_PATTERNS
from rig import make_store
from test_ledger_versions import build_root, refusal
from test_receipt_document import finding, receipt
from review_gate import cli
from review_gate.ledger_runtime import load_ledger
from review_gate.store import StoreCheck


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    root = build_root(store.root, "0.7.0", "0.7.0", tmp_path / "ran")
    (root / "ledger" / "extra.py").write_text("")
    # Restore the previous entries even when a successful import creates new keys.
    for name in ("ledger", "ledger.extra"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    return root, plugin_check_for(store.check, root)


def test_failed_import_removes_new_submodules(candidate):
    root, check = candidate
    (root / "ledger" / "__init__.py").write_text("from . import extra\nraise RuntimeError('broken plugin')\n")
    with pytest.raises(RuntimeError, match="broken plugin"):
        load_ledger(check)
    assert "ledger" not in sys.modules
    assert "ledger.extra" not in sys.modules


def test_failed_import_keeps_unrelated_imports(candidate, monkeypatch):
    root, check = candidate
    monkeypatch.setitem(sys.modules, "graphlib", None)
    del sys.modules["graphlib"]
    (root / "ledger" / "__init__.py").write_text("import graphlib\nraise RuntimeError('broken plugin')\n")
    assert "graphlib" not in sys.modules
    with pytest.raises(RuntimeError, match="broken plugin"):
        load_ledger(check)
    assert "graphlib" in sys.modules


def test_accepted_import_keeps_submodules(candidate):
    root, check = candidate
    (root / "ledger" / "__init__.py").write_text("from . import extra\n__version__ = '0.7.0'\n")
    module = load_ledger(check)
    assert sys.modules["ledger"] is module
    assert sys.modules["ledger.extra"] is module.extra


def test_failed_import_keeps_preexisting_submodules(candidate, monkeypatch):
    root, check = candidate
    sentinel = ModuleType("ledger.sentinel")
    monkeypatch.setitem(sys.modules, "ledger.sentinel", sentinel)
    (root / "ledger" / "__init__.py").write_text("raise RuntimeError('broken plugin')\n")
    with pytest.raises(RuntimeError, match="broken plugin"):
        load_ledger(check)
    assert sys.modules["ledger.sentinel"] is sentinel


@pytest.mark.parametrize("metadata", [[], "ledger-hooks", 7, None])
def test_non_object_manifest_refuses_before_execution(candidate, tmp_path, metadata):
    root, check = candidate
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(metadata))
    found = refusal(check)
    assert found.name == "ledger_plugin_invalid", found.line()
    assert found.detail == "the ledger-hooks manifest is not a JSON object"
    assert not (tmp_path / "ran").exists()


@pytest.mark.parametrize("declaration", ["", "__version__ = 7"], ids=["missing", "integer"])
def test_invalid_package_version_refuses_and_unloads(candidate, declaration):
    root, check = candidate
    (root / "ledger" / "__init__.py").write_text("from . import extra\n" + declaration)
    found = refusal(check)
    assert found.name == "ledger_version_unsupported", found.line()
    assert found.detail == "the ledger package version must equal the manifest's 0.7.0"
    assert "ledger" not in sys.modules
    assert "ledger.extra" not in sys.modules


def test_preimported_version_mismatch_does_not_evict_the_module(candidate):
    root, check = candidate
    existing = load_ledger(check)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "ledger-hooks", "version": "0.6.3"}))
    assert refusal(check).name == "ledger_version_unsupported"
    assert sys.modules["ledger"] is existing


def test_record_reports_non_object_manifest(candidate, tmp_path, monkeypatch, capsys):
    root, check = candidate
    (root / ".claude-plugin" / "plugin.json").write_text("[]")
    policy = tmp_path / "guards.json"
    policy.write_text(json.dumps({"version": 1, "patterns": GUARD_PATTERNS}))
    monkeypatch.setenv("LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(StoreCheck, "shipped", classmethod(lambda cls: check))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(receipt(finding()))))
    assert cli.main(["record", "--guard-patterns", str(policy)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("ledger_plugin_invalid:"), err


def test_failed_import_restores_existing_none_entry(candidate, monkeypatch):
    root, check = candidate
    monkeypatch.setitem(sys.modules, "ledger", None)
    (root / "ledger" / "__init__.py").write_text("raise RuntimeError('broken plugin')\n")
    with pytest.raises(RuntimeError, match="broken plugin"):
        load_ledger(check)
    assert sys.modules["ledger"] is None
