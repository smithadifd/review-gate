# review-gate

A head-pinned merge library and companion commands for GitHub pull requests. The library merges
only at the exact head it is given, only when every stage below passes on review records and
live GitHub reads. It never reads the pull request body as an input.

- **State:** a 0.x release; [CHANGELOG.md](CHANGELOG.md) lists the versions, newest first.
- **The command:** it cannot merge; only the library can. The command can still `check` whether a
  merge would pass, find or create a pull request's `item`, `record` or `import` review receipts,
  and `recover` (close the items of a merge the gate already recorded). See [Usage](#usage).
- **Needs an existing ledger:** it works on an existing [ledger](https://github.com/smithadifd/ledger)
  database through the `ledger-hooks` plugin, and does not create one. See [Install](#install).

## Install

review-gate is a Python command, not a Claude plugin, so it has no marketplace entry. It needs
Python 3.11 or newer. Install a release tag with pipx, then set the two environment lines in the
shell that runs it. Replace each placeholder with an absolute path:

```sh
pipx install 'review-gate @ git+https://github.com/smithadifd/review-gate.git@vX.Y.Z'
export PYTHONPATH=<ledger-hooks plugin root>
export LEDGER_DB=<file>
```

`vX.Y.Z` is a release tag. This command prints the newest one (it needs `git` and the network):

```sh
git ls-remote --tags --refs --sort=-v:refname https://github.com/smithadifd/review-gate.git 'v*' | sed -n '1s|.*refs/tags/||p'
```

Without pipx, install the same tag into a virtual environment made with a Python 3.11 or newer
(here `python3.12`), and run the command from that environment's `bin` folder, by its full path or
with that folder on your `PATH`:

```sh
mkdir -p ~/review-gate-venv
cd ~/review-gate-venv
python3.12 -m venv .venv
.venv/bin/python -m pip install 'review-gate @ git+https://github.com/smithadifd/review-gate.git@vX.Y.Z'
```

The command is then `~/review-gate-venv/.venv/bin/review-gate`. pip may also print a notice that a
new release of pip is available; it does not affect the install.

It reads the ledger through the ledger-hooks plugin, the ledger's own Claude Code plugin, which the
public harness default also installs. The plugin root to put on `PYTHONPATH` is the folder Claude
Code installed that plugin into, `$HOME/.claude/plugins/cache/<marketplace>/ledger-hooks/<version>`:
`<marketplace>` is `ledger-plugins` when you added the ledger repository's own marketplace and
`harness-core` when the plugin came with the harness, and `<version>` is the installed plugin's
version folder. This lists the installed copies:

```sh
ls -d "$HOME"/.claude/plugins/cache/*/ledger-hooks/*/
```

Put the one you use on `PYTHONPATH` as an absolute path, for example
`export PYTHONPATH="$HOME/.claude/plugins/cache/ledger-plugins/ledger-hooks/0.7.0"` (the shell
expands `$HOME`); see Status for the rules it must pass. With `LEDGER_DB` set and no plugin root on
`PYTHONPATH`, a verb refuses `ledger_plugin_missing`, exit 2. The accepted ledger-hooks
versions are exactly `0.6.1`, `0.6.2`, `0.6.3`, `0.7.0`, `0.8.1` and `0.9.0`. The manifest's version
must be one of them, and the imported ledger package must report the same version as the manifest;
any other version, a range or a prefix refuses `ledger_version_unsupported`.

**Check the install.** review-gate has no `--version` or `--help`: both refuse `command_unknown`,
exit 2, and the usage line they print names only the retired `merge` verb. To check that the
command, the plugin root and the database are all found, look up the item of any pull request URL,
with `PYTHONPATH` set as above and `LEDGER_DB` naming your existing ledger database:

```sh
review-gate item --pr https://github.com/OWNER/REPO/pull/1 --lookup
```

The lookup is read-only. On a ledger that has no item for that pull request it prints
`pr_item_missing: ...` on standard error and exits 3: that is the expected answer, because
everything it needs was found and read. If an item links that pull request, it prints the item's
id and exits 0. Any other refusal exits 2 and starts with the name of what is wrong, such as
`ledger_plugin_missing` or `ledger_db_relative`.

**Upgrade or roll back.** Install the tag you want over the one you have, newer or older:

```sh
pipx install --force 'review-gate @ git+https://github.com/smithadifd/review-gate.git@vX.Y.Z'
```

In the virtual environment, run its `.venv/bin/python -m pip install` line again, with that tag,
from the folder that holds `.venv`. Before you move, read the accepted ledger-hooks versions in the
README at the tag you move to: a ledger-hooks plugin outside that list refuses
`ledger_version_unsupported`.

**Uninstall.** Run `pipx uninstall review-gate`, or delete the virtual environment's folder
(`~/review-gate-venv` above). Then delete the `PYTHONPATH` and `LEDGER_DB` lines from wherever you
set them. Neither step touches the ledger database or the ledger-hooks plugin.

**Status: bare CLI merge retired globally in 0.5.0.** Valid `review-gate merge`, `python3 -m review_gate merge`
and direct `review_gate.cli.main` merge calls now refuse `cli_merge_requires_policy_entry`,
exit 2, with empty stdout and one stderr line, before records, transport or store construction.
Malformed argv keeps its existing grammar refusals. No environment, cwd or target repository
confers authority. Use a policy-bound library entry; the `gate.run` API is unchanged.

Non-merge verbs keep eager dependency construction order.
For those verbs, set `LEDGER_DB` to an absolute database file; unset or empty refuses
`records_unavailable` at store access (receipt admission without policy first refuses
`guard_set_missing`), and a relative spelling refuses `ledger_db_relative`.
The variable names a file, never policy. The runtime loads ledger (one of the accepted ledger-hooks versions, above) from the ledger-hooks
plugin root on `PYTHONPATH`, not from a checkout-local `ledger/` or a vendored copy. The plugin
root is an absolute `PYTHONPATH` entry, never the current directory or `sys.path[0]`, and it must
pass stage 1's directory checks (git trees, lane roots, temp roots, sandbox write roots) before
anything in it is read or imported. An entry's `plugins/ledger-hooks` is also tried, which is where
the plugin sits in a copy of the ledger repository; a git clone of that repository is a git tree,
so it fails those checks, and the installed plugin's folder is the one to use. No database opens before stage 1 admission;
read stages use fresh read-only connections. Receipt writing and indexed-store import use the same admission.

Receipt admission requires caller-owned guard patterns. Construct library records with
`LedgerRecords(database, guard_patterns=("docs/**", "src/core/*.py"))`; use the complete
policy for the repository being reviewed, not this illustrative set. Native writes, import,
record and deciding/hardening reads use that records instance's policy. Direct document
derivation and preparation take the same `guard_patterns` keyword. Omission refuses
`guard_set_missing`; an explicitly empty tuple means the caller chose no guard paths.
Patterns match case-insensitively by segment: `*` stays within a segment and `**` spans
zero or more segments. No guard data or static floor ships with review-gate.
With a ledger database, `check`, `record` and `import` require `--guard-patterns FILE`;
omission refuses `guard_set_missing`. Both `--guard-patterns FILE` and
`--guard-patterns=FILE` work before or after the verb's other options, but not after
`--` or as another option's value. `check` remains a read-only diagnostic when the
option is supplied.
The file is a JSON object such as `{"version": 1, "patterns": ["docs/**", "src/core/*.py"]}`;
extra keys are ignored. An unreadable file refuses `guard_file_unreadable`; invalid JSON,
object shape, version or patterns refuse `guard_file_malformed`, all with exit 2.
Library policy must be a list or tuple of strings, otherwise `guard_set_malformed`.
Patterns and locators are casefolded. A pattern matches under its written or its
POSIX-normalized spelling against the locator's written or normalized spelling.
Pattern normalization preserves `**` segments and never turns a non-empty pattern
into an empty one. Empty, absolute and above-root locators also match their original
spelling, failing closed. This normalization is deliberately stricter than the matcher
in the toolkit, a private repository of the author's that review-gate's receipt rules are
ported from. "Toolkit" means that repository throughout; review-gate does not need it to run.

## Usage

```sh
# Retired: valid merge arguments produce cli_merge_requires_policy_entry, exit 2.
review-gate merge <PR URL> <full head sha> --items ID[,ID...] [--remediation=JOB[,JOB...]]
python3 -m review_gate merge ...
review-gate check <PR URL> <full head sha> --items ID[,ID...] [--remediation=JOB[,JOB...]] --guard-patterns FILE
review-gate recover <PR URL> <full head sha> --items ID[,ID...]
review-gate import --store <absolute directory> --pr <PR URL> --guard-patterns FILE
review-gate record --guard-patterns FILE < sol-round-1.json
review-gate item --pr <PR URL> [--lookup]
```

- `<PR URL>` is `https://github.com/<owner>/<repo>/pull/<N>`, matched whole: no trailing slash, no
  `/files`, no query or fragment, no leading zero.
- `<full head sha>` is 40 lowercase hex characters. It is compared, never folded or shortened.
- `--items` is required: the ledger items the merge closes, comma separated.
- `--remediation=` names exactly the jobs that are red on the default branch, for a merge onto a red
  main; it also needs the owner's grant `grant:remediation:<owner>/<repo>#<N>:<head>`.
- `--guard-patterns FILE` is the guard patterns file that `check`, `record` and `import` require
  with a ledger database; [Install](#install) gives its format.
- `record` takes a [receipt document](#receipt-document-format), not a summary of a review;
  copy and fill one of the JSON examples below for each lane.

Anything outside this grammar refuses by name before any read.

`check` runs merge's stages 0 to 10, prints `would-merge` or the refusal, writes nothing,
and merges nothing. This is a generic diagnostic, not toolkit-policy approval. A pass is not
a promise: state can move before a policy-bound library merge, which decides again from stage 0.
Concurrent GitHub and ledger writers remain visible to the recheck; a stopped or repeated
`check` leaves no intent or other ledger event to recover.

This retirement closes only the bare CLI dispatch. `gate.run` with raw `LedgerRecords` stays
one `python -c` away. Bare `recover` writes no finished record, but it still closes the items of a
finished record without the toolkit pending-note protocol; that residual is tracked separately, not fixed here. No sole-shell
enforcement is claimed before the official toolkit pin/tree integration.

### Merging without a policy-bound entry

An install with no policy-bound library entry has no merge command, since the bare CLI merge is
retired. The step it can take is `check` followed by GitHub's own head-pinned merge, with the same
head sha in both:

```sh
review-gate check <PR URL> <reviewed sha> --items <ID> --guard-patterns <FILE> && gh pr merge <PR URL> --squash --match-head-commit <reviewed sha>
```

`check` needs two recorded review lanes: it passes only when two deciding receipts from distinct
lanes are recorded for that head (see [The stages](#the-stages)). Limits of this step:

- Nothing forces it. Any person or tool can run `gh pr merge` without `check`.
- No merge record is written. `check` writes nothing and `gh` writes nothing to the ledger, so the
  item is not closed and no merge intent or finish event exists.
- A change between `check` and the merge, other than a new head, goes unseen. `--match-head-commit`
  refuses a moved head only; a withdrawn grant, a new receipt, a retarget or a CI change after the
  `check` is not seen.

### Find or create the pull request's item

Before the first review, run `review-gate item --pr <URL>`. It prints the one linking
item's id and exits 0, without changing an existing item. If none links, it creates
one ticket and its `pr` link atomically. The title is the canonical URL alone and
the source is `pr:<canonical URL>`; canonicalization casefolds owner and repository.
Stored full URLs and `owner/repo#N` links compare exactly as ledger's `pr_item` does.
Repeated or concurrent calls return the same item without repeating either event.

`--lookup` is read-only: one item prints its id and exits 0; none exits 3 with
`pr_item_missing`. Either flag order is accepted (`--pr URL --lookup` or
`--lookup --pr URL`); flags are exact, given once, without equals forms.
Malformed argv refuses `argument_unknown`, malformed URLs `pr_url_invalid`.
There is no JSON output convention; stdout is one item id followed by a newline.
Other refusals exit 2 with `<name>: <detail>` on stderr and no stdout:
`pr_item_ambiguous` for multiple linking items, `pr_item_link_conflict` for a
competing link seen by the append precondition, `pr_item_source_conflict` for a
conflicting source or derived id, `pr_item_loop_managed` when the loop owns the
source item, and `pr_item_foreign_link` when that item already has a foreign PR link.
Store and dependency admission use the same checks as receipt writing; unexpected
errors report `item_failed: <Type>`.

Creation and linking share one write transaction, including the append's cross-item
precondition. A refusal or stop before commit rolls back both; after commit, a rerun
returns the linked item. A previously created matching source without a link is
completed on retry. Ledger and loop writers serialize on the database transaction.
Raw `ledger link --rel pr` can still add a second linking item after this commits:
store-level uniqueness remains follow-up `LEDGER-PR-LINK-UNIQUE1`.

## Output

| Exit | Meaning | Output |
|---|---|---|
| 0 | library merge completed and recorded | one stdout line: `merged <URL> head=<sha> merge_commit=<oid>` |
| 0 | check passed stages 0 to 10; nothing written or merged | one stdout line: `would-merge <URL> head=<sha>` |
| 2 | refused; this run merged nothing | one stderr line that starts with the refusal's name: `<name>: <detail>` |
| 4 | a library merge call was made and its outcome is not confirmed in the records | one stderr line: `merge_unconfirmed: ...` or `merge_finish_unrecorded: ...`; when `gh` exited non-zero and GitHub still reads the head open and unmerged, the line carries `gh_said="<gh's first stderr line that is not blank>"` before `attempt=` |

An error that escapes a stage is a named refusal (`internal_error`), never a traceback.
`check` exits only 0 (would merge) or 2 (refused, including internal errors), never 4.
Each `gh` process has a 60-second deadline; a stalled process refuses `gh_timeout`.

## The stages

The library merge runs these stages in order; the first refusal stops the run.
Bare CLI merge stops after argument validation, before stage 1.

| # | Stage | What it requires |
|---|---|---|
| 0 | arguments | the grammar above |
| 1 | store | the ledger database the records port names, its `-wal` and `-shm` files and its documents folder are not where a lane can write: no hand-back, `.omp`, git tree, registered lane root, lane settings write root, temp root or sandbox write root overlaps the database's directory (compared by file identity); the database has one link and is the caller's |
| 2 | state read 1 | the head equals the sha; the pull request is open, not a draft, based on the default branch and not from a fork; the complete changed-file list and its digest (see [Large changes](#large-changes)) |
| 3-7 | records | the item, the receipts, open bugs, hardening and the round cap, each answered by the records port |
| 8 | CI | every run bound to this pull request by its trigger fields and created after READY is green at job grain (a skipped job is not success), and every workflow the pull request's paths select has such a run; with no workflow file, `unchecked_head` unless `grant:no-ci:<owner>/<repo>` stands |
| 9 | main is green | for each selected workflow that runs on a push to the default branch at its tip, by its file path: main's newest push run is on the default branch's tip, or an ancestor when every later commit changes no path admitted by the tip's push path filter; the run is green at job grain, a skipped job only with a valid main-tree proof; red jobs only with an exact `--remediation=` and its grant |
| 10 | recheck | the file list and the state read again, equal on every field; stages 3 to 7 and every grant asked again and equal; the default branch's tip is in the head and is the tip stage 9 judged |
| 11 | merge | on a retry, an unmerged read; then GitHub's review decision, null or `APPROVED` at the head; then the write-ahead intent (on a retry, `resume_intent`), then a fresh 256-bit nonce, then `gh pr merge <URL> --squash --match-head-commit <sha> --body "Review-Gate-Merge: <merge key> <nonce>"`, then a read showing MERGED at that head with that line, carrying this run's nonce, first in the merge commit's body, then the finished record, then the items closed |

Stage 8 counts only runs created after the pull request was marked ready, so every workflow the merge needs must list `ready_for_review` in `on.pull_request.types`. A bare `pull_request:` uses GitHub's default types, which leave out `ready_for_review`, so flipping a draft to ready starts no run and stage 8 refuses `ci_no_runs`. A library caller may supply stage 8 through the keyword-only `gate.run(..., ci_stage=...)` or `gate.check(..., ci_stage=...)`; both take the same keyword-only arguments, and the command line never can replace stage 8.

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
```

The module docstrings carry each stage's full rules and refusal names.

A selected workflow that does not run on a push to the default branch at the tip (it names no
push, or its push filter admits only tags or other branches) has no push run on main to read, so
stage 9 does not judge it and does not refuse for it; stage 8 already required a green run of it
on the exact head. The tip decides, and a selected file missing at the tip still refuses
`main_workflow_added_or_renamed`. An `on` the reader cannot parse still refuses
`workflow_paths_unreadable`. Stage 9 reads only push runs on the default branch, so a workflow that
gates main only through `schedule`, `workflow_run` or `merge_group` is not read by it.

Stage 9 checks path-filtered push workflows per commit, not against the aggregate diff: GitHub
judges a push by that push's diff, and the union of per-commit file lists covers every push diff
in the range, so this check is never looser. It uses the filter at the tip, including both names
of a renamed file. A touching commit refuses `main_workflow_path_filtered`, naming the commit
and path. An unreadable, malformed, capped, non-ancestor or merge-commit read refuses
`main_filter_commits_unreadable`: the compare must enumerate fewer than 250 commits exactly,
and each single-parent commit must list fewer than 300 files. Unfiltered workflows still
require a run on the tip (`main_ci_run_stale` otherwise). All checks on the newest run still
apply; stage 10 still compares the default branch's tip, not the older run's head.

If the push filter does not list the workflow's own file and a commit changes only that file,
GitHub starts no run and main's newest run stays on an older commit. Stage 9 refuses
`main_workflow_path_filtered` when a later commit's `filename` or `previous_filename` is the
workflow's own path, whatever the filter says: it is the definition being judged. Nothing in
the gate clears this state; `--remediation` does not apply because it needs red jobs.
Prevent it by listing the workflow's own path in its push filter. Clear it with a push to
the default branch, outside the gate, that touches an admitted path.

### Large changes

GitHub lists at most 300 files for a comparison and does not say when it cut the list. Under 300 listed
files the list is GitHub's, and its length must equal the pull request's `changedFiles`. At exactly 300,
`review_gate.changed_files.resolve_files` proves the complete list or refuses:

- it fetches the base and head commit ids of the state read, by id, from the repository's https address
  on github.com into a temporary bare repository, and diffs them from their single merge base. The user's
  and the system's git configuration, attributes, hooks, templates and replace refs have no effect, no
  submodule is fetched, and credentials come only from `gh auth git-credential`;
- the diff must have `changedFiles` entries and hold each of the 300 listed entries with the same
  previous name;
- a last state read must show the same base, head and `changedFiles`.

A list that is not proved refuses, mostly under a `changed_files_` name (all of them are in the module's
docstring), and nothing else is tried after it. A refusal for a failed command names the step and the exit
code, never git's or `gh`'s error text. A fetch has 300 seconds and every other git step 120, after which
the run refuses `changed_files_timeout`. The gate tries to remove the temporary folder unless stopped by SIGKILL. Cleanup failure can trigger a refusal, but an earlier diff failure takes precedence.
Each file read makes its own fetch, so one `check` or merge fetches twice.

Above the cap the records port must supply `guard_patterns` (`guard_set_missing` otherwise). A
guard-matched file that the change deletes, or renames to a path no pattern matches, refuses
`changed_files_guard_removed_over_cap`; that change stays a hand merge. Train admissions and checks keep
refusing a list at the cap, `compare_files_capped`.

## Library-only train checks

`gate.admit` takes `check` arguments and the records, GitHub, store check and error
stream dependencies. It returns an `Admission` binding the item, head, default branch,
file digest and records answers after a second snapshot read, or `None` on refusal.
It neither writes nor checks CI or main. It is not permission to merge.

`gate.run` and `gate.check` accept `train_main=main_green.TrainMain(...)`. Supply the
starting tip, ordered squash prefix, union of member workflow paths and saved baseline.
The first judgment calls `on_baseline` with push run ids and attempts before recheck;
save them idempotently, since a later refusal can require a retry. Later judgments
require that exact linear prefix, unchanged workflows and a still-green baseline.
Missing, `queued` or `in_progress` prefix runs can pass, but observed red jobs
(including cancellations) stop the train. A prefix run with status `waiting`,
`requested` or `pending` refuses `main_ci_runs_unreadable`.
Runs can turn red after the read. The caller must certify the final
tree separately at stage 8. Neither remediation nor a no-CI grant is allowed.
There is no command-line flag, environment variable or configuration for these calls.

## Record rules and recovery

Two deciding receipts from distinct lanes are required. Only reserved `review.receipt` events
count, bound to repository, pull request, head and files digest. Every inline receipt document
is verified by the ledger. Sibling-bearing slots also bind every event and earlier raised-root
document to the writer's derived projection. Stage 6 derives harden ids from verified bytes.
Each slot validates its ascending-id sibling chain before the highest round per lane decides:
plain, plain/adjudicated, plain/settled, or plain/adjudicated/settled. Every replacement names
its immediate predecessor and exact document digest; bad links refuse `receipt_sibling_chain_invalid`.
Settlement preserves the source verdict and own findings, removing only evidenced carried blocks
or resolved carried hardens. Only adjudication changes unparseable to approved.
Only deciding receipts are checked for the current files digest and an empty changes request;
a later-round approval can correct either failure. Approved and changes-requested receipts count.
Crashed and unparseable newest rounds never fall back.
Block findings each need their own standing waiver. A block with no location cannot be
waived: when its id, or the id it was first raised under, starts with `/unlocated:` or
`/unlocated/`, stage 5 refuses `open_bug_unlocated` before it reads any waiver, whatever
grant stands, and the finding needs the owner's disposition. Every document harden, including one
collapsed into a block on the same id in the event, needs an exact-source child outside
`--items`; a block waiver does not answer it. Links that name the pull request still
refuse; any link type other than `child-of` and `item` whose target is the row still
refuses; an `item` link to the row is accepted and is neither an identity nor an
anchor; the latest `child-of` link alone sets the parent. GitHub URL identity uses the hostname,
ignoring userinfo, case, one terminal dot and one `www.` prefix; only `github.com` and
`api.github.com` count, with `/repos/` required on the API host. HTTPS permits no port or
443, HTTP no port or 80, and schemeless links no port, 80 or 443; other schemes and ports
do not count. Path identity decodes percent-escaped unreserved characters once, never
reserved separators or recursively encoded escapes. URL suffixes, queries, fragments and
short references still name the PR. The source is `<item>:harden:<origin>`,
with the origin resolved through the event entry's carried root. Event hardens must occur in
the document's harden set; any other document harden must have a block event entry on its id,
else `receipt_document_inconsistent` names the receipt event. Missing, by-path or altered
documents refuse `receipt_doc_missing`, `receipt_doc_not_inline` or `receipt_doc_altered`;
verified documents that cannot derive retain the derivation's refusal name. Stage 6's token
retains the document harden ids for the pre-merge recheck. Round-cap accounting separately reads
all heads and honours `counts_toward_cap`; counted rounds past three need a standing grant or a
current cite, without applying the deciding-only digest and empty-request checks.
Group settlements and reparses refuse `receipt_settlement_group_unsupported` and
`receipt_reparse_unsupported`, in the deciding slot or any earlier slot on its `prior_receipt`
chain. Other invalid evidence in an earlier slot refuses by its own name; a missing, mismatched
or round-skipping link refuses `receipt_prior_mismatch`. The record stays on the chain: later
rounds on it refuse, and a new round 1 refuses `receipt_round_restart`. The way out is a new
pull request. Synthetic payload verdicts/flags and settled cells remain
`receipt_settlement_unsupported`. Invalid settlement/adjudication evidence retains its named
refusal; projection disagreement is `receipt_document_inconsistent`. Stage 10 reads again:
a new valid sibling changes the identity token and refuses `records_moved_before_merge`,
even if it improves the decision; an invalid sibling propagates its own refusal.

The database's adjacent `config.json` may set `"review_second_family": "anthropic"` (also
`openai` or `google`). It can only add a family requirement. A malformed, unreadable or symlinked
file refuses. Model families are derived from anchored provider/model forms in `ledger_records.py`;
unknown models never satisfy this requirement. A standing head-bound exception can lift it.

Stage 11 commits `review.merge-intent` before invoking GitHub and records `review.merge-done`
only after confirming its own merge. The merge key is `merge:<owner>/<repo>#<N>:<head>`, with the
repository casefolded. Right before the merge call the run makes a nonce, 64 lowercase hex
characters (256 bits), and sets `Review-Gate-Merge: <merge key> <nonce>` as the squash body, with
no subject. The nonce lives only in that run's memory and in the call's one `--body` argument: the
gate never writes it to the ledger, stdout, stderr or a log. A nonce that cannot be made refuses
`merge_nonce_unavailable`, exit 2, with no call.

A run counts a merge as its own only when it reads the pull request MERGED at the supplied head and
the first body line of the merge commit (the line after the message's first blank line) matches
`Review-Gate-Merge: <merge key> <64 lowercase hex>` whole, with that key and this run's nonce. Any
other merge at that head refuses `merge_not_by_gate` and is never recorded as finished: exit 2
before a merge call and in `recover`, exit 4 after a call (that line starts `merge_unconfirmed:` and
then names `merge_not_by_gate`; its detail names neither marker line). The key alone is public, so a
merge typed by hand with the old key-only line, or with another run's nonce, confirms nothing. Both
records contain key, pull request and head; no accepted ledger version has a merge-commit field. The
commit remains on GitHub and stdout.

Every exit-4 line (a call was made and its outcome is not confirmed) ends with
`attempt=<sha256 of the key, a NUL byte and the nonce, in hex>`. A person can check a merge commit's
nonce against it; the gate never reads it back and the hash helps no one forge a commit.

Closing an already closed item is a no-op; close failures can be retried through `recover`, except on a loop-managed item whose pull request the loop linked (ledger 0.7.0, 0.8.1 and 0.9.0): the ledger refuses that close (`reserved-transition:loop-close`), and `recover` keeps refusing until the loop closes the item.

A merge call that failed or was interrupted is retried by running the merge again. That run
passes every stage again, then reads GitHub. When the read shows state OPEN, merged false, the
same head and no merge commit, GitHub's review decision is read as on a first attempt (below), the
records port's `resume_intent` is asked (it creates nothing and refuses unless the intent is
started; its refusal means no call), a new nonce is made and one merge call is made. A run never
makes more than one and never reuses a nonce. A started intent
whose read shows the pull request MERGED at the head refuses `merge_not_by_gate` with no call,
whatever the merge commit says: only the run that made a call holds its nonce, so no path finishes
a started intent from a merged read. Any other read makes no call. A pull request that already
reads merged at stage 2 refuses `pr_not_open` there. There is no reset-to-absent operation.

Before the intent is written or resumed, the run reads GitHub's review decision for the pull request
once. Null (no decision) and `APPROVED` go on. `REVIEW_REQUIRED` and `CHANGES_REQUESTED` refuse
`host_review_missing: <decision>`, even where the merging identity could bypass the review rule. A
read that fails, carries `errors` or answers anything else refuses `host_review_unreadable`, and
another head refuses `head_mismatch`. Each is exit 2 with no merge call, and the key stays as it was:
absent on a first attempt, started on a retry. An `APPROVED` replaces no receipt, grant or CI rule,
and `check`, `admit` and `recover` do not read the decision.

When the call exits non-zero and GitHub still reads the head open and unmerged, the exit-4 line shows
the first line `gh` wrote to stderr that is not blank, as `gh_said="..."` right before `attempt=`:
characters outside printable ASCII become `?` and the text is cut to 200 characters. If `gh` echoed
the run's nonce anywhere, the field is `gh_said=withheld`. The text decides nothing.

`recover` never merges and never writes a finished record. After grammar and store admission it
resolves the current item and requires a live read of the pull request MERGED at the pinned head
(otherwise `merge_intent_unreconciled`). Then the write-ahead state decides: absent refuses
`merge_intent_missing`; started refuses `merge_not_by_gate` and writes nothing; finished closes
the items, which is how a failed close is retried. A finished record is written only by a run that
confirmed its own call, so `recover` applies no test to the merge commit's body. A finished record
written by 0.5.0, which set no squash line and finished on any MERGED read at the head, may stand
for a merge made by hand; `recover` closes its items all the same.

### A stuck started key

A confirmation the run lost is permanent. A crash after the call, a lagging or failed read after it
(exit 4 `merge_unconfirmed`), a racing run that lost, a confirmed merge whose finished record could
not be written (exit 4 `merge_finish_unrecorded`) and a manual merge of a pull request whose intent
is started all leave the key started with no finished record, and nothing in the gate resets it.
A later `merge` then refuses `pr_not_open` and `recover` refuses `merge_not_by_gate`, by design.
A `gh_timeout` on the call where GitHub did not merge is not in this list: the next run reads a
clean OPEN and retries.

When this happens, do not rerun `merge` or `recover`. Ask the person who merges, giving the pull
request URL, the head, the merge commit's oid and first body line (read with the repository named),
the `attempt=` hash from that run's own captured stderr, and whether the sha256 of the key, a NUL
byte and the nonce on the commit's line equals it. A match is corroboration only when the hash comes
from that run's own captured stderr; with no match or no hash the gate cannot tell. The intent
itself shows that the pull request passed every stage at that head before the call. The person who
merges then decides: close the items by hand with a note that says why, or leave them open. A
loop-managed item has no closing path through the gate, since the ledger refuses a plain close and
`recover` refuses a started key.


## Writing and importing receipts

`review_gate.receipt_writer.write_receipt(document, *, records, store_check)` takes document bytes,
not a path or decided fields. One derivation supplies verdict, cells, ids, counts and model family.
Each finding's stored cell and reason must agree with the v2 rubric. Unknown tags, cells or
reasons that cannot be verified, and disagreement with `cells` or `open_bugs` prevent admission.
The lane, served model, tier, cap flag and document remain the runner's word: agreement and binding
do not prove that a review happened. The writer attaches the same bytes and writes one receipt
through the ledger's transaction, with constant attribution. A live write never sets `imported_from`.
Non-finite numbers (including exponent overflow), repeated keys and escaped unpaired surrogates
refuse before any write. If the database disappears after admission, the writer refuses rather
than creating it.

Finding tags are exact lowercase words: `reach` is `lane`, `concurrent`, `user`, or `owner`;
`breaks` is `gate`, `data`, `avail`, `docs`, or `evidence`; `evidence` is `probed`, `quoted`,
or `read`. A `cell_reason` of `untagged` or `tag_invalid` requires a block with null tags;
`minor-note` requires a nit with null tags and the weight parsed from its trailing
`[weight: h/m/l]` group (bare or backtick-wrapped; each word is `h`, `m`, or `l`).
Located `breaks: "evidence"` findings use the caller-supplied guard patterns;
review-gate ships no guard data.
`repeat_untouched` findings require the same lane's canonical previous-round receipt at
`reconcile_base`, with the recorded `same` answer, matching prior identity, cell and breaks,
and no increased reach. Both writers check repeats against digest-verified documents;
the importer also uses the digest-verified index. Disagreement refuses `receipt_contradictory`.

The item must already exist and link the pull request. Resolve it before the first review
with `review-gate item --pr <URL>`. Neither writer nor importer creates or links items.

### Receipt document format

`record` reads one UTF-8 JSON object, at most 65536 bytes. The tables below describe the
fields read by `receipt_document.py` and `receipt_writer.py`; unknown fields are preserved
in the attached bytes but do not supply receipt event fields. Use the exact names:
`pr_repo`, not `repo`; `reviewed_head`, not `head`; `requested_model` and `served_model`, not `model`.

| Field | Required / type | Value |
|---|---|---|
| `pr_repo` | Required string | GitHub `owner/repo` of the PR, not a URL; casefolded for recording. |
| `pr` | Required integer, ≥ 1 | The PR number in that repository; booleans are not integers here. |
| `reviewed_head` | Required string | The reviewed commit: exactly 40 lowercase hex characters, equal to the head supplied to merge. |
| `base` | Required string for a live write | The base commit used for the review comparison: 40 lowercase hex characters. `record` checks its shape, not live GitHub state. Import instead supplies its comparison's merge base. |
| `changed_files_sha256` | Required string | 64 lowercase hex characters: the file-list digest described below, equal to merge's comparison digest. |
| `lane` | Required string | Token matching `[a-z0-9][a-z0-9._-]{0,63}`. Merge counts distinct exact lane strings, e.g. `sol` and `claude`; there is no fixed lane-name enum. Changing only the model does not create a second lane. A lane here is a reviewer's name and is unrelated to the delegation repository. |
| `tier` | Required string | Same token grammar as `lane`, e.g. `full-live`; merge does not judge the tier against the change. |
| `round` | Required integer, ≥ 1 | This lane's review round; continues across heads of this PR, not restarted at 1. |
| `counts_toward_cap` | Required boolean | Whether this round counts toward the review cap; it does not control whether the lane decides. |
| `requested_model` | Required string, 1–200 characters | The model requested from the review runner. |
| `verdict` | Required string | Exactly `approved`, `changes_requested`, `unparseable` or `crashed`. Only the first two decide a merge; merge refuses a `changes_requested` receipt with no findings. |
| `served_model` | Required for deciding verdicts; otherwise optional string or null | Actual model reported by the runner, 1–200 characters when non-null. |
| `family` | Optional string | If present, must equal the family derived from non-null `served_model`: `anthropic`, `openai`, `google`, or `unknown`. Omit it to let the writer derive it. Unknown models do not satisfy a configured second-family requirement. |
| `severity_rubric` | Required for deciding verdicts; string | Must equal `v2`. |
| `findings` | Required for deciding verdicts; array | This round's findings, shaped as below. For `crashed`/`unparseable`, omit, give null or give an empty array. |
| `hardened_carried` | Required for deciding verdicts; array | Unresolved carried hardens; entries must have `cell: "harden"`. Empty at round 1. |
| `blocks_carried` | Optional array | Carried blocks, each with `cell: "block"`; default `[]`. |
| `nits_carried` | Optional array | Carried nits, each with `cell: "nit"`; default `[]`. |
| `resolved_carried` | Optional array | A located entry with exactly matching `file`, `line`, `description` removes a `hardened_carried` entry. Other entries do not resolve it. |
| `standing_carried`, `unsettled_carried` | Optional arrays | Checked only for array type; their entries do not add event findings or counts. |
| `cells` | Required for deciding verdicts; object | Exactly `block`, `harden`, `nit`, each a nonnegative integer. `block` counts own block findings plus all `blocks_carried`; `harden` and `nit` count own findings only. Carried hardens/nits add no cell count. |
| `open_bugs` | Required for deciding verdicts; nonnegative integer | Must equal `cells.block` and the number of derived block entries. For `crashed`/`unparseable`, omit or give null. |
| `prior_receipt` | Required at round ≥ 2; object | `{"sha256": "<prior-document-sha256>"}`: 64 lowercase hex characters naming the already-recorded document of this lane's previous round on this PR's item. Forbidden at round 1. This is a document digest, not an event id. |
| `rerun_of` | Optional object | `{"sha256": "<failed-document-sha256>"}` names the newest recorded `crashed` or `unparseable` document in the same item/repository/PR/lane/round/head slot. A rerun derives `supersedes` from that digest, never from a path or caller-supplied event id. |
| `settled_from`, `adjudicated_from`, `reparsed_from` | Optional objects | Each has `{"sha256": "<source-document-sha256>"}` naming the newest recorded document in the same slot. At most one correction source, except `settled_from` plus `adjudicated_from`: the latter names the event the former supersedes. Corrections may also retain `rerun_of` unchanged as provenance. |

Every present source digest must be exactly 64 lowercase hexadecimal characters.
Immediate source precedence is `settled_from`, `adjudicated_from`, `reparsed_from`,
then `rerun_of`; inherited rerun provenance is not another immediate edge. Source
paths are unopened metadata. A missing, ambiguous, stale or other-slot rerun source
refuses `receipt_supersedes_mismatch`. A nonfailed predecessor refuses
`receipt_rerun_verdict_forbidden`; an occupied slot without a source still refuses
`receipt_supersedes_required`. Exact-byte retries write nothing, even after later
siblings. The next round's `prior_receipt` names the recorded rerun, while carried
findings still link to the previous round, not to this round's failed attempt.

The pure settlement checker accepts a failed-attempt prefix linked by `rerun_of`,
one last attempt, optional adjudication, then optional settlement. Failed retries
do not consume the three-event correction capacity (source attempt included).
Reruns cannot replace counted verdicts or follow corrections. Each correction
preserves its source's rerun marker; settled adjudication binds the last attempt,
not the first failure. Every attempt is checked for unbound settlement evidence.
Invalid rerun chains refuse `receipt_sibling_chain_invalid`; reparse and group
settlement remain unsupported. Only the final effective event is returned.

Storage and import accept these links, but the base merge port still refuses the
whole decision with `receipt_settlement_unsupported` if any current-head receipt
contains an immediate or inherited `rerun_of` marker, even outside a deciding
slot, until the owner elects otherwise. Settlement and adjudication chains without
reruns decide when their verified documents and projections hold.

For a plain or adjudicated slot, absent or null `fixed_by_delta` means no fixed entries;
non-null values still require an empty array unless bound by settlement.
The pure `check_slot` checker does not reject null `findings` or `blocks_carried` by
itself; merge's `derive_document` check still refuses either on a counted document.

Import needs retained, distinct indexed paths: repeated canonical paths still
refuse `import_index_invalid`, or `import_index_digest_mismatch` when stale bytes
are encountered first. It does not repair indexes or infer missing rerun markers.
PR receipt paths must be `pr-<positive canonical ASCII decimal>-*/review-run.json`: malformed namespaces refuse `import_path_identity_invalid`, and path/document PR disagreements refuse `import_path_identity_mismatch` before selection or writes; ordinal paths are no longer accepted.

For deciding verdicts, entries of `findings`, `hardened_carried`, `blocks_carried` and
`nits_carried` use this shape:

| Entry field | Required / type | Value |
|---|---|---|
| `cell` | Required string | Exactly `block` (BUG), `harden` or `nit`; carried lists require their named cell. |
| `description` | Required string | Finding text; the writer hashes it to derive a stable root when no `residual_root` is supplied. |
| `file` | Optional string or null | Nonempty locator path, without whitespace, `:` or `#`. Omit/null together with `line` for an unlocated finding. A file without a line gets `/unlocated/<file>:1`; neither gets `/unlocated:1`. |
| `line` | Optional integer or null | ≥ 1 when supplied; requires `file`. The derived finding id must fit the ledger grammar and be at most 300 characters. |
| `residual_root` | Optional string or null; required for some carried entries | `<path>:<positive-line>@<16-lowercase-hex>` from the first raise, with no whitespace, `:` or `#` in the path. Reuse the root, not a new hash, for a carried finding. |
| `residual_of` | Optional value | Any non-null value marks a `findings` entry as carried and requires `prior_receipt` plus a non-null `residual_root`. A fixed-root bridge additionally requires the exact toolkit identity of the canonical prior's fixed entry. |

Every carried entry requires a prior receipt. Located `nits_carried` entries require a
non-null `residual_root`; `blocks_carried`, `hardened_carried` and unlocated `nits_carried`
may instead link through their own derived id's root. An active root in the canonical
prior must lead through every branch to one origin; a broken active root never falls
back to settlement history. Duplicate ids within a list, or two block entries on one
id across lists, refuse. Across other lists one id merges into its most severe cell
(`block` > `harden` > `nit`), carried if any copy is carried; counts must still agree.

When the canonical prior has no active entry on that root, only an own residual block
with an explicit full root can re-raise it. The prior's verified `fixed_by_delta` must
contain exactly one matching toolkit identity and full-root witness. Its exact
`settled_from` digest and stored `supersedes` must resolve one earlier same-item,
repository, PR, lane and slot source. The supported settlement grammar, exact source
bytes, normalized projections and every carried branch are verified before acceptance.
The new receipt keeps `prior_receipt` on the settled prior and `carried_from` on the
real source; the current block stays open and the prior stays settled. No arbitrary
older-root search, list-only resurrection, waiver or hardening authority is introduced.
Missing or withdrawn origin grants still refuse; hardening children remain origin-bound.

Merge reads the derived event's repository, PR, head, file digest, lane, round, verdict,
served model/family, findings/ids/carried links, counts and cap flag, and verifies its
attached document digest. Stage 6 also re-derives harden ids from the verified document.
`base`, `tier` and `requested_model` are recorded metadata, not additional merge gates;
`severity_rubric`, `cells` and the carried lists participate in document derivation.

To obtain the comparison inputs, read the PR's `headRefOid` and `baseRefOid`, then compare
that base to that head. Include both previous and current filenames for renames. The digest
is SHA-256 of sorted, de-duplicated paths encoded as UTF-8 (surrogateescape), each followed
by a NUL byte, not a patch digest or a hash of JSON. For example:

```sh
gh pr view "https://github.com/<owner>/<repo>/pull/<pr-number>" --json headRefOid,baseRefOid
gh api "repos/<owner>/<repo>/compare/<base-sha>...<reviewed-head-sha>" --jq '[.files[] | (.previous_filename // empty), .filename]' > changed-paths.json
python3 -c 'import json; from review_gate.github import files_digest; print(files_digest(json.load(open("changed-paths.json"))))'
```

Use the complete comparison file list. GitHub's compare response is capped at 300 files, and
merge never trusts a list at the cap: for such a change take the paths from
`review_gate.changed_files.resolve_files` (see [Large changes](#large-changes)), which is the list
merge digests. `record` itself makes no GitHub read and does not obtain these values for you.

#### Approving lane, no findings

Copy this into `sol-round-1.json`. Replace every `<...>` value with the actual review
inputs; replace the quoted `"<pr-number>"` with an **unquoted integer**. Model placeholders
mean the real requested/served model ids, not a guessed family. If they differ, put each
actual id in its corresponding field. For a second lane use a distinct `lane`, as in the
next example; set counts and findings to that lane's actual result.

```json
{
  "pr_repo": "<owner/repo>",
  "pr": "<pr-number>",
  "reviewed_head": "<reviewed-head-sha>",
  "base": "<base-sha>",
  "changed_files_sha256": "<changed-files-sha256>",
  "lane": "sol",
  "tier": "full-live",
  "round": 1,
  "counts_toward_cap": true,
  "requested_model": "<sol-model-id>",
  "served_model": "<sol-model-id>",
  "severity_rubric": "v2",
  "verdict": "approved",
  "findings": [],
  "hardened_carried": [],
  "cells": {"block": 0, "harden": 0, "nit": 0},
  "open_bugs": 0
}
```

#### Approving lane, one nit

Copy this into `claude-round-1.json`, replace the placeholders as above, and replace `line: 1`
with the finding's actual line. A nit does not increment `open_bugs`.

```json
{
  "pr_repo": "<owner/repo>",
  "pr": "<pr-number>",
  "reviewed_head": "<reviewed-head-sha>",
  "base": "<base-sha>",
  "changed_files_sha256": "<changed-files-sha256>",
  "lane": "claude",
  "tier": "full-live",
  "round": 1,
  "counts_toward_cap": true,
  "requested_model": "<claude-model-id>",
  "served_model": "<claude-model-id>",
  "severity_rubric": "v2",
  "verdict": "approved",
  "findings": [
    {"file": "<finding-file>", "line": 1, "description": "<nit-description>", "cell": "nit",
     "reach": "lane", "breaks": "docs", "evidence": "probed", "cell_reason": null}
  ],
  "hardened_carried": [],
  "cells": {"block": 0, "harden": 0, "nit": 1},
  "open_bugs": 0
}
```

Import checks the admitted store's seven-column index, exact bytes, repository and number before
writing. A document whose digest the item already records for the same lane, round and head is
already recorded, whether the writer or an earlier import recorded it and whatever `base` it was
recorded with; it is skipped, not written again. Import checks every other selected document first,
then writes rounds and named siblings in dependency order. Receipts the item recorded for the pull
request before the run, by the writer or from another store, are kept whether or not the index lists
them: the read-back requires the recorded digest set to equal that earlier set plus the index's
selected set. `imported_from` names the store as given. Imported receipts count exactly as live
receipts. Each imported
`base` is the merge base GitHub compare reported at import time; it is not what the review ran
against. Import is not atomic across receipts: a stop can leave a partial import; an unchanged
rerun completes it without repeating events. No document supplies grants, waivers, cites or items.

Native writing and import preflight share the same verified-source preparation and
full carried-root walk, including single-entry hops. Real import appends prepare again
against actual receipt ids; preview ids are never persisted. Dependencies already
recorded remain unchanged, but their bytes and projections are verified when new
carried evidence needs them.

### Walk step: record one lane result

`review-gate record` reads one writer document from standard input and records it with
`write_receipt`. Use the [field tables](#receipt-document-format) and the
[no-findings](#approving-lane-no-findings) or [one-nit](#approving-lane-one-nit) JSON example
above. Run each lane, then pipe each lane's document in once:

```sh
export LEDGER_DB=/absolute/path/to/ledger.db
export PYTHONPATH=/absolute/path/to/ledger-hooks-plugin-root
review-gate item --pr https://github.com/OWNER/REPO/pull/1
review-gate record --guard-patterns guard-patterns.json < sol-round-1.json
review-gate record --guard-patterns guard-patterns.json < claude-round-1.json
```

Preconditions, none of which the verb supplies: `LEDGER_DB` is an absolute database file (when it
is unset or empty, `record` does not take `--guard-patterns` and the two `record` lines refuse
`argument_unknown`); the ledger plugin root is an absolute `PYTHONPATH` entry;
`guard-patterns.json` is your guard patterns file for the repository under review, in the format
[Install](#install) gives; and the pull request's item already exists and links the pull request
(resolve it with `review-gate item --pr <URL>`), because `record` never creates or links items
(`pr_item_missing` refuses).

The one option is `--guard-patterns FILE` (or `--guard-patterns=FILE`); `record` takes no other
flag and no operand. `records` refuses `command_unknown`. With a valid guard patterns file,
`record x` and `record --flag` refuse `argument_unknown`; without the option they refuse
`guard_set_missing`. Each of these refuses before standard input is read. Standard input is
read as bytes, at most 65536 bytes plus one; a longer input refuses `receipt_doc_too_large` and is
never cut to fit, and empty or closed input refuses `record_empty`. The verb adds no field and
derives nothing: verdict, cells, family, the prior receipt chain and idempotency are the writer's, so
every refusal the writer already makes (family mismatch, count disagreement, a round restart, a
second document for an occupied slot, a credential shape) stays refused, with no event written.

Malformed documents refuse before any write: `receipt_doc_not_json` (invalid UTF-8/JSON,
non-object, repeated keys, non-finite numbers or unpaired surrogates), `receipt_doc_too_large`,
`receipt_repository_missing` (absent/null `pr_repo`), `pr_url_invalid` (invalid repository
spelling), `receipt_document_shape` (missing fields, wrong types, formats or chain shape),
`receipt_family_mismatch`, `receipt_cell_unknown`, `receipt_finding_id_invalid`,
`receipt_finding_duplicate`, `receipt_contradictory` (finding rubric or counts disagree),
or `receipt_document_inconsistent` (carried-list cells disagree).
The writer also checks `base` and the derived ledger schema under `receipt_document_shape`
before appending; credential-shaped content refuses `doc_credential_shape`.

Exit 0 prints one line, `written <PR URL> round=<n> lane=<lane>` or, when the same bytes were
already recorded for that slot, `already_recorded <PR URL> round=<n> lane=<lane>`; a rerun writes
nothing. As with `import`, bytes already recorded for their slot are that document's receipt
whatever their provenance, so a document first recorded by `import` is `already_recorded` and the
writer is not called. The written or already-recorded word comes from the writer's own decision
under its lock, so a concurrent record of the same bytes reports `already_recorded`.

Exit 2 prints `<refusal name>: <detail>` on standard error, or `record_failed: <Type>` for any
other error. There are no other exit codes.

Settlement is derived from verified receipt documents. A replacing record in a deciding slot decides when its chain and document hold, and refuses by name otherwise. Rerun chains remain unsupported by the base merge port until the owner elects otherwise.

## Diagnosing a file store

`review_gate.file_store.diagnose(store, guard_patterns=patterns, found=None, store_check=None)`
reads the entire store without changing it. Pass a `StoreCheck` to enforce its
gated root policy before opening receipts. Otherwise the folder boundary is
the same as `collect`. An optional `collect` result is compared with the fresh
inventory; it never selects the files to inspect.

The version 1 report has `schema_version`, `coverage` and a tuple of `checks`.
`complete` means every applicable check could run, not that it passed.
`partial` means at least one check could not run. Each check has an `id`
of `(path, kind, locator)`, the store-relative `path` (`.` for the store),
a `locator` such as an index line or a zero-based entry and turn, and a
`status`. Only `failed` has a `refusal` with `name` and `detail`; only
`cannot_assess` has nonempty `blocked_by` IDs. The other status is `passed`.
Checks are ordered by ID, not by refusal priority.

This is not a merge decision or a replacement map. Receipt writers can
append index lines or replace receipts and outputs during a read; this is
not an atomic snapshot. Run again after writers stop. A failed read never
repairs the store. Use the strict readers for decisions.

## Residual risks

- GitHub's merge call takes an expected head and no expected base. A retarget, a default-branch
  change or a move of the default branch after the final reads and before GitHub merges is not seen.
- A review dismissed, or changes requested, after the review decision is read and before the merge
  call is not seen by the gate: the intent is written and GitHub decides. If GitHub refuses, the run
  exits 4 with the key started, and the next run reads the decision again before it resumes. That read
  is one more `gh` call, at most 60 seconds, between the final recheck and the merge.
- A pull request flipped to draft and back to ready between stage 8 and the merge moves READY past
  the runs stage 8 counted, and the draft flag reads the same in both state reads.
- A library caller supplying its own stage 8 owns what green CI means for its merges; the public
  command always runs the shipped stage. Review-gate checks only the shape of the selection the
  supplied stage leaves, not how it judged runs: either a non-empty `expected` dict whose keys
  and values are non-empty strings with `no_ci_grant` set to `None`, or a `GrantProof` in
  `no_ci_grant` with `expected` an empty dict. Anything else refuses `ci_stage_selection_invalid`
  before stage 9. Stage 10 rechecks that grant with `_same_grant`, whichever stage set it;
  it does not re-judge CI runs.
- The main-tree proof reader checks the marker step's grammar and conclusion only; it does not check
  that the head or the run the marker names is the one the proof was made for.
- The push path-filter check does not replay GitHub's own filter evaluation (push diffs and its
  file cap); it bounds that evaluation with the stricter per-commit check against the tip's filter.
  A later commit changing only a reusable workflow or local action that the filter does not list
  leaves the older run standing as main's status, as GitHub would not run the workflow for that
  push either. This is an accepted residual; the workflow's own file instead refuses because it
  is the definition being judged.
- A grant withdrawn or a new receipt written after the final recheck and before the merge is not seen.
- The squash body is built from public facts, so a merge made outside the gate with that exact line
  reads as the gate's own.
- On a branch that requires a merge queue, `gh pr merge` can queue the merge for later. Whether the
  queued merge keeps the call's body has not been tested; if it does, it reads as the gate's own
  although the gate did not judge the time or base it merged at.
- Two runs for one head can both call GitHub, when one retries while another's call is in flight.
  GitHub merges a pull request once, and both runs can report it merged.
- A second item linking the pull request after intent makes later writes refuse `pr_item_ambiguous`;
  links cannot be removed through this command.
- Tier is not judged against the change: a lighter-tier receipt counts for any change. No tier or
  path lowers a requirement. Verified sibling chains decide only at the current head; earlier heads
  supply raised-root evidence, never a fallback decision. Groups and reparses remain unsupported.
- The adjacent family configuration is not an owner-authenticated record. Picker capture is defended
  by an external rail, not by the ledger against an in-process caller.
- Case and Unicode spellings of a lane root are compared by file identity, which only matters on a
  case-insensitive filesystem such as macOS. The hosted CI runs on Linux, so those cases are proved
  by a macOS run of the store tests, not by CI.
- A process running as the same user can write the ledger database directly; the records design does
  not defend that boundary.

## Development

```sh
python3 -m pip install pytest PyYAML
python3 -m pip install 'ledger @ git+https://github.com/smithadifd/ledger.git@v0.7.0'
python3 -m pytest -q -p no:cacheprovider
python3 -I scripts/check-no-person.py
```

The ledger line installs one of the accepted versions; the suite runs unchanged against any of them, and
CI runs it once per accepted version.

The runtime needs Python 3.11 or later, `gh` on `PATH`, and PyYAML; without PyYAML the command
refuses `pyyaml_missing`. A change at GitHub's 300-file cap also needs `git` on `PATH`.

This repository is public; CI runs on GitHub-hosted runners. Every job retains a condition that
disables it if the repository becomes private. The no-person scan reads its work-email term (the one hard person term) and its private-system words
from the `NO_PERSON_DENY` secret and fails in CI when it is unset. It checks the index and history.
History means commits reachable from HEAD: their message, author, committer, paths and blobs;
not read: tag objects, other refs, commit header fields other than author and committer, and bytes
that are not UTF-8 text lines. The same path-scoped allowances apply to file contents.
Index path/blob pairs are scanned only once; staged changes do not hide committed content.
Whenever any name rule fires (shape, secret or deny), every finding under that name uses a hidden label:

- Index: `tracked path #<n>: path name: <rule>`, `tracked path #<n>: deny-list (path name)`,
  `tracked path #<n>:<line>: <rule>` or `tracked path #<n>: unreadable (<reason>)`.
- History: `commit <sha12>: historical path (redacted): path name: <rule>`,
  `commit <sha12>: historical path (redacted): deny-list (path name)`,
  `commit <sha12>: historical path (redacted):<line>: <rule>` or
  `commit <sha12>: historical path (redacted): unreadable (<reason>)`.

Shallow repositories refuse `history_shallow`; fetch the full history before running the scan locally.

## License

MIT; see [LICENSE](LICENSE).
