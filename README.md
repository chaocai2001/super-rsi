# Super-RSI

跨 harness 的 agent 经验学习系统：从真实任务日志生成经验，在相似任务中召回，并把经过外部验证的经验可选地发布为可移植、可回滚的 Agent Skill。

Super-RSI 不训练模型、不修改权重，也不要求用户维护手工预测记录。默认流程只有：

```text
Kimi/Codex 日志 → LLM 评审 → Lesson + UsageRecord → 相似任务召回
```

0.5.0 的持久业务模型只有两类对象：经验规则与召回/验证历史。任务前召回和后续结果都写入 UsageRecord；程序根据这些历史计算可信状态、隔离错误规则并自动修订，评测、审批、导出和回滚仍是可选发布能力。

## 两个业务对象

| 对象 | 保存什么 | 作用 |
|---|---|---|
| `Lesson` | 规则、scope、能力要求、项目、创建时间和状态 | 同一条规则可被多个 session 支持；沿用 Lesson 名称与 ID，保留已有 Skill 引用 |
| `UsageRecord` | 规则 ID、session/task、召回与评审时间、结果、外部来源与摘要 | 统一记录 `recalled / observed / helped / harmed / no_effect / unknown`，保留完整历史 |

一次召回为每条选中的规则写一条 `recalled` 记录。后续结果另追加一条记录，通过 `recall_id` 引用那条召回记录的 `usage_id`；不会用最新结果覆盖历史。首次从日志提出规则时追加 `observed`，没有事前召回时间。

LLM 直接输出候选规则和旧规则的复用结果；每条结果自带 `outcome_source` 和 `observation_summary`，不再经过 Episode、观察数组和观察索引。代码校验身份、来源枚举与召回关联，补充 ID、时间和状态，在同一事务中保存规则、使用记录及已评审标记。日志队列/游标和 Skill 发布记录另作为运行数据保留。

## 安装

需要 Python 3.11+，运行时只使用标准库，包括 `sqlite3`。不需要向量数据库、常驻服务或额外 LLM API key。

```bash
./install.sh
```

安装程序会创建 `.venv`、检测本地 harness、安装 Super-RSI 元 Skill，并为支持日志学习的 Kimi/Codex 安装 SessionEnd 钩子和 macOS launchd 任务。

交给 Agent 安装时，请让它遵循 [QUICKSTART.md 的 Agent 安装流程](QUICKSTART.md#agent-安装流程)：检查本地 CLI 与当前生效的模型/服务配置，用合成日志验证 Kimi、Codex 的评审能力，再自动生成带 `--reviewer` 和 `--fallback-reviewer` 的安装命令。主工具优先沿用用户指定或已有设置；首次安装从探测通过的候选中选择，优先当前 Agent 所属的受支持工具，否则按 Codex、Kimi 排序，其余通过的工具作为备用。仅有一个通过时不配置备用，没有通过时先安装 CLI 和 Skill。

Agent 只提取非敏感配置元信息，认证由各 CLI 自行读取；探测不使用真实任务日志、不写生产学习数据。Skill 安装目标和评审候选分别判断，Claude、OpenCode 当前可以安装 Skill，尚不能加入评审列表。直接运行 `./install.sh` 仍沿用已有设置或各来源原有评审方式；根据探测结果生成参数由安装 Agent 完成。

让 Codex 统一评审 Kimi 和 Codex 的任务日志，可以在安装或更新时指定：

```bash
./install.sh --force --reviewer codex
```

`--reviewer` 可选 `kimi` 或 `codex`，设置保存在 `~/.super-rsi/setup.json`，供定时学习和 SessionEnd 处理使用。重新安装时省略该参数会保留已有选择；没有保存的选择时，继续由各日志来源使用原有评审方式。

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

Codex 新钩子需要用户在 `/hooks` 中检查并信任，安装程序不会绕过这项安全检查。非 macOS 环境可由 agent 使用 systemd user timer 或用户 cron。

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

每条日志先由主评审者处理；CLI 无法启动、退出码非零或超时时，才按顺序切换到备用。JSON 格式、会话身份或证据校验失败不会触发切换。同一批次会跳过已判定不可用的评审者，下一批次重新尝试主评审者。`--timeout-seconds` 是每条日志的总时间预算，在剩余评审者之间分配，不会按评审者数量倍增。

备用评审成功时，该日志只标记一次已评审，记录实际评审者和尝试过程；成功切换本身不计为批次失败。全部不可用时，日志保持待评审，并沿用 1 小时退避后重试。备用配置不代表备用 CLI 当前可用。

预览本轮同步和待评审数量：

```bash
.venv/bin/super-rsi auto --dry-run
```

预览使用临时数据库快照，不推进真实游标、不调用评审者，也不整理 Skill 或发送通知。`backoff` 只计算仍在重试退避中的记录，不包含因为本轮数量限制而延后的记录。

查看真正需要注意的事项：

```bash
.venv/bin/super-rsi next
```

检查接入状态：

```bash
.venv/bin/super-rsi doctor
```

定时任务每 5 分钟检查一次，默认只评审已静默 10 分钟的会话。SessionEnd 钩子会立即后台处理刚结束的会话。重复同步和评审由 SQLite 唯一约束保证幂等，失败评审退避 1 小时。

自动安装默认启用 macOS 系统通知：评审失败、stable Lesson 可生成候选或候选等待评测/批准时主动提醒。相同事项不会重复通知，事项消失后再出现会重新提醒；通知失败不会中断学习。首次使用时需允许系统通知权限。可通过 `./install.sh --no-notify` 关闭。

## 召回经验

在相似任务开始前，agent 执行：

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

检索逻辑复用 super-memory 的英文词干、中文双字和低权重单字匹配，并按字段加权；实现保存在 Super-RSI 项目内，保持离线、零运行时依赖。它不会自动翻译，因此中文查询需要由 Agent 补充英文改写，才能匹配纯英文经验。

将示例中的 project 替换为日志中使用的实际项目标识或完整目录路径；`--capability` 只填写当前可用的能力，可以重复。任务、会话和 harness 也必须使用实际值。

返回结果只包含 Agent 需要的短字段：Lesson ID、规则、scope、状态、匹配分和召回模式。

`match_score` 表示关键词匹配程度，不代表经验的可信度；可信状态由外部证据决定。Agent 仍需检查 `scope.when` 和 `scope.not_when`，判断经验是否适用于当前任务。

- `provisional_hypothesis`：从日志总结出，仍需验证。
- `verified_rule`：已经满足外部证据门控。

提供 `task-id/session-id/harness` 时，系统为最终返回的每条经验写一条 `result=recalled` 的 UsageRecord。一次多查询调用对同一规则只记录一次；没有匹配规则时不写使用记录。省略任务上下文时，`recall` 是纯查询，不写数据。后续评审会验证同 task/session 的实际召回记录，再复制召回时间并追加复用结果。

默认只召回当前 project 和人工公开的 user 级经验。跨项目召回必须显式添加 `--include-other-projects`。

声明性事实、偏好和项目约定由各自的记忆系统负责。例如 super-memory 可以通过自己的 Skill 独立召回；Super-RSI 不调用、包装或转发 super-memory CLI。

## 经验如何成为 stable

事后日志无需 Prediction 就能生成 provisional Lesson，但不能仅凭模型总结成为 stable。

stable 必须同时满足：

1. 至少两个不同 session 的 `tool/test/user` 来源记录支持规则，结果为 `observed` 或 `helped`。
2. 至少一条外部 `helped` 记录关联真实召回，时间满足 `Lesson.created_at ≤ recalled_at ≤ reviewed_at`。
3. 没有未解决的外部 `harmed` 反例。

`observed` 表示这次经历支持规则，不要求原任务成功；同一个 session 的多个日志片段只算一次独立支持。私有规则在其他项目中的历史 `observed` 不参与稳定化。未解决的外部 `harmed` 会使规则进入 `quarantined`，立即退出默认召回；不会与仅仅尚未验证的 provisional 规则混在一起。

`self_assessment` 和 `unknown` 可以保存在使用记录中，但不能支撑 stable。状态由确定性代码自动计算，不需要 `promote`，评审 worker 也不能直接指定 stable。结果摘要与 helped/harmed 判断仍来自 LLM；字段、关联与时序门控不能替代对摘要真实性和因果关系的独立验证。

## 隔离、自动修订与归档

规则状态为 `provisional / stable / quarantined / archived`；默认召回只返回前两类。一次有 `tool/test/user` 结果支持的未解决 `harmed` 会在同一事务中隔离旧规则。停用前已召回的进行中任务仍可补充结果，历史不会覆盖，隔离或归档状态也不会被后来的 helped 自动恢复。

后台 `auto` 每轮最多修订一条符合条件的隔离规则。LLM 读取原规则、scope、支持和反例，返回替代规则、明确无法修复或暂无法判断；沿用已保存的主/备用评审者，总时间预算 60 秒。服务失败、非法建议或暂无法判断时，旧规则保持隔离，间隔一小时重试，最多失败三次后报告人工处理。明确无法修复则归档。每条规则谱系最多自动生成三代替代版，第三代再出现反例则归档，不继续自动生成第四代。

替代规则是新的 Lesson，用 `replaces_lesson_id` 指向旧版，从 provisional 重新开始，旧版归档。它不继承旧版外部证据或 stable 状态，也不会把旧反例批量标记为已解决。相同正文与 scope 的建议不能复活旧规则。公开规则的自动修订版属于触发任务的项目私有范围，不继承公开批准。

最近三个独立 session 的已评审外部结果连续为 `no_effect`，且该窗口内没有 helped 时，规则自动归档。同一 session 不重复累计；未知、自评、仅召回或长期未使用不作为无用证据。归档保留全部数据，只退出召回。

需要主动管理规则时：

```bash
.venv/bin/super-rsi revise lesson_... --data @replacement.json
.venv/bin/super-rsi archive-lesson lesson_... --reason "已不适用"
```

`replacement.json` 包含新的 `statement`、`scope` 和可选 `required_capabilities`；修订公开规则可用 `--project` 指定项目。命令与后台调用同一修订实现，不会直接把替代规则设为 stable。`next` 会报告隔离原因、修订退避/耗尽以及需要人工处理的关联 Skill。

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

评测在隔离临时目录中比较 baseline/candidate，候选侧使用包含脚本、引用和资源的完整包快照，并自动把报告关联到候选。报告记录 `candidate_hash`，关联和发布时核对包哈希；候选修改后需要重新创建并评测。旧报告缺少包哈希时不能授权脚本发布。只有 `IMPROVED` 或 `NO_CHANGE` 允许发布。

发布和回滚会先保存并同步快照，再提交操作意图，最后替换文件并提交元数据。真实写操作会在文件锁内恢复未完成的操作；遇到未知的人工修改时拒绝覆盖。

人工改写并脱敏 stable Lesson 后，可公开为 user 级副本：

```bash
.venv/bin/super-rsi publicize lesson_... --approved-by your-name --data '{
  "statement": "在自动化测试验证中检查测试收集数量",
  "scope": {"when": "项目预期包含测试", "not_when": "项目明确没有测试"}
}'
```

## 从旧版本迁移

0.5.0 的 SQLite 业务表仍只有 `lessons` 和 `usage_records`。打开含 0.3.x 旧 `episodes / recalls / evidence` 表的 `state.db` 时，程序先用 SQLite backup 原子保存同目录的 `state.before-usage.db`，再在事务中合并历史记录并移除旧表。每次实际升级旧结构前会刷新备份；升级后的普通打开不会再次迁移或改写备份。Lesson ID、Skill 引用、时间和已解决反例均保留。

0.4.x 数据库首次打开时先原子备份为 `state.before-lifecycle.db`，再添加替代关系和修订重试字段、隔离已有未解决外部反例。已有 archived 和合法 resolved 记录保留，普通重新打开不重复升级。

从更早的 JSON 目录显式导入：

```bash
.venv/bin/super-rsi --home ~/.super-rsi-v5 migrate --from ~/.super-rsi
```

导入时仅在内存中读取旧 Episode、Prediction 和 Observation，直接生成 Lesson 与 UsageRecord，并保留日志游标和 Skill 元数据。源 JSON 目录保持不变，重复导入幂等；缺少有效召回关联的历史结果保留为空召回时间，不能被当作事前复用证据。

也可迁移回同一个 HOME；旧 JSON 文件不会被自动删除。

## 数据与边界

```text
~/.super-rsi/
  state.db                 # 经验规则、使用历史、日志进度及发布元数据
  state.before-usage.db     # 0.3.x 结构升级前备份
  state.before-lifecycle.db # 0.4.x 生命周期升级前备份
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
- 新的项目私有经验按项目区分身份；既有 Lesson ID 与引用保留，历史跨项目的事后观察不支撑私有经验稳定化。
- 自动学习维护 Lesson 和 UsageRecord、修订与停用规则；不会自动发布修订后的 Skill。
- 跨项目公开、发布、脚本评测、回滚和强制覆盖保留人工边界。
- 自动生成的脚本没有隐式执行权限。

## 验证

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m compileall -q src tests
```

测试覆盖 SQLite 事务与幂等、日志适配、UsageRecord 状态门控、后台自动化、旧 SQLite/JSON 迁移、CLI 端到端、Skill 发布/回滚和隔离评测。
