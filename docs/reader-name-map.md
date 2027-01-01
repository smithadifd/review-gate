# Receipt reader refusal names

review-gate is gaining its own copy of the receipt reader in the toolkit, a
private repository of the author's that review-gate does not need to run. This
map says, for each refusal the toolkit's reader makes, what each review-gate path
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

A path that normalizes to nothing (`.`, `./`, `a/..`) is read as empty by the
file store's matcher and as `.` by the ledger-records matcher. The file store
takes both readings (`reconcile.EMPTY_PATH_READINGS`): a stored cell, a repeat
and an excuse for guard-list drift must each hold under both, and a carried nit
is re-derived when either gives it a block. This can only refuse more. The
ledger-records path reads such a path as `.` alone, as before. One thing takes
the empty reading alone: `carry_guard_file_drift`, which projects the next
round's input and accepts nothing.

## Names raised by `review_gate/file_store.py`

The store folder checks, the index and the receipt files. The ledger-records
path reads no index and no receipt file.

`file_store.diagnose` reports these same names and details at each independent
failure, including multiple sites under one name. Count by `(path, kind,
locator)`, not by name alone. For example, malformed unindexed bytes can
give both `receipt_not_indexed` and `receipt_unparseable`. A malformed
seven-field index line instead makes membership `cannot_assess`, with
that line's ID in `blocked_by`. A failed archive read likewise blocks digest
comparison. Neither case supplies a refusal or a pass for the blocked check.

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
| `receipt_unrecognised` | a `*.json` that is neither `review-run.json` nor a divergence waiver at its path | `receipt_unrecognised` | not offered |
| `receipt_not_indexed` | no index line names these bytes at this path | `receipt_not_indexed` | not offered |
| `receipt_unparseable` | a receipt is not a readable regular file or not JSON | `receipt_unparseable` | not offered |

A receipt needs no `tier` here and does not go through the document projection
the ledger-records path uses.

## Names raised by the sibling readers

`collect`, `read_in_place`, `adjudications`, `settlements` and `reparsings` in
`review_gate/file_store.py`, with the sibling rules in
`review_gate/file_siblings.py`. They check every receipt in the store, so one
refused sibling refuses the store: nothing falls back to its source or to an
earlier round.

| Toolkit name | Fault | File store | Ledger records |
|---|---|---|---|
| `receipt_adjudication_invalid` | an adjudication marker or directory without the other, no receipt beside it, another receipt or other bytes named, or the sibling rules in `review_gate/settlement.py` | the same name | the same name, or `receipt_sibling_chain_invalid` |
| `receipt_settlement_invalid` | the same faults of a settled sibling, a changed path field, a lane turn or a block's answer that breaks the lane words below, or an archived output that is absent, not the store's own regular file, at another path or with another digest | the same name | the same name, or `receipt_sibling_chain_invalid`; no output is replayed and no lane word is checked |
| `receipt_reparse_invalid` | a `-reparsed` directory whose document has no `reparsed_from` | the same name | not offered |
| none | a document with `reparsed_from`, any value | `receipt_reparse_unsupported` | `receipt_reparse_unsupported` |
| none | an entry whose `settle` object has `group` or kind `group-member` | `receipt_settlement_group_unsupported` | `receipt_settlement_group_unsupported` |
| `receipt_contradictory` | a finding a settlement moved whose tags give another cell, or an adjudication with a `fixed_by_delta` entry | `receipt_contradictory` | the moved finding's case was not compared; the adjudication is `receipt_settlement_invalid` |
| none | the index names a receipt file the store no longer holds | `receipt_indexed_file_missing` | not offered |
| none | the receipts given to a sibling reader are not all of the store's, as it holds them now | `receipt_store_changed` | not offered |
| none | a guard pattern with a `**` segment that normalizing changes | `guard_pattern_unnormalized` | accepted |
| none | no guard patterns, an empty list included, or a value that is not a list of strings | `guard_set_missing`, `guard_set_malformed` | an empty set is accepted; the other two have the same names |
| `receipt_reader_failed` | a document of a shape the sibling rules cannot compare | `receipt_reader_failed` | not compared |

One absent receipt is passed over: a sibling that a rerun retired, which is one
whose receipt's present bytes were indexed after the sibling was.

## Lane words

Spelled in `review_gate/file_siblings.py` and nowhere else in the package, as the
toolkit's tests give them:

| Name | Holds |
|---|---|
| `REVIEW_LANE_KINDS` | the review lanes and their launch kinds: `sol` with `lane-launch`, `claude-empirical` with `claude-p` |
| `FALLBACK_LANE` | `codex` |
| `FALLBACK_FOR` | `sol`, the review lane whose rows the fallback stands in for |
| `LANE_FAMILIES` | all three lanes with their families, in `ledger_records.family`'s words |

A settled sibling refuses `receipt_settlement_invalid` unless:

- each lane turn it records (a lane probe, its second turn, a `settle_open`
  record) names a review lane, that lane's launch kind and a served model of that
  lane's family. The fallback word is no review lane.
- a block's first turn and a block's `open` answer are of the family of the lane
  the receipt names, and a `disagree` answer is not. A lane outside
  `LANE_FAMILIES` has no family. This is asked on top of the served model's
  family. Hardens, quotes and probe runs are not held to the lane.

One fallback settlement is taken: a Sol row (`<row>-sol-r<N>`) whose round 2 ran
on the fallback lane, with an OpenAI-family served model, may settle blocks that
a `sol` round raised, by a probe run or a lane probe, with no harden resolved and
no adjudication between.

The ledger-records path checks none of this: there a record's `lane` and
`launch_kind` carry no authority, as before.

## Where `settlement` and the toolkit differ

The file store reads siblings through `review_gate/settlement.py`, so two of its
differences from the toolkit apply here. What each admits and refuses was seen by
running both readers on synthetic stores; parity beyond those is unverified.

**Family derivation.** `settlement` takes a family from `served_model`; the
toolkit takes it from the lane name. The file store asks both, so on the
synthetic stores it accepted no settlement the toolkit refused. Refused here and
accepted by the toolkit:

- A finding raised by a document that names another `lane` in the same row,
  outside the one fallback settlement above. That includes a fallback round after
  round 2, one that resolves a harden, settles by a quote or was adjudicated, and
  a `sol` round settling what a fallback round raised.
- A block whose served model's family is not the family of the lane the receipt
  names, where the turns or the answer follow the lane.

**Adjudication of carried findings.** An adjudication here may not drop or
resolve a carried finding (`receipt_adjudication_invalid`); the toolkit accepts
what the seat wrote.

## Also refused here and accepted by the toolkit's reader

- A settlement whose source is `crashed` or `unparseable`, carries `rerun_of` or
  a `settle` record, or names a served model of no family.
- A settlement whose raising receipt records a `round` that is not lower.
- An adjudication that is not `approved`, that lacks or changes `requested_model`,
  `tier`, `counts_toward_cap`, `changed_files_sha256`, `base`, `pr_repo` or
  `prior_receipt`, or that has a `fixed_by_delta` entry. A receipt without those
  fields cannot be adjudicated here.
- An adjudication of a served model of no family, or of a round 2 or later
  receipt that has no `blocks_carried` or `hardened_carried` list.
- A receipt whose finding or carried list is not a list.
- A moved finding whose tags give another cell: the toolkit refuses it when it
  counts the receipt, not when it reads the siblings.
- An indexed receipt that is gone, but for the retired sibling above.

## Cases that differ by path

| Case | File store | Ledger records |
|---|---|---|
| receipts name another head | `receipt_stale_head` (not ported yet) | `receipts_missing`: receipts of another head are not read |
| a document with `rerun_of` | no name of its own: one with no sibling is read as written; as the source of a sibling it refuses under the sibling's name | `receipt_settlement_unsupported` |
| settlement shapes in the event payload | there is no event payload; a document's settlement faults keep the names below | `receipt_settlement_unsupported` |
| a `fixed_by_delta` entry outside a verified settled sibling | `receipt_contradictory`; as the source of a settlement, `receipt_settlement_invalid` | `receipt_settlement_invalid` |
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
- Not ported: `receipt_reparse_chain_stale`, since reparses are retired.
