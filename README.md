# Super-RSI

**English** · [简体中文](README.zh-CN.md)　|　[Quick start](QUICKSTART.md) · [Install](#installation) · [Verify](#verification) · [v0.8.1](https://github.com/chaocai2001/super-rsi/releases/tag/v0.8.1) · [Changelog](CHANGELOG.md)

**Recursive Self-Improvement (RSI) for AI agents**

Super-RSI helps Codex, Claude Code, Kimi, and OpenCode learn from real tasks, refine their practices as results come in, and retire lessons that stop helping or cause harm.

## How does recursive self-improvement work?

**The rules an agent learns become the subject of its next round of learning.** Super-RSI turns task logs into rules with explicit limits on when they apply. An agent recalls these Lessons to guide its next actions. Super-RSI uses test results, tool output, and user feedback to reassess each rule. Any revision goes back into use for a fresh round of validation.

```mermaid
flowchart LR
    A["Recall a lesson"] --> B["Act on it"]
    B --> C{"External feedback"}
    C -->|Still helps| A
    C -->|Causes harm| D["Quarantine and stop recall"]
    D -->|Revalidate the revision| A
    C -->|Repeatedly has no effect| F["Archive and retain history"]
```

Super-RSI updates the lessons it manages based on task outcomes and preserves their history. It leaves external prompts, model weights, and the learning algorithm unchanged. Publishing a Skill still requires human approval.

## From memory to action

| Learning artifact | Question it answers |
| --- | --- |
| [Super-Memory](https://github.com/chaocai2001/super-memory) Wiki | Which facts, preferences, and project conventions should we remember? |
| Super-RSI `Lesson` | What should the agent do next time, and when does the rule apply? |
| Super-RSI `UsageRecord` | When did the agent recall the rule? Did the outcome support it? |
| Optional Agent Skill | Which verified practices have people approved for reuse, export, and rollback? |

The two projects run independently. Neither invokes the other's CLI. By default, Super-RSI recalls lessons from the current project and any you explicitly shared at the user level. Clients using the same local data directory can reuse lessons in the same project.

## Installation

You need **Python 3.11+** and a supported client with a working model configuration. The runtime uses only the Python standard library, including SQLite. Storage and retrieval are local. Review uses the model service configured in your CLI. Check that you can share task logs with that service before enabling review.

[Ask your agent to install Super-RSI](QUICKSTART.md#let-an-agent-install-it) or run these commands from the repository root.

```bash
./install.sh
.venv/bin/super-rsi doctor
```

The installer creates `.venv`, detects local harnesses, installs the Super-RSI meta-Skill, installs SessionEnd hooks for Kimi, Codex, and Claude Code, installs the `session.idle` plugin for OpenCode, and configures a macOS launchd job.

New Codex hooks must be inspected and trusted by the user in `/hooks`; the installer does not bypass this security check. The OpenCode hook is installed globally as `plugins/super-rsi.js` without modifying other plugins. On non-macOS systems, an agent can use a systemd user timer or user cron.

<details>
<summary>Choose reviewers, configure fallbacks, preview setup, or skip automation</summary>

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

</details>

## Everyday Use

Give your agent a task as usual. It can recall lessons before starting. Background review checks the outcomes when the session ends or goes idle.

### Use inject for Everyday Tasks

Activate the virtual environment or put `super-rsi` on your PATH. Replace the placeholders with task keywords, a paraphrase, and the actual task ID. Set `--harness` to `codex`, `claude`, `kimi`, or `opencode`.

```bash
super-rsi inject "<task keywords>" "<paraphrase>" \
  --harness codex --task-id "<task-id>"
```

Give each new task a fresh `--task-id` and reuse it on retries. In `tracked` mode, each matched lesson gets a recall record. A `matched` count of zero is normal on a fresh install. If a lesson comes back, read `scope.when` and `scope.not_when`. Check that the rule applies to the current task.

<details>
<summary>Diagnose read-only mode, verify session identity, and install task-start instructions</summary>

You can explicitly pass `--session-id` and the `--project` recorded in logs, or a launcher can provide `SUPER_RSI_HARNESS` and `SUPER_RSI_SESSION_ID` as a pair. Client environment variables are used only when they actually exist. Supported names are `CODEX_THREAD_ID`, `CLAUDE_CODE_SESSION_ID`, `KIMI_SESSION_ID`, and `OPENCODE_SESSION_ID`. Some versions do not export these variables. Never guess the most recent session. Native logs and collected records provide the project directory; writing stops if there is a conflict. Without a verifiable project, accounting is possible only when complete identity and project details are explicitly provided.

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

```bash
super-rsi doctor --check-recall
super-rsi status
super-rsi duplicates --project "$PWD" --limit 5
```

`status` reports `learning.reuse`: recorded tasks, recalled lessons, recalls with and without feedback, externally evaluated recalls, and feedback coverage deduplicated by recall ID. A zero denominator returns null. Tasks with no invocation or zero matches have no record, so these figures cannot be used to calculate a hit rate across all tasks. Read-only `duplicates` lists candidates within the specified project based on term overlap in rule text. Direction, exceptions, and capabilities require human review; it neither merges rules nor transfers evidence.

Reviewers independently receive the rule text and its applicability scope. Recall blocks are ordered newest first and limited to 8,000 characters; an entire entry is skipped if it does not fit. See `omitted_recalls` in `auto --json`. External feedback from automatic review must reference a non-empty evidence_turn with a timestamp and a matching source. Similar rules are listed separately, up to three, solely to identify duplicate suggestions; they cannot be used for attribution.

</details>

### Did the lesson help?

After a session ends or goes idle, background review looks for outcomes linked to earlier recalls. Run these commands from the installation directory to check progress and pending decisions.

```bash
.venv/bin/super-rsi status
.venv/bin/super-rsi next
```

Under `learning.reuse` in `status`, `feedback_coverage` is the share of recalls with feedback, including unknown outcomes. `externally_evaluated` counts recalls with a definite external outcome. Even with full coverage, you still need to ask which outcomes were `helped`, `harmed`, or `no_effect`.

<details>
<summary>Run or preview reviews, configure retries, and manage notifications</summary>

Run manual reviews in a separate terminal. If an agent executes `super-rsi auto` in a session, that session is excluded from learning.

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

The scheduled job checks every 5 minutes and by default reviews only sessions that have been idle for 10 minutes. SessionEnd hooks immediately process just-ended sessions in the background, and the OpenCode plugin triggers the same entry point when a session becomes idle. SQLite unique constraints make repeated synchronization and review idempotent. Failed reviews are retried directly on the next run without a cooldown.

Automatic installation enables macOS system notifications by default for review failures, stable Lessons eligible for candidate generation, and candidates awaiting evaluation or approval. The same item is not notified repeatedly; if it disappears and later reappears, a new notification is sent. Notification failures do not interrupt learning. Allow system notification permission on first use. Disable notifications with `./install.sh --no-notify`.

</details>

## Lifecycle of Key Objects

Logs capture what happened. Super-RSI tracks learning with two records. A `Lesson` holds a rule and its scope. Each `UsageRecord` adds a recall or feedback event. A model reads the logs, interprets outcomes, and suggests revisions. [The engine](src/super_rsi/engine.py) checks sources and timing and computes each lesson’s status.

### Lessons: How Experience Gains and Loses Trust

A lesson earns `stable` status only when all three conditions hold.

1. **Independent support.** At least two distinct sessions have `observed` or `helped` records backed by a tool, test, or user.
2. **Evidence that prior recall helped.** At least once, the agent recalled the lesson before the external outcome that supports `helped`. A rule written after a success cannot take credit for it.
3. **No unresolved harm.** An unresolved `harmed` result backed by external evidence stops further recall.

Later tasks continue to put `stable` lessons to the test. See [Quarantine, Automatic Revision, and Archiving](#quarantine-automatic-revision-and-archiving).

<details>
<summary>Inspect state transitions, recall eligibility, and evidence timing</summary>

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

Log review uses timezone-aware outcome timestamps to verify `rule creation ≤ recall ≤ outcome ≤ log collection`. When one log contains multiple outcomes, the reviewer can use `evidence_turn` to identify the message supporting the conclusion. Evidence inherited by a public copy retains the source rule's creation time.

Multiple log fragments from the same session count as only one supporting session. An `observed` result for a private rule in another project does not contribute to stabilization. Model self-assessments and unknown outcomes can be recorded but cannot support stable status. The LLM's judgments about summaries and causality can still be wrong; field validation is not independent verification that those judgments are true.

For a new Lesson in log review, an external `observed` result must use `lesson.evidence_turn` to reference a specific message, numbered from 1. `tool/test` references tool output, while `user` references a user message. The message must be non-empty and have a timezone-aware timestamp no later than log collection. External observations without a valid reference are stored as `unknown`; historical records are not rewritten.

</details>

### UsageRecords: Feedback Is Appended, Never Overwritten

A `recalled` record only shows that the agent received the lesson. The reviewer links later outcomes to that recall to assess what changed. Model self-assessments can go on record, but they cannot make a lesson `stable`.

<details>
<summary>See all six outcomes, evidence sources, and recall links</summary>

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

</details>

### Logs: How Experiences Enter Learning

Logs move through **incremental collection → waiting for the session to end or become idle → pending review → reviewed**. SessionEnd hooks, the OpenCode `session.idle` plugin, and scheduled jobs all use the same processing path. Repeated runs do not count the same log twice. Failed reviews remain pending and are retried directly on the next run without a cooldown.

<details>
<summary>See incremental sync, internal session filtering, and error handling</summary>

Synchronization records cursors by resolved absolute path. When an old JSONL path resolves to the same file, source, session, and workspace, existing progress and review records are reused. If reading the OpenCode database fails, `auto` reports the path and error and returns `degraded`, while other sources continue to be processed.

Internal review and revision sessions use the `super-rsi review` prefix. When creating a session dedicated to learning orchestration, its first task message must begin with `super-rsi learning` followed by whitespace. Collection strips the leading context wrapper and retains the task body that follows in the same message. Logs that have not yet written a complete task message are deferred. Old backlog items are checked again before review; internal fragments are marked processed and reported under `skipped`, without generating Lessons or UsageRecords. When the raw log exists, the first task message of the complete session is authoritative. When the log is missing, the first task saved in the database is located in offset order to avoid mistaking a later incremental fragment for the first task.

Even without a dedicated prefix on the first message, actually invoking `super-rsi auto` through a terminal tool anywhere in a session excludes the entire session from learning, including previously unreviewed fragments. Detection covers direct commands, absolute paths, Python module entry points, and Codex JavaScript terminal wrapper calls. Users or assistants discussing a command, printing examples, or showing command text in tool output does not trigger exclusion. Log fragments save a `runs_auto` flag before tool arguments can be truncated; when logs are missing, all saved fragments are checked together. Dynamic invocations that cannot be identified statically should still use the dedicated learning-session prefix.

Review and revision subprocesses inherit `SUPER_RSI_WORKER=1`; their SessionEnd hooks and nested `auto` calls exit immediately to prevent recursive learning. Codex continues to use `--ephemeral`. These protections require neither a session blocklist nor a database schema change.

Super-RSI also excludes distillation sessions initiated by [super-memory](https://github.com/chaocai2001/super-memory), recognizing the `super-memory digest` prefix and historical Chinese worker prompts. Codex and OpenCode exclude descendants of either system’s workers when parent links are available. Codex skips inherited records before `subagent_history_start_ordinal`. OpenCode recognizes literal quotes around multiline worker prompts and the reserved titles `super-memory digest` and `super-memory digest readiness`. Log collection and backlog rechecks use the same rules. Ordinary discussion, quotations, or later messages mentioning these prompts do not trigger exclusion. Super-RSI filters super-memory sessions independently and never calls its CLI; super-memory's own exclusion rules handle filtering in the opposite direction.

</details>

## Recalling Experience

Use [inject](#use-inject-for-everyday-tasks) for everyday tasks. The interface below also supports manual queries and existing scripts.

### Compatibility Interface: recall

<details>
<summary>See recall syntax, keyword matching, scope, and multi-task feedback</summary>

```bash
.venv/bin/super-rsi recall \
  --query "<task keywords>" \
  --query "<paraphrase>" \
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

</details>

## Quarantine, Automatic Revision, and Archiving

As tools, task requirements, or the underlying model change, even a verified rule can become ineffective or get in the agent’s way. Super-RSI uses external evidence from later tasks to decide when to stop recalling it.

- **Quarantine harmful rules.** A single unresolved `harmed` outcome backed by external evidence stops recall. A successful revision archives the original with its evidence intact. The new rule starts as `provisional` and must earn its own evidence.
- **Archive ineffective rules.** A lesson is archived when the last three independent sessions with external outcomes all report `no_effect` and none contains `helped`. Inactivity or an unknown outcome alone cannot establish ineffectiveness.
- **Deactivate linked Skills.** Super-RSI deactivates unmodified managed copies. It preserves edited, locked, or pinned copies and flags them for human review. Deactivation affects future loads only.

<details>
<summary>See revision limits, manual commands, and how linked Skills are deactivated</summary>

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

</details>

## Optional: Publishing Skills

Agents can use lessons directly. When you want a procedure that several clients can load, draft a Skill from a `stable` lesson. Candidates containing scripts must pass evaluation first. Every publication needs human approval and can be rolled back.

<details>
<summary>Draft, evaluate, approve, export, and roll back a Skill</summary>

When `next` reports a stable Lesson for which no candidate has been generated:

```bash
.venv/bin/super-rsi draft lesson_... --skill-name "<skill-name>"
```

Publication preserves the base hash, locking, destination-copy modification protection, pre-publication snapshots, and single-step rollback. A candidate containing `scripts/` must first pass an explicit holdout evaluation:

```bash
.venv/bin/super-rsi evaluate revision_... \
  --source kimi --data @held-out-cases.json --allow-execution
```

Evaluation runs the baseline and the complete candidate package—including scripts, references, and resources—in temporary directories and automatically associates the report with the candidate. Only paired cases with explicit test results on both sides participate in comparison. With no comparable cases, the result is `UNVERIFIABLE`. Publication verifies `candidate_hash` and recalculates results by case; only `IMPROVED` or `NO_CHANGE` may be published.

After inspecting the candidate, a human approves it:

```bash
.venv/bin/super-rsi approve revision_...
```

Export it to different harnesses:

```bash
.venv/bin/super-rsi export "<skill-name>" --harness kimi
.venv/bin/super-rsi export "<skill-name>" --harness codex
.venv/bin/super-rsi export "<skill-name>" --harness claude
.venv/bin/super-rsi export "<skill-name>" --harness opencode
```

Roll back the current published revision:

```bash
.venv/bin/super-rsi rollback revision_... --approved-by your-name
```

Publication and rollback first save and synchronize snapshots, then commit the operation intent, and finally replace files and commit metadata. Real write operations recover incomplete operations while holding the file lock and refuse to overwrite unknown human modifications.

A locked Skill cannot be published or rolled back. Normal publication rechecks that the rule is still stable before installation and during interruption recovery, and cancels that publication if it is no longer valid. `next` and `approve` share the same evaluation judgment. When evaluation returns `REGRESSION` or `UNVERIFIABLE`, `next` requests another evaluation and the candidate is not counted as awaiting approval.

</details>

<details>
<summary>Share a sanitized lesson across projects</summary>

Manually rewrite and sanitize a `stable` Lesson. Save its `statement` and `scope` (including `when` and `not_when`) in `public-lesson.json` to create a user-level copy.

```bash
.venv/bin/super-rsi publicize lesson_... --approved-by your-name --data @public-lesson.json
```

</details>

## Data and Boundaries

Super-RSI stores its data in `~/.super-rsi/` by default. Logs can contain sensitive data or untrusted instructions. Your client and runtime handle access control, redaction, and execution isolation. Super-RSI manages lesson status, Skill approval, and rollback.

<details>
<summary>Inspect the directory layout, write guarantees, and permissions</summary>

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

</details>

## Data Format

Version 0.8.1 filters internal workers and skips inherited Codex history. Existing 0.7.x and 0.8.0 databases require no migration.

<details>
<summary>SQLite format and compatibility with older versions</summary>

Version 0.8.1 retains the SQLite format from 0.6.0 (`PRAGMA user_version = 1`), with `lessons` and `usage_records` as the learning business tables. Opening an existing database in the current format only checks its version; it does not perform an upgrade or request an initialization write transaction.

Unmarked databases and other versions produce explicit errors. They are not converted automatically, and no `migrate` command is provided. In the current format, Lesson IDs are generated from rule, scope, and project; usage and publication references consistently point to that ID. Candidates must contain the actual package and its bound hash. Publication recovery requires complete before/after snapshots and no longer reconstructs files from old metadata.

A new installation can use an empty data directory. Before updating an existing installation, finish offline data cleanup and then switch the code; historical conversion tools are not distributed with the runtime.

</details>

## Verification

Run the [core tests](tests/test_engine.py) from the repository root to verify prior recall, limits on self-assessment, quarantine, and retirement of ineffective rules. These tests use temporary databases and need no model calls.

```bash
.venv/bin/python -m unittest discover -s tests -p test_engine.py -v \
  -k prospective_reuse -k self_assessment_cannot_promote \
  -k counterexample_quarantines -k independent_no_effect
```

<details>
<summary>Run the full suite and compilation checks</summary>

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests
```

Tests cover SQLite transactions and idempotency, log adapters, UsageRecord status gates, background automation, current data-format validation, CLI end-to-end behavior, Skill publication/rollback, and quarantine evaluation.

</details>
