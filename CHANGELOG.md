# Changelog

## [0.6.0] - 2026-12-11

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

[0.6.0]: https://github.com/chaocai2001/super-rsi/releases/tag/v0.6.0
