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
takes no argument: it reads one receipt document (at most 65536 bytes) from standard input.
"""
from __future__ import annotations

import os
import shutil
import sys

from .gate import check
from .grammar import parse_merge_args
from .refusal import Refusal
from .gh import GhTransport
from .records import UnfilledRecords
from .ledger_records import LedgerRecords
from .recovery import run as recover
from .receipt_import import run as import_receipts
from .receipt_record import run as record_receipt
from .pr_item import run as resolve_item
from .store import StoreCheck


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
    return runner(
        argv,
        records=LedgerRecords(database) if database else UnfilledRecords(),
        gh=GhTransport(shutil.which("gh")),
        store_check=StoreCheck.shipped(),
        out=sys.stdout,
        err=sys.stderr,
    )


if __name__ == "__main__":
    sys.exit(main())
