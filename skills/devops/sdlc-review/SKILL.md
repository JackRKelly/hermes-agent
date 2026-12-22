---
name: sdlc-review
description: Review Kanban handoffs and route verified outcomes.
version: 1.1.0
author: Jakub Wolniewicz (@frizikk) + Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [kanban, review, quality, verification]
    category: devops
    requires_toolsets: [kanban]
environments:
  - kanban
---

# SDLC Review Skill

Independently verify work handed from a Kanban implementation run to the review lane, then approve it, request changes, or escalate. This skill reviews the deliverable and its evidence; it does not take over the implementer's work.

## When to Use

Use this skill when all of the following are true:

- the dispatcher spawned you for a task claimed from the `review` lane;
- an implementer submitted a `review_requested` handoff;
- the task needs an independent verdict before it can be completed.

Do not use it for a separate downstream review card. A downstream card is ordinary implementation work with a review-oriented specification and completes through its own lifecycle.

## Prerequisites

- A Kanban worker context with the current task and run identifiers.
- Native Kanban tools: `kanban_show`, `kanban_comment`, `kanban_complete`, `kanban_request_changes`, and `kanban_block`.
- Workspace access through `read_file`, `search_files`, and `terminal` when the deliverable is code.
- The task's original specification, acceptance criteria, handoff summary, and prior run history must be available through `kanban_show`.

## How to Run

This skill is loaded automatically by the review dispatcher. Start with `kanban_show` before inspecting files or choosing a verdict.

1. Read the task specification and the latest `review_requested` handoff.
2. Inspect the actual deliverable and run relevant verification.
3. Choose exactly one verdict: approve, request changes, or escalate.
4. Record concrete evidence in the terminal Kanban transition.

## Quick Reference

| Verdict | When | Final action |
|---|---|---|
| Approve | Acceptance criteria and verification pass | `kanban_complete` |
| Request changes | Correctable implementation defects remain | `kanban_comment`, then `kanban_request_changes` |
| Escalate | A human decision or external prerequisite is required | `kanban_block` |

A requested-changes transition returns the task to its original implementer. When that implementer requests review again without naming a reviewer, the persisted reviewer provenance routes the re-review back to the same reviewer profile.

## Review Lenses

Vary how you look at the work on each round instead of repeating the same inspection. Decorrelated lenses catch different defect classes: a cold read of the artifact surfaces design and correctness problems that the implementer's narrative would have framed away, execution surfaces claims that do not reproduce, and a strict contract audit surfaces quiet scope drift. Repeating the round-1 lens on round 3 mostly re-finds what round 1 already found.

Determine the current round from the history the task record already gives you: count the `changes_requested` entries in the "Prior attempts on this task" section of your worker context (also visible as prior runs in `kanban_show`). The current review round is that count plus one. Round 1 therefore shows zero `changes_requested` attempts; round 2 shows one; and so on.

| Round | Lens | How to apply it |
|---|---|---|
| 1 | Artifact | Read the diff or deliverable cold, before the implementer's summary. Form an independent judgment, then compare it against the handoff narrative and investigate every mismatch. |
| 2 | Execution | Check out the work and actually run it via `terminal`: build, test, and exercise the reported behavior yourself. Verify each handoff claim empirically instead of re-reading the artifact. |
| 3+ | Contract | Re-read the ORIGINAL task body and acceptance criteria, then audit the deliverable strictly against them. Also verify that every item from every prior `kanban_request_changes` round actually landed. |

The baseline duties in the Procedure section still apply on every round; the lens sets which inspection you lead with and weight most heavily.

### Lens variation for ad-hoc review fan-outs

The same principle applies outside the Kanban review lane. When spawning multiple parallel reviewers via `delegate_task`, give each reviewer a different lens — one diff-only brief, one full-context brief, one checkout-and-run brief — rather than identical briefs. Identical briefs produce correlated verdicts and duplicate findings; varied briefs cover more defect classes for the same review spend.

## Procedure

### 1. Orient from the durable task record

Call `kanban_show` and identify:

- the original task body and acceptance criteria;
- the latest implementation summary and structured metadata;
- changed files, commit identifiers, and test evidence;
- comments and decisions from earlier runs;
- findings from prior review rounds.

Treat the handoff as a claim to verify, not as proof that the work is correct.

### 2. Compare requested behavior with delivered behavior

Map every acceptance criterion to concrete implementation or output evidence. Note omissions, changed semantics, and unrelated scope before deciding whether to run deeper checks.

For code work:

1. Use `read_file` and `search_files` to inspect the changed paths and their callers.
2. Use `terminal` to inspect the diff and run the project's existing focused tests, lint, type checks, or build commands.
3. Exercise the reported failure path and at least one ordinary control path when practical.
4. Check error handling, edge cases, concurrency boundaries, data preservation, security boundaries, and cross-platform behavior relevant to the change.
5. Confirm that tests assert behavior rather than merely snapshotting source text or constants.

For non-code work:

1. Inspect the complete deliverable rather than only its summary.
2. Check correctness, completeness, formatting, and provenance.
3. Validate referenced URLs or external facts with the appropriate native tools when they affect the verdict.

### 3. Choose one verdict

#### Approve

Approve only when the acceptance criteria are satisfied and the evidence is sufficient. Call:

```text
kanban_complete(
    summary="Reviewed and approved. <what was verified>",
    metadata={"review_outcome": "approved", "reviewer_checks": [...]}
)
```

Include the exact checks that passed and any bounded caveat that does not block acceptance.

#### Request changes

Use this for specific, correctable defects. First record actionable findings:

```text
kanban_comment(
    task_id="<current-task-id>",
    body="Changes requested:\n1. <file or artifact + defect>\n2. <required correction>",
)
```

Then return the same task to its implementer:

```text
kanban_request_changes(
    reason="<concise summary of the required corrections>"
)
```

State where the defect is, how it reproduces, why it violates the task, and what minimum outcome would resolve it. The transition does not use blocker recurrence accounting.

#### Escalate

Use escalation only when the reviewer and implementer cannot resolve the problem without a human decision or external prerequisite:

```text
kanban_block(
    reason="escalation: <decision or prerequisite required>"
)
```

Explain the blocked decision and the smallest information needed to continue.

### 4. Preserve role separation

Do not edit the implementation while acting as reviewer. Request changes and let the implementer produce the next candidate; then independently verify that candidate in the next review run.

## Pitfalls

- **Rubber-stamping:** A passing handoff summary is not independent evidence.
- **Reviewer implementation:** Editing the deliverable hides ownership and weakens the re-review boundary.
- **Vague findings:** “Needs work” does not give the implementer a reproducible correction target.
- **Style-only blocking:** Do not request changes for preference-level nits when behavior and repository standards are satisfied.
- **Skipping prior rounds:** Re-review must confirm both the requested corrections and preservation of previously passing behavior.
- **Using blockers for ordinary rework:** Correctable defects belong in `kanban_request_changes`; reserve `kanban_block` for genuine external blockers or human decisions.
- **Completing without evidence:** Every approval summary must name the checks or artifacts actually inspected.
- **Evidence held only in context:** On a long review, write each verified conclusion (path:line plus the quoted text) to a scratch notes file right after the read that proves it, and post a checkpoint comment on the card about every 40 tool calls. Compaction drops read output, so evidence kept only in context is lost and the run can exhaust its budget without a verdict.
- **Unverified quotes:** Before the terminal transition, re-print every line the verdict quotes in one batched command. Quotes rebuilt from notes or memory drift, and a wrong quote in the verdict is itself an inconsistency. A line checker keeps it cheap: `q() { sed -n "${2}p" "$1" | grep -F -q -- "$3" && echo "OK $1:$2" || echo "MISS $1:$2"; }`, one `q <file> <line or a,b> <exact text>` per quote, all in one call; drop or re-cite any MISS.
- **Fixtures in the wrong wire shape:** When code parses an SDK or API response, check that the test fixture uses the shape the SDK really returns at runtime (some SDKs rename keys, e.g. REST `id` to `_id`) and that the parser is not mocked away whole. A fixture in the documented REST shape lets a wrong key pass every test; one repro through the real SDK transform settles it.
- **A new display or sort over an old write path:** When a PR starts showing or sorting by an existing column (a `resolved_at`, a `last_seen_at`), read every writer of that column, including scheduled re-syncs and group refreshes the diff never touches. A writer that re-stamps it unconditionally turns the PR's new label into a wrong one; this is rated on the new exposure, not marked as pre-existing.
- **CI location claims:** When a PR body says which CI shard or job ran its tests, grep that job's log for the test files before repeating the claim. Shard assignment moves between heads.
- **Close-path claims without a close-path assertion:** When the spec, a steer or the PR body says closing or cancelling a dialog writes nothing, find an assertion on the saved or rendered state after the close (the step's label, a DB read, a reload). A closing `toBeHidden()` proves only that the dialog shut and passes whether or not a save happened, so it pins nothing.
- **Copied values carry their source's defaults:** When a fix or a data repair copies a value from another row (a team setting from its first warehouse), check the source column for a schema default or a form pre-fill. A pre-filled default is not the customer's statement, so verify the target against an independent fact (an address) before accepting it.
- **API version bumps validate requests, not responses:** When a PR moves an external API version and proves it by validating its request documents against the new schema, diff the old and new schema's enums and grep the response parsers for closed enums (`z.enum`) of those types, and grep error handling for removed error codes or messages. A value added upstream is a hard parse failure in a closed enum, and a removed error code silently kills the fallback keyed on it; request-document validation sees neither.
- **Reversed-address flows escape one-sided guards:** When a PR says readiness or an upstream check already blocks a bad address, confirm which side the check covers and grep every creator of the other side. Return and RTS packages reverse the addresses (the customer becomes the sender), so a recipient-only guard leaves the sender open, and a rate the label path refuses can then be auto-selected as the cheapest.
- **Posted carrier drift:** A long `github_review` carrier typed into `kanban_comment` can drift from the preflighted file. After posting, read the comment back from the board DB in read-only mode (`sqlite3` URI `mode=ro`, table `task_comments`) and compare the parsed JSON with the file before the terminal transition. An APPROVE carrier in `kanban_complete` metadata can only be read back afterwards (table `task_runs`, the latest run's `metadata`). Completion removes the broker-owned worktree, so run that check with the terminal `workdir` set to the scratch dir; a call still in the old cwd fails with "No such file or directory".
- **The board redacts secret-looking text on write:** `kanban_comment` stores `Authorization: <value>` as `Authorization: ***`, even inside a code span such as `` `Authorization: Bearer` ``, so the posted carrier no longer equals the preflighted file. Name header values without the `Authorization: ` prefix ("the bare scheme `Bearer`"), and grep the built carrier for `Authorization: ` and `***` before posting. An env assignment whose name looks secret (`PRIVATE_..._KEYS=k1:<hex>`, `*_TOKEN=...`) is redacted the same way, up to the next space, which breaks the code span: name the variable alone ("`PRIVATE_CARRIER_SECRETS_KEYS` set to `k1:<hex>`"). A TypeScript parameter whose name looks secret is redacted the same way: `(apiKey: string)` is stored as `(apiKey: ***`, so describe the signature in words ("takes the API key string") rather than quoting it.
- **A re-levelled or re-worded log on a falsy branch:** When a PR changes the level or text of the log in an `if (!x)` branch, list every input that makes `x` falsy, not only the case the card names. A parser that returns null for a malformed value as well as an absent one (a header regex, `safeParse`, `?? null`) moves the malformed case too. Run the parser verbatim over absent, empty, malformed and valid inputs, and require a test for the malformed case.
- **Carrier summary cap:** a reviewer card's `github_review` carrier goes through `crew_review_poster.compose`, which caps the summary at `bot_review.LIMITS["summary"][1]` (20000) with `br.clean_review(data, max_summary=cap)`. `v2_review_delivery.MAX_SUMMARY` (6000) is enforced by its `validate_review`, which the poster calls only per finding with a stub summary; it gates the review-trigger path's envelope, not the card carrier. The embedded checklist render counts toward the cap, so keep each viewed-file note to a few words and the summary under 19000. Before the transition, preflight the assembled carrier: `_finding` on each finding, then `br.clean_review({summary, findings}, max_summary=br.LIMITS["summary"][1])`. A long checklist then cannot fail the post after the verdict is recorded. `rule` accepts only `R01`-`R25` or null (a free word like "correctness" is refused), and `clean_review` refuses a `path: null` finding, so preflight only the anchored findings; the poster keeps off-diff findings as text under "More findings" and still counts their severity.
- **Hook claims need every commit form:** when a PR changes a pre-commit hook that rewrites and re-stages files (a `--staged` formatter, lint-staged), run the head's hook in a throwaway repo. Run it with no TTY (stdin `/dev/null`) for each of these:
  - a plain commit;
  - `commit -a`;
  - `commit -i <path>`;
  - `commit -- <path>` (the `--only` default);
  - a commit in a linked worktree.

  After each one, print HEAD, the index (`git show :<path>`), the disk and `git status`. A path-limited commit runs the hook against a temporary index (`GIT_INDEX_FILE`). A hook that re-stages into the wrong index exits 0 but leaves `MM` behind, and the next commit then trips over it. The probe settles this in seconds; a PR body's single-case probe does not.
- **A delta round goes stale against its base:** Before the verdict on a same-PR delta round, run `git merge-tree --write-tree origin/<base> <head>` even when the PR was mergeable at the approved head, because a base commit merged after the push can conflict with the delta's region. In the finding, name the base-side behaviour the resolution must keep (the shared component or call the base switched to): "merge the base" alone invites a keep-ours resolution that silently reverts the other PR.
- **Docs-only v2 PRs and the acceptance gate:** a docs-only v2 PR skips the required `build` job through a workflow filter. Since hermes-agent#88, `kanban_pr_acceptance` passes that lone skipped check as `skipped` when its check suite id is known and every other run in the same suite concluded `success`, `skipped` or `neutral`, so `kanban_complete` accepts the approval like any other. If it still refuses, read the latest `pr_acceptance` receipt in `task_events` for the classification. A skip beside a failed, cancelled, timed-out, action-required, stale or still-running job in the same suite blocks as `infra`, as does a skipped run with no suite id: re-running the bad job (not the skipped one) replaces it in its suite and can clear the block, so wait for the rerun and the re-read before you save the APPROVE carrier to scratch and `kanban_block(kind="capability")` for an operator decision.
- **A cancelled duplicate run blocks acceptance:** `kanban_pr_acceptance` classifies the jobs of a cancelled run of the same workflow at the same head as `infra`, even when a later run passed every required check, and `gh pr checks` lists a `test shard (${{ matrix.shard }})` fail row from it. Before calling `kanban_complete` on APPROVE, check `gh run list --commit <head>` for a cancelled run. If one exists, do not rerun it yourself. Post a prose comment with the verdict, then `kanban_block(kind="needs_input", reason="[captain:escalation] rerun <run id> or fix the gate, then re-dispatch")`. A `capability` block without an owner tag is refused.
- **PR-contract cards need `published_pr` on approval:** a card whose `completion_contract` is a repo (`cybership-io/v2`) refuses `kanban_complete` with "PR acceptance missing" unless metadata carries `published_pr` as the full PR URL (`https://github.com/cybership-io/v2/pull/<n>`). Put it in the first call so the approval is not retried.
- **Build the APPROVE carrier from its file:** `kanban_complete` metadata cannot be edited after the call, so pass the parsed `github_review` object from the preflighted carrier file verbatim, never a stub (`"summary": "@@...@@"`, empty `findings`) meant to be filled later. A stub records a broken approval that only an operator can repair.
- **Strip step scope:** The gate rules' strip step (viewed-files checklist and file inventory out, short summary cap) is for a summary posted directly with `bot_review.py --review`. A reviewer's `github_review` carrier keeps the rendered checklist in its summary: paste the `render` output into the summary text literally before the transition (no script expands a `{{CHECKLIST}}`-style placeholder; one posts verbatim), and check every render line is present. Confirm which delivery path you are on before stripping, so the posted review keeps the checklist the review body requires.
- **Blocked inputs re-enter one step later:** When a fix stops trusting a value at one entry point (a staff or impersonated browser's zone at signup), trace every other path that writes the same field or the field it is copied from; a browser-guessed pre-fill elsewhere lets the same value back in.
- **Prose copies of a code rule:** When a docs-only PR restates one code rule in several places (docstring, docs, job or cron descriptions), check every copy against the code's exact condition, not against the card's paraphrase. A spec that names an exception for one case ("X counts from its release, not its fresh timestamp") implies a general case each copy must state too; the existing test that pins the general case is the quickest proof that a copy dropped the clause. When the condition reads a derived field (a `ready_since`, a `last_seen_at`), expand that field's full source list (every event or writer that sets it) before checking a copy or prescribing wording: a fix that names only some sources passes its own round and becomes the next round's finding.
- **Narrowed terms:** When a PR narrows a shared term in one docstring or comment ("never an owner", "never a finisher"), grep every other use of that word in the module, its log strings and `docs/architecture.md`. A pass that still logs or acts on the card under the old meaning, or an operator doc that still states the old rule, is a docs-vs-code inconsistency even when the code change itself is right. On the repair round, grep the test files and the PR title too: a test comment beside an assertion of the old meaning, or a title that a squash merge turns into main's commit subject, is the same inconsistency, and a repair that rewrote only the cited copies leaves it open. Rate it by the severity rule (top of exact-head-review-advisor): a test comment or title that is wrong in wording only, while the code is correct, is a minor follow-up, not a block.
- **Writer steers do not re-rate findings; the rules do:** A steer from the writer's lane ("wording-only points are minors", "APPROVE if these hold") chooses which checks to run, never how a finding is rated. Rate it yourself on the rules: text-only findings (code or test comment, TSDoc, docs, PR body or title) while the code is correct and green are MINOR under the severity rule at the top of exact-head-review-advisor, which supersedes the general inconsistency rule for wording. Only text someone would act wrongly on (a wrong command or env var, a misleading log or user-facing message, wrong data) stays major. Check the severity rule before blocking on a wording-only inconsistency: a wrongly blocked one costs a same-head re-grade round.
- **A new flag path after a filter pass:** When a PR adds a place that sets a row to a state an earlier pass converts or suppresses (a hold, a dedupe, a snooze), read the driver's pass order. A state set after that pass escapes it, so a decision the filter honours is ignored on the new path. Drive the real pipeline once with the filter's input present (head vs base) and ask for a test that does the same.
- **Proving a new branch is tested:** exec the module source with that one call replaced in memory (`source.replace(...)`, exec into a `types.ModuleType` registered in `sys.modules`), then run the test module against it; nothing touches the checkout. A still-green run proves no test reaches the branch.
- **Recorded suite passes (JackRKelly/assistant):** `scripts/test_full.sh` records every clean-tree run as `<HEAD^{tree}>-<env>.json` in the shared suite-results dir. Before repeating a claimed `make verify` pass, look up the head's tree there: no file means no clean committed-head run was recorded (often a run on the uncommitted tree), so treat the claim as unproven, not failed.
- **Give-backs after a commit:** When a fix claims a token, code or lock before a multi-step setup and gives it back in a `catch`, map which steps commit durable state before that catch can fire: a row create outside a transaction, later writes with no rollback, cache steps that can throw after the insert. A give-back after a committed row reopens the double use the fix closes. Ask for the give-back only after a successful rollback, or none once the row exists, plus a test that fails a post-commit step and asserts a retry cannot create a second row.
- **A widened input window re-reads old text:** When a PR widens which rows an unchanged parser reads (a time window, a status or author filter), test that parser against the rows it now admits, not only the cases the PR's tests seed. Text that was harmless outside the old window, such as a refusal or an "ask for X later" note that quotes the grant token, can parse as a grant inside the new one. Replay the head's window and parser read-only over live data, list every newly honoured row, and rate any that is not a real grant on the new exposure; ask for an anchored parse plus refusal and mention tests.
- **A per-call limit can still be a raise:** When a steer or rule forbids added or raised timeouts, retries or limits, read the value the caller had at the merge-base (`git show <base>:<file>`), not only the new default. A new parameter that keeps the old default for one caller but passes a higher value for another still raises the second caller's limit. Report both numbers and rate it on that caller.
- **Test a stated cause against live timestamps:** When a fix rests on a cause such as a cold start, load or a restart, match the failure timestamps in the service's own log against the process start time (`ps -o lstart= -p <pid>`) or the load at those moments. One failure long after the start disproves a cold-start cause, and unmeasured hand timing on an idle host proves nothing about the failing runs.
- **`dotenv -e .env.example` points v2 server tests at the dev Redis:** `.env.example` sets `PRIVATE_KV_URL` to 127.0.0.1:6379 (the `cybership-redis` container), and the `crew_test_db.py env` refusal checks that variable before dotenv loads it, so a focused vitest run under `dotenv -e ../../.env.example` writes to the dev Redis. Before running one, check whether the test needs Redis at all. If it does, point `PRIVATE_KV_URL` at a card-owned Redis or skip the run and rely on CI. Never let a server test touch :6379.
- **Look at every embedded screenshot:** a ui-screenshots gate `ok` only proves images exist. Download each PNG (`gh api repos/<o>/<r>/contents/<path>?ref=<sha> -H "Accept: application/vnd.github.raw"`), view it, and compare it with its label and with the base code. A builder without an image tool can embed a "before" set taken from the fixed build, or "cleared" frames where the clear never happened. Also check identical hashes across states. A mislabelled set is an inconsistency (major). Fetch each image by the exact path the body links (`.../contents/<path>?ref=<sha>`), not by the asset commit's tree listing: an asset commit can store the files without the `.png` the body links, so every image 404s on the PR page while the gate still reports `ok`. Broken embeds mean no screenshots (major).
- **A "restored" prop needs its call site:** when a fix adds support for a prop to a shared component to restore behaviour on one screen, grep that screen for the prop at the head. A component test that passes the prop itself cannot catch a call site that never does.
- **Run a focused test through the package's own runner:** packages in v2 do not share one test runner (`packages/shared` runs `bun test` via `scripts/test-runner.sh`, the apps run vitest). Read the package's `test` script and run the focused file through it. A vitest pass on a bun package proves nothing about CI. On a merge from dev, check whether dev changed a runner the PR's new tests depend on: Vite-only APIs such as `import.meta.glob` or `vite/client` types break under `bun test`, a semantic conflict that `merge-tree` cannot see.
- **Main moves during a long delta round:** Right before the verdict, re-read the live base with `git ls-remote origin refs/heads/main` and re-run `git merge-tree --write-tree` against it. When the new base commits touch the PR's files, run the overlapping test modules on the merged tree. Copy that tree into scratch through a temporary index (`GIT_INDEX_FILE=<scratch idx> git read-tree <tree>`, then `git checkout-index -a --prefix=<scratch dir>/`), so that no ref or worktree changes.

- **Semantic conflicts hide outside the both-sides file list:** on a merge-from-base round, an empty remerge diff and "files both sides touched" miss a base file that encodes an assumption about a constant or rule the PR changes (a raw-SQL fence equal to a shared rule only while a list excludes X, with a guard test). Grep the base side's added lines for every exported symbol the PR's own hunks change (lists, enums, shared predicates) before giving a content verdict while CI runs.
- **A base that extends an enum the PR matches exhaustively:** when the PR adds a `ts-pattern` `.exhaustive()` match, a `switch` ending in `satisfies never`, a lookup map declared `satisfies Record<<Enum>, ...>`, or a test over `Object.values(<Enum>)`, diff the live base's Prisma schema and shared enums against the merge-base just before the verdict. A new value (a new sales channel `ShopType`) merges cleanly in `merge-tree`, yet fails the typecheck and throws `NonExhaustiveError` at runtime. Also grep the base's new code for the value's semantics (what holds or states it places), so the fix names which branch the value belongs in and does not just say "add it".
- **Probe homes under a profile path escape to the live root:** Hermes tools derive the root by stripping `/profiles/...` from `HERMES_HOME`/`HERMES_KANBAN_HOME`, and the reviewer scratch dir sits under `profiles/<name>/`. A probe that sets either variable to a scratch path then writes into the live `~/.hermes/state`. Point probe homes at a path without `/profiles/` (e.g. `mktemp -d` under `getconf DARWIN_USER_TEMP_DIR`), and check `~/.hermes/state` after the probe.
- **promtool without docker (v2 observability):** CI does not run `test:alert-promql`, and a local `docker run prom/prometheus` is blocked. Download the darwin-arm64 release tarball and `sha256sums.txt` into scratch, verify the hash and extract only `promtool`. The tests' `rule_files` use the container's absolute `/rules` and `/tests` mounts, so first copy `prometheus/tests` and `prometheus/alerts` into scratch and rewrite those prefixes, then run `promtool test rules` on the file list from the package script. Run against the real paths, every test that loads rules fails with a misleading FAILED.
- **v2 tRPC masks 500 messages:** `lib/trpc/trpc.ts` `errorFormatter` replaces every `INTERNAL_SERVER_ERROR` (`errors.internal`) message with `DEFAULT_ERROR_MESSAGE`, so a carefully worded `errors.internal` text reaches public-API callers only, never the web toast. When a PR or a suggested fix puts user guidance in an error, check the code's tRPC mapping (`errorCodeToTRPC`). Never suggest `errors.internal` for user-facing text; a 4xx such as `conflict` passes through. Screenshots from a faked server bypass this formatter.
- **Base-relative "new file" guards break on promotions:** when a guard exempts what the target branch already has ("only fail groups containing a path the base lacks"), simulate it on the promotion path too: previous main tip vs staging, previous staging tip vs dev+PR. A promotion carries many files the target lacks, so legacy repeats that dev exempts turn the release PR and push-check red. Run the head's pure function over `git ls-tree` of each pair.
- **"Every sync stores X" claims need every channel's translator:** when a version-token or stale check relies on a column that syncs write (`updated_at`), grep each channel's payload translator for that column. A channel that stores only its own field (`synced_at`) never moves the token, so the check and any notice are no-ops there. Also grep the repo for an existing realtime room (`useSocketRoom`) before accepting a polling interval as "how the resource learns it changed".
- **Dropping an idempotency key on a side effect:** When a fix removes a fixed key so a retry is no longer handed back Stripe's saved error, check what still dedupes a call that already succeeded, such as an email or a charge. A later step that throws after the send marks the attempt failed, and the scheduled retry repeats the side effect. A manual resend that an alert tells on-call to do adds a second copy. A by-value precedent (a draft `update`) does not carry over. Ask for a persisted done-marker plus a test where the side effect succeeds, the next step throws and the retry calls it zero more times. Never suggest "drop the key or a per-attempt suffix" for a non-idempotent call.
- **Swallow-vs-retry evidence covers one caller only:** When a fix stops a shared function from throwing (stores a FAILED row instead) because "the caller swallows the throw, so nothing retries", grep every caller of that function. Another caller may have a real retry on a throw (a scheduler that re-arms its occurrence when no row exists), and the new no-throw branch silently drops that retry. Ask for the throw on that caller's path plus a test that drives it.
- **A field added to a response schema is not a field the query returns:** when a client guard or display reads a column the PR adds to a shared zod schema (an `updated_at` for a stale-write guard), trace each query that feeds that client path. A Prisma `select` (unlike `include`) drops any column it does not list, and an `.optional()` schema field then parses as `undefined` and quietly disables the guard on that path. Tests that hand-add the field to the fixture hide it.
- **v2 format failures can be reproduced exactly:** `bun fmt` (oxfmt, built into Bun, no install) reads `.oxfmtrc.jsonc`. Copy the listed files and that config into a scratch dir, run `bun fmt <files>` there and `diff` against the copies. That names the exact lines (e.g. `trailingComma: "es5"` drops commas after parameters and call arguments) without touching the checkout, so a builder without oxfmt gets a precise fix rather than another hand-wrap guess.
- **"Has the card answered yet?" predicates:** gate cards on this board answer a Jack reply by handing off (run outcome `blocked`, event `dependency_wait`, card back to `todo`), rarely with a `completed` run. When a PR decides a card still owes an answer from the latest park or completed run, query live `task_events`/`task_runs` after the reply for each card it would act on: a predicate that ignores `dependency_wait` acts on cards that answered long ago.
- **Open-PR slot scans miss big PRs:** `gh pr list --json files` returns at most 100 files per PR, so a migration-slot clash scan silently skips migrations in large PRs (it will not even list the PR under review). Re-scan every PR with `changedFiles >= 100` through `gh api --paginate repos/<o>/<r>/pulls/<n>/files`, and sanity-check that the scan finds the PR's own slots.
- **A delta render can exceed the summary cap:** on a 170+ file PR the `render` output with `(carried from <head>)` suffixes alone can pass 20000 chars, and the poster then cuts the summary at a sentence boundary, dropping the findings and verdict at its tail. Keep the re-read-at-this-head lines literal and collapse the carried lines into one line naming their count, the old head and the earlier review that lists them.
- **A compare-and-set that a purge or scrub also satisfies:** When a PR saves a rebuilt artifact with a CAS such as `WHERE file IS NULL`, and a purge or scrub writes the same NULL while stamping a marker, the CAS does not fence the purge. A rebuild that read the marker before a mid-flight purge commits will write the purged data back. Ask for the marker in the CAS `where`, deletion of the losing attempt's upload, and a test that stamps the purge between the read and the save. Re-check this even when an earlier round approved byte-identical code.
- **A suggested `aria-label` must contain all visible text:** before you prescribe an `aria-label` to stop a link reading its name twice, list everything the link shows (a date, a badge, an excerpt). axe `label-content-name-mismatch` (WCAG 2.5.3) fails when the name leaves out any visible text, so "Read article: <title>" on a card that also shows a date adds a new failure. The safer fix is usually `aria-hidden="true"` on the duplicate image, so it keeps its alt for crawlers and the link takes its name from its visible text. To check, put the markup on a local `file://` page with `<script src>` pointing at the repo's `node_modules/axe-core/axe.min.js`, then run `axe.run` with `runOnly` set to that one rule in browser_exec. Injecting the axe source through `js()` breaks the IPC pipe.
- **Repro a SQL ranking without a DB fixture:** a throwaway `initdb` cluster is blocked; to test a CTE pipeline (window ranks, capacity/demand number lines), copy the head's CTE text verbatim, replace table reads with inline `VALUES` and params with literals, and run it with `psql` against the shared test Postgres from `crew_test_db.py env <card>` (read-only, nothing written). Add a control row set that the PR's own test covers, so a wrong result is not your transcription. When a PR adds a priority key to such a ranking ("target first"), probe with a source that already had excess before the event: a key on the whole capacity row takes more than the event's quantity.
- **Stub hosts that ignore cwd:** when a command-runner stub answers by argv alone (a `FakeHost.run` that never reads `cwd`), list every call made with a repo-relative path (`scripts/x.py`) and check that the file exists in the cwd each code path really uses. A second repo flavour (a fork clone beside the main checkout) usually lacks it. A subclass that fails on a missing `<cwd>/<path>` settles it in one run.
- **Renamed UI strings vs unchanged E2E specs (v2):** `web-e2e-dev-pr.yml` runs only the Playwright specs a PR adds or changes, so a PR that renames a label or reformats a cell is green on dev while an untouched spec still asserts the old exact text; the full suite then fails on the staging/main promotion. Collect every quoted UI string the diff removes (`git diff <base>...<head> -- apps/web/src packages/shared`), keep those absent at head, and grep `apps/web/e2e` for them; each hit is a major finding asking for the spec update.
- **A base merge can collide on numbered files:** when a merge from dev brings in new numbered files (ADRs `docs/adr/NNNN-*`, migration slots), run dev's numbering checks at the head before the content verdict (`node scripts/check-adr-numbers.js origin/dev` in v2). A same-number file arriving from dev shows up in neither the remerge-diff nor `merge-tree`, yet it fails PR Preflight. For the fix, prescribe the next free number above dev and every open PR's `docs/adr/`, found with a paginated scan.
- **Install-layout tests that symlink the repo:** when a plugin or hook imports a script from the installed home (`<root>/scripts`), check that script is in the installer's list (assistant: `profile_sync.RUNTIME_SCRIPT_NAMES`). A test that symlinks the temp home's `scripts/` to the whole repo dir passes whether the installer ships the file or not. Build a temp home with only the listed files and call `register` there.
- **A new channel's own push path skips the PR's channel guard:** when a base merge adds a sales channel that reports shipments from its own hook (Faire sends after pack and from a poll, not through `createRemoteFulfillment`), a PR's "never report this package to the channel" skip in the shared remote path does not cover it. Grep the new channel's send and poll candidate queries for the PR's predicate, and do not trust a contract test that mocks that send out.
- **A public page moved into an app layout inherits its gates:** when a PR wraps an external-entry page (an install callback, a `/link/*` claim page) in an app shell such as v2's `MerchantLayout`, trace the shell's wrappers (`TeamsSessionWrapper` then `SessionPreferenceResolution`) for every session state: no session team, zero teams, no app chosen. A gate that renders its own picker or create link without the page's return path loses the entry's query parameters, and unit tests that mock the layout cannot see it.
- **A whole-body parse wrapper misses records split inside the schema:** when a PR counts or alerts on a failed `safeParse` of a response, grep its schemas for `.transform`/`.refine` that read records one at a time (`z.array(z.unknown())` plus a per-record `safeParse`, with an "N unreadable" threshold). The outer parse then succeeds on a partly broken page, so the wrapper never fires for it. Run the head's schema on a page with one good and one bad record, and ask for the count on the unreadable list after a successful parse.
- **Locks taken inside an AFTER row/statement trigger come after the triggering row's lock:** when a trigger on a child table (line items) locks a parent (`FOR SHARE` on the FO or order), the real sequence is child then parent, whatever the comment says. Check it against the documented lock order: a writer that holds the parent `FOR NO KEY UPDATE` and then locks the children deadlocks with it. Race tests whose holder is a single statement cannot form that cycle. Reproduce it with two `psql` sessions in a throwaway schema on the card test DB, using the head's lock helpers verbatim, and drop the schema afterwards.
- **Streamed-cap tests that send Content-Length:** a TestClient or httpx `content=<bytes>` body carries `Content-Length`, so a route that prechecks the declared length never reaches its streaming loop, and a core-level size check returns the same 413 anyway. Disable the stream check in memory (the module-swap probe) and rerun; ask for a generator (chunked) body with the core call mocked and asserted not called.
- **A merge-resolution that swaps the PR's write for the base's re-orders what tests model:** when a conflict resolution drops the PR's own implementation in favour of the base's statement (a release, a clawback, a ranking), diff the two `ORDER BY` / tie-break rules and grep the PR's tests for helpers that compute expected rows (sorting by id, lowest-first). Rows created with random UUIDs make a mismatched helper pass about half the time, so green CI does not settle it.
- **A display recomputation diffed against the base tip:** when a PR rebuilds on the display side a value the decision path derives from the merged tree ("patterns the PR added", "files the PR changed"), check which old side it diffs against. Head vs live base tip is wrong for a branch that is behind: a base addition makes the PR look like it removed something (the note vanishes), and a base removal is credited to the PR. Probe it with a tip that has diverged from the head's, and ask for the merge-base as the old side.
- **Carrier build scripts: no f-strings around code spans.** A summary written as a Python f-string evaluates any `{ a, b }` in the review text (a Prisma select, an object literal) as a tuple and stores its repr. Build the summary with plain strings plus `.replace("@@RENDER@@", render)`, and grep the built file for `<built-in` and `<class` before posting.
- **A steer's "infra noise" label on a red E2E shard:** before accepting that a red Web E2E shard is network noise (an `ETIMEDOUT` in the log), grep the log for the numbered Playwright failure lines (`  1) [chromium] ›`) and read their error. A logged third-party timeout (a label-logo fetch) often sits beside a real failure in the very spec the PR is about. Then check whether the PR's version of that spec would tolerate the failure that was actually seen.
- **Follow-ups on files outside the diff:** a minor follow-up about a file the PR never touched (a sibling export still using the old label) goes in `findings` with `path: null, line: null`. Before the transition, check each anchored finding's path against `git diff --name-only <base>...<head>`. An anchored path outside the diff cannot become an inline comment, and metadata on a completed run cannot be fixed afterwards.
- **A guard or nested write that adds a lock before the stock:** when a fix adds a nested Prisma write (`location.update` with `product_stock.updateMany`) or an `EXISTS (... FOR SHARE)` guard on a parent, Prisma runs the parent `UPDATE ... RETURNING` first and the children after it, so the parent is locked first. Check that order against the documented order (v2: stock first, then location through `trg_location_on_hand_product_stock`). To prove a deadlock, make a throwaway schema on the card test DB, copy the trigger into it, log the head's generated client queries (`log: [{emit: "event", level: "query"}]` with an adapter `schema` option), and run a psql writer that holds a child row, sleeps, then fires the trigger. Run the base head's SQL as a control.
- **Class-body imports escape name-based import guards:** a static allow-list that tracks names bound by `import` misses `class C:\n    import tempfile` then `C.tempfile._os.system(...)`: the import binds a class attribute, and the use is an Attribute on the class name. When a PR guards imports or module handles by name, probe a class-body import directly and through a local module (`from helpers import C`). The cheap fix is to decline an import whose nearest enclosing scope is a `ClassDef`.
- **A removed UI field still shown in an embedded support video:** when a PR removes a form field or column, grep `apps/support/content/docs` for `<SupportVideo videoKey=...>` on the pages it edits and check the matching `apps/posts/product-demos/<key>.demo.ts` for that field. A published video of the old UI next to rewritten steps is a customer-facing inconsistency (major); the cheap fix is dropping the embed until the re-record lands.
- **A "never recorded" counter may have another writer:** when a PR revives a dead metrics branch because a series looks unrecorded, grep every `.inc(`/`.observe(` of that metric before accepting the claim (v2: `api/public/auth.ts` counts API key and MCP requests on finish). A second writer means the fix double counts and the "undercount" story is false. A test that mocks that writer's module out cannot see it.
- **"Rollback: delete the key" vs merge-only installers (assistant):** `home_config.merge` and `generate_crew_profiles.install_config` write declared leaves only and never remove a key, and `profile-check` diffs only declared leaves. A config PR whose rollback is "delete the key" leaves the live value in place, and nothing reports it. Probe it with the head's own `installable`/`merge`/`diff_config` in memory, and ask for a rollback that goes through install (a `null` or default value) or a named live unset.
- **Per-round scratch names:** On a re-review of the same card, name new scratch scripts and carriers with the round or head (`<card>-r2-build.py`). A `write_file` over an earlier round's file is refused as stale and leaves the old file in place. Running it in the same batch then re-marks the old head or rebuilds the old carrier. Check the write result before running the file.

## Verification

Before submitting the verdict, confirm:

- [ ] `kanban_show` was read for the current task and run.
- [ ] Every acceptance criterion was mapped to evidence.
- [ ] The actual deliverable was inspected.
- [ ] Relevant focused checks were run or an explicit reason was recorded when execution was impossible.
- [ ] Prior requested changes were re-tested on re-review.
- [ ] Unrelated regressions and scope changes were considered.
- [ ] The verdict uses exactly one terminal action.
- [ ] The summary contains concrete, non-secret evidence.
- [ ] No implementation files were edited by the reviewer.
