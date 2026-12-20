# Super-RSI

**English** | [简体中文](README.zh-CN.md)

A cross-harness experiential learning system for agents: it distills lessons from real task logs, validates them on similar tasks, and optionally publishes reliable lessons as portable, rollback-capable Agent Skills.

Current version: **0.8.1**. See the [GitHub Release](https://github.com/chaocai2001/super-rsi/releases/tag/v0.8.1) for downloads and [CHANGELOG.md](CHANGELOG.md) for version changes.

Version 0.8.1 filters internal workers and skips inherited Codex history. Existing 0.7.x and 0.8.0 databases require no migration.

Think of it as a learner that reflects on its work: **have an experience → distill a lesson → apply it again → revise it from feedback → turn it into a guide**. This analogy is only an aid to understanding: the system improves behavior through external records and Skills; it does not train models or modify weights.

## Logs → Lessons → Skills in One Minute

| Name | Human learning analogy | What it is in the program |
|---|---|---|
| Logs | Today's experiences | Raw material such as conversations, tool calls, and test results from Kimi, Codex, Claude Code, and OpenCode |
| `Lesson` | "Next time this happens, I can do this" | A rule with applicability boundaries: `statement`, `scope.when/not_when`, project, required capabilities, and trust status |
| `UsageRecord` | A record of each practice session and its feedback | Links a Lesson to a session/task and stores recall time, outcome, source, and summary |
| Skill | A guide written after repeated practice | `SKILL.md` plus optional scripts and references; retains the source Lesson and publication revision and can be exported to different harnesses |

The only learning business objects are **Lesson + UsageRecord**. Log queues, processing progress, and Skill publication revisions are stored separately as operational and publication data.

```mermaid
flowchart TD
    H["Harness logs<br/>Task experiences from Kimi / Codex / Claude Code / OpenCode"]
    R["LLM review<br/>Distills rules and applicability boundaries"]
    P["Lesson: provisional<br/>Experience awaiting validation"]
    V["Recalled and applied in later independent tasks<br/>UsageRecords appended; every feedback item retained"]
    E{"Code verification<br/>External evidence and rule status"}
    S["Lesson: stable<br/>External evidence requirements met"]
    Q["Lesson: quarantined<br/>Immediately isolated; recall stopped"]
    F["Revise the rule or narrow its scope<br/>Automatic LLM suggestion / manual revise"]
    N["Archive the old Lesson and create a new provisional one<br/>replaces_lesson_id links the old revision"]
    X["Lesson: archived<br/>Recall stopped; complete history retained"]
    D["Generate a Skill candidate<br/>draft"]
    A["Human approval, publication, and export<br/>Candidates containing scripts are evaluated first"]
    K["Skill<br/>An operational guide that harnesses can load"]
    H --> R --> P --> V --> E
    E -->|Evidence requirements met| S
    S --> D --> A --> K
    E -->|Insufficient evidence; keep collecting| V
    S -->|Further tasks continue validation| V
    E -->|Unresolved external harmed| Q
    Q --> F
    F -->|Replacement passes validation| N
    N -->|New revision revalidated; old evidence not transferred| V
    F -->|Failure or uncertain outcome; remain isolated| Q
    F -->|Confirmed unrepairable| X
    E -->|External no_effect across three consecutive independent sessions| X
```

The main flow runs from harness logs to Skills, with Lessons continuously validated, quarantined, and revised based on feedback. Revision creates a new version: the old version is archived and the new one is validated again. Failed revisions remain quarantined and are handled according to retry limits. Archiving for `no_effect` also requires no `helped` result within the window. Skills associated with old rules are deactivated when protection conditions allow; see the lifecycle details below.

The main flow has three steps:

1. **Distill experience from events.** In the background, the system reads ended or idle sessions. An LLM determines whether a reusable practice can be distilled, creates a Lesson with a scope, and records the observation. Not every log produces a rule.
2. **Validate experience through practice.** Before a new task, the agent calls `inject` to retrieve relevant rules and record the recall. A later log review appends feedback: helped, harmed, no effect, or unknown. A Lesson becomes stable only after the external evidence requirements are met.
3. **Turn reliable experience into a Skill.** A stable Lesson can generate a candidate that is published and exported after human approval. Lessons can already be recalled and used on their own; publishing a Skill is optional.

**The LLM understands and proposes; code keeps the records and enforces the gates.** The LLM reads logs, judges the outcomes of previous rules, and proposes revisions for quarantined rules. Keyword recall, identity and timestamp validation, status calculation, and publication checks are performed by deterministic code. The LLM cannot directly mark a rule stable or approve a Skill.

For example, if a test run shows that "the command exited successfully but collected zero tests," the system can distill this lesson: **when verifying tests, check both the exit code and the number of tests collected**, scoped to projects expected to contain tests. This begins as an unvalidated lesson. A later independent session recalls it before a task and actually catches missing tests; only after sufficient external evidence does it become stable and eligible to become a test-verification Skill. If later external evidence shows that it harms a particular class of task, the old rule is quarantined and the system attempts to narrow its scope.

## Lifecycle of Key Objects

### Logs: How Experiences Enter Learning

Logs move through **incremental collection → waiting for the session to end or become idle → pending review → reviewed**. SessionEnd hooks, the OpenCode `session.idle` plugin, and scheduled jobs all use the same processing path. Repeated runs do not count the same log twice. Failed reviews remain pending and are retried directly on the next run without a cooldown.

Synchronization records cursors by resolved absolute path. When an old JSONL path resolves to the same file, source, session, and workspace, existing progress and review records are reused. If reading the OpenCode database fails, `auto` reports the path and error and returns `degraded`, while other sources continue to be processed.

Internal review and revision sessions use the `super-rsi review` prefix. When creating a session dedicated to learning orchestration, its first task message must begin with `super-rsi learning` followed by whitespace. Collection strips the leading context wrapper and retains the task body that follows in the same message. Logs that have not yet written a complete task message are deferred. Old backlog items are checked again before review; internal fragments are marked processed and reported under `skipped`, without generating Lessons or UsageRecords. When the raw log exists, the first task message of the complete session is authoritative. When the log is missing, the first task saved in the database is located in offset order to avoid mistaking a later incremental fragment for the first task.

Even without a dedicated prefix on the first message, actually invoking `super-rsi auto` through a terminal tool anywhere in a session excludes the entire session from learning, including previously unreviewed fragments. Detection covers direct commands, absolute paths, Python module entry points, and Codex JavaScript terminal wrapper calls. Users or assistants discussing a command, printing examples, or showing command text in tool output does not trigger exclusion. Log fragments save a `runs_auto` flag before tool arguments can be truncated; when logs are missing, all saved fragments are checked together. Dynamic invocations that cannot be identified statically should still use the dedicated learning-session prefix.

Review and revision subprocesses inherit `SUPER_RSI_WORKER=1`; their SessionEnd hooks and nested `auto` calls exit immediately to prevent recursive learning. Codex continues to use `--ephemeral`. These protections require neither a session blocklist nor a database schema change.

Super-RSI also excludes distillation sessions initiated by [super-memory](https://github.com/chaocai2001/super-memory), recognizing the `super-memory digest` prefix and historical Chinese worker prompts. Codex and OpenCode exclude descendants of either system’s workers when parent links are available. Codex skips inherited records before `subagent_history_start_ordinal`. OpenCode recognizes literal quotes around multiline worker prompts and the reserved titles `super-memory digest` and `super-memory digest readiness`. Log collection and backlog rechecks use the same rules. Ordinary discussion, quotations, or later messages mentioning these prompts do not trigger exclusion. Super-RSI filters super-memory sessions independently and never calls its CLI; super-memory's own exclusion rules handle filtering in the opposite direction.

### Lessons: How Experience Gains and Loses Trust

```mermaid
stateDiagram-v2
    [*] --> provisional: Rule distilled from logs
    provisional --> stable: External evidence requirements met
    provisional --> quarantined: Unresolved external harmed
    stable --> quarantined: Unresolved external harmed
    provisional --> archived: Persistently ineffective or manually deactivated
    stable --> archived: Persistently ineffective or manually deactivated
    quarantined --> archived: Revised successfully, unrepairable, or manually deactivated
    quarantined --> quarantined: Revision failed or uncertain; remain isolated
```

| Status | Meaning | Included in default recall |
|---|---|---|
| `provisional` | A proposed hypothesis that still needs validation | Yes, returned as an unvalidated rule |
| `stable` | Reliable experience that meets external evidence requirements | Yes, returned as a verified rule |
| `quarantined` | A harmful counterexample exists; stop using it and await revision | No |
| `archived` | Replaced, confirmed unrepairable, persistently ineffective, or manually deactivated | No; history is retained |

A stable Lesson must meet all of these requirements:

1. At least two different sessions have `tool/test/user` source records supporting the rule, with an outcome of `observed` or `helped`.
2. At least one actual recall received external `helped` feedback. Log review uses timezone-aware outcome timestamps to verify `rule creation ≤ recall ≤ outcome ≤ log collection`. When one log contains multiple outcomes, the reviewer can use `evidence_turn` to identify the message supporting the conclusion. Evidence inherited by a public copy retains the source rule's creation time.
3. There is no unresolved external `harmed` counterexample.

Multiple log fragments from the same session count as only one supporting session. An `observed` result for a private rule in another project does not contribute to stabilization. Model self-assessments and unknown outcomes can be recorded but cannot support stable status. The LLM's judgments about summaries and causality can still be wrong; field validation is not independent verification that those judgments are true.

For a new Lesson in log review, an external `observed` result must use `lesson.evidence_turn` to reference a specific message, numbered from 1. `tool/test` references tool output, while `user` references a user message. The message must be non-empty and have a timezone-aware timestamp no later than log collection. External observations without a valid reference are stored as `unknown`; historical records are not rewritten.

"Persistently ineffective" means the external outcomes from the most recent three independent sessions are consecutively `no_effect`, with no `helped` in that window. **A successful revision creates a new Lesson and archives the old one.** The new Lesson links to the old one through `replaces_lesson_id` and restarts validation as provisional. Old counterexamples and evidence are fully retained and are not transferred to the new Lesson. Quarantine and archiving are not automatically reversed by later helped feedback. See [Quarantine, Automatic Revision, and Archiving](#quarantine-automatic-revision-and-archiving).

### UsageRecords: Feedback Is Appended, Never Overwritten

A UsageRecord's `result` describes one recall or feedback event. **Later outcomes are written as new records; history is never overwritten.**

| result | Meaning |
|---|---|
| `observed` | The rule was distilled from, or observed again in, this experience; the original task need not have succeeded |
| `recalled` | The rule was retrieved before a task; this does not mean it was actually used or effective |
| `helped` | The reviewer determined that the rule helped the task |
| `harmed` | The reviewer determined that the rule caused a problem |
| `no_effect` | The reviewer determined that the rule had no effect |
| `unknown` | The effect could not be determined |

A new rule first receives an `observed` record. A recall with task context appends `recalled`; later review appends another outcome and uses `recall_id` to point to the actual recall record. Sources `tool/test/user` are stored separately from `self_assessment/unknown`; only the former can serve as evidence for stabilization, quarantine, or archiving for ineffectiveness. Recall alone, an unknown outcome, or a long period without use does not prove that a Lesson is ineffective.

### Skills: How Reliable Experience Becomes a Guide

A Skill follows **stable Lesson → `draft` candidate → necessary `evaluate` assessment → human `approve` publication → `export` → on-demand harness loading**. **A stable Lesson does not automatically publish a Skill.** Replacement rules must also be revalidated and go through candidate generation and approval; approved revisions are not automatically rewritten.

Published revisions can be rolled back. Skills are not retired based on publication age or days without recorded use; deactivation is based on the evidence status of associated rules. When an associated Lesson is quarantined or archived, the background process deactivates unmodified managed copies and prevents old candidates from being approved. Manually modified, locked, or pinned files are preserved and reported. Deactivation affects future loading and cannot retract content that has already entered a session context. See [Optional: Publishing Skills](#optional-publishing-skills).

## Installation

Python 3.11+ is required. Runtime uses only the standard library, including `sqlite3`. No vector database, resident service, or additional LLM API key is needed.

```bash
./install.sh
```

The installer creates `.venv`, detects local harnesses, installs the Super-RSI meta-Skill, installs SessionEnd hooks for Kimi, Codex, and Claude Code, installs the `session.idle` plugin for OpenCode, and configures a macOS launchd job.

When delegating installation to an agent, ask it to follow the [Agent installation workflow in QUICKSTART.md](QUICKSTART.md#agent-installation-workflow): inspect local CLIs and the currently effective model/service configuration, use synthetic logs to verify review capability for Kimi, Codex, Claude Code, and OpenCode, and then automatically generate an installation command with `--reviewer` and `--fallback-reviewer`. The primary reviewer should preserve a user-specified or existing choice where possible. On first installation, choose from candidates that pass probing, preferring the supported tool used by the current agent, otherwise following the order Codex, Kimi, Claude, OpenCode. Other working tools become fallbacks. If only one passes, no fallback is configured; if none passes, install only the CLI and Skill.

The agent extracts only non-sensitive configuration metadata; authentication remains the responsibility of each CLI. Probes do not use real task logs or write production learning data. All four harnesses can have the Skill installed, have logs read, and be included in the reviewer list. Running `./install.sh` directly still preserves existing settings or each source's original review method; generating options from probe results is the installing agent's responsibility.

To have Codex review task logs from all four harnesses, specify this during installation or update:

```bash
./install.sh --force --reviewer codex
```

`--reviewer` accepts `kimi`, `codex`, `claude`, or `opencode`. The setting is saved in `~/.super-rsi/setup.json` for scheduled learning and session-end processing. Omitting this option during reinstallation preserves the existing choice. If no choice has been saved, each log source continues to use its original review method.

You can also configure fallback reviewers, such as trying Codex first and Kimi if Codex is unavailable:

```bash
./install.sh --force --reviewer codex --fallback-reviewer kimi
```

`--fallback-reviewer` can be repeated. Reviewers are deduplicated and tried in configuration order, then saved as `fallback_reviewers` in `setup.json`. The default is an empty list, preserving the original behavior. Omitting the option during reinstallation preserves the existing configuration. `--no-failover` clears fallback choices and cannot be combined with `--fallback-reviewer`. Review calls use each local CLI's model and credential configuration.

To install only the CLI without enabling automation:

```bash
./install.sh --no-auto
```

To preview automatic installation:

```bash
./install.sh --dry-run
```

New Codex hooks must be inspected and trusted by the user in `/hooks`; the installer does not bypass this security check. The OpenCode hook is installed globally as `plugins/super-rsi.js` without modifying other plugins. On non-macOS systems, an agent can use a systemd user timer or user cron.

## Everyday Use

Give tasks to your agent as usual. To trigger learning immediately:

```bash
.venv/bin/super-rsi auto
```

To use Codex for review only during this run:

```bash
.venv/bin/super-rsi auto --reviewer codex
```

This override does not change the saved choice. `--source` controls which log sources are collected; `--reviewer` controls who reviews them. Using Codex for review does not relabel Kimi logs as Codex: UsageRecord harness, project, and session values still come from the original logs.

`auto` also accepts repeated `--fallback-reviewer` options for this run only. To disable failover only for this run:

```bash
.venv/bin/super-rsi auto --no-failover
```

The primary reviewer processes each log first. If the CLI cannot start, exits nonzero, times out, or returns invalid JSON, the same reviewer is attempted at most three times: after the first and second failures it waits 5 minutes and 15 minutes respectively, and after the third failure it switches immediately to a fallback. Session identity or evidence validation failures are still reported directly and trigger neither retries nor failover. `--timeout-seconds` is the total execution budget shared by all attempts for a log; backoff waits do not count against it.

When a fallback succeeds, the log is marked reviewed only once, and the actual reviewer and complete attempt history are recorded. A successful failover does not itself count as a batch failure. If all reviewers are unavailable, the log remains pending and is retried directly on the next run without a cooldown. Set `SUPER_RSI_RETRY_BACKOFF_SECONDS=300,900` to adjust backoff. A configured fallback does not guarantee that its CLI is currently available.

To preview synchronization and pending-review counts for this run:

```bash
.venv/bin/super-rsi auto --dry-run
```

The preview uses a temporary database snapshot. It does not advance real cursors, invoke reviewers, organize Skills, or send notifications. `backoff` is retained for output compatibility and is currently always 0; records deferred by this run's count limit are not included.

To see items that genuinely need attention:

```bash
.venv/bin/super-rsi next
```

To check integration status:

```bash
.venv/bin/super-rsi doctor
```

The scheduled job checks every 5 minutes and by default reviews only sessions that have been idle for 10 minutes. SessionEnd hooks immediately process just-ended sessions in the background, and the OpenCode plugin triggers the same entry point when a session becomes idle. SQLite unique constraints make repeated synchronization and review idempotent. Failed reviews are retried directly on the next run without a cooldown.

Automatic installation enables macOS system notifications by default for review failures, stable Lessons eligible for candidate generation, and candidates awaiting evaluation or approval. The same item is not notified repeatedly; if it disappears and later reappears, a new notification is sent. Notification failures do not interrupt learning. Allow system notification permission on first use. Disable notifications with `./install.sh --no-notify`.

## Recalling Experience

### Use inject for Everyday Tasks

Codex, Claude Code, Kimi, and OpenCode use the same entry point. The following example runs in Codex. For other clients, change `--harness` to `claude`, `kimi`, or `opencode` and use that client's real session.

```bash
super-rsi inject "fix background task" "worker repaired backoff" --harness codex --task-id verify-worker-01 --capability test
super-rsi doctor --check-recall
super-rsi status
super-rsi duplicates --project "$PWD" --limit 5
```

Use a new `--task-id` for each independent task and retain it for retries. You can explicitly pass `--session-id` and the `--project` recorded in logs, or a launcher can provide `SUPER_RSI_HARNESS` and `SUPER_RSI_SESSION_ID` as a pair. Client environment variables are used only when they actually exist. Supported names are `CODEX_THREAD_ID`, `CLAUDE_CODE_SESSION_ID`, `KIMI_SESSION_ID`, and `OPENCODE_SESSION_ID`. Some versions do not export these variables. Never guess the most recent session. Native logs and collected records provide the project directory; writing stops if there is a conflict. Without a verifiable project, accounting is possible only when complete identity and project details are explicitly provided.

| Return value | How to handle it |
| --- | --- |
| `tracked` | The production database deduplicates by client, project, session, task, and lesson. Inspect matched, new_records, and existing_records. Zero matches write no usage record |
| `read_only` | Inspect reason. Existing data can still be queried when task or identity information is missing or the database is unwritable, but the production database receives no feedback evidence |
| `skipped` | An internal worker skipped recall |
| `error` field | The database is unreadable or malformed, or identity conflicts; exits with status 2. Diagnose before retrying |

Add `--require-tracking` for acceptance checks. Degraded or skipped operation exits 1; a normal query exits 0. `doctor --check-recall` checks the current process's ability to read and to begin and roll back a write transaction. In a restricted directory, use the client's existing authorization mechanism to allow the command to access the dedicated data directory. The program does not relax permissions for you. Read-only fallback uses a temporary snapshot that includes the WAL; backfilling afterward is prohibited.

Optional task-start instructions can be installed separately in a workspace. Preview first, then rerun without `--dry-run`. Codex, Kimi, and OpenCode share AGENTS.md; Claude Code uses CLAUDE.md. Clients sharing a file also share the same block. Remove an unchanged block with `--remove-recall-instructions`. Modified blocks are protected. This operation does not reinstall Skills, hooks, or the scheduler.

```bash
super-rsi setup --workspace "$PWD" --harness codex --harness kimi --harness claude --harness opencode --install-recall-instructions --dry-run
```

`status` reports `learning.reuse`: recorded tasks, recalled lessons, recalls with and without feedback, externally evaluated recalls, and feedback coverage deduplicated by recall ID. A zero denominator returns null. Tasks with no invocation or zero matches have no record, so these figures cannot be used to calculate a hit rate across all tasks. Read-only `duplicates` lists candidates within the specified project based on term overlap in rule text. Direction, exceptions, and capabilities require human review; it neither merges rules nor transfers evidence.

Reviewers independently receive the rule text and its applicability scope. Recall blocks are ordered newest first and limited to 8,000 characters; an entire entry is skipped if it does not fit. See `omitted_recalls` in `auto --json`. External feedback from automatic review must reference a non-empty evidence_turn with a timestamp and a matching source. Similar rules are listed separately, up to three, solely to identify duplicate suggestions; they cannot be used for attribution.

### Compatibility Interface: recall

Manual queries and existing scripts can continue to use the following command.

```bash
.venv/bin/super-rsi recall \
  --query "Python 测试收集数量" \
  --query "Python tests collected" \
  --capability test \
  --project project-a \
  --task-id task-b \
  --session-id codex-session-b \
  --harness codex
```

`--query` can be repeated. Providing 2–3 Chinese/English or synonymous paraphrases at once is recommended; existing single-query commands remain supported. The Python interface `LearningEngine.recall` likewise accepts a string or a list of strings. Results are deduplicated by Lesson, with each lesson receiving its highest match score across all queries.

The retrieval logic reuses [super-memory](https://github.com/chaocai2001/super-memory)'s English stemming, Chinese bigrams, and low-weight unigram matching, with field weighting. The implementation lives inside the Super-RSI project and remains offline with zero runtime dependencies. A small set of Chinese-English phrase expansions is supported, with direct matches taking priority. English paraphrases are still recommended. Only case and hyphens are normalized for known capability names; shell, terminal, and execute_code cannot substitute for one another.

Replace the example project with the actual project identifier or full directory path used in logs. Specify only currently available capabilities with `--capability`; it can be repeated. Task, session, and harness values must also be real.

Results contain only the short fields an agent needs: Lesson ID, rule, scope, status, match score, and recall mode.

`match_score` indicates keyword relevance, not trustworthiness; trust status is determined by external evidence. The agent must still inspect `scope.when` and `scope.not_when` to decide whether the lesson applies to the current task.

- `provisional_hypothesis`: distilled from logs and still awaiting validation.
- `verified_rule`: has met the external evidence gate.

When `task-id/session-id/harness` are provided, the system writes one `result=recalled` UsageRecord for each lesson ultimately returned. A multi-query call records the same rule only once; no usage record is written when there are no matching rules. Without task context, `recall` is a pure query and writes no data. Later review verifies the actual recall record for the same task/session, copies its recall time, and appends the reuse outcome.

By default, recall returns only experience from the current project and manually publicized user-level experience. Both Python and CLI use `default` when the project is omitted. Cross-project recall requires explicitly specifying `--include-other-projects` or `include_other_projects=True`.

When one log contains multiple tasks, each `applications[]` entry can specify its own `task_id` and `recall_id`, with feedback for the entire batch submitted together. Older single-task reviews can continue using top-level `task_id`. Review matches the project, harness, session, and task at the time of recall. Even if a rule from elsewhere was explicitly reused across projects, only outcomes from the project where this recall occurred are accepted.

Declarative facts, preferences, and project conventions belong to their respective memory systems. For example, [super-memory](https://github.com/chaocai2001/super-memory) can recall them independently through its own Skill; Super-RSI does not call, wrap, or forward the super-memory CLI.

## Quarantine, Automatic Revision, and Archiving

Rule statuses are `provisional / stable / quarantined / archived`; default recall returns only the first two. An unresolved `harmed` supported by a `tool/test/user` result quarantines the old rule in the same transaction. In-progress tasks that recalled the rule before deactivation can still append outcomes. History is not overwritten, and quarantine or archived status is not automatically reversed by later helped feedback.

Background `auto` revises at most one eligible quarantined rule per run. The LLM reads the original rule, scope, supporting evidence, and counterexamples, then returns a replacement, a definite unrepairable judgment, or an uncertain outcome. It uses the saved primary/fallback reviewers, and all attempts share a 60-second execution budget. Each reviewer is attempted at most three times, with 5/15-minute incremental backoff before failover. On service failure, an invalid suggestion, or an uncertain outcome, the old rule remains quarantined and is retried directly next run; after at most three failures, human handling is requested. A definite unrepairable judgment archives the rule. Each rule lineage receives at most three automatically generated replacement generations; if the third generation receives another counterexample, it is archived instead of generating a fourth.

A replacement is a new Lesson that points to the old one through `replaces_lesson_id`, restarts as provisional, and archives the old Lesson. It inherits neither external evidence nor stable status, and it does not mark old counterexamples resolved in bulk. A suggestion with identical text and scope cannot revive an old rule. An automatic revision of a public rule is private to the project of the triggering task and does not inherit public approval.

A rule is automatically archived when reviewed external outcomes from the most recent three independent sessions are consecutively `no_effect`, with no helped outcome in that window. The same session is not counted more than once. Unknown outcomes, self-assessments, recall alone, and long periods without use do not count as ineffectiveness evidence. Archiving retains all data and only removes the rule from recall.

To manage rules manually:

```bash
.venv/bin/super-rsi revise lesson_... --data @replacement.json
.venv/bin/super-rsi archive-lesson lesson_... --reason "No longer applicable"
```

`replacement.json` contains a new `statement`, `scope`, and optional `required_capabilities`; when revising a public rule, `--project` can specify the project. The command and background processing use the same revision implementation and never directly mark a replacement stable. `next` reports quarantine reasons, failed or exhausted revisions, and associated Skills requiring human handling.

Published Skills associated with quarantined or archived rules are automatically deactivated. The canonical package and each exported copy are checked against its saved hash. An unmodified program-managed copy is backed up first; then the deactivation intent is committed, the package is atomically moved out of the loading directory, and finally disabled status is saved. Rerunning after interruption resumes safely and does not incorrectly mark an already removed package active. Manually modified files are preserved and reported; locked or pinned Skills are only reported. Deactivation backups are stored in `archive/.disabled-snapshots/` and `archive/.disabled-sources/` and are never permanently deleted automatically.

Deactivation affects future loading and cannot retract content already in a session context. Old candidates can no longer be approved, and revisions referencing deactivated rules cannot be re-exported or restored. Once a replacement rule becomes stable again, a new Skill candidate must be generated and published through the normal approval workflow.

## Optional: Publishing Skills

When `next` reports a stable Lesson for which no candidate has been generated:

```bash
.venv/bin/super-rsi draft lesson_... --skill-name testing-verification
```

After inspecting the candidate, a human approves it:

```bash
.venv/bin/super-rsi approve revision_...
```

Export it to different harnesses:

```bash
.venv/bin/super-rsi export testing-verification --harness kimi
.venv/bin/super-rsi export testing-verification --harness codex
.venv/bin/super-rsi export testing-verification --harness claude
.venv/bin/super-rsi export testing-verification --harness opencode
```

Roll back the current published revision:

```bash
.venv/bin/super-rsi rollback revision_... --approved-by your-name
```

Publication preserves the base hash, locking, destination-copy modification protection, pre-publication snapshots, and single-step rollback. A candidate containing `scripts/` must first pass an explicit holdout evaluation:

```bash
.venv/bin/super-rsi evaluate revision_... \
  --source kimi --data @held-out-cases.json --allow-execution
```

Evaluation runs the baseline and the complete candidate package—including scripts, references, and resources—in temporary directories and automatically associates the report with the candidate. Only paired cases with explicit test results on both sides participate in comparison. With no comparable cases, the result is `UNVERIFIABLE`. Publication verifies `candidate_hash` and recalculates results by case; only `IMPROVED` or `NO_CHANGE` may be published.

Publication and rollback first save and synchronize snapshots, then commit the operation intent, and finally replace files and commit metadata. Real write operations recover incomplete operations while holding the file lock and refuse to overwrite unknown human modifications.

A locked Skill cannot be published or rolled back. Normal publication rechecks that the rule is still stable before installation and during interruption recovery, and cancels that publication if it is no longer valid. `next` and `approve` share the same evaluation judgment. When evaluation returns `REGRESSION` or `UNVERIFIABLE`, `next` requests another evaluation and the candidate is not counted as awaiting approval.

After manually rewriting and sanitizing a stable Lesson, you can publicize it as a user-level copy:

```bash
.venv/bin/super-rsi publicize lesson_... --approved-by your-name --data '{
  "statement": "Check the number of tests collected during automated test verification",
  "scope": {"when": "The project is expected to contain tests", "not_when": "The project explicitly has no tests"}
}'
```

## Data Format

Version 0.8.1 retains the SQLite format from 0.6.0 (`PRAGMA user_version = 1`), with `lessons` and `usage_records` as the learning business tables. Opening an existing database in the current format only checks its version; it does not perform an upgrade or request an initialization write transaction.

Unmarked databases and other versions produce explicit errors. They are not converted automatically, and no `migrate` command is provided. In the current format, Lesson IDs are generated from rule, scope, and project; usage and publication references consistently point to that ID. Candidates must contain the actual package and its bound hash. Publication recovery requires complete before/after snapshots and no longer reconstructs files from old metadata.

A new installation can use an empty data directory. Before updating an existing installation, finish offline data cleanup and then switch the code; historical conversion tools are not distributed with the runtime.

## Data and Boundaries

```text
~/.super-rsi/
  state.db                 # Lessons, usage history, log progress, and publication metadata
  skills.lock              # Process lock for Skill file changes and recovery
  notifications.json       # System notification deduplication state
  skills/                  # Canonical Skills
  candidates/              # Candidates awaiting approval
  revision_blobs/          # Before/after publication snapshots
  archive/                 # Recoverable archive
  setup.json               # Harness and scheduling configuration
```

- Raw transcripts, tool results, and worker output are all untrusted input.
- Log fragments and cursors are committed atomically; review results and reviewed markers are committed atomically.
- Project-private experience uses project-specific identity, and Lesson IDs remain consistent across usage and publication references; observations from other projects do not stabilize private experience.
- Automatic learning maintains Lessons and UsageRecords and revises and deactivates rules; it does not automatically publish revised Skills.
- Cross-project publication, Skill publication, script evaluation, rollback, and forced overwrite retain human boundaries.
- Automatically generated scripts have no implicit execution permission.

## Verification

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests
```

Tests cover SQLite transactions and idempotency, log adapters, UsageRecord status gates, background automation, current data-format validation, CLI end-to-end behavior, Skill publication/rollback, and quarantine evaluation.
