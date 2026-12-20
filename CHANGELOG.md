# Changelog

## [Unreleased]

## [0.8.1] - 2026-12-20

### 修复

- OpenCode 识别双引号包裹的多行评审提示、Super-Memory 消化任务和就绪检查，避免后台会话进入学习队列。旧积压在评审前也会复查。
- Codex 沿父会话关系排除内部评审、学习、消化任务及其后代。含有 `subagent_history_start_ordinal` 的日志只收集分支自身的记录。
- 新增与 Super-Memory 的跨项目回归测试，覆盖标题修改、消息追加、同毫秒编辑和工作会话重复入队。

### 验证与升级

macOS 上 329 项测试通过，包含使用模拟模型回复的七轮跨项目联测。现有 0.8.0 数据库无需迁移。建议同时更新到 [Super-Memory v0.2.8](https://github.com/chaocai2001/super-memory/releases/tag/v0.2.8)。

安装包需要 Python 3.11 或更高版本。下载 wheel 和 `SHA256SUMS` 后，可运行 `shasum -a 256 -c SHA256SUMS` 校验。

[完整变更](https://github.com/chaocai2001/super-rsi/compare/v0.8.0...v0.8.1)

## [0.8.0] - 2026-12-17

### 新功能

- Codex、Claude Code、Kimi 和 OpenCode 统一使用 `super-rsi inject`。同一任务重试复用原召回记录和时间。缺少可信上下文或数据库不可写时，已有经验可通过只读快照查询。
- `doctor --check-recall` 检查当前进程的读写能力。`status` 新增 `learning.reuse`，显示已记录任务、召回、反馈覆盖率和外部评价数量。
- 支持有限的中英文短语扩展。`duplicates --project <项目路径>` 列出相似经验供核对，保留原始规则和证据。
- 可用 `setup --install-recall-instructions` 在工作区安装任务开始指令，支持预览和移除。

### 反馈与兼容性

- 评审单独接收规则正文、适用条件和例外，避免工具输出截断。自动评审仅接受本次实际提供的召回。外部反馈必须引用对应类型、带时间且非空的 `evidence_turn`。
- 保留原有 `recall` 接口。0.7.x 用户无需迁移数据库。升级前请保留自行修改的 Skill。客户端未提供会话信息时，传入真实的 `--harness`、`--session-id` 和 `--project`。

### 验证与安装包

- macOS 本地 326 项测试通过。四种客户端均使用合成样本完成了真实模型评审验证，测试结果保存在隔离数据库中。
- `super_rsi-0.8.0-py3-none-any.whl` 适用于 Python 3.11 及以上版本。下载后可用 `shasum -a 256 -c SHA256SUMS` 核验。完整安装脚本见源码包。

## [0.7.2] - 2026-12-16

### 修复

- 同一日志里的多个任务可以分别提交反馈。召回必须匹配原始 Harness、项目、会话和任务，Python 接口省略项目时与 CLI 一样使用 `default`。
- 新日志中的外部观察必须引用带时间的对应类型消息。无法确认的观察保留为 `unknown`，不参与稳定化。
- 日志使用规范化路径，兼容可确认归属的旧游标。OpenCode 数据库读取失败会报告具体错误，其他来源继续处理。
- 锁定的 Skill 拒绝回滚。发布和中断恢复重新检查规则状态，失效时撤销本次安装。`next` 按评测用例重新判断能否批准。

### 验证

- 310 项自动化测试通过。使用合成日志分别调用 Codex、Kimi、Claude Code 和 OpenCode，均完成真实评审、候选经验写入和重复同步验证。
- Codex 在同一会话的两个任务中分别记录 `helped` 和 `harmed`，随后归档原规则并生成 provisional 替代规则。再次运行无重复同步、评审或修订。

### 发布文件

- `super_rsi-0.7.2-py3-none-any.whl` 适用于 Python 3.11 及以上版本，包含 CLI 和元 Skill。
- `SHA256SUMS` 提供安装包的 SHA-256 校验值。完整安装脚本位于源码包中。

### 升级说明

从 0.7.0 或 0.7.1 更新源码后运行 `./install.sh --force`。数据库格式保持不变，既有证据不会自动重评。自定义评审器应在外部观察中提供 `lesson.evidence_turn`，在多任务反馈中为每条 application 提供对应的 `task_id`。

## [0.7.1] - 2026-12-16

### 变更

- 评审与修订统一采用每个 Harness 最多三次尝试、5/15 分钟递增退避和第三次失败后立即切换；无效 worker JSON 使用相同策略，退出码为 0 的结构化错误不再绕过备用 Harness。
- 取消评审失败和修订失败的一小时冷却，下一轮直接重试首选 Harness；保留旧数据库字段兼容历史记录，但不再用于调度。修订次数与自动替代代数上限保持不变。

### 修复

- wheel 现在包含元 Skill。首次安装和强制升级共用分阶段复制流程，源文件缺失、复制失败或目标冲突时能保留旧版本。
- 持续失败的日志会回到队列等待下一轮，后续日志可以继续评审。启用通知后，评审失败会触发提醒。无效的退避配置不会消耗规则修订次数。
- Codex 可以识别超过 64 KiB 的会话元数据。JSONL 消息中的 Unicode 行分隔符会完整保留。遇到截断日志时，同步会报告文件路径并继续处理其他会话，原日志恢复后从保存的位置续读。
- 四种评测器识别结构化服务错误，即使进程以零退出也将对应结果记为 unknown。没有可比结果时，评测返回 UNVERIFIABLE。已有评测报告可重新运行以应用新的判定。
- 多个进程首次打开 SQLite 时会在写锁冲突后重试。模拟故障的自动化测试使用零等待，消除了默认测试命令中的 20 分钟等待。

### 验证

- 298 项测试通过，覆盖重试预算、队列轮转、安装失败保护、日志截断、结构化错误和 SQLite 并发首启。另在干净虚拟环境中验证了 wheel 首次安装和强制升级。
- 本地重新安装后四套 Skill 与源码一致，doctor 全部通过；真实 `review_with_failover` 子进程实证零退出结构化错误依次进入 300 秒、900 秒退避，第三次失败后立即切换备用并成功。

### 发布文件

- `super_rsi-0.7.1-py3-none-any.whl`：Python 3.11+ 的 CLI 安装包。
- `SHA256SUMS`：安装包的 SHA-256 校验值。
- 完整安装脚本和元 Skill 位于该标签的源码包中。

### 升级说明

从 0.7.0 更新源码并运行 `./install.sh --force`，沿用现有 `state.db`、评审顺序和历史记录，不需要数据库迁移。

## [0.7.0] - 2026-12-15

### 新增

- Claude Code 与 OpenCode 支持完整日志学习、评审及备用评审、SessionEnd/session.idle 自动触发、定时学习、修订和评测流程。
- Claude Code 适配项目 JSONL 增量日志；OpenCode 适配当前及旧版 SQLite 存储和旧版 JSON 存储，并按 turn 内容生成增量。
- 新增 `--claude-home`、`--opencode-data` 以及 `CLAUDE_BIN`、`OPENCODE_BIN` 配置入口；四种 harness 均可作为 `--source`、`--reviewer` 和 `--fallback-reviewer`。
- OpenCode 安装独立的 `session.idle` 插件，保留其他配置和插件；内部 worker 与 super-memory 派生会话继续排除。

### 修复

- 指定工作区同时过滤已同步积压；召回与结果按日志时间验证，事后召回不能形成事前使用证据。
- 回滚恢复被还原版本的规则引用并拒绝重新启用失效规则；公开副本保留继承证据，未知反馈不再造成错误降级。
- 评测只比较双方均有确定结果的用例，无有效配对时返回 UNVERIFIABLE；同一 harness 的多个导出目的地分别管理和停用。
- Claude 前置空元数据不再遮蔽项目路径；OpenCode 纯改名不重放证据，工具错误文本保留，SQLite/JSON 迁移去重，普通会话改名不触发内部会话误判。
- OpenCode 待评审状态只检查目标会话及父会话，避免全库重复扫描；插件冲突在写入前检查，launchd 保存评审器路径，doctor 使用显式日志目录。

### 验证

- 287 项测试通过，覆盖四种日志适配器、时间证据、工作区隔离、回滚恢复、配对评测、公开证据和多个导出副本。
- 15 项审查问题均通过独立合成场景复验；四种 harness 的重复运行均不再次调用评审器，内部会话及旧内部积压的评审调用均为零。
- 重新安装后四种 Skill 与源码一致，launchd RunAtLoad 实跑退出码为零；Claude/OpenCode 日志完成真实后台学习，数据库完整性检查通过。

### 发布文件

- `super_rsi-0.7.0-py3-none-any.whl`：Python 3.11+ 的 CLI 安装包。
- `SHA256SUMS`：安装包的 SHA-256 校验值。
- 完整安装脚本和元 Skill 位于该标签的源码包中。

### 升级说明

从 0.6.1 更新源码并运行 `./install.sh --force`，继续使用原有 `state.db`、评审顺序和历史记录，不需要数据库迁移。自动安装会检测四种 harness，并为新来源安装钩子或插件。

## [0.6.1] - 2026-12-15

修复内部学习会话反复进入经验提取的问题，保留普通任务日志的处理和既有经验历史。

### 修复

- 首条任务消息检测跳过 Codex 的 AGENTS.md 上下文包装，未完成的任务消息暂缓收集。
- 保留内部评审、修订前缀，增加专用学习会话的 `super-rsi learning` 前缀，避免误排除普通命令讨论。
- 评审前复查旧积压的会话身份，跳过内部片段并保留普通会话的后续增量处理。
- 内部评审、修订进程传递运行标记，阻止 SessionEnd 和嵌套 auto 再次触发学习。
- 无专用前缀但实际通过终端工具执行 auto 的会话也退出学习；复查所有待处理片段，并在工具文本截断前保存执行标记。
- 区分真正的入口调用与讨论、打印、脚本示例、未调用函数及无关工具，支持直接命令、Python 模块和 Codex 终端包装调用。
- 排除 [super-memory](https://github.com/chaocai2001/super-memory) 蒸馏会话及可确认来源的 Codex 派生会话，兼容历史中文提示，并在旧积压评审前复查。

### 验证

- 250 项测试通过，覆盖包装与截断消息、命令执行识别、普通讨论、已存游标、旧积压、派生会话和内部钩子。
- 重装后使用 10 个真实 [super-memory](https://github.com/chaocai2001/super-memory) Kimi 会话日志在独立验证状态中重放，10 条待处理记录全部跳过，未触发评审或新增 Lesson/UsageRecord；重复运行没有新增处理。
- 普通命令讨论的对照会话由真实 Codex 成功评审，确认正常学习路径仍可使用。

### 升级说明

从 0.6.0 更新源码并运行 `./install.sh --force`，继续使用原有 `state.db`。本版本不增加数据库迁移或持久会话黑名单；已生成的经验和使用记录保留。CLI wheel 与校验文件见本版本 Release，完整安装脚本和元 Skill 在标签源码包中。

## [0.6.0] - 2026-12-12

### 破坏性变更

- 数据库只接受当前格式（`PRAGMA user_version = 1`）；移除旧 JSON、旧 SQLite 的导入和自动升级代码。
- 移除 `migrate` 和 `restore` 命令。已有安装需在升级前离线整理数据；新安装可使用空数据目录。
- 候选必须包含实际完整包及绑定 hash；发布恢复必须具备完整的 before/after 快照，不再从旧元数据补建文件。
- `run_auto` 的 Python 接口统一为 `run_auto(root, adapters, workspace, ...)`。

### 改进

- 统一自动学习与无副作用预览入口，CLI 不再调用私有执行函数。
- 纯查询召回不申请写锁；记录召回时，在事务内重新确认规则仍然有效。
- 每批开始恢复未完成的 Skill 停用；评审和修订按本次失效规则定向检查关联 Skill。
- 修订选择使用定向 SQL，避免反复读取全部 Lesson。
- worker 检测流式读取首条用户消息，减少历史日志的重复完整解析。
- 补充 Lesson、UsageRecord 和 Skill 生命周期说明。

### 移除

- 未接入实际使用观测的 Skill 时间淘汰，以及 `record_use`、`curate` 和相关字段。
- 旧 Lesson ID 复用、metadata-only 候选重建、旧发布快照补写和旧评测兼容分支。
- 仅服务于旧数据导入的批量写入接口及测试包装。

### 修复

- 修复新数据库并发初始化时误报不支持数据格式的问题。
- 保留进行中召回的结果、手工修改保护、locked/pinned、发布恢复与回滚。

### 验证

- 219 项单元测试通过，覆盖事务、召回、定向停用、严格包格式和真实子进程崩溃恢复。
- 发布 wheel 已核查，不包含旧迁移模块。
- 本机数据迁移的完整记录比较、数据库完整性及外键检查通过。

### 发布文件

- `super_rsi-0.6.0-py3-none-any.whl`：Python 3.11+ 的 CLI 安装包。
- `SHA256SUMS`：安装包的 SHA-256 校验值。
- 完整安装脚本和元 Skill 位于该标签的源码包中。

### 升级说明

旧版本数据不能直接交给 0.6.0 打开。已有安装应先停用后台学习并备份，在离线整理和完整性检查通过后再切换；也可以使用新的空数据目录。运行时不分发历史转换工具。

[0.8.1]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.8.1
[0.8.0]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.8.0
[0.7.2]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.7.2
[0.7.1]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.7.1
[0.7.0]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.7.0
[0.6.1]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.6.1
[0.6.0]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.6.0
