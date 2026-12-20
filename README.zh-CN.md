# Super-RSI

[English](README.md) | **简体中文**

跨 harness 的 agent 经验学习系统：从真实任务日志总结经验，在相似任务中验证，并把可靠经验可选地发布为可移植、可回滚的 Agent Skill。

当前版本：**0.8.1**。下载见 [GitHub Release](https://github.com/chaocai2001/super-rsi/releases/tag/v0.8.1)，版本变更见 [CHANGELOG.md](CHANGELOG.md)。

0.8.1 修复了后台会话误收录与 Codex 子会话重复处理父会话历史的问题。已有 0.7.x 和 0.8.0 数据库无需迁移。

可以把它想成一个会复盘的学习者：**经历事情 → 总结经验 → 再次实践 → 根据反馈修正 → 整理成操作指南**。这是帮助理解的类比；系统通过外部记录和 Skill 改善行为，不训练模型、不修改权重。

## 日志 → Lesson → Skill：一分钟看懂

| 名称 | 类比人类学习 | 在程序中是什么 |
|---|---|---|
| 日志 | 今天的经历 | Kimi、Codex、Claude Code、OpenCode 的对话、工具调用、测试结果等原始材料 |
| `Lesson` | “下次遇到这种情况，可以这样做” | 带适用边界的规则：`statement`、`scope.when/not_when`、项目、能力要求和可信状态 |
| `UsageRecord` | 每次练习与反馈的记录 | 关联 Lesson 和 session/task，保存召回时间、结果、来源与摘要 |
| Skill | 练熟后整理的操作指南 | `SKILL.md` 及可选脚本、参考资料；保留来源 Lesson 和发布版本，可导出给不同 harness |

学习业务对象只有 **Lesson + UsageRecord**；日志队列、处理进度和 Skill 发布版本另作为运行与发布数据保存。

```mermaid
flowchart TD
    H["Harness 日志<br/>Kimi / Codex / Claude Code / OpenCode 的任务经历"]
    R["LLM 复盘<br/>提炼规则和适用边界"]
    P["Lesson：provisional<br/>待验证的经验"]
    V["后续独立任务中召回、实践<br/>追加 UsageRecord，保留每次反馈"]
    E{"代码核验<br/>外部证据与规则状态"}
    S["Lesson：stable<br/>已满足外部证据要求"]
    Q["Lesson：quarantined<br/>立即隔离，停止召回"]
    F["修订规则或收窄 scope<br/>LLM 自动建议 / 人工 revise"]
    N["旧 Lesson 归档，创建新版 provisional<br/>replaces_lesson_id 关联旧版"]
    X["Lesson：archived<br/>停止召回，保留完整历史"]
    D["生成 Skill 候选<br/>draft"]
    A["人工审批、发布与导出<br/>含脚本的候选先评测"]
    K["Skill<br/>可供 Harness 加载的操作指南"]
    H --> R --> P --> V --> E
    E -->|证据达标| S
    S --> D --> A --> K
    E -->|证据不足，继续积累| V
    S -->|后续任务继续检验| V
    E -->|未解决的外部 harmed| Q
    Q --> F
    F -->|替代建议通过校验| N
    N -->|新版重新验证，旧证据不转移| V
    F -->|失败或暂无法判断，保持隔离| Q
    F -->|确认无法修复| X
    E -->|连续三个独立 session 的外部 no_effect| X
```

主线从 Harness 日志走向 Skill，中间根据反馈持续验证、隔离和修订 Lesson。修订创建新版本，旧版归档，新版重新验证；失败时保持隔离，按重试限额处理。`no_effect` 归档还要求窗口内没有 `helped`。关联旧规则的 Skill 会按保护条件停用，详见下方生命周期。

主线分为三步：

1. **从经历提炼经验。** 后台读取结束或静默的会话，LLM 判断是否有值得复用的做法，生成带 scope 的 Lesson，同时记录这次观察。每条日志不一定都会产生规则。
2. **通过实践验证经验。** Agent 在新任务开始前调用 `inject`，取回相关规则并记录召回；任务后的日志评审再追加“有帮助、有害、无效果或未知”的反馈。只有外部证据达标，Lesson 才成为 stable。
3. **把可靠经验整理成 Skill。** stable Lesson 可以生成候选，经过人工审批后发布和导出。Lesson 本身已可召回使用，发布 Skill 是可选步骤。

**LLM 负责理解和提出建议，代码负责记账与执行门控。** LLM 读取日志、判断旧规则的使用结果，也为隔离规则提出修订；关键词召回、身份与时间校验、状态计算和发布检查由确定性代码完成。LLM 不能直接指定 stable 或批准 Skill。

例如，一次测试显示“命令成功退出，但收集了 0 个测试”，系统可以总结：**验证测试时，应同时检查退出码和测试收集数量**，并限定“项目预期包含测试时适用”。这只是待验证经验；后续独立会话在任务前召回它，实际发现了漏测问题，外部证据达标后才成为 stable，再可整理为测试验证 Skill。若后续外部结果表明它在某类任务中有害，就隔离旧规则，并尝试收窄 scope。

## 关键对象的生命周期

### 日志：经历如何进入学习流程

日志经过“增量收集 → 等待会话结束或静默 → 待评审 → 已评审”。SessionEnd 钩子、OpenCode `session.idle` 插件和定时任务走同一处理路径；重复运行不会重复计入同一日志。评审失败时保留待处理状态，下一轮直接重试，不设置冷却期。

同步按解析后的绝对路径记录游标。旧 JSONL 路径能定位到同一文件、来源、会话和工作区时，沿用已有进度和评审记录。OpenCode 数据库读取失败时，`auto` 报告路径和错误并返回 `degraded`，其余来源继续处理。

内部评审、修订会话使用 `super-rsi review` 前缀；创建专门用于学习调度的会话时，其第一条任务消息应以 `super-rsi learning` 加空白开头。收集会去除开头的上下文包装并保留同一消息中后接的任务正文，尚未写出完整任务消息的日志暂缓处理；旧积压在评审前也会复查，内部片段标记为已处理并在 `skipped` 中报告，不生成 Lesson 或 UsageRecord。原始日志存在时以完整会话的首条任务消息为准；日志缺失时按偏移顺序查找数据库已保存的首条任务，避免误判后续增量片段。

即使首条消息没有专用前缀，会话中实际通过终端工具调用 `super-rsi auto` 也会使整个会话退出学习，包括此前尚未评审的片段。检测覆盖直接命令、绝对路径、Python 模块入口及 Codex 的 JavaScript 终端包装调用；用户或助手讨论命令、打印示例、工具输出中的命令文本都不会触发排除。日志片段在工具参数被截断前保存 `runs_auto` 标记，日志缺失时结合所有已保存片段复查。无法静态识别的动态调用仍应使用专用学习会话前缀。

评审和修订子进程继承 `SUPER_RSI_WORKER=1`，其 SessionEnd 钩子及嵌套 `auto` 调用直接退出，避免递归启动学习。Codex 继续使用 `--ephemeral`。这些保护不需要会话黑名单或数据库结构变更。

Super-RSI 也会排除 [super-memory](https://github.com/chaocai2001/super-memory) 发起的蒸馏会话，识别 `super-memory digest` 及历史中文 worker 提示；Codex 和 OpenCode 会沿父会话关系排除两个系统的工作会话及其后代。Codex 按 `subagent_history_start_ordinal` 跳过继承的历史。OpenCode 识别用双引号包裹的多行工作提示和保留标题 `super-memory digest`、`super-memory digest readiness`。日志收集和旧积压复查使用同一规则，普通讨论、引用和后续消息中提到这些提示不会触发排除。Super-RSI 独立过滤 super-memory 会话，不调用其 CLI；super-memory 对 Super-RSI 会话的反向过滤由 super-memory 自身的排除规则负责。

### Lesson：经验如何获得、失去信任

```mermaid
stateDiagram-v2
    [*] --> provisional: 从日志提出规则
    provisional --> stable: 外部证据达标
    provisional --> quarantined: 未解决的外部 harmed
    stable --> quarantined: 未解决的外部 harmed
    provisional --> archived: 持续无用或人工停用
    stable --> archived: 持续无用或人工停用
    quarantined --> archived: 修订成功、无法修复或人工停用
    quarantined --> quarantined: 修订失败或暂无法判断，保留隔离
```

| 状态 | 含义 | 默认召回 |
|---|---|---|
| `provisional` | 提出的假设，仍需验证 | 可以，以待验证规则返回 |
| `stable` | 满足外部证据要求的可靠经验 | 可以，以已验证规则返回 |
| `quarantined` | 已有有害反例，停止使用并等待修订 | 不返回 |
| `archived` | 已被替代、确认无法修复、持续无用或人工停用 | 不返回，保留历史 |

stable 必须同时满足：

1. 至少两个不同 session 的 `tool/test/user` 来源记录支持规则，结果为 `observed` 或 `helped`。
2. 至少一次真实召回得到外部 `helped`。日志评审用带时区的结果时间核验 `规则创建 ≤ 召回 ≤ 结果 ≤ 日志收集`。同一日志有多次结果时，评审可以用 `evidence_turn` 指明支持结论的消息。公开副本继承的证据沿用来源规则的创建时间。
3. 没有未解决的外部 `harmed` 反例。

同一 session 的多个日志片段只算一次支持；私有规则在其他项目中的 `observed` 不参与稳定化。模型自评与未知结果可以记录，但不能支撑 stable；LLM 对摘要和因果关系的判断仍可能出错，字段校验不等于独立验证其真实性。

日志评审中新 Lesson 的外部 `observed` 必须用 `lesson.evidence_turn` 引用具体消息（从 1 开始）。`tool/test` 引用工具输出，`user` 引用用户消息。消息需有内容，时间带时区且不晚于日志收集。无有效引用的外部观察按 `unknown` 保存，历史记录不回写。

“持续无用”指最近三个独立 session 的外部结果连续为 `no_effect`，且窗口内没有 `helped`。**修订成功会创建新 Lesson，旧版归档。** 新版通过 `replaces_lesson_id` 关联旧版，从 provisional 重新验证；旧反例和证据完整保留，也不会转移给新版。隔离、归档不会因后来的 helped 自动恢复。详见[隔离、自动修订与归档](#隔离自动修订与归档)。

### UsageRecord：反馈追加，历史不覆盖

UsageRecord 的 `result` 描述一次召回或反馈，**后续结果另写新记录，历史不覆盖**：

| result | 含义 |
|---|---|
| `observed` | 从这次经历提炼出或再次观察到规则；不要求原任务成功 |
| `recalled` | 任务前取回了规则；不代表实际使用或有效 |
| `helped` | 评审认为规则帮助了任务 |
| `harmed` | 评审认为规则导致了问题 |
| `no_effect` | 评审认为规则没有产生效果 |
| `unknown` | 无法判断效果 |

新规则首先附带 `observed`；携带任务上下文的召回追加 `recalled`；事后评审另追加结果，通过 `recall_id` 指向真实召回记录。来源 `tool/test/user` 与 `self_assessment/unknown` 分开保存，前者才可作为稳定化、隔离和无用归档的证据。单纯召回、未知结果或长期未使用都不证明 Lesson 无用。

### Skill：可靠经验如何成为操作指南

Skill 走“stable Lesson → `draft` 候选 → 必要的 `evaluate` 评测 → 人工 `approve` 发布 → `export` 导出 → harness 按需加载”。**stable 不会自动发布 Skill**；替代规则也需要重新验证、生成候选和审批，不自动改写已批准版本。

已发布版本可回滚。Skill 不按发布时间或未记录使用的天数自动淘汰；停用依据关联规则的证据状态。关联 Lesson 被隔离或归档时，后台停用未修改的管理副本，并阻止旧候选获批；手工修改、锁定或 pinned 的文件保留并报告。停用影响后续加载，不能撤回已进入会话上下文的内容。详见[发布 Skill](#可选发布-skill)。

## 安装

需要 Python 3.11+，运行时只使用标准库，包括 `sqlite3`。不需要向量数据库、常驻服务或额外 LLM API key。

```bash
./install.sh
```

安装程序会创建 `.venv`、检测本地 harness、安装 Super-RSI 元 Skill，为 Kimi、Codex、Claude Code 安装 SessionEnd 钩子，为 OpenCode 安装 `session.idle` 插件，并配置 macOS launchd 任务。

交给 Agent 安装时，请让它遵循 [QUICKSTART.zh-CN.md 的 Agent 安装流程](QUICKSTART.zh-CN.md#agent-安装流程)：检查本地 CLI 与当前生效的模型/服务配置，用合成日志验证 Kimi、Codex、Claude Code、OpenCode 的评审能力，再自动生成带 `--reviewer` 和 `--fallback-reviewer` 的安装命令。主工具优先沿用用户指定或已有设置；首次安装从探测通过的候选中选择，优先当前 Agent 所属的受支持工具，否则按 Codex、Kimi、Claude、OpenCode 排序，其余通过的工具作为备用。仅有一个通过时不配置备用，没有通过时先安装 CLI 和 Skill。

Agent 只提取非敏感配置元信息，认证由各 CLI 自行读取；探测不使用真实任务日志、不写生产学习数据。四种 harness 均可安装 Skill、读取日志和加入评审列表。直接运行 `./install.sh` 仍沿用已有设置或各来源原有评审方式；根据探测结果生成参数由安装 Agent 完成。

让 Codex 统一评审四种 harness 的任务日志，可以在安装或更新时指定：

```bash
./install.sh --force --reviewer codex
```

`--reviewer` 可选 `kimi`、`codex`、`claude` 或 `opencode`，设置保存在 `~/.super-rsi/setup.json`，供定时学习和会话结束处理使用。重新安装时省略该参数会保留已有选择；没有保存的选择时，继续由各日志来源使用原有评审方式。

也可以配置备用评审者，例如优先 Codex、不可用时尝试 Kimi：

```bash
./install.sh --force --reviewer codex --fallback-reviewer kimi
```

`--fallback-reviewer` 可以重复，按配置顺序去重后尝试，保存为 `setup.json` 中的 `fallback_reviewers`。默认空列表，保持原有行为；重新安装时省略该参数会保留已有配置。`--no-failover` 清除备用选择，不能与 `--fallback-reviewer` 同时使用。评审调用沿用各本地 CLI 的模型和凭证配置。

只安装 CLI、不启用自动化：

```bash
./install.sh --no-auto
```

预览自动安装：

```bash
./install.sh --dry-run
```

Codex 新钩子需要用户在 `/hooks` 中检查并信任，安装程序不会绕过这项安全检查。OpenCode 钩子安装为全局 `plugins/super-rsi.js`，不修改其他插件。非 macOS 环境可由 agent 使用 systemd user timer 或用户 cron。

## 日常使用

正常向 agent 交代任务即可。需要立即学习时：

```bash
.venv/bin/super-rsi auto
```

只在本次运行中改用 Codex 评审：

```bash
.venv/bin/super-rsi auto --reviewer codex
```

本次覆盖不会更改保存的选择。`--source` 控制收集哪些来源的日志，`--reviewer` 控制由谁评审；使用 Codex 评审不会将 Kimi 日志改记为 Codex，UsageRecord 的 harness、项目和会话仍来自原始日志。

`auto` 也接受重复的 `--fallback-reviewer`，用于本次运行的备用选择。仅在本次关闭故障切换：

```bash
.venv/bin/super-rsi auto --no-failover
```

每条日志先由主评审者处理。CLI 无法启动、退出码非零、超时或返回无效 JSON 时，同一评审者最多尝试三次：第一次、第二次失败后分别等待 5 分钟、15 分钟，第三次失败后立即切换备用。会话身份或证据校验失败仍直接报告，不触发重试或切换。`--timeout-seconds` 是每条日志所有尝试共享的总执行预算，退避等待不计入该预算。

备用评审成功时，该日志只标记一次已评审，记录实际评审者和完整尝试过程；成功切换本身不计为批次失败。全部不可用时，日志保持待评审，下一轮直接重试且不设置冷却。可通过 `SUPER_RSI_RETRY_BACKOFF_SECONDS=300,900` 调整退避。备用配置不代表备用 CLI 当前可用。

预览本轮同步和待评审数量：

```bash
.venv/bin/super-rsi auto --dry-run
```

预览使用临时数据库快照，不推进真实游标、不调用评审者，也不整理 Skill 或发送通知。`backoff` 为兼容输出保留，当前始终为 0；因本轮数量限制而延后的记录不计入其中。

查看真正需要注意的事项：

```bash
.venv/bin/super-rsi next
```

检查接入状态：

```bash
.venv/bin/super-rsi doctor
```

定时任务每 5 分钟检查一次，默认只评审已静默 10 分钟的会话。SessionEnd 钩子会立即后台处理刚结束的会话，OpenCode 插件在会话空闲时触发同一入口。重复同步和评审由 SQLite 唯一约束保证幂等，失败评审在下一轮直接重试，不设置冷却期。

自动安装默认启用 macOS 系统通知：评审失败、stable Lesson 可生成候选或候选等待评测/批准时主动提醒。相同事项不会重复通知，事项消失后再出现会重新提醒；通知失败不会中断学习。首次使用时需允许系统通知权限。可通过 `./install.sh --no-notify` 关闭。

## 召回经验

### 日常任务用 inject

Codex、Claude Code、Kimi、OpenCode 使用同一个入口。下例在 Codex 里执行。其他客户端将 `--harness` 换为 `claude`、`kimi` 或 `opencode`，并使用该客户端的真实会话。

```bash
super-rsi inject "修复后台任务" "worker repaired backoff" --harness codex --task-id verify-worker-01 --capability test
super-rsi doctor --check-recall
super-rsi status
super-rsi duplicates --project "$PWD" --limit 5
```

每个独立任务用一个新的 `--task-id`，重试沿用。可显式传入 `--session-id` 和日志中的 `--project`，也可由启动器成对传入 `SUPER_RSI_HARNESS` 与 `SUPER_RSI_SESSION_ID`。客户端环境变量仅在实际存在时使用。可用名称为 `CODEX_THREAD_ID`、`CLAUDE_CODE_SESSION_ID`、`KIMI_SESSION_ID`、`OPENCODE_SESSION_ID`。部分版本不会导出这些变量。请勿猜测最近的会话。原生日志和已采集记录提供项目目录，冲突时停止写入。无可核实的项目时，仅显式提供完整身份和项目才能记账。

| 返回值 | 如何处理 |
| --- | --- |
| `tracked` | 正式库按客户端、项目、会话、任务、经验去重。检查 matched、new_records 和 existing_records。命中为零不写使用记录 |
| `read_only` | 查看 reason。缺少任务或身份、无法写库时仍可查询已有数据，正式库不会收到反馈依据 |
| `skipped` | 内部工作进程跳过召回 |
| `error` 字段 | 库不可读、格式错误或身份冲突，退出码 2。排查后再试 |

验收时加 `--require-tracking`。降级或跳过时退出 1，正常查询退出 0。`doctor --check-recall` 在当前进程检查读取、开启和回滚写事务的能力。目录受限时，可用客户端原有的授权机制允许该命令访问专用数据目录。程序不会替你放宽权限。只读降级使用含 WAL 的临时快照，禁止事后补记。

可选的任务开始指令单独安装到工作区。先预览，去掉 `--dry-run` 后执行。Codex、Kimi 和 OpenCode 共用 AGENTS.md，Claude Code 使用 CLAUDE.md。共用同一文件的客户端也共用同一个区块。用 `--remove-recall-instructions` 移除原样区块。改动过的区块受保护。这个操作不会重装 Skill、钩子或调度器。

```bash
super-rsi setup --workspace "$PWD" --harness codex --harness kimi --harness claude --harness opencode --install-recall-instructions --dry-run
```

`status` 的 `learning.reuse` 给出已记录任务、召回条数、有反馈、无反馈、外部已评价的召回数，以及按召回 ID 去重的反馈覆盖率。零分母返回 null。未调用和零命中任务没有记录，不能据此计算全量任务命中率。只读的 `duplicates` 在指定项目内按正文词项重合度列出候选，需人工核对方向、例外和能力。不会合并或转移证据。

评审独立接收规则正文和适用范围。召回区块按时间从新到旧，最多 8,000 字符，放不下的整条跳过，见 `auto --json` 的 `omitted_recalls`。自动评审的外部反馈必须引用有时间、来源相符且非空的 evidence_turn。相似规则另列，最多三条，仅用于识别重复建议，不能用来归因。

### 兼容接口 recall

手动查询或原有脚本可继续使用以下命令。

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

`--query` 可以重复，建议一次提供 2–3 个中英文或同义改写；已有的单查询命令继续可用。Python 接口 `LearningEngine.recall` 同样接受字符串或字符串列表。结果按 Lesson 去重，每条经验取各查询中的最高匹配分。

检索逻辑复用 [super-memory](https://github.com/chaocai2001/super-memory) 的英文词干、中文双字和低权重单字匹配，并按字段加权；实现保存在 Super-RSI 项目内，保持离线、零运行时依赖。支持少量中英文短语扩展，直接匹配优先。仍建议提供英文改写。仅规范已知能力名的大小写和连字符，shell、terminal、execute_code 不能互相替代。

将示例中的 project 替换为日志中使用的实际项目标识或完整目录路径；`--capability` 只填写当前可用的能力，可以重复。任务、会话和 harness 也必须使用实际值。

返回结果只包含 Agent 需要的短字段：Lesson ID、规则、scope、状态、匹配分和召回模式。

`match_score` 表示关键词匹配程度，不代表经验的可信度；可信状态由外部证据决定。Agent 仍需检查 `scope.when` 和 `scope.not_when`，判断经验是否适用于当前任务。

- `provisional_hypothesis`：从日志总结出，仍需验证。
- `verified_rule`：已经满足外部证据门控。

提供 `task-id/session-id/harness` 时，系统为最终返回的每条经验写一条 `result=recalled` 的 UsageRecord。一次多查询调用对同一规则只记录一次；没有匹配规则时不写使用记录。省略任务上下文时，`recall` 是纯查询，不写数据。后续评审会验证同 task/session 的实际召回记录，再复制召回时间并追加复用结果。

默认只召回当前 project 和人工公开的 user 级经验。Python 和 CLI 省略项目时均使用 `default`。跨项目召回需要显式指定 `--include-other-projects` 或 `include_other_projects=True`。

同一日志包含多个任务时，每个 `applications[]` 可分别指定 `task_id` 和 `recall_id`，整批反馈一起提交。旧的单任务评审可沿用顶层 `task_id`。评审匹配召回发生时的项目、Harness、会话和任务，即使显式跨项目复用了别处的规则，也只接受本次召回所在项目的结果。

声明性事实、偏好和项目约定由各自的记忆系统负责。例如 [super-memory](https://github.com/chaocai2001/super-memory) 可以通过自己的 Skill 独立召回；Super-RSI 不调用、包装或转发 super-memory CLI。

## 隔离、自动修订与归档

规则状态为 `provisional / stable / quarantined / archived`；默认召回只返回前两类。一次有 `tool/test/user` 结果支持的未解决 `harmed` 会在同一事务中隔离旧规则。停用前已召回的进行中任务仍可补充结果，历史不会覆盖，隔离或归档状态也不会被后来的 helped 自动恢复。

后台 `auto` 每轮最多修订一条符合条件的隔离规则。LLM 读取原规则、scope、支持和反例，返回替代规则、明确无法修复或暂无法判断；沿用已保存的主/备用评审者，所有尝试共享 60 秒执行预算。每个评审者最多尝试三次，按 5/15 分钟递增退避后切换。服务失败、非法建议或暂无法判断时，旧规则保持隔离，下一轮直接重试，最多失败三次后报告人工处理。明确无法修复则归档。每条规则谱系最多自动生成三代替代版，第三代再出现反例则归档，不继续自动生成第四代。

替代规则是新的 Lesson，用 `replaces_lesson_id` 指向旧版，从 provisional 重新开始，旧版归档。它不继承旧版外部证据或 stable 状态，也不会把旧反例批量标记为已解决。相同正文与 scope 的建议不能复活旧规则。公开规则的自动修订版属于触发任务的项目私有范围，不继承公开批准。

最近三个独立 session 的已评审外部结果连续为 `no_effect`，且该窗口内没有 helped 时，规则自动归档。同一 session 不重复累计；未知、自评、仅召回或长期未使用不作为无用证据。归档保留全部数据，只退出召回。

需要主动管理规则时：

```bash
.venv/bin/super-rsi revise lesson_... --data @replacement.json
.venv/bin/super-rsi archive-lesson lesson_... --reason "已不适用"
```

`replacement.json` 包含新的 `statement`、`scope` 和可选 `required_capabilities`；修订公开规则可用 `--project` 指定项目。命令与后台调用同一修订实现，不会直接把替代规则设为 stable。`next` 会报告隔离原因、修订失败/耗尽以及需要人工处理的关联 Skill。

关联到隔离或归档规则的已发布 Skill 会自动停用。canonical 包和每个导出副本分别按保存的哈希检查：未改动的程序管理副本先备份，再提交停用意图、原子移出加载目录，最后保存 disabled 状态；中断后重跑恢复，不会把已移出的包错误标为 active。手工修改的文件保留并报告，锁定或 pinned 的整个 Skill 只报告。停用备份保存在 `archive/.disabled-snapshots/` 和 `archive/.disabled-sources/`，不会自动永久删除。

停用影响后续加载，无法撤回已经进入会话上下文的内容。旧候选不能再批准，引用停用规则的版本也不能重新导出或恢复；替代规则重新成为 stable 后需生成新 Skill 候选，仍按原审批流程发布。

## 可选：发布 Skill

当 `next` 提示有尚未生成候选的 stable Lesson：

```bash
.venv/bin/super-rsi draft lesson_... --skill-name testing-verification
```

检查候选后，由人工批准：

```bash
.venv/bin/super-rsi approve revision_...
```

导出到不同 harness：

```bash
.venv/bin/super-rsi export testing-verification --harness kimi
.venv/bin/super-rsi export testing-verification --harness codex
.venv/bin/super-rsi export testing-verification --harness claude
.venv/bin/super-rsi export testing-verification --harness opencode
```

回滚当前发布版本：

```bash
.venv/bin/super-rsi rollback revision_... --approved-by your-name
```

发布保留 base hash、锁定、目标副本修改保护、发布前快照和单次回滚。包含 `scripts/` 的候选必须先通过显式 holdout 评测：

```bash
.venv/bin/super-rsi evaluate revision_... \
  --source kimi --data @held-out-cases.json --allow-execution
```

评测在临时目录中运行 baseline 和包含脚本、引用、资源的完整候选包，并自动把报告关联到候选。只有两侧都有明确测试结果的配对用例才参与比较。没有可比用例时，结果为 `UNVERIFIABLE`。发布时核对 `candidate_hash` 并按用例重新计算结果，只有 `IMPROVED` 或 `NO_CHANGE` 允许发布。

发布和回滚会先保存并同步快照，再提交操作意图，最后替换文件并提交元数据。真实写操作会在文件锁内恢复未完成的操作；遇到未知的人工修改时拒绝覆盖。

锁定的 Skill 无法发布或回滚。普通发布在安装前和中断恢复时复核规则是否仍为 stable，失效时撤销该次发布。`next` 和 `approve` 共用评测判定。评测结果为 `REGRESSION` 或 `UNVERIFIABLE` 时，`next` 提示重新评测，候选不计入待批准数量。

人工改写并脱敏 stable Lesson 后，可公开为 user 级副本：

```bash
.venv/bin/super-rsi publicize lesson_... --approved-by your-name --data '{
  "statement": "在自动化测试验证中检查测试收集数量",
  "scope": {"when": "项目预期包含测试", "not_when": "项目明确没有测试"}
}'
```

## 数据格式

0.8.1 沿用 0.6.0 的 SQLite 格式（`PRAGMA user_version = 1`），学习业务表为 `lessons` 和 `usage_records`。已有当前格式的数据库打开时只检查版本，不执行升级或申请初始化写事务。

未标记或其他版本的数据库会明确报错，不自动转换，不提供 `migrate` 命令。当前格式的 Lesson ID 按规则、scope 和项目生成，使用记录与发布引用统一指向该 ID。候选必须包含实际包及绑定 hash，发布恢复必须具备完整的 before/after 快照，不再从旧元数据补建文件。

新安装可使用空数据目录。更新既有安装前应先完成离线数据整理，再切换代码；历史转换工具不随运行时分发。

## 数据与边界

```text
~/.super-rsi/
  state.db                 # 经验规则、使用历史、日志进度及发布元数据
  skills.lock              # Skill 文件变更与恢复的进程锁
  notifications.json       # 系统通知去重状态
  skills/                  # canonical Skill
  candidates/              # 待审批候选
  revision_blobs/          # 发布前后快照
  archive/                 # 可恢复归档
  setup.json               # harness 与调度配置
```

- 原始 transcript、工具结果和 worker 输出都是不可信输入。
- 日志片段与游标原子提交，评审结果与 reviewed 标记原子提交。
- 项目私有经验按项目区分身份，Lesson ID 与使用、发布引用保持一致；跨项目的事后观察不支撑私有经验稳定化。
- 自动学习维护 Lesson 和 UsageRecord、修订与停用规则；不会自动发布修订后的 Skill。
- 跨项目公开、发布、脚本评测、回滚和强制覆盖保留人工边界。
- 自动生成的脚本没有隐式执行权限。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests
```

测试覆盖 SQLite 事务与幂等、日志适配、UsageRecord 状态门控、后台自动化、当前数据格式校验、CLI 端到端、Skill 发布/回滚和隔离评测。
