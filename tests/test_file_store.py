"""The file store: its folder checks, its index and the receipt files the index names."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from review_gate import file_store as fs
from review_gate.refusal import Refusal

from rig import make_store
from test_receipt_document import finding, receipt

# A receipt from before tiers: no `tier`, no rubric, no head.
LEGACY = {"pr": 7, "verdict": "approved", "open_bugs": 0}
RECEIPT = "pr-7-sol-r1/review-run.json"


def refused(call, *args, **kwargs) -> Refusal:
    with pytest.raises(Refusal) as caught:
        call(*args, **kwargs)
    return caught.value


def put(store, relative, document=LEGACY) -> bytes:
    data = document if isinstance(document, bytes) else json.dumps(document).encode("utf-8")
    path = store.root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def entry(data, relative) -> str:
    return "\t".join([hashlib.sha256(data).hexdigest(), relative, "a" * 40, "sol", "1", "7", ""])


def write_index(store, *entries) -> None:
    (store.root / "review-run.index").write_text("".join(f"{each}\n" for each in entries), encoding="utf-8")


def indexed(store, document=LEGACY, relative=RECEIPT) -> bytes:
    data = put(store, relative, document)
    write_index(store, entry(data, relative))
    return data


@pytest.fixture
def store(tmp_path):
    made = make_store(tmp_path, "receipts")
    indexed(made)
    return made


def both_reads(store):
    """The two ways a gated command reaches the receipt files: directly and behind the folder checks."""
    return (
        lambda: fs.indexed_receipts(str(store.root)),
        lambda: fs.check_gated_store(str(store.root), store_check=store.check),
    )


def names(store) -> list:
    return [refused(read).name for read in both_reads(store)]


def test_a_clean_store_reads(store):
    root = str(store.root)
    data = (store.root / RECEIPT).read_bytes()
    assert fs.read_index(root) == {(hashlib.sha256(data).hexdigest(), RECEIPT)}
    assert fs.indexed_receipts(root) == [(str(store.root / RECEIPT), LEGACY)]
    assert fs.check_store(root) == root
    assert fs.check_gated_store(root, store_check=store.check) == root


def whole_but_for_its_tier() -> dict:
    """A receipt the ledger-records projection would take, had it a tier."""
    document = json.loads(receipt(finding()))
    del document["tier"]
    return document


@pytest.mark.parametrize(
    "document", [whole_but_for_its_tier(), LEGACY, dict(LEGACY, note="x" * 70000)],
    ids=["no-tier", "legacy", "over-the-inline-limit"],
)
def test_a_receipt_with_no_tier_is_read_as_written(store, document):
    indexed(store, document)
    assert fs.indexed_receipts(str(store.root)) == [(str(store.root / RECEIPT), document)]
    assert fs.check_gated_store(str(store.root), store_check=store.check) == str(store.root)


def test_a_receipt_absent_from_the_index_refuses(store):
    put(store, "pr-7-opus-r1/review-run.json", dict(LEGACY, open_bugs=2))
    assert names(store) == ["receipt_not_indexed"] * 2


def test_an_edited_receipt_refuses_whatever_the_index_recorded(store):
    put(store, RECEIPT, dict(LEGACY, open_bugs=1))
    assert names(store) == ["receipt_not_indexed"] * 2


def test_indexed_bytes_at_another_path_refuse(store):
    put(store, "pr-8-sol-r1/review-run.json")
    assert names(store) == ["receipt_not_indexed"] * 2


def test_an_indexed_receipt_that_is_gone_is_not_returned(store):
    (store.root / RECEIPT).unlink()
    assert fs.indexed_receipts(str(store.root)) == []


def test_a_receipt_written_after_the_index_was_read_refuses_until_a_rerun(store, monkeypatch):
    real = fs.read_index
    late = "pr-7-opus-r1/review-run.json"

    def read_then_write(path):
        entries = real(path)
        data = put(store, late)
        write_index(store, entry((store.root / RECEIPT).read_bytes(), RECEIPT), entry(data, late))
        return entries

    monkeypatch.setattr(fs, "read_index", read_then_write)
    assert refused(fs.indexed_receipts, str(store.root)).name == "receipt_not_indexed"
    monkeypatch.setattr(fs, "read_index", real)
    assert len(fs.indexed_receipts(str(store.root))) == 2


def snapshot(root) -> dict:
    found = {}
    for path in [root, *sorted(root.rglob("*"))]:
        status = path.lstat()
        data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        found[str(path.relative_to(root))] = (status.st_mode, status.st_mtime_ns, data)
    return found


def test_reading_leaves_the_store_as_it_was(store):
    root = str(store.root)
    before = snapshot(store.root)
    fs.read_index(root)
    fs.indexed_receipts(root)
    fs.check_store(root)
    fs.check_gated_store(root, store_check=store.check)
    fs.check_store_in_temp_root(root, store_check=store.check)
    assert snapshot(store.root) == before


def test_a_refused_read_leaves_the_store_as_it_was(store):
    put(store, "pr-7-opus-r1/review-run.json", dict(LEGACY, open_bugs=2))
    before = snapshot(store.root)
    assert names(store) == ["receipt_not_indexed"] * 2
    assert snapshot(store.root) == before


NEAR_MISSES = {
    "six-fields": lambda good: good.rsplit("\t", 1)[0],
    "eight-fields": lambda good: good + "\t",
    "uppercase-digest": lambda good: good[:64].upper() + good[64:],
    "short-digest": lambda good: good[1:],
    "empty-path": lambda good: good.replace(RECEIPT, ""),
    "spaces-for-tabs": lambda good: good.replace("\t", " "),
    "bulleted": lambda good: "- " + good,
    "leading-space": lambda good: " " + good,
    "blank-line": lambda good: "",
    "fence": lambda good: "```",
}


@pytest.mark.parametrize("miss", sorted(NEAR_MISSES))
def test_an_index_line_outside_the_grammar_refuses_the_index(store, miss):
    good = entry((store.root / RECEIPT).read_bytes(), RECEIPT)
    write_index(store, good, NEAR_MISSES[miss](good))
    found = refused(fs.read_index, str(store.root))
    assert (found.name, found.detail.endswith(" line 2")) == ("receipt_index_unparseable", True), found


def test_an_index_that_is_not_utf8_refuses(store):
    # A lone bad byte: dropping or replacing it would not leave a line that refuses for another reason.
    (store.root / "review-run.index").write_bytes(b"\xff")
    assert refused(fs.read_index, str(store.root)).name == "receipt_index_unparseable"


def test_a_missing_index_refuses(store):
    (store.root / "review-run.index").unlink()
    assert names(store) == ["receipt_index_missing"] * 2


@pytest.mark.parametrize("target", ["copy", "nothing"])
def test_a_symlinked_index_refuses(store, target):
    index = store.root / "review-run.index"
    other = store.root.parent / "other-index"
    if target == "copy":
        other.write_bytes(index.read_bytes())
    index.unlink()
    index.symlink_to(other)
    assert names(store) == ["receipt_index_symlink"] * 2


@pytest.mark.parametrize("relative", ["review-run.index", RECEIPT])
def test_a_hardlinked_file_refuses(store, relative):
    os.link(store.root / relative, store.root.parent / "second-name")
    assert names(store) == ["receipt_hardlinked"] * 2


def test_an_index_that_is_not_a_file_refuses(store):
    (store.root / "review-run.index").unlink()
    (store.root / "review-run.index").mkdir()
    assert names(store) == ["receipt_index_unreadable"] * 2


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_a_symlinked_receipt_refuses(store, where):
    target = (store.root.parent if where == "outside" else store.root) / "kept"
    target.write_bytes((store.root / RECEIPT).read_bytes())
    (store.root / RECEIPT).unlink()
    (store.root / RECEIPT).symlink_to(target)
    assert names(store) == ["receipt_symlink"] * 2


def test_a_symlinked_directory_refuses(store):
    elsewhere = store.root.parent / "elsewhere"
    elsewhere.mkdir()
    (store.root / "linked").symlink_to(elsewhere, target_is_directory=True)
    assert names(store) == ["receipt_symlink"] * 2


def test_a_receipt_that_resolves_outside_the_base_given_refuses(store):
    alias = store.root.parent / "alias"
    alias.symlink_to(store.root, target_is_directory=True)
    assert refused(fs.indexed_receipts, str(alias)).name == "receipt_symlink"


def test_another_json_file_refuses(store):
    put(store, "pr-7-sol-r1/notes.json")
    assert names(store) == ["receipt_unrecognised"] * 2


WAIVER = "divergence/pr-7-waiver.json"


@pytest.mark.parametrize("relative", [WAIVER, "divergence/pr-1-waiver.json", "divergence/pr-1090-waiver.json"])
def test_a_divergence_waiver_is_passed_over_unread(store, relative):
    put(store, relative, b"{")  # not JSON and not indexed, and then not openable: a read would refuse
    (store.root / relative).chmod(0)
    root = str(store.root)
    assert fs.indexed_receipts(root) == [(str(store.root / RECEIPT), LEGACY)]
    assert fs.check_gated_store(root, store_check=store.check) == root


WAIVER_NEAR_MISSES = {
    "store-root": "pr-7-waiver.json",
    "other-directory": "other/pr-7-waiver.json",
    "deeper-directory": "divergence/old/pr-7-waiver.json",
    "directory-below-another": "pr-7-sol-r1/divergence/pr-7-waiver.json",
    "leading-zero": "divergence/pr-07-waiver.json",
    "zero": "divergence/pr-0-waiver.json",
    "no-digits": "divergence/pr--waiver.json",
    "non-ascii-digit": "divergence/pr-\u0667-waiver.json",
    "non-ascii-later-digit": "divergence/pr-7\u0667-waiver.json",
    "directory-case": "Divergence/pr-7-waiver.json",
    "prefix-case": "divergence/PR-7-waiver.json",
    "suffix-case": "divergence/pr-7-Waiver.json",
    "text-before-the-directory": "old-divergence/pr-7-waiver.json",
    "text-before-the-name": "divergence/old-pr-7-waiver.json",
    "text-after-the-number": "divergence/pr-7x-waiver.json",
    "text-after-the-name": "divergence/pr-7-waiver-old.json",
    "second-extension": "divergence/pr-7-waiver.json.json",
    "trailing-newline": "divergence/pr-7-waiver.json\n",
    "newline-before-the-extension": "divergence/pr-7-waiver\n.json",
    "newline-after-the-directory": "divergence\n/pr-7-waiver.json",
}


@pytest.mark.parametrize("miss", sorted(WAIVER_NEAR_MISSES))
def test_a_near_miss_of_the_waiver_path_refuses(store, miss):
    put(store, WAIVER_NEAR_MISSES[miss])
    assert names(store) == ["receipt_unrecognised"] * 2


@pytest.mark.parametrize("where", ["outside", "inside", "nowhere"])
def test_a_symlink_at_the_waiver_path_refuses(store, where):
    target = (store.root if where == "inside" else store.root.parent) / "kept"
    if where != "nowhere":
        target.write_bytes(b"{}")
    (store.root / "divergence").mkdir()
    (store.root / WAIVER).symlink_to(target)
    assert names(store) == ["receipt_symlink"] * 2


def test_a_symlinked_waiver_directory_refuses(store):
    elsewhere = store.root.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "pr-7-waiver.json").write_bytes(b"{}")
    (store.root / "divergence").symlink_to(elsewhere, target_is_directory=True)
    assert names(store) == ["receipt_symlink"] * 2


def test_a_waiver_that_resolves_outside_the_base_given_refuses(store):
    put(store, WAIVER)
    (store.root / RECEIPT).unlink()  # so the waiver is the only file that can resolve outside
    alias = store.root.parent / "alias"
    alias.symlink_to(store.root, target_is_directory=True)
    assert refused(fs.indexed_receipts, str(alias)).name == "receipt_symlink"


def test_a_file_that_is_not_json_by_name_is_not_read(store):
    put(store, "pr-7-sol-r1/output.txt", b"not a receipt")
    assert len(fs.indexed_receipts(str(store.root))) == 1


def test_a_receipt_that_is_not_a_regular_file_refuses(store):
    (store.root / RECEIPT).unlink()
    os.mkfifo(store.root / RECEIPT)
    assert names(store) == ["receipt_unparseable"] * 2


@pytest.mark.parametrize("data", [b"{", b"\xff"], ids=["not-json", "not-utf8"])
def test_indexed_bytes_that_do_not_parse_refuse(store, data):
    indexed(store, data)
    assert names(store) == ["receipt_unparseable"] * 2


def reverse_listings(monkeypatch) -> None:
    real = os.scandir

    class Reversed:
        def __init__(self, path="."):
            with real(path) as found:
                self.entries = iter(sorted(found, key=lambda each: each.name, reverse=True))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.entries)

        def close(self):
            pass

    monkeypatch.setattr(os, "scandir", Reversed)


@pytest.mark.parametrize(
    "first, second",
    [("a/notes.json", "b/notes.json"), ("c/a.json", "c/b.json")],
    ids=["directories", "files"],
)
def test_the_first_refusal_does_not_depend_on_listing_order(store, monkeypatch, first, second):
    put(store, first)
    put(store, second)
    reverse_listings(monkeypatch)
    assert refused(fs.indexed_receipts, str(store.root)).detail.startswith(str(store.root / first))


@pytest.fixture
def hidden(store):
    directory = store.root / "hidden"
    directory.mkdir()
    directory.chmod(0)
    yield directory
    directory.chmod(0o700)


def test_an_unlistable_directory_stops_the_receipt_walk(store, hidden):
    found = refused(fs.indexed_receipts, str(store.root))
    assert (found.name, found.detail) == ("receipt_unreadable", str(hidden))


def test_an_unlistable_directory_has_one_name_on_each_path(store, hidden):
    root = str(store.root)
    assert refused(fs.check_store, root).name == "receipt_unreadable"
    assert refused(fs.check_gated_store, root, store_check=store.check).name == "receipt_unreadable"
    assert refused(store.check.check, store.paths).name == "receipt_store_unreadable"


def test_the_folder_checks_answer_by_their_own_names(store):
    store.root.chmod(0o770)
    root = str(store.root)
    assert refused(fs.check_store, root).name == "receipt_store_permissions"
    assert refused(fs.check_gated_store, root, store_check=store.check).name == "receipt_store_permissions"


def test_a_stray_error_refuses_by_name(store):
    path = str(store.root) + "\0"
    assert refused(fs.check_store, path).name == "receipt_reader_failed"
    assert refused(fs.check_store_in_temp_root, path, store_check=store.check).name == "receipt_reader_failed"


@pytest.mark.parametrize(
    "root, name",
    [("lane_tmp", "receipt_store_in_temp_root"), ("user_home", "receipt_store_in_sandbox_root")],
)
def test_the_gated_check_refuses_a_lane_writable_root_before_it_reads_the_index(store, root, name):
    base = store.lane_tmp if root == "lane_tmp" else store.user_home / ".npm" / "_logs"
    inner = base / "receipts"
    inner.mkdir(parents=True, mode=0o700)
    assert fs.check_store(str(inner)) == str(inner)
    assert refused(fs.check_gated_store, str(inner), store_check=store.check).name == name


def test_the_temp_root_check_places_a_store_that_is_not_made_yet(store):
    under = str(store.lane_tmp / "not-made" / "receipts")
    above = str(store.lane_tmp.parent)
    apart = str(store.root.parent / "not-made")
    assert refused(fs.check_store_in_temp_root, under, store_check=store.check).name == "receipt_store_in_temp_root"
    assert refused(fs.check_store_in_temp_root, above, store_check=store.check).name == "receipt_store_in_temp_root"
    assert fs.check_store_in_temp_root(apart, store_check=store.check) is None
    assert not os.path.exists(apart)
