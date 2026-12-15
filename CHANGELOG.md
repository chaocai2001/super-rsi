# Changelog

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

[0.7.0]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.7.0
[0.6.1]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.6.1
[0.6.0]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.6.0
