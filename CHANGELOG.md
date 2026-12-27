# Changelog

## Unreleased

- Read the complete file list of a pull request with 300 changed files or more. GitHub lists at most 300 files for a comparison, so such a change always refused `compare_files_capped`. The new `review_gate.changed_files.resolve_files` fetches the two commits of the state read by id into a temporary bare repository, diffs them from their single merge base and accepts the list only when it has `changedFiles` entries, holds each of the 300 entries GitHub listed with the same previous name, and a last state read shows the same base, head and count. Any other result refuses by name with no fallback; a refusal for a failed command names the step and the exit code, never git's or gh's error text. Lists under 300 files are read as before, with no git process.
- Above the cap a guard-matched file that is deleted, or renamed to a path no guard pattern matches, refuses `changed_files_guard_removed_over_cap`: that change stays a hand merge.
- `github.read_files` takes the caller's guard patterns, and the gate reads them from the records port's `guard_patterns`. A port without them refuses `guard_set_missing` for a change at the cap; smaller changes do not need them. `compare_file_paths`, train admission and checks, and the per-commit file lists of stage 9 keep refusing a capped list.
- `check` and the library merge need `git` on `PATH` for a change at the cap, and make one full fetch for each of their two file reads.

## 0.10.0 — 2026-12-25

- Accept ledger-hooks 0.9.0. The accepted versions are exactly 0.6.1, 0.6.2, 0.6.3, 0.7.0, 0.8.1 and 0.9.0; 0.8.0 and every other version are still refused. The known limit on closing a loop-managed item whose pull request the loop linked applies with 0.9.0 as it does with 0.7.0 and 0.8.1: the ledger refuses that close (`reserved-transition:loop-close`) until the loop closes the item.
- A block finding with no location can no longer be waived. When its id, or the id it was first raised under, starts with `/unlocated:` or `/unlocated/`, stage 5 refuses the new name `open_bug_unlocated`, exit 2, even when a waiver for that id stands; the finding needs the owner's disposition. Stage 5 now judges every block of every deciding receipt before it asks for any waiver, so an unwaived located block cannot hide the refusal. Located blocks keep one waiver per origin id, and recording a finding with no location is unchanged.
- Read GitHub's review decision once in stage 11, before the merge intent is written and before a retry resumes one. On `REVIEW_REQUIRED` or `CHANGES_REQUESTED`, the gate exits 2 with `host_review_missing: <decision>` without calling merge: a first attempt writes no intent, and a retry leaves the existing intent started. No decision (null) and `APPROVED` go on. The gate reports `host_review_unreadable` for a non-zero `gh` exit, GraphQL errors, a malformed response or an unknown decision, `head_mismatch` for a different head, `gh_timeout` for a timeout and `gh_unavailable` if `gh` cannot start. An identity that may bypass the review rule on GitHub is still refused.
- When the merge call exits non-zero and GitHub still reads the head open and unmerged, the exit-4 line adds `gh_said` before `attempt=` only if stderr has a nonblank line: `gh_said="<text>"` for the first such line in printable ASCII, cut to 200 characters, or `gh_said=withheld` if stderr contains the run's nonce. Exit codes and the retry rule are unchanged.
- Library callers that test with their own fake `gh` need an answer for the new query, `github.REVIEW_QUERY`. `check`, `admit` and `recover` do not send it.
- Clarify in the README that a receipt's `lane` is a reviewer's name. Changing only the model does not create a second lane.

## 0.9.2 — 2026-12-22

- Accept ledger-hooks 0.8.1. The accepted versions are exactly 0.6.1, 0.6.2, 0.6.3, 0.7.0 and 0.8.1; 0.8.0 and every other version are still refused. The known limit on closing a loop-managed item whose pull request the loop linked applies with 0.8.1 as it does with 0.7.0: the ledger refuses that close (`reserved-transition:loop-close`) until the loop closes the item.

## 0.9.1 — 2026-12-19

- Count a hardening follow-up when an `item` link repeats its current `child-of` parent. An `item` link alone cannot establish parentage, and links identifying the pull request still disqualify the follow-up.

## 0.9.0 — 2026-12-16

- Add `file_store.diagnose` to report independent receipt and sibling failures and identify checks blocked by missing evidence. Strict readers still stop at their first refusal.

## 0.8.0 — 2026-12-15

- The history scan exempts only this repository's slug in a single exact squash trailer on the first body line from the deny list. Shape and secret checks still apply.
- Add read-only member admission and an optional train policy for the default branch to the library. The command line is unchanged.

## 0.7.0 — 2026-12-13

- A hardening follow-up cannot cover a finding when its ledger links identify the pull request under review, including the item alias. Malformed or ambiguous child identities do not count; another legitimate follow-up can still cover the finding. Every hardening read checks current ledger state, without reading the pull request body.
- On the merge path, apply the sibling rules to every earlier slot on each lane's `prior_receipt` chain: group settlements, reparses and other invalid sibling evidence now refuse there as well as in the deciding slot. Missing, mismatched or round-skipping prior links refuse `receipt_prior_mismatch`; a later round cannot bypass an invalid earlier slot. (#44)
- Add `review_gate.reconcile`: the file-store receipt reader's pure rules for cells, finding ids, diff hunks, reconcile, carry and finding validation, ported from the toolkit with its refusal names kept byte for byte (`docs/reader-name-map.md`). It reads the cell table, finding id, minor-note weight and repeat rule from `receipt_cells`, takes guard patterns from the caller and normalizes them as `LedgerRecords` does, including a pattern with a `**` segment. A stored cell must hold both with such a pattern normalized and with it read as written, so the reader may refuse more than the toolkit does there and admits no receipt the as-written reading refuses. In the same way a stored cell on a path that normalizes to nothing must hold with that path read as empty and as `.`, which is how `LedgerRecords` reads it. It refuses four receipts the toolkit accepts: a `hardened_carried` entry that is not a harden, a `repeat_untouched` entry of `nits_carried` that cannot be verified, a `nits_carried` entry stored `nit` with no `cell_reason` whose tags give a block, and the same entry recording a reason such as `unprobed`, `guard-file` or an unknown word. Nothing on the merge path calls it: `LedgerRecords` answers and token shapes are unchanged.
- Add `review_gate.file_store`: the file-store reader's store checks, index and receipt files, ported from the toolkit with its refusal names. The folder checks are the ones in `store`; a directory inside the store that cannot be listed is `receipt_unreadable` here and stays `receipt_store_unreadable` on the ledger-records path. A receipt with no `tier` is read as written. A divergence waiver at `divergence/pr-<n>-waiver.json` in a store is skipped unread, while a near miss that ends in `.json` is refused `receipt_unrecognised`; the name is the writer's, and whether the toolkit's reader accepts the same set is unverified. Nothing on the merge path calls the module.
- Add the file store's sibling readers: `file_store.collect`, `read_in_place`, `adjudications`, `settlements` and `reparsings`, with the sibling rules in `review_gate.file_siblings`. A settlement counts only if every archived output it names is the sibling directory's own regular file with the recorded digest. Reparses refuse `receipt_reparse_unsupported` and group settlements `receipt_settlement_group_unsupported`. A receipt the index names and the store no longer holds refuses, but for a sibling a rerun retired. The caller supplies non-empty guard patterns, and one with a `**` segment must be in its normal form. A lane turn must name a review lane, its launch kind and a model of its family, a block is also held to the family of the lane its receipt names, and a Sol row whose round 2 ran on the fallback lane can settle blocks; the words are spelled in `file_siblings`. They refuse more than the toolkit does in several places: see `docs/reader-name-map.md`. Parity is unverified. Nothing on the merge path calls them: `LedgerRecords` answers and token shapes are unchanged.

## 0.6.0 — 2026-12-09

- Retry a failed merge call: a run that finds the write-ahead intent started calls GitHub again only when the read shows the pull request OPEN, not merged, at the same head and with no merge commit, after passing every stage again. At most one merge call per run; `recover` still makes none.
- Add the records port call `resume_intent(item, key)`, asked only on a retry and before the merge call. A custom port must supply it. `LedgerRecords` requires a started intent and creates nothing.
- Set the squash body to `Review-Gate-Merge: <merge key> <nonce>`. The nonce is 64 lowercase hex characters (256 bits) that the run makes right before its merge call and keeps only in memory and in that call's argument: it is never written to the ledger, stdout, stderr or a log. A merge counts as the gate's own only in the run that made the call, when the merge commit's first body line matches that line whole, with this key and this run's nonce. Any other merge at the head, including one typed by hand with the public key-only line, refuses the new name `merge_not_by_gate` and is never recorded as finished; its detail names neither marker line.
- Add the refusal `merge_nonce_unavailable` (exit 2, before any merge call) for a nonce that cannot be generated.
- End every exit-4 line (`merge_unconfirmed`, `merge_finish_unrecorded`, including a `gh_timeout` on the call) with `attempt=<sha256 of the key, a NUL byte and the nonce>`, so a person can check a merge commit's nonce against it. The gate never reads it back and never stores it.
- No path finishes a started intent from a merged read. A retry whose read shows the pull request MERGED at the head refuses `merge_not_by_gate` with no call. `recover` never writes a finished record: a started intent refuses `merge_not_by_gate` when the read is MERGED at the head and `merge_intent_unreconciled` when it is not, an absent key refuses `merge_intent_missing`, and a finished record only has its items closed again, with no test of the merge commit.
- A confirmation the run lost is now permanent: a crash after the call, a failed or lagging read after it, a racing run that lost, or a confirmed merge whose finished record could not be written leaves the key started for good, and nothing in the gate repairs it. A person closes it by hand; see the README's "A stuck started key". The earlier unreleased recovery of a real gate merge by `recover` is given up on purpose.
- Legacy records: 0.5.0 sets no squash line, and its `recover` and its post-call read finished on any MERGED read at the head, so a finished record it wrote may stand for a merge made by hand. 0.6.0 `recover` closes the items of a finished record without testing the merge commit. 0.6.0 finishes only on its own call's nonce.
- Drain before upgrading: started intents are not recoverable after the upgrade. Running `recover` at 0.5.0 finishes on any MERGED read at the head, so the person who merges names each started intent to drain first.
- `gate_line` and `merge_argv` take the nonce as a last argument, `_merged_at` is replaced by `merged_at_head` (no author test) and an own-merge test inside the merge stage, and the merged-state read now returns the merge commit's `message`. `Gate` has an `attempt` field.
- Stage 9 no longer judges a selected workflow that does not run on a push to the default branch at the tip (pull-request-only, tag-only, or filtered to other branches): it has no push run on main to read, and stage 8 already required a green run of it on the exact head. The `main_workflow_no_push_trigger` refusal is removed. A selected file missing at the tip still refuses `main_workflow_added_or_renamed`, an unparseable `on` still refuses `workflow_paths_unreadable`, and every other stage 9 refusal is unchanged. Stage 9 reads only push runs on the default branch, so a workflow that gates main only through `schedule`, `workflow_run` or `merge_group` is not read by it.

## 0.5.0 — 2026-12-06

- Deliberately retire bare CLI merge globally: valid console, module and direct-main merge calls refuse `cli_merge_requires_policy_entry`, exit 2 with empty stdout, before records, transport or store construction. Existing malformed-argument refusals remain, including bounded arguments-stage internal errors.
- Preserve the library API and non-merge command semantics and construction order. `check` remains a generic diagnostic, not toolkit-policy approval. Runtime security witnesses still exercise admitted plugin imports instead of the retired CLI.
- Residuals: `gate.run` with raw `LedgerRecords` stays one `python -c` away; bare `recover` still writes finish/close records without toolkit pending notes (tracked separately). No sole-shell enforcement is claimed before the official toolkit pin/tree integration.
- Refuse malformed legacy PR receipt paths as `import_path_identity_invalid` and path/document PR disagreements as `import_path_identity_mismatch` before import selection or writes; previously accepted ordinal paths now refuse.
- Treat null `fixed_by_delta` as absent on plain and adjudicated receipt slots, so a crashed lane does not block two healthy lanes. Malformed non-null settlement evidence and null counted-document findings or carried blocks still refuse; clarify the README's failed-receipt and validation-layer rules.
- Correct the 0.4.1 rerun entry: a nonfailed predecessor refuses `receipt_rerun_verdict_forbidden`. Indexed import neither repairs repeated paths nor infers missing paths or rerun markers.
- Correct the 0.4.1 merge-port scope and README: any current-head receipt containing immediate or inherited `rerun_of` provenance refuses the whole decision with `receipt_settlement_unsupported`, even outside a deciding slot. Verified settlement and adjudication chains without reruns continue to decide.
- Test that the package's `__version__` matches the version in `pyproject.toml`.
- Preserve the canonical settled prior when an own residual block re-raises an explicitly fixed root. Resolve its carried source only through byte-verified same-item settlement lineage, validate every branch and historical projection, and retain origin waiver/hardening identities.
- Share verified-source preparation across native writes, reader binding, import preflight and real-id append. Plain carried deciding receipts cannot bypass projection binding by removing their stored carried links; imports reject foreseeable deeper provenance defects before any append.
- Require caller-supplied `guard_patterns` for receipt admission, including import, recording and hardening reads; omission refuses `guard_set_missing`, invalid policy types refuse `guard_set_malformed`. Add `--guard-patterns FILE` to `check`, `record` and `import`, with `guard_file_unreadable` and `guard_file_malformed` refusals. Remove bundled guard data and the static floor. Matching is case-insensitive with segment-aware wildcards and normalized locators. Repeats use the canonical adjudicated prior.

## 0.4.2 — 2026-12-01

- Bind an imported receipt's stored event to its verified document using the base the importer resolved and recorded, not a base re-derived at decision time. Live receipts still use the document's base. An adjudication whose document has no base is still refused, and rerun chains remain refused by the base merge port. (#27)

Install with `@v0.4.2`.

## 0.4.1 — 2026-11-30

- Validate the current files digest and reject empty changes requests only for deciding receipts, so a later-round approval can correct either failure. Round-cap accounting still reads all heads and honours which rounds count. (#23)
- Accept verified settlement and adjudication sibling chains at the current head, checking exact predecessor links and document evidence before deciding. Settlement preserves the source verdict and own findings; adjudication alone can change an unparseable verdict to approved. Recheck sibling identity before merging; groups and reparses remain unsupported. (#24)
- Record same-slot reruns linked by document digest to the newest crashed or unparseable attempt, with exact-byte retries remaining idempotent. The settlement checker and indexed import accept failed-attempt prefixes without consuming correction capacity, preserve inherited rerun provenance and bind adjudication to the last attempt. A slot that holds an immediate or inherited rerun is still refused by the base merge port with `receipt_settlement_unsupported` until the owner elects otherwise. (#25)

Install with `@v0.4.1`.

## 0.4.0 — 2026-11-25

- A library caller may supply stage 8 through the keyword-only `gate.run(..., ci_stage=...)`; the command line never can (`--ci-stage=...` refuses `argument_unknown`). The selection is checked before stage 9; invalid shapes refuse `ci_stage_selection_invalid`. (#18)
- Stage 9 judges a selected path-filtered push workflow by its newest run on an ancestor of the default branch's tip when no later commit touches a path admitted by the tip's filter or the workflow's own file. All existing run checks still apply. A touching commit refuses `main_workflow_path_filtered`; unreadable, malformed, capped, non-ancestor or merge-commit reads refuse `main_filter_commits_unreadable`. Unfiltered workflows still refuse stale runs with `main_ci_run_stale`. (#19)
- Add `review-gate check`: run stages 0 to 10 and write nothing, with no write-ahead and no merge. A pass prints `would-merge <URL> head=<sha>` and exits 0; a refusal prints the merge's refusal and exits 2. (#21)
- Add a settlement module that checks settled and adjudicated sibling receipt chains over their verified parsed documents. Invalid chains refuse `receipt_sibling_chain_invalid`; invalid adjudication or settlement content refuses `receipt_adjudication_invalid` or `receipt_settlement_invalid`. Group settles and reparses refuse `receipt_settlement_group_unsupported` and `receipt_reparse_unsupported`. The module ships inert: nothing calls it yet, and the merge still refuses a replacing record in a deciding slot with `receipt_settlement_unsupported`. Wiring is reserved for v0.4.1. (#20)

Install with `@v0.4.0`.

## 0.3.1 — 2026-11-24

- Document the required `ready_for_review` workflow trigger, with a copyable YAML example and the stage 8 refusal when no run starts after a draft is marked ready. (#16)

Install with `@v0.3.1`.

## 0.3.0 — 2026-11-24

- Document the receipt fields, copyable approving and single-nit JSON examples, and shape refusals at the record step. Exercise both README examples through the real record command and ledger writer. (#15)
- Add `review-gate item --pr <URL> [--lookup]`: find the existing pull request item or atomically create one deterministic ticket and PR link. Retries and concurrent calls do not duplicate events. Lookup is read-only and exits 3 with `pr_item_missing` when absent; ambiguity, source conflicts and competing links refuse without writes. (#12)
- Replace manual item creation/linking guidance with the item verb. Raw ledger PR linking still has no cross-item uniqueness guarantee. (#12)
- Merge hardening derives every unresolved harden id from the verified receipt document, including a harden collapsed into a block on the same id. Its exact-source child follow-up remains required even with a standing block waiver. Event/document harden mismatches refuse `receipt_document_inconsistent`; missing, by-path, altered or underivable documents never fall back to event findings. (#13)

Install with `@v0.3.0`.

## 0.2.2 — 2026-11-23

- **A carried finding whose prior receipt holds several entries on its root records and merges when they all reach one origin.** A runner can record two entries on one root at different lines in one round, for example a carried block and a carried harden of one earlier finding. The next round's carried entry on that root used to refuse `receipt_carried_root_missing` in the writer and at the merge port. Now the writer and the merge port's open-bug and hardening reads follow every entry on the root through its `carried_from` link, over the stored receipt events alone, and accept only when every branch ends at one origin finding id. At import, `prepare_receipt` follows the link one hop when the prior holds one entry on the root; the full walk runs at write and at the merge port. That id is the waiver id and the hardening source, and the history is every receipt the walk visited, newest first. Nothing is chosen by cell, line or description. Entries that reach different origins refuse `receipt_carried_root_missing` with the detail `<finding id>: root matches several entries that do not reach one origin`; no entry on the root, a link to no receipt, and a cycle refuse as before. (#10)
- **One waiver covers every block on one root, and one follow-up item every harden on it.** Every entry on a root shares its origin, so two carried blocks on one root need one waiver and two carried hardens on it need one follow-up item. v0.2.1 already behaved this way one round earlier, where each entry reached the origin through a single match. (#10)

Install with `@v0.2.2`.

## 0.2.1 — 2026-11-23

The receipt writer now records the receipt documents the review runner publishes and its merge reader counts.

- **Carried hardens and nits enter no cell.** `cells.block` is the own block findings plus every `blocks_carried` entry, `cells.harden` and `cells.nit` count own findings only, and `open_bugs` equals `cells.block`. A document that disagrees, or whose event would hold a different number of block entries than its `open_bugs`, refuses `receipt_document_inconsistent`. So does an entry of `hardened_carried`, `blocks_carried` or `nits_carried` whose cell is not its list's (for `hardened_carried` this is stricter than the runner's reader). (#8)
- **One event entry per finding id.** The same id in two lists, such as a nit finding that matched a block still carried, is one entry with the most severe cell, carried when any of its entries is. An id twice in one list, and two block entries on one id, refuse `receipt_finding_duplicate`. A harden entry that shares an id with a block is recorded as the block only. (#8)
- **A carried harden is resolved only by a located match**, on exact file, line and description; an unlocated carried harden stays open. (#8)
- **A settled sibling of an adjudication records.** A document may name `settled_from` and `adjudicated_from` together. It supersedes the `settled_from` receipt, and `adjudicated_from` must name the receipt that one supersedes, else `receipt_supersedes_mismatch`. Any other pair of sources, or all three, refuses `receipt_document_shape`. (#8)
- **Some carried entries need no `residual_root`.** A `blocks_carried` entry, a `hardened_carried` entry (located or not), and an unlocated `nits_carried` entry, may omit it or give null; the entry links to the prior receipt through the root of its own id, and a prior receipt without that root still refuses `receipt_carried_root_missing`. A located `nits_carried` entry and a finding with `residual_of` still need one. (#8)
- **A finding with a file and no line records.** Its id is `/unlocated/<file>:1#<root>`, a function of the file and the description only, so a finding and its carried copy share it; the same file and description twice in one list refuses `receipt_finding_duplicate`. An entry with neither keeps the `/unlocated:1#<root>` form. An empty file, whitespace in a file, and a line of 0 or a non-integer still refuse. (#8)

Install with `@v0.2.1`.

## 0.2.0 — 2026-11-22

review-gate now accepts the ledger-hooks versions the public harness default serves, as an exact set, and is installable with a pinned git install.

- **Accepted ledger-hooks versions are an exact set: 0.6.1, 0.6.2, 0.6.3 and 0.7.0.** The manifest's version must be a member by exact string equality, and the imported package's version must equal the manifest's. Anything else, including a neighbour such as 0.7.1, a prefix or a manifest and package that differ, refuses `ledger_version_unsupported`, which now lists the accepted versions. Receipts, credential scanning, the doc and grants verbs, `CliError` and the review and merge-record schemas were checked as unchanged across the four. (#6)
- **Known limit with ledger 0.7.0.** On a loop-managed item whose pull request was linked by the loop, the merge succeeds and is recorded, but closing the items is refused (`reserved-transition:loop-close`): the merge prints `items_close_failed` and exits 0, and `recover` keeps refusing until the loop closes the item. Nothing reaches this until the loop links pull requests. (#6)
- **CI runs the whole suite once per accepted ledger version** (a `ledger-version` matrix axis next to the Python version). (#6)
- **README gains an Install section**: the pinned git install, the ledger-hooks plugin it reads, and the accepted versions. (#6)

Install with `@v0.2.0`.

## 0.1.0 — 2026-11-22

The first release: a head-pinned merge command that reads review records from the ledger and live GitHub state, plus the verbs that record and recover them. It needs ledger v0.6.1, loaded from the ledger-hooks plugin root on `PYTHONPATH`, and an absolute `LEDGER_DB`.

- **`review-gate merge <PR URL> <full head sha> --items ID[,ID...]`** merges a pull request only at the exact head it is given, and only when every stage passes on review records and live GitHub reads. It never reads the pull request body as an input. `--remediation=` names the jobs that are red on the default branch, for a merge onto a red base. (#1, #2)
- **Review records come from the ledger.** The records port reads review receipts and merge records through fresh read-only connections, only after stage 1 admits the database and the ledger plugin root. Without `LEDGER_DB` the command refuses `records_unavailable`; a relative spelling refuses `ledger_db_relative`. (#2)
- **`review-gate recover <PR URL> <full head sha> --items ID[,ID...]`** records a merge that already completed, and never merges. (#2)
- **`review-gate import --store <absolute directory> --pr <PR URL>`** imports a review store's receipts as ledger records. It checks every document before the first write, writes them in dependency order, and reads the item back. A document already recorded for its slot is skipped whatever recorded it, so a rerun completes with zero new events. (#3)
- **`review-gate record`** records one writer document read from standard input, for a person who runs each review lane by hand. It prints `written` or `already_recorded` and exits 0, or exits 2 with the refusal name; the writer's own decision under its lock chooses the word. (#4)

Install with `@v0.1.0`.
