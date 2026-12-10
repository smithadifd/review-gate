# Receipt reader refusal names

review-gate is gaining its own copy of the toolkit's receipt reader. This map
says, for each refusal the toolkit's reader makes, what each review-gate path
answers. It is written before the ported code so the names are fixed first.

The two paths:

- **File store**: the ported reader over receipt documents in a store folder.
- **Ledger records**: `LedgerRecords`, the records port the merge command reads.

Two rules:

1. The file-store path keeps the toolkit's name byte for byte.
2. The ledger-records path keeps its existing answers. Porting changes none.

## Names raised by `review_gate/reconcile.py`

Cells, finding ids, diff hunks, reconcile, carry and finding validation.

| Toolkit name | Fault | File store | Ledger records |
|---|---|---|---|
| `cell_word_unknown` | a `reach`, `breaks` or `evidence` word outside the rubric | `cell_word_unknown` | `receipt_contradictory`, with a detail that starts `cell_word_unknown:` |
| `reconcile_diff_unparseable` | a diff that does not follow `git diff --unified=0` | `reconcile_diff_unparseable` | not offered: it reads no diff |
| `receipt_rubric_unknown` | rubric fields with no `severity_rubric`, or a version other than `v2` | `receipt_rubric_unknown` | `receipt_document_shape` for a counted document |
| `receipt_findings_unparseable` | a malformed entry, list, reconcile record or `cells` object | `receipt_findings_unparseable` | see below |
| `receipt_contradictory` | stored counts or cells that the entries do not give | `receipt_contradictory` | `receipt_contradictory` |

The ledger-records path checks documents with its own rules. For a document the
file store calls `receipt_findings_unparseable` it answers by the fault
(`receipt_document_shape`, `receipt_cell_unknown` and others). It does not
check every field the file store checks: a finding's `fix` and a carried
entry's `raised_round` are two it ignores, so a bad value there refuses on the
file store only.

The ported functions that read guard patterns take them from the caller and
refuse `guard_set_missing` or `guard_set_malformed`, as the ledger-records path
does. The toolkit reads its own table, so it has no name for either.

## Names raised by `review_gate/file_store.py`

The store folder checks, the index and the receipt files. The ledger-records
path reads no index and no receipt file.

| Toolkit name | Fault | File store | Ledger records |
|---|---|---|---|
| `receipt_store_missing`, `receipt_store_symlink`, `receipt_store_unresolvable`, `receipt_store_permissions` | the store folder itself | the same name | the same name, from `review_gate/store.py` |
| `receipt_store_in_handback`, `receipt_store_in_lane_root`, `receipt_store_lane_writable`, `receipt_store_in_temp_root`, `receipt_store_in_sandbox_root` | the store overlaps a place a lane can write | the same name | the same name, from `review_gate/store.py` |
| `receipt_temp_roots_unreadable`, `receipt_sandbox_roots_unreadable` | a root list or the home directory cannot be read | the same name | the same name, from `review_gate/store.py` |
| `receipt_reader_failed` | a stray filesystem or parse error in a store check; which errors the toolkit's own wrapper turns into it was not compared | `receipt_reader_failed` | `receipt_reader_failed` |
| `receipt_unreadable` | a directory inside the store cannot be listed | `receipt_unreadable` | `receipt_store_unreadable` |
| `receipt_index_symlink`, `receipt_index_missing`, `receipt_index_unreadable`, `receipt_index_unparseable` | `review-run.index` is a symlink, absent, not a readable file, or has a line outside its seven fields | the same name | not offered |
| `receipt_hardlinked` | the index or a receipt has a second link | `receipt_hardlinked` | not offered; its database files refuse `db_hardlinked` |
| `receipt_symlink` | a symlinked directory or `*.json`, or one that resolves outside the store | `receipt_symlink` | not offered |
| `receipt_unrecognised` | a `*.json` that is neither `review-run.json` nor a divergence waiver at its path, or that waiver path with a newline after it | `receipt_unrecognised` | not offered |
| `receipt_not_indexed` | no index line names these bytes at this path | `receipt_not_indexed` | not offered |
| `receipt_unparseable` | a receipt is not a readable regular file or not JSON | `receipt_unparseable` | not offered |

A receipt needs no `tier` here and does not go through the document projection
the ledger-records path uses.

## Cases that differ by path

| Case | File store | Ledger records |
|---|---|---|
| receipts name another head | `receipt_stale_head` (not ported yet) | `receipts_missing`: receipts of another head are not read |
| a document with `rerun_of` | no name of its own: the toolkit reader groups read so far do not mention `rerun_of`, and none is added | `receipt_settlement_unsupported` |
| settlement shapes in the event payload | there is no event payload; a document's settlement faults keep the names below | `receipt_settlement_unsupported` |
| a `fixed_by_delta` entry outside a verified settled sibling | `receipt_contradictory` | `receipt_settlement_invalid` |
| a `hardened_carried` entry in another cell (the toolkit accepts it) | `receipt_findings_unparseable` | `receipt_document_inconsistent`, unless `resolved_carried` names it |
| a `nits_carried` entry stored `nit` whose tags give a block, with no `cell_reason` or one such as `unprobed`, `guard-file` or an unknown word (the toolkit accepts it) | `receipt_contradictory` | accepted |
| model document faults | not ported yet; their names come with the model policy | not offered |
| a directory inside the store cannot be listed | `receipt_unreadable` | `receipt_store_unreadable`, from the store check in `review_gate/store.py` |
| a divergence waiver file in the store (the toolkit skips it) | skipped unread at `divergence/pr-<n>-waiver.json` only (`<n>`: ASCII digits, no leading zero), the writer's name for it; whether the toolkit's pattern accepts the same set is unverified | not offered |

## Names for later port steps

These toolkit names are not raised by review-gate's file-store path yet. They
stay byte for byte when their code is ported.

- Tier: `receipt_tier_invalid`.
- Receipt files: `receipt_missing`.
- Sibling receipts: `receipt_adjudication_invalid`,
  `receipt_settlement_invalid`, `receipt_reparse_invalid`,
  `receipt_reparse_chain_stale`.
