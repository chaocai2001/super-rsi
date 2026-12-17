# Super-RSI 快速入门

[English](QUICKSTART.md) | **简体中文**

Super-RSI 0.8.0 从真实任务日志学习可复用经验。日常使用只需要“召回经验、正常执行、自动学习”，不需要手工编写预测或观察 JSON。

## 让 Agent 安装

把下面这段话发给具备终端能力的个人 agent：

```text
请安装并启用当前 Super-RSI 项目。
先阅读 QUICKSTART.zh-CN.md 和 install.sh，按下面的 Agent 安装流程检查 Python、本地 harness 和实际生效的 LLM 配置。
用合成日志验证候选评审工具，自动选择主评审者和备用顺序，生成带 --reviewer / --fallback-reviewer 的安装命令。
优先保留我指定或已有的评审选择，说明探测结果及命令后执行安装；缺少必要配置时再询问。
安装元 Skill、SessionEnd 钩子或 OpenCode session.idle 插件和定时学习，保留我的本地修改，不展示或复制凭证，不使用 sudo，不擅自强制覆盖已有文件。
安装后运行项目测试并验证实际接入。Codex 新钩子需要我在 /hooks 中检查并信任，不要绕过。
```

### Agent 安装流程

1. **发现工具和配置**：检查 Python 3.11+、本地 CLI，以及各 harness 的实际配置目录；考虑环境变量指定的目录和配置选择。区分“目录存在”“CLI 可运行”“LLM 已配置”和“评审探测通过”。可为检测到的 Kimi、Codex、Claude、OpenCode 安装 Skill、读取日志并配置评审；四个来源均可作为评审候选。
2. **只提取非敏感元信息**：读取当前生效的模型、提供商、服务地址和 CLI 路径。使用本地解析器只输出这些字段，不将配置全文、密钥、令牌、认证文件或环境变量值放入对话。认证交给各 CLI 自行读取，保持原有 LLM 配置。
3. **探测实际评审能力**：每个候选用一份明确标记的合成日志做一次限时 JSON 评审，建议最多 60 秒；复用 `src/super_rsi/review.py` 的评审协议，在临时数据库中应用结果，验证返回字段、会话标识、Lesson/UsageRecord 写入和已评审标记。探测不读取真实任务日志、不写入生产 `state.db`。`doctor` 的程序和目录检查不能代替这一步；失败候选列出原因，不反复重试。
4. **确定顺序**：用户明确指定的选择优先，其次保留已有 `setup.json` 中的主/备用设置，并报告其中的探测失败。首次安装没有指定选择时，只从探测通过的候选中选择：当前安装 Agent 所属的 harness 若支持且通过则优先，否则按 Codex、Kimi、Claude、OpenCode 顺序选择；其余通过的候选按该顺序加入备用。仅一个通过时不配置备用；没有通过时，安装 CLI 和 Skill（`--no-auto` 配合检测到的 `--harness`），说明尚缺少可用评审服务。
5. **生成并执行命令**：根据前面的发现生成实际安装命令，主评审者使用 `--reviewer`，每个备用使用一个 `--fallback-reviewer`。检测到的 Skill 目标可分别传入 `--harness`。已有选择需要保留时省略相应评审参数；只有用户明确要求关闭备用时才使用 `--no-failover`。更新已有安装前检查目标文件，用户已授权替换时才加入 `--force`。
6. **核对安装结果**：验证 Skill、钩子、定时任务，以及 `setup.json` 中实际保存的评审顺序。需要进一步验证时继续使用合成日志，并区分“安装完成”和“LLM 评审已验证”。

例如，首次安装发现 Codex 和 Kimi 都能评审，选择 Codex 优先时，Agent 可自动生成：

```bash
./install.sh --reviewer codex --fallback-reviewer kimi
```

具体参数来自当前机器的探测结果。配置只保存 harness 名称及顺序，各 CLI 继续使用自己的模型和认证配置。

如果手动安装、不需要 Agent 选择评审顺序，可以运行：

```bash
./install.sh
```

如果希望统一由 Codex 学习四种 harness 的任务日志，在安装或更新时运行：

```bash
./install.sh --force --reviewer codex
```

选择会保存下来，后续定时学习和会话结束时优先使用 Codex 评审。重新安装时不指定 `--reviewer` 会保留已有选择；未设置时沿用各日志来源原有的评审方式。

希望 Codex 不可用时尝试 Kimi，可以同时保存备用选择：

```bash
./install.sh --force --reviewer codex --fallback-reviewer kimi
```

`--fallback-reviewer` 可以重复，系统按配置顺序去重后尝试；省略时保留已有设置，默认不启用备用评审。调用沿用各本地 CLI 的模型和凭证配置，不保证备用 CLI 当前可用。

只创建 `.venv` 和安装 CLI：

```bash
./install.sh --no-auto
```

## 正常使用

安装后新开 harness 会话，正常交代任务即可。对于复杂任务，agent 会召回相关经验。

内部评审、修订及 [super-memory](https://github.com/chaocai2001/super-memory) 蒸馏会话会自动排除。专用学习调度会话的首条任务消息应以 `super-rsi learning` 加空白开头；实际通过终端工具执行 `super-rsi auto` 的会话也会被排除。普通讨论、引用或打印命令仍正常处理。无法静态识别的动态调用请保留专用前缀。

四个客户端都可以用 `super-rsi inject` 在任务前查询。指定当前客户端，使用独立的任务 ID。下例选择 Kimi。

```bash
super-rsi doctor --check-recall
super-rsi inject "测试收集" "test collection" --harness kimi --task-id check-suite-01 --capability test
super-rsi status
```

确认返回 `tracked`，重试同一任务时检查 `new_records` 是否为零。若返回 `read_only`，查看 `reason`。客户端未提供会话信息时，传入真实 `--session-id` 与 `--project`。参见[四个客户端的任务接入及只读诊断](README.zh-CN.md#日常任务用-inject)。

召回时，Agent 应一次提供 2–3 个中英文或同义改写，并填写实际项目、当前可用能力和任务上下文。例如，“验证后台任务修复”可以配合英文 `worker repaired backoff` 查询。检索离线运行，仅扩展少量双语短语。匹配分只表示关键词相关程度，Agent 还需要检查经验的适用范围。

会话结束或空闲后，系统从日志生成 provisional Lesson。程序只持久化规则（Lesson）和使用历史（UsageRecord）两类业务对象：召回时为选中的每条规则记录一次 recalled，后续真实结果另追加 helped/harmed 等记录，满足证据条件后自动成为 stable。没有匹配规则的召回不写使用记录。

有外部结果支持的反例会让旧规则进入 quarantined，停止召回。后台会自动尝试修订，替代规则重新从 provisional 开始，旧版与反例保留；无效建议不能清除旧反例。每轮最多修订一条，所有尝试共享 60 秒执行预算；每个评审者最多尝试三次，按 5/15 分钟递增退避后切换，失败不设置冷却。最多失败三次，每条谱系最多三代自动修订。明确无法修复或连续三个独立 session 均无帮助的规则会归档。

关联的已发布 Skill 也会停用：程序管理且哈希未改变的副本先备份再退出加载；锁定、pinned 或手工改动的副本保留并报告。替代规则重新成为 stable 后，发布新 Skill 仍需你批准。

主动修订或停用可交给 Agent 执行 `revise <lesson_id> --data @replacement.json` 或 `archive-lesson <lesson_id>`；需要处理的隔离规则、失败和保护副本会出现在 `next` 中。


需要立即学习，并仅在这一次使用 Codex 评审，可以运行 `.venv/bin/super-rsi auto --reviewer codex`。它不会更改保存的选择；`--source` 用来选择日志来源，而不是评审者。更换评审者后，使用记录仍保留原始日志的来源、项目和会话。

本次运行可用 `--fallback-reviewer kimi` 指定备用，或用 `.venv/bin/super-rsi auto --no-failover` 关闭切换，两种选项不能同时使用。CLI 无法启动、退出码非零、超时或返回无效 JSON 时，每个评审者最多尝试三次，第一次、第二次失败后分别等待 5 分钟、15 分钟，第三次失败后立即切换；会话身份或证据校验失败仍直接报告。每条日志的所有尝试共享总执行预算，退避等待不计入其中。成功切换只记录一次评审；全部不可用时保留待处理日志，下一轮直接重试且不设置冷却。可用 `SUPER_RSI_RETRY_BACKOFF_SECONDS=300,900` 调整退避。

macOS 自动安装默认开启系统通知，只在出现评审失败、可生成候选的 stable Lesson 或待处理候选时提醒，并对相同事项去重。安装时添加 `--no-notify` 可关闭。

## 将学习的经验变成 Skill

你不需要记命令，也不需要理解 Lesson ID 或 Revision ID。经验经过足够多的真实任务验证后，Super-RSI 会提示你“这条经验可以整理成 Skill”。是否发布完全由你决定，不发布也不会影响继续学习和使用经验。

直接用自然语言告诉 Agent 即可：

1. **看看有什么可以发布**

   > 有哪些经验可以做成 Skill？

   Agent 会找出已经验证成熟的经验，并用通俗语言说明它们能做什么。

2. **先做一个草稿，不要立即启用**

   > 把这条经验做成 Skill 草稿，先不要发布。

   Agent 会整理规则、适用场景和验证方法，再请你检查。此时草稿不会影响 Agent 的行为。

3. **确认内容后再批准**

   > 我检查过了，批准发布这个草稿，并安装到 Kimi。

   你也可以把“批准发布”和“安装到 Kimi”分成两步。除了 Kimi，还可以让 Agent 安装到 Codex、Claude 或 OpenCode。

如果草稿包含可执行脚本，Agent 会先说明需要在隔离环境中做效果评测，并征得你的同意，不会直接运行。

发现发布后的 Skill 不合适时，可以说：

> 把这个 Skill 回滚到发布前，并更新已经安装的版本。

Agent 会再次向你确认，然后执行回滚。需要命令行操作时，可查看 `README.zh-CN.md` 的“可选：发布 Skill”一节。

## 支持范围

- **Kimi Code、Codex、Claude Code、OpenCode**：元 Skill、日志读取、后台评审、故障切换、定时学习、自动修订、评测和 Skill 导出。
- Kimi、Codex、Claude Code 使用 SessionEnd 钩子；OpenCode 使用 `session.idle` 插件。OpenCode 支持当前 `session_v2/session_message/session_part` SQLite 表，以及旧版 SQLite 和 JSON 存储。

自动完成：日志同步、评审、经验生成、使用历史、状态计算、错误规则隔离、有限自动修订、无用规则归档和关联受管理 Skill 停用。

0.8.0 沿用 0.6.0 的 SQLite 格式，不提供更旧版本的导入或自动升级。从 0.7.x 更新源码后运行 `./install.sh --force` 即可升级，现有数据库、评审顺序和历史记录继续使用。更旧格式的既有数据需先离线整理，也可使用新的空数据目录。Skill 不因发布时间或未记录使用的天数自动淘汰，关联规则失效时按保护条件停用。

需要人工：跨项目召回、脱敏公开、Skill 发布、脚本评测、回滚、强制覆盖和锁定。
