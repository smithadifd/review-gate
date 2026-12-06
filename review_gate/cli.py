"""The ``review-gate`` command line.

    review-gate merge <PR URL> <full head sha> --items ID[,ID...] [--remediation=JOB[,JOB...]]
    review-gate check <PR URL> <full head sha> --items ID[,ID...] [--remediation=JOB[,JOB...]]
    review-gate recover <PR URL> <full head sha> --items ID[,ID...]
    review-gate import --store <absolute directory> --pr <PR URL>
    review-gate record < one-document.json
    review-gate item --pr <PR URL> [--lookup]

Valid bare merges refuse before dependency construction; use a policy-bound
library entry. For other verbs LEDGER_DB names an absolute database file;
unset or empty refuses ``records_unavailable``.
The recovery verb records an already completed merge and never merges. The record verb
reads one receipt document (at most 65536 bytes) from standard input. Check, record
and import accept --guard-patterns FILE when a ledger database is in use.
"""
from __future__ import annotations

import json
from pathlib import Path
import os
import shutil
import sys

from .gate import check
from .grammar import parse_merge_args
from .refusal import Refusal, refuse
from .gh import GhTransport
from .records import UnfilledRecords
from .ledger_records import LedgerRecords
from .recovery import run as recover
from .receipt_import import run as import_receipts
from .receipt_record import run as record_receipt
from .pr_item import run as resolve_item
from .store import StoreCheck


def _guard_file(argv):
    """Remove the policy option before the verb parser reads its own grammar."""
    remaining = [argv[0]]
    filename = None
    index = 1
    # Only these verb options consume the following token (not --remediation=).
    value_options = {"check": ("--items",), "import": ("--store", "--pr"), "record": ()}[argv[0]]
    while index < len(argv):
        token = argv[index]
        if token == "--":
            remaining.extend(argv[index:])
            break
        if token in value_options:
            remaining.extend(argv[index:index + 2])
            index += 2
            continue
        option, equals, value = token.partition("=")
        if option == "--guard-patterns":
            if filename is not None or (not equals and index + 1 == len(argv)) or (equals and not value):
                refuse("guard_file_malformed", "--guard-patterns requires one file")
            filename = value if equals else argv[index + 1]
            index += 1 if equals else 2
        else:
            remaining.append(token)
            index += 1
    if filename is None:
        refuse("guard_set_missing", "--guard-patterns FILE is required with a ledger database")
    try:
        data = Path(filename).read_text(encoding="utf-8")
    except OSError:
        refuse("guard_file_unreadable", "cannot read guard patterns file")
    except UnicodeError:
        refuse("guard_file_malformed", "guard patterns file is not UTF-8 JSON")
    try:
        value = json.loads(data)
    except ValueError:
        refuse("guard_file_malformed", "guard patterns file is not JSON")
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
            or not isinstance(value.get("patterns"), list)
            or not all(isinstance(pattern, str) for pattern in value["patterns"])):
        refuse("guard_file_malformed", "expected version 1 and a patterns array of strings")
    return remaining, value["patterns"]


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    runner = (resolve_item if argv and argv[0] == "item" else
              import_receipts if argv and argv[0] == "import" else
              record_receipt if argv and argv[0] == "record" else
              check if argv and argv[0] == "check" else
              recover if argv and argv[0] == "recover" else None)
    if runner is None:
        try:
            parse_merge_args(argv)
        except Refusal as refusal:
            sys.stderr.write(refusal.line() + "\n")
            return 2
        except Exception as exc:
            detail = " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
            sys.stderr.write(f"internal_error: stage arguments: {detail}\n")
            return 2
        sys.stderr.write(Refusal(
            "cli_merge_requires_policy_entry",
            "bare merge is retired; use a policy-bound library entry",
        ).line() + "\n")
        return 2
    database = os.environ.get("LEDGER_DB")
    try:
        if database and argv[0] in ("check", "record", "import"):
            argv, patterns = _guard_file(argv)
            records = LedgerRecords(database, guard_patterns=patterns)
        else:
            records = LedgerRecords(database) if database else UnfilledRecords()
    except Refusal as refusal:
        sys.stderr.write(refusal.line() + "\n")
        return 2
    return runner(
        argv,
        records=records,
        gh=GhTransport(shutil.which("gh")),
        store_check=StoreCheck.shipped(),
        out=sys.stdout,
        err=sys.stderr,
    )


if __name__ == "__main__":
    sys.exit(main())
