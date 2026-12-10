"""The file store: its folder checks, its index and the receipt files the index names.

Ported from the toolkit's receipt reader, with its refusal names kept byte for
byte (``docs/reader-name-map.md``). The folder checks are the ones in
``store``, read here under the file store's names. It writes nothing. Nothing
on the merge path calls it, so ``LedgerRecords`` answers are what they were.

A receipt is the JSON its indexed bytes hold. It needs no ``tier`` and does
not go through ``receipt_document.project_document``.

A divergence waiver at ``divergence/pr-<n>-waiver.json`` in the store is passed
over unread. That is the name its writer gives it; whether the toolkit's reader
accepts the same set of names is unverified.
"""
from __future__ import annotations

import hashlib
import json
import os
import re

from .receipt_document import DIGEST
from .refusal import Refusal, refuse
from .store import StoreCheck, _chain, _identity, _read_bytes, _refuse_in_roots
from .store import check_store as _check_folder

INDEX = "review-run.index"
RECEIPT = "review-run.json"
# A whole store-relative path, so it is only ever used with ``fullmatch``.
DIVERGENCE_WAIVER = re.compile(r"divergence/pr-[1-9][0-9]*-waiver\.json")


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
    path = os.path.join(store, INDEX)
    if os.path.islink(path):
        refuse("receipt_index_symlink", path)
    if not os.path.lexists(path):
        refuse("receipt_index_missing", f"{path} (the review runner writes it beside its receipts)")
    try:
        text = _read_bytes(path, "receipt_index_unreadable", single_link=True).decode("utf-8")
    except UnicodeDecodeError:
        refuse("receipt_index_unparseable", path)
    entries = set()
    for number, line in enumerate(text.splitlines(), 1):
        fields = line.split("\t")
        if len(fields) != 7 or not DIGEST.fullmatch(fields[0]) or not fields[1]:
            refuse("receipt_index_unparseable", f"{path} line {number}")
        entries.add((fields[0], fields[1]))
    return entries


def indexed_receipts(base: str) -> list:
    """Every receipt under the resolved store ``base``, as (path, doc), each one the index names.

    A symlinked directory or ``*.json``, or a path that resolves outside the
    store, is refused by name: skipping it would let a blocking receipt hide.
    A divergence waiver is not a receipt: it is neither read nor returned.
    """
    index = read_index(base)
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
            path = os.path.join(root, name)
            relative = os.path.relpath(path, base).replace(os.sep, "/")
            # The waiver's path with a newline after it does not end in ".json"; it is refused, not ignored.
            if not name.endswith(".json") and not DIVERGENCE_WAIVER.fullmatch(relative.rstrip("\n")):
                continue
            real = os.path.realpath(path)
            if os.path.islink(path) or os.path.commonpath([base, real]) != base:
                refuse("receipt_symlink", path)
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
            found.append((path, doc))
    return found
