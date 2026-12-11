"""The file store: its folder checks, its index, the receipt files and their siblings.

Ported from the toolkit's receipt reader, with its refusal names kept byte for
byte (``docs/reader-name-map.md``). The folder checks are the ones in
``store``, read here under the file store's names. It writes nothing. Nothing
on the merge path calls it, so ``LedgerRecords`` answers are what they were.

A receipt is the JSON its indexed bytes hold. It needs no ``tier`` and does
not go through ``receipt_document.project_document``.

A divergence waiver at ``divergence/pr-<n>-waiver.json`` in the store is passed
over unread. That is the name its writer gives it; whether the toolkit's reader
accepts the same set of names is unverified.

``collect`` and ``read_in_place`` are the sibling readers' entry points; the
sibling rules are in ``file_siblings``. They run the folder checks of
``check_store`` and not the temp and sandbox root checks: a gated command runs
``check_gated_store`` first.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import NamedTuple

from . import file_siblings
from .receipt_document import DIGEST
from .refusal import Refusal, refuse
from .store import StoreCheck, _chain, _identity, _read_bytes, _refuse_in_roots
from .store import check_store as _check_folder

INDEX = "review-run.index"
RECEIPT = "review-run.json"
# A whole store-relative path, so it is only ever used with ``fullmatch``.
DIVERGENCE_WAIVER = re.compile(r"divergence/pr-[1-9][0-9]*-waiver\.json")


class Receipt(NamedTuple):
    path: str
    relative: str
    digest: str
    doc: object


def _named(call):
    """Run a folder check under the file store's names; a stray error refuses by name.

    ``store`` answers a directory it cannot list below the store as
    ``receipt_store_unreadable`` for the ledger-records path; the file store's
    name is ``receipt_unreadable``.
    """
    try:
        return call()
    except Refusal as exc:
        if exc.name == "receipt_store_unreadable":
            refuse("receipt_unreadable", exc.detail)
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        refuse("receipt_reader_failed", f"{type(exc).__name__}: {exc}")


def check_store(store: str) -> str:
    """Refuse a store that overlaps a lane-writable root the reader can name; return its resolved path."""
    return _named(lambda: _check_folder(store))


def check_gated_store(store: str, *, store_check: StoreCheck) -> str:
    """The check a gated command runs first, with no pull request input; return the resolved store.

    ``check_store``, then the temp and sandbox write roots, then the index and
    every receipt file against it. ``store_check`` holds the root lists, the
    environment and the temp directory; a command passes
    ``StoreCheck.shipped()``.
    """

    def run() -> str:
        real = store_check.check_root(store)
        indexed_receipts(real)
        return real

    return _named(run)


def check_store_in_temp_root(store: str, *, store_check: StoreCheck) -> None:
    """Refuse a store, made yet or not, that a gated command would refuse as under a temp root.

    A store that does not exist yet is placed by its nearest existing ancestor.
    """

    def run() -> None:
        resolved = os.path.realpath(store)
        _refuse_in_roots(
            store_check.temp_roots(), _identity(resolved, store), _chain(resolved, store), store,
            "receipt_store_in_temp_root", "temp root",
        )

    _named(run)


def read_index(store: str) -> set:
    """The (sha256, store-relative path) pairs the review runner recorded.

    Each line is seven tab-separated fields: the first a 64-character
    lowercase hex digest, the second a path that is not empty. Any other line,
    a blank one included, refuses the whole index.
    """
    return set(_index_lines(store))


def _index_lines(store: str) -> list:
    """``read_index``'s pairs in the order they were appended."""
    path = os.path.join(store, INDEX)
    if os.path.islink(path):
        refuse("receipt_index_symlink", path)
    if not os.path.lexists(path):
        refuse("receipt_index_missing", f"{path} (the review runner writes it beside its receipts)")
    try:
        text = _read_bytes(path, "receipt_index_unreadable", single_link=True).decode("utf-8")
    except UnicodeDecodeError:
        refuse("receipt_index_unparseable", path)
    entries = []
    for number, line in enumerate(text.splitlines(), 1):
        fields = line.split("\t")
        if len(fields) != 7 or not DIGEST.fullmatch(fields[0]) or not fields[1]:
            refuse("receipt_index_unparseable", f"{path} line {number}")
        entries.append((fields[0], fields[1]))
    return entries


def indexed_receipts(base: str) -> list:
    """Every receipt under the resolved store ``base``, as (path, doc), each one the index names.

    A symlinked directory or ``*.json``, or a path that resolves outside the
    store, is refused by name: skipping it would let a blocking receipt hide.
    A divergence waiver is not a receipt: it is neither read nor returned.
    A receipt the index names and the store no longer holds is not noticed
    here; ``collect`` notices it.
    """
    return [(receipt.path, receipt.doc) for receipt in _walk(base, read_index(base))]


def _walk(base: str, index: set) -> list:
    found = []

    def unlistable(error):
        refuse("receipt_unreadable", str(getattr(error, "filename", None)))

    for root, dirs, files in os.walk(base, followlinks=False, onerror=unlistable):
        # Sorted in place, so the first refusal names the same receipt on every filesystem.
        dirs.sort()
        for name in dirs:
            path = os.path.join(root, name)
            if os.path.islink(path):
                refuse("receipt_symlink", path)
        for name in sorted(files):
            if not name.endswith(".json"):
                continue
            path = os.path.join(root, name)
            real = os.path.realpath(path)
            if os.path.islink(path) or os.path.commonpath([base, real]) != base:
                refuse("receipt_symlink", path)
            relative = os.path.relpath(path, base).replace(os.sep, "/")
            # After the symlink check: a link at the waiver's path still refuses.
            if DIVERGENCE_WAIVER.fullmatch(relative):
                continue
            if name != RECEIPT:
                refuse("receipt_unrecognised", f"{path} (only review-run.json written by scripts/review run counts)")
            data = _read_bytes(path, "receipt_unparseable", single_link=True)
            digest = hashlib.sha256(data).hexdigest()
            if (digest, relative) not in index:
                refuse(
                    "receipt_not_indexed",
                    f"{path} sha256={digest} (the review runner's index names no receipt with these bytes here)",
                )
            try:
                doc = json.loads(data.decode("utf-8"))
            except ValueError:
                refuse("receipt_unparseable", path)
            found.append(Receipt(path, relative, digest, doc))
    return found


def _refuse_gone(base: str, lines: list, receipts: list) -> None:
    """Refuse a store whose index names a receipt file that is no longer there.

    Reading on without it could let an older round, or the receipt a sibling
    replaces, count in its place. One absence is passed over: a sibling that a
    rerun retired, which is one whose receipt's present bytes were indexed after
    the sibling was.
    """
    present = {receipt.relative: receipt.digest for receipt in receipts}
    last = {relative: number for number, (_, relative) in enumerate(lines)}
    for relative, number in sorted(last.items()):
        if relative in present or relative.rpartition("/")[2] != RECEIPT:
            continue
        directory, kind = file_siblings.place(relative)
        source = f"{directory}/{RECEIPT}"
        if kind and source in present and (present[source], source) in lines[number + 1:]:
            continue
        refuse(
            "receipt_indexed_file_missing",
            f"{os.path.join(base, relative)} (the index names a receipt the store no longer holds)",
        )


def _refusing(call):
    """``_named``, and a document of an unexpected shape refuses too instead of raising."""
    try:
        return _named(call)
    except (TypeError, KeyError, AttributeError, RecursionError) as exc:
        refuse("receipt_reader_failed", f"{type(exc).__name__}: {exc}")


def _read_store(store: str) -> tuple:
    """(resolved store, every receipt), after the folder checks; nothing indexed may be gone."""

    def run() -> tuple:
        real = _check_folder(store)
        lines = _index_lines(real)
        receipts = _walk(real, set(lines))
        _refuse_gone(real, lines, receipts)
        return real, receipts

    return _refusing(run)


def collect(store: str) -> list:
    """Every receipt of the store, as (path, doc), siblings included, in walk order.

    Refuses ``receipt_indexed_file_missing`` when a receipt the index names is
    gone, unless a rerun retired that sibling (``_refuse_gone``).
    """
    return [(receipt.path, receipt.doc) for receipt in _read_store(store)[1]]


def _snapshot(found) -> list:
    return sorted((path, json.dumps(doc, sort_keys=True)) for path, doc in found)


def _verified(store: str, found: list, guard_patterns) -> file_siblings.Verified:
    """The siblings of the store as it is now; ``found`` must be all of its receipts.

    The store is read again: a receipt that went since ``collect`` refuses, and
    so does a ``found`` that leaves one out or holds other contents
    (``receipt_store_changed``).
    """
    real, receipts = _read_store(store)

    def run() -> file_siblings.Verified:
        if _snapshot(found) != _snapshot((receipt.path, receipt.doc) for receipt in receipts):
            refuse("receipt_store_changed", f"{real} (the receipts given are not the ones the store holds)")
        return file_siblings.verify(real, receipts, guard_patterns=guard_patterns)

    return _refusing(run)


def read_in_place(store: str, found: list, *, guard_patterns=None) -> tuple:
    """(replaced paths, verified settled siblings, reparsed paths) of ``collect``'s answer.

    A reader skips the replaced paths, so each receipt's last sibling stands for
    it, and passes ``settled`` true to ``reconcile.refuse_cell_contradictions``
    for the settled ones. The third set is always empty: reparses are retired.
    ``guard_patterns`` is the caller's, and re-derives the cells of the findings
    a settlement moved.
    """
    view = _verified(store, found, guard_patterns)
    return view.replaced, set(view.settlements.values()), set()


def adjudications(store: str, found: list, *, guard_patterns=None) -> dict:
    """Each adjudicated receipt's path to its adjudication's, after every check of ``read_in_place``."""
    return _verified(store, found, guard_patterns).adjudications


def settlements(store: str, found: list, *, guard_patterns=None) -> dict:
    """Each settled receipt's path to its settled sibling's, after every check of ``read_in_place``."""
    return _verified(store, found, guard_patterns).settlements


def reparsings(store: str, found: list, *, guard_patterns=None) -> dict:
    """Always empty: a store holding a reparse refuses, as every check of ``read_in_place`` does."""
    _verified(store, found, guard_patterns)
    return {}
