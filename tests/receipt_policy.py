"""Synthetic caller policy for receipt integration fixtures."""
from functools import partial

from review_gate import receipt_cells, receipt_document, receipt_writer

GUARD_PATTERNS = ("docs/**", "src/core/*.py")
derive_document = partial(receipt_document.derive_document, guard_patterns=GUARD_PATTERNS)
prepare_receipt = partial(receipt_writer.prepare_receipt, guard_patterns=GUARD_PATTERNS)
VerifiedHistory = partial(receipt_writer.VerifiedHistory, guard_patterns=GUARD_PATTERNS)
guard_match = partial(receipt_cells.guard_match, guard_patterns=GUARD_PATTERNS)
tag_cell = partial(receipt_cells.tag_cell, guard_patterns=GUARD_PATTERNS)
repeat_problem = partial(receipt_cells.repeat_problem, guard_patterns=GUARD_PATTERNS)
