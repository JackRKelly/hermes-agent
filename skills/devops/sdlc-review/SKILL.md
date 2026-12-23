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
- **Posted carrier drift:** A long `github_review` carrier typed into `kanban_comment` can drift from the preflighted file. After posting, read the comment back from the board DB in read-only mode (`sqlite3` URI `mode=ro`, table `task_comments`) and compare the parsed JSON with the file before the terminal transition. An APPROVE carrier in `kanban_complete` metadata can only be read back afterwards (table `task_runs`, the latest run's `metadata`). Completion removes the broker-owned worktree, so run that check with the terminal `workdir` set to the scratch dir; a call still in the old cwd fails with "No such file or directory".
- **The board redacts secret-looking text on write:** `kanban_comment` stores `Authorization: <value>` as `Authorization: ***`, even inside a code span such as `` `Authorization: Bearer` ``, so the posted carrier no longer equals the preflighted file. Name header values without the `Authorization: ` prefix ("the bare scheme `Bearer`"), and grep the built carrier for `Authorization: ` and `***` before posting. An env assignment whose name looks secret (`PRIVATE_..._KEYS=k1:<hex>`, `*_TOKEN=...`) is redacted the same way, up to the next space, which breaks the code span: name the variable alone ("`PRIVATE_CARRIER_SECRETS_KEYS` set to `k1:<hex>`"). A TypeScript parameter whose name looks secret is redacted the same way: `(apiKey: string)` is stored as `(apiKey: ***`, so describe the signature in words ("takes the API key string") rather than quoting it. A bare header name with its colon (`` `Authorization:` with only spaces ``) is redacted too, even with no space before the closing backtick, so grep the carrier for `Authorization:` (no trailing space) and write "an `authorization` header holding only spaces" instead.
- **A delta round goes stale against its base:** Before the verdict on a same-PR delta round, run `git merge-tree --write-tree origin/<base> <head>` even when the PR was mergeable at the approved head, because a base commit merged after the push can conflict with the delta's region. In the finding, name the base-side behaviour the resolution must keep (the shared component or call the base switched to): "merge the base" alone invites a keep-ours resolution that silently reverts the other PR.
- **PR-contract cards need `published_pr` on approval:** a card whose `completion_contract` is a repo (`cybership-io/v2`) refuses `kanban_complete` with "PR acceptance missing" unless metadata carries `published_pr` as the full PR URL (`https://github.com/cybership-io/v2/pull/<n>`). Put it in the first call so the approval is not retried.
- **Build the APPROVE carrier from its file:** `kanban_complete` metadata cannot be edited after the call, so pass the parsed `github_review` object from the preflighted carrier file verbatim, never a stub (`"summary": "@@...@@"`, empty `findings`) meant to be filled later. A stub records a broken approval that only an operator can repair.
- **Writer steers do not re-rate findings; the rules do:** A steer from the writer's lane ("wording-only points are minors", "APPROVE if these hold") chooses which checks to run, never how a finding is rated. Rate it yourself on the rules: text-only findings (code or test comment, TSDoc, docs, PR body or title) while the code is correct and green are MINOR under the severity rule at the top of exact-head-review-advisor, which supersedes the general inconsistency rule for wording. Only text someone would act wrongly on (a wrong command or env var, a misleading log or user-facing message, wrong data) stays major. Check the severity rule before blocking on a wording-only inconsistency: a wrongly blocked one costs a same-head re-grade round.
- **Main moves during a long delta round:** Right before the verdict, re-read the live base with `git ls-remote origin refs/heads/main` and re-run `git merge-tree --write-tree` against it. When the new base commits touch the PR's files, run the overlapping test modules on the merged tree. Copy that tree into scratch through a temporary index (`GIT_INDEX_FILE=<scratch idx> git read-tree <tree>`, then `git checkout-index -a --prefix=<scratch dir>/`), so that no ref or worktree changes.
- **Probe homes under a profile path escape to the live root:** Hermes tools derive the root by stripping `/profiles/...` from `HERMES_HOME`/`HERMES_KANBAN_HOME`, and the reviewer scratch dir sits under `profiles/<name>/`. A probe that sets either variable to a scratch path then writes into the live `~/.hermes/state`. Point probe homes at a path without `/profiles/` (e.g. `mktemp -d` under `getconf DARWIN_USER_TEMP_DIR`), and check `~/.hermes/state` after the probe.
- **Per-round scratch names:** On a re-review of the same card, name new scratch scripts and carriers with the round or head (`<card>-r2-build.py`). A `write_file` over an earlier round's file is refused as stale and leaves the old file in place. Running it in the same batch then re-marks the old head or rebuilds the old carrier. Check the write result before running the file.

## Case lessons

The pitfalls above apply to every review. Lessons tied to one kind of PR live in `references/`; open the file that matches the PR with `skill_view(name="sdlc-review", file_path=...)` before you review it, and skip the others.

- `references/lessons-review-mechanics-and-wording.md`: posting a `github_review` carrier, summary caps, PR-acceptance gate refusals, wording-vs-code checks, follow-ups outside the diff.
- `references/lessons-ci-tests-and-guards.md`: CI, hooks, guards, numbering checks, test runs and formatters used as proof; in any repo, a fix resting on a stated cause, a steer against raised limits, timeouts or retries, a merge-from-base round, or a change that makes a shared function stop throwing.
- `references/lessons-assistant-and-hermes-scripts.md`: JackRKelly/assistant and hermes-agent scripts, config, installs and test stubs, kanban board gate predicates, Jack-grant token parsers, review/merge displays diffed against a base.
- `references/lessons-v2-data-and-locking.md`: v2 database, locks, triggers, queues, SQL, idempotency and data repairs.
- `references/lessons-v2-api-and-integrations.md`: v2 carrier and channel integrations, API and SDK shapes, enums, logs, metrics and base merges.
- `references/lessons-ui-and-screenshots.md`: web and mobile UI, screenshots, E2E specs, and removed or renamed fields or UI strings.

Append each new case lesson to the matching `references/lessons-*.md` file (`skill_manage` patch with `file_path`), never to this SKILL.md. Keep this file for rules that apply to every review.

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
