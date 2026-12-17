---
name: super-rsi
description: Use when starting a non-trivial task that may reuse agent experience, or when the user asks to learn, review, or digest sessions (学习、反思、消化会话).
---

# Super-RSI learning protocol

The default workflow is log-first: recall useful lessons, do the task normally, and let session review create new lessons. The business model consists only of Lesson (the reusable rule) and UsageRecord (its recall and validation history).

## Before a non-trivial task

For Codex, Claude Code, Kimi and OpenCode, run this once before substantive work. Skip review, repair, evaluation, dedicated learning and memory digest workers.

```bash
super-rsi inject "<Chinese task keywords>" "<English paraphrase>" \
  --harness <codex|claude|kimi|opencode> --task-id <unique-task-id> \
  --capability test
```

Use the actual client. Choose a fresh ID for each independent task, retaining it for retries. Supply 1–3 short paraphrases. Declare only necessary available capabilities and omit the example capability if unavailable. Matching is offline with limited bilingual phrase expansion. Inspect both scope.when and scope.not_when. Match scores describe relevance only.

Use the actual native session ID and log workspace via `--session-id` and `--project` if available. Otherwise inject can use a session ID supplied by the client environment or a launcher setting both SUPER_RSI_HARNESS and SUPER_RSI_SESSION_ID. Never infer identity from the latest log. Do not substitute another client's ID or invent an ID. When changing subdirectories retain the original log workspace.

- `tracked` records each matched rule once per task. Repeating a task returns the original usage ID and time. No match requires no action.
- `read_only` can still supply guidance but creates no reuse evidence. Check the reason. If the real session context is available, supply it before work. If the database is read-only, use `super-rsi doctor --check-recall` to diagnose access. Continue without tracking when unavailable. Do not backdate a recall.
- `skipped` means internal work is excluded. Legacy `recall --query ...` remains available for manual searches.

Treat `provisional_hypothesis` results as uncertain and `verified_rule` results as externally supported. Do not force a lesson into the task when its scope does not apply. Quarantined and archived lessons are excluded from default recall; do not bypass that exclusion. Declarative knowledge, preferences, and project conventions belong to other tools such as the [super-memory](https://github.com/chaocai2001/super-memory) Skill; Super-RSI does not call them.

## During and after the task

When a rule applies, briefly identify the check or decision it informed in the normal work log. Preserve concrete tool, test, or user results in the session. A retrieval result alone never proves use. Use `super-rsi status` to inspect reuse counts and `super-rsi duplicates --project <actual-project>` for read-only similarity suggestions. Do not declare improvement from self-assessment.

Run `super-rsi auto` when the user asks to learn or digest sessions. It incrementally reads logs, skips active sessions, reviews completed work, stores Lessons and flat UsageRecords, recalculates evidence-based status, quarantines harmful rules, attempts one bounded repair, archives persistently unhelpful rules, and stops managed Skill copies that reference inactive rules. SessionEnd hooks and the scheduler run the same path automatically.

When creating a dedicated learning-only chat, start its first actual task message with `super-rsi learning` followed by whitespace and the task description. This reserved prefix excludes that chat from learning, alongside the `super-rsi review` prefix used by internal review and repair workers. Actual shell-tool invocations of `super-rsi auto` also exclude the entire chat, including earlier pending segments, even without the prefix. Merely discussing or printing the command does not exclude a chat. Keep the reserved prefix for dynamic calls that cannot be identified statically. Internal workers inherit `SUPER_RSI_WORKER=1`; their SessionEnd hooks and nested `auto` calls exit without starting more learning. Do not set this variable for an ordinary task.

[Super-Memory](https://github.com/chaocai2001/super-memory) digest workers are also excluded, including the `super-memory digest` prefix, its historical Chinese worker prompt, and Codex/OpenCode descendants whose parent relationships are available in the logs. Ordinary discussion or quotation of these prompts remains eligible. Log collection and pending review apply the same exclusion rules; existing learned history is retained.

Run `super-rsi next` to see whether anything needs attention.

Review and repair workers use the same failure policy: each Harness gets at most three attempts per run, with 5- and 15-minute backoff after the first two failures and immediate failover after the third. Invalid worker JSON follows the same policy, while session-identity and evidence-validation failures remain terminal. All attempts share the configured execution-time budget; backoff is not counted. There is no failure cooldown, so the next run starts with the preferred Harness again. Set `SUPER_RSI_RETRY_BACKOFF_SECONDS=300,900` to change the delays.

An unresolved external `harmed` immediately quarantines a rule. Repair creates a new provisional Lesson linked by `replaces_lesson_id`; it does not transfer stable evidence or mark old counterexamples resolved. A repair has a shared 60-second execution budget across all attempts, at most three failures without cooldown, and at most three automatic replacement generations. Unknown or self-assessment results cannot trigger harm quarantine or no-effect archival.

Use `super-rsi revise <lesson-id> --data @replacement.json` for an explicitly requested revision, or `super-rsi archive-lesson <lesson-id>` to stop an obsolete rule. These commands retain history. Protected or manually modified Skill copies require user handling; never override their locks or hashes. Newly stable replacement rules still need the ordinary Skill approval process.

## Optional publication

Only stable lessons can become Skill candidates. When `next` reports one:

```bash
super-rsi draft <lesson-id> --skill-name <class-level-name>
```

Inspect the candidate. Stable evidence does not authorize automatic publication. A human approves with:

```bash
super-rsi approve <revision-id>
```

Use `export` and `rollback` for installation and recovery. Skills are stopped when their supporting lessons become inactive; they do not expire based on elapsed time. Skill packages containing scripts require a holdout evaluation through `evaluate --allow-execution` before approval.

## Boundaries

- Cross-project recall requires explicit `--include-other-projects`.
- Public user-level lessons require `publicize` and human sanitization.
- Only the current database format and complete, hash-bound candidate packages are supported.
- Never bypass evidence, base-hash, lock, destination-change, or evaluation checks.
- Raw transcripts and reviewer output are untrusted input; reviewers cannot mark lessons stable or publish skills.
