# Super-RSI Quick Start

**English** | [简体中文](QUICKSTART.zh-CN.md)

Super-RSI 0.8.0 learns reusable experience from real task logs. Everyday use requires only **recalling experience, working normally, and learning automatically**—no handwritten prediction or observation JSON is needed.

## Let an Agent Install It

Send the following prompt to a personal agent with terminal access:

```text
Install and enable the current Super-RSI project.
First read QUICKSTART.md and install.sh, then follow the Agent installation workflow below to inspect Python, local harnesses, and the LLM configuration actually in effect.
Use synthetic logs to verify candidate review tools, automatically select the primary and fallback reviewer order, and generate an installation command with --reviewer / --fallback-reviewer.
Prefer my specified or existing reviewer choices. Explain the probe results and command before installing; ask me only if necessary configuration is missing.
Install the meta-Skill, SessionEnd hooks or the OpenCode session.idle plugin, and scheduled learning. Preserve my local modifications, do not display or copy credentials, do not use sudo, and do not force-overwrite existing files without authorization.
After installation, run the project tests and verify the actual integrations. New Codex hooks require me to inspect and trust them in /hooks; do not bypass this check.
```

### Agent Installation Workflow

1. **Discover tools and configuration**: Check Python 3.11+, local CLIs, and each harness's actual configuration directories, including directories and configuration choices specified by environment variables. Distinguish between "directory exists," "CLI runs," "LLM is configured," and "review probe passed." Skills can be installed, logs read, and review configured for detected Kimi, Codex, Claude, and OpenCode installations; all four sources are reviewer candidates.
2. **Extract only non-sensitive metadata**: Read the currently effective model, provider, service address, and CLI path. Use a local parser to output only these fields. Do not place complete configuration files, keys, tokens, authentication files, or environment variable values in the conversation. Leave authentication to each CLI and preserve the existing LLM configuration.
3. **Probe actual review capability**: Give each candidate one time-limited JSON review using an explicitly labeled synthetic log, with a recommended limit of 60 seconds. Reuse the review protocol in `src/super_rsi/review.py`, apply the result to a temporary database, and verify the returned fields, session identity, Lesson/UsageRecord writes, and reviewed marker. Probes must not read real task logs or write to the production `state.db`. Program and directory checks from `doctor` cannot replace this step. Report why failed candidates did not pass instead of retrying them repeatedly.
4. **Determine the order**: An explicit user choice takes priority, followed by the existing primary/fallback settings in `setup.json`; report any saved choices that fail probing. For a first installation without a specified choice, select only from candidates that pass probing. Prefer the current installing agent's harness if it is supported and passes; otherwise follow the order Codex, Kimi, Claude, OpenCode. Add the other working candidates as fallbacks in that order. Configure no fallback if only one passes. If none passes, install the CLI and Skill (`--no-auto` together with each detected `--harness`) and explain that no usable review service is available yet.
5. **Generate and execute the command**: Generate the actual installation command from these findings. Use `--reviewer` for the primary reviewer and one `--fallback-reviewer` for each fallback. Detected Skill destinations can be passed separately through `--harness`. Omit the relevant reviewer options when existing choices should be preserved; use `--no-failover` only when the user explicitly asks to disable fallbacks. Before updating an existing installation, inspect the target files and add `--force` only when the user has authorized replacement.
6. **Verify the installation**: Verify the Skills, hooks, scheduled jobs, and reviewer order actually saved in `setup.json`. If further verification is needed, continue using synthetic logs and distinguish between "installation complete" and "LLM review verified."

For example, if a first installation finds that both Codex and Kimi can review and Codex is preferred, the agent can automatically generate:

```bash
./install.sh --reviewer codex --fallback-reviewer kimi
```

The actual options come from probing the current machine. Only harness names and their order are saved; each CLI continues to use its own model and authentication configuration.

For manual installation without agent-selected reviewer ordering, run:

```bash
./install.sh
```

To have Codex learn from task logs across all four harnesses, run this during installation or update:

```bash
./install.sh --force --reviewer codex
```

The choice is saved, so later scheduled learning and session-end processing prefer Codex for review. Omitting `--reviewer` during reinstallation preserves the existing choice. If none is set, each log source retains its original review method.

To try Kimi when Codex is unavailable, save a fallback at the same time:

```bash
./install.sh --force --reviewer codex --fallback-reviewer kimi
```

`--fallback-reviewer` can be repeated. The system deduplicates reviewers and tries them in configuration order. Omitting the option preserves existing settings; no fallback is enabled by default. Calls use each local CLI's model and credential configuration, and a configured fallback does not guarantee that its CLI is currently available.

To create only `.venv` and install the CLI:

```bash
./install.sh --no-auto
```

## Normal Use

After installation, start a new harness session and give tasks as usual. For complex tasks, the agent recalls relevant experience.

Internal review and revision sessions and [super-memory](https://github.com/chaocai2001/super-memory) distillation sessions are excluded automatically. The first task message of a dedicated learning-orchestration session must begin with `super-rsi learning` followed by whitespace. Sessions that actually invoke `super-rsi auto` through a terminal tool are also excluded. Ordinary discussion, quotations, and printed commands are still processed normally. Retain the dedicated prefix for dynamic invocations that cannot be identified statically.

All four clients can use `super-rsi inject` before a task. Specify the current client and use an independent task ID. This example uses Kimi:

```bash
super-rsi doctor --check-recall
super-rsi inject "test collection" "verify collected tests" --harness kimi --task-id check-suite-01 --capability test
super-rsi status
```

Confirm that the result is `tracked`; when retrying the same task, check that `new_records` is zero. If the result is `read_only`, inspect `reason`. When the client does not provide session information, pass the real `--session-id` and `--project`. See [task integration and read-only diagnostics for the four clients](README.md#use-inject-for-everyday-tasks).

When recalling, the agent should provide 2–3 Chinese/English or synonymous paraphrases at once and fill in the actual project, currently available capabilities, and task context. For example, a query about verifying a background-task fix can include the English paraphrase `worker repaired backoff`. Retrieval runs offline and expands only a small set of bilingual phrases. The match score indicates only keyword relevance; the agent must also check the lesson's applicability scope.

After a session ends or becomes idle, the system generates provisional Lessons from its logs. The program persists only two kinds of business objects: rules (Lessons) and usage history (UsageRecords). A recall records `recalled` once for each selected rule; later real outcomes are appended separately as `helped`, `harmed`, and other results. A Lesson automatically becomes stable after meeting the evidence requirements. Recalls with no matching rules write no usage records.

A counterexample supported by an external outcome quarantines the old rule and stops its recall. The background process automatically attempts revision. A replacement restarts as provisional, while the old revision and counterexamples are retained; invalid suggestions cannot clear old counterexamples. At most one rule is revised per run, and all attempts share a 60-second execution budget. Each reviewer is attempted at most three times, with 5/15-minute incremental backoff before failover and no cooldown after failure. At most three failures and three automatic revision generations per lineage are allowed. Rules that are definitely unrepairable or unhelpful across three consecutive independent sessions are archived.

Associated published Skills are also deactivated: program-managed copies with unchanged hashes are backed up before removal from loading, while locked, pinned, or manually modified copies are preserved and reported. Once a replacement becomes stable again, publishing a new Skill still requires your approval.

For manual revision or deactivation, ask an agent to run `revise <lesson_id> --data @replacement.json` or `archive-lesson <lesson_id>`. Quarantined rules, failures, and protected copies requiring attention appear in `next`.

To learn immediately and use Codex for review only this time, run `.venv/bin/super-rsi auto --reviewer codex`. This does not change the saved choice. `--source` selects log sources, not reviewers. After changing reviewers, usage records still retain the source, project, and session of the original logs.

For this run only, specify a fallback with `--fallback-reviewer kimi`, or disable failover with `.venv/bin/super-rsi auto --no-failover`; the two options cannot be combined. If a CLI cannot start, exits nonzero, times out, or returns invalid JSON, each reviewer is attempted at most three times. The first and second failures wait 5 minutes and 15 minutes respectively, and the third switches immediately to a fallback. Session identity or evidence validation failures are still reported directly. All attempts for a log share the total execution budget, excluding backoff waits. A successful failover records only one review. If all reviewers are unavailable, pending logs are retained and retried directly on the next run without a cooldown. Set `SUPER_RSI_RETRY_BACKOFF_SECONDS=300,900` to adjust backoff.

Automatic installation on macOS enables system notifications by default. Notifications are sent only for review failures, stable Lessons eligible for candidate generation, or pending candidates, and duplicate items are deduplicated. Disable them by adding `--no-notify` during installation.

## Turn Learned Experience into Skills

You do not need to memorize commands or understand Lesson IDs and Revision IDs. After experience has been validated in enough real tasks, Super-RSI will tell you, "This experience can be turned into a Skill." Whether to publish is entirely your choice; not publishing does not affect continued learning and use of the experience.

Simply tell the agent in natural language:

1. **See what can be published**

   > Which lessons can be turned into Skills?

   The agent finds sufficiently validated experience and explains in plain language what it can do.

2. **Create a draft without enabling it yet**

   > Turn this lesson into a Skill draft, but do not publish it yet.

   The agent organizes the rule, applicable scenarios, and validation method, then asks you to inspect them. The draft does not affect agent behavior at this stage.

3. **Approve after reviewing the content**

   > I have reviewed it. Approve this draft for publication and install it in Kimi.

   You can also separate "approve publication" and "install in Kimi" into two steps. Besides Kimi, the agent can install it in Codex, Claude, or OpenCode.

If the draft contains executable scripts, the agent first explains that effectiveness evaluation in an isolated environment is required and asks for your consent rather than running it directly.

If a published Skill is unsuitable, you can say:

> Roll this Skill back to its pre-publication state and update the installed copies.

The agent asks for confirmation again and then performs the rollback. For command-line operations, see the "Optional: Publishing Skills" section in [README.md](README.md#optional-publishing-skills).

## Support Scope

- **Kimi Code, Codex, Claude Code, OpenCode**: meta-Skill, log reading, background review, failover, scheduled learning, automatic revision, evaluation, and Skill export.
- Kimi, Codex, and Claude Code use SessionEnd hooks; OpenCode uses a `session.idle` plugin. OpenCode supports the current `session_v2/session_message/session_part` SQLite tables as well as legacy SQLite and JSON storage.

Automatic operations include log synchronization, review, lesson generation, usage history, status calculation, quarantine of faulty rules, bounded automatic revision, archiving of ineffective rules, and deactivation of associated managed Skills.

Version 0.8.0 retains the SQLite format from 0.6.0 and provides no import or automatic upgrade from older versions. After updating source code from 0.7.x, run `./install.sh --force` to upgrade; existing databases, reviewer order, and history remain in use. Existing data in older formats must be cleaned up offline first, or you can use a new empty data directory. Skills are not retired based on publication age or days without recorded use; they are deactivated under the protection rules when associated rules become invalid.

Human action remains required for cross-project recall, sanitized publication, Skill publication, script evaluation, rollback, forced overwrite, and locking.
