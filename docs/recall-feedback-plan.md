# Super-RSI 召回与反馈改造方案

基线为 0.7.2，调研日期为 2026-12-17。本文保留原设计。实现已覆盖四个客户端，实际接口见 [README](../README.zh-CN.md#日常任务用-inject)，测试与已知限制见[验证记录](recall-feedback-verification.md)。

## 第一版要交付什么

从 Codex 的一个真实任务开始，能回答三个问题：调用时找到了哪些经验，哪些成功记到了该任务名下，事后评审能否看到原规则并将结果关联到正确的召回。先交付 PR 1–3，再依据数据决定检索优化的优先级。

保留 `Lesson` 和 `UsageRecord`。第一版无需数据库迁移，保留原有 `recall` 命令、项目隔离、能力过滤、稳定化和隔离条件。既往记录不补写，正式库不做批量合并。

### 现场依据

| 已验证的现象 | 对设计的影响 |
| --- | --- |
| 同一次任务的三条召回均没有关联结果 | 不能从经验总数计算任务召回率。分别统计任务、召回记录和有反馈的召回 |
| 同一会话有三个符合时间条件的日志片段。用当前代码重建评审输入，完整规则正文可见数依次为 1、0、0。显式附加三条规则和范围约需 1,839 个字符 | 规则正文单独传入，避免依赖被截断的工具输出。可见性改善尚不能证明发生过复用 |
| 受限工作区内直接打开数据库失败，获得相应访问权限后查询可用。调用现有 `preview_home` 在临时副本查询成功，单次约 153 ms | 优先解决正式写入权限。只读降级可以复用现有快照代码，不能把临时副本上的写入算作成功 |
| 一次中文查询无命中，加英文改写后返回 3 条。相似的会话过滤规则中，存在过滤方向相反的两条 | 先用双语查询。相似度只负责寻找候选，合并要核对方向和范围 |

## PR 1　把规则正文送到评审模型

**修改** [engine.py](../src/super_rsi/engine.py)、[automation.py](../src/super_rsi/automation.py)、[review.py](../src/super_rsi/review.py)、[store.py](../src/super_rsi/store.py)。

1. 保留 `recalls_for_event(event)` 的返回结构和时间筛选。新增 `review_context_for_event(event)`，先调用前者，再按唯一 lesson_id 批量查询正文和 scope。只取已经通过会话、项目、客户端和时间校验的记录。停用前合法召回的规则仍可接收后续结果。
2. 在 `_review_pending` 中把附带规则的召回副本交给评审器。保持 `reviewer(..., recalls=..., timeout=...)` 签名不变。`build_review_prompt` 输出两个独立区块：按 ID 去重的规则字典，以及包含 usage_id、lesson_id、task_id、query、recalled_at 的召回列表。规则和日志都按不可信数据处理。无需复制整条数据库记录或其他项目历史。
3. 正文区块独立于 `render_transcript` 的 24,000 字符限制，完整保留 when 和 not_when。首版给规则与召回列表合计 8,000 字符预算，按召回时间从新到旧装入完整记录，重复规则只占一份正文。装不下的记录跳过，报告 `omitted_recalls` 数量。禁止截掉例外条件后继续评判。正式自动评审提交时校验返回的 recall_id 属于本次实际传入的集合；旧格式省略 ID 时，仅在提供给评审器的匹配项唯一时接受。沿用原有时间和身份校验。
4. 提示词要求先找到具体采用行为，再引用召回以后的结果。只看到检索输出、任务最终成功或后续无关任务时，省略该条 application。确认采用但成效不明时，才允许用有时间戳的采用记录报告 unknown。没有结果不能推断 no_effect。模型不得直接设置状态。
5. 保留现有外部来源、独立会话和反例判定。对于自动评审新提交的外部反馈，要求有效的 evidence_turn、匹配的角色和非空结果文本。保留直接调用 `apply_review` 的兼容路径，外部证据检查不能被省略 ID 绕过。

**验收** 在 [test_review.py](../tests/test_review.py) 和 [test_auto_applications.py](../tests/test_auto_applications.py) 构造三条规则、三段日志，分别让工具输出只剩一条、完全缺失、出现在被截断的中段。三段评审输入都应包含全部三条正文和范围。另测同规则多任务、超预算、冒用未传入 ID、结果早于召回、空工具输出、无复用证据和停用后补评。历史日志回放只比较输入，不将模拟结论写回正式库。

## PR 2　增加任务入口，明确写入结果

**修改** [cli.py](../src/super_rsi/cli.py)、[engine.py](../src/super_rsi/engine.py)、[automation.py](../src/super_rsi/automation.py)、[Codex 适配器](../src/super_rsi/adapters/codex.py)。新增 `src/super_rsi/inject.py` 管理上下文和降级。先在 CLI 创建默认 LearningEngine 之前分派 inject，否则初始化数据库时就可能失败。

```bash
super-rsi inject "修复后台任务" "worker repaired backoff" \
  --task-id verify-worker-recovery --capability test
```

| 参数 | 解析规则 |
| --- | --- |
| 查询 | 接受 1–3 个位置参数，沿用 normalize_queries 和最高分去重。默认最多 3 条 |
| 会话与客户端 | 优先使用明确传入的一对 `--harness` 和 `--session-id`。Codex 可读取本轮已验证存在的 `CODEX_THREAD_ID`。其他客户端先要求显式传入。禁止猜最近活跃的会话 |
| 项目 | 优先使用与当前会话匹配的日志 cwd，可用已采集的同会话元数据或按准确 ID 定位的原生日志。显式 `--project` 与已知 cwd 冲突时报错。无元数据时允许显式项目，否则仅按当前目录只读查询。避免每次扫描所有历史会话 |
| 任务 | Agent 为每个独立任务提供会话内唯一的短 ID，重试沿用。同一会话可以有多个任务。没有可靠任务 ID 时仅查询。先不从查询文本推算 ID，改写查询和重复任务都会造成歧义 |
| 能力 | 只接受实际具备且显式声明的能力。缺省为空集。项目可见性和 required_capabilities 继续由引擎过滤 |

**写入协议**

- 正常路径复用 `LearningEngine.recall` 的排序和状态复核。抽出共用的候选选择与记录函数。旧 `recall` 保持原 JSON 数组和重复调用语义，新入口返回结构化对象。
- 仅对 inject，在现有写事务内按 `harness + project + session_id + task_id + lesson_id` 查询既有 recalled。已存在则返回原 usage_id 和原时间，不覆盖。补充查询仅写新命中的规则。使用已有 usage_session 索引，读写置于同一 BEGIN IMMEDIATE 事务。提交成功后才报告已记录。
- 内部学习、修订和评测进程跳过调用。沿用现有 worker 标记和会话排除规则。没有可信身份时不生成 manual 记录。只读操作不得创建正式库。

示例返回值，ID 和正文为示意。

```json
{
  "mode": "tracked",
  "task_id": "verify-worker-recovery",
  "matched": 1,
  "new_records": 1,
  "existing_records": 0,
  "lessons": [{
    "lesson_id": "lesson_example",
    "usage_id": "usage_example",
    "statement": "检查修复后是否实际处理了任务。",
    "scope": {"when": "验证后台任务恢复", "not_when": "当前没有待处理任务"},
    "status": "provisional",
    "recall_mode": "provisional_hypothesis",
    "match_score": 12
  }]
}
```

| 情况 | 输出和退出码 |
| --- | --- |
| 成功或幂等重试 | tracked，退出 0。无命中返回空列表与零计数，不创建 UsageRecord |
| 会话、项目或任务缺失，或正式目录不可写 | read_only，带 reason，退出 0。绝不返回伪造的 usage_id。支持 `--require-tracking` 让部署验收遇到降级时退出 1 |
| 原库不存在且无法初始化、快照失败、数据库损坏、版本不兼容或身份冲突 | error，退出 2，提供可操作的原因，不能伪装成零命中 |

**权限处理** 在实际执行 inject 的环境运行拟新增的 `doctor --check-recall`。分别检查库是否存在、可否查询、能否开启并回滚写事务。检查结果只代表当前进程。若目录不可写，优先使用客户端已支持的授权机制，仅为实际调用或专用数据目录授权。安装器不自动修改全局权限。遇到明确的只读或打开失败且源库可读，复用 `preview_home` 处理主库与 WAL，在临时库调用不带 task_id 的查询。写入结果不确定时报告错误并以同一任务 ID 重试。禁止忽略活动 WAL、事后补记或把诊断进程的成功当作真实任务成功。

**验收** 在 [test_cli.py](../tests/test_cli.py)、[test_engine.py](../tests/test_engine.py)、[test_automation.py](../tests/test_automation.py) 覆盖真实格式的会话元数据、子目录、会话冲突、双语命中、两次并发重试、同会话不同任务、只读目录、活动 WAL、损坏库、空库和旧命令输出。首次命中三条、重试再命中相同三条，正式记录总数仍为三。只读降级后正式记录增量为零。

## PR 3　让入口在真实工作中被调用，并能检查效果

**接入** 更新 [任务指令](../skills/super-rsi/SKILL.md)、[QUICKSTART.md](../QUICKSTART.zh-CN.md)、[README.md](../README.zh-CN.md)。现有 SessionEnd 和 OpenCode idle 继续负责事后学习。首版通过任务开始指令触发 inject，不依赖尚未验证的客户端事件。

1. 先在 super-rsi 项目试用。为 setup 增加可选 `--install-recall-instructions`，仅在已选 Codex 时向指定 workspace 的 AGENTS.md 写入带起止标记的独立区块。保留其他文本，重复安装无变化，dry-run 展示目标与差异。标记损坏或内容被人工改动时停止覆盖。提供只移除原样区块的卸载方法。默认不写全局指令。
2. 指令要求非平凡任务在首次实质操作前调用一次 inject，传两种关键词和真实任务 ID。查询无结果或降级时继续工作，避免循环重试。实际采用时在正常工作记录中说明采用的判断和后续可验证结果。无需为了获得反馈强行使用任何规则。
3. Claude、Kimi、OpenCode 先用显式上下文入口，逐个验证真实会话 ID 与日志 ID 相同后再自动填充。不得将一个客户端的环境变量套用到另一个客户端。

**指标** 在 `LearningEngine.metrics()` 中新增 `learning.reuse`，原字段保留。第一版只统计现有数据可证明的事实。

| 字段 | 口径 |
| --- | --- |
| tracked_tasks | 对真实 recalled 的客户端、项目、会话、任务四元组去重，排除 manual 占位记录 |
| recalled_records | 上述任务的 recalled 记录数 |
| with_feedback | 至少关联一次合法结果的 recalled 数，按 recall_id 去重，排除公开副本继承的结果，并核对 lesson 和四元组 |
| externally_evaluated | 至少关联一次 tool、test 或 user 给出的 helped、harmed 或 no_effect 的 recalled 数 |
| feedback_coverage | with_feedback / recalled_records。分母为零返回 null。另报无反馈数量，不据此断言评审失败 |

另在试点验收表逐次记录任务数、调用数、命中数、降级原因和实际记账数。现有数据库没有未调用任务和零命中查询的完整分母，暂不在 status 显示任务覆盖率或命中率。需要长期跟踪时再单独设计最小化运行统计，避免保存原始查询和会话内容。

## 第二版　检索和重复经验

**PR 4，检索。** 在 [search.py](../src/super_rsi/search.py) 增加独立的中英短语映射，先覆盖“召回、任务重试、测试收集、会话过滤”等已知场景。原查询优先，扩展词仅作为低权重补充，原文和 scope 不改写，防止影响 lesson_id。依据人工标注的正例和无关查询对比前 3 条结果，分别报告中文、英文和混合查询的命中、误召回。能力名称只规范明确等价的拼写，shell、terminal、execute_code 不直接互认。新经验生成时只声明必要能力，未知历史标签继续严格过滤。

**PR 5，去重。** 新增只读的 `duplicates --project <path>`，按同项目、同可见范围筛选候选，展示正文、方向、适用条件、例外和能力差异。用历史数据构造“同义改写”“相反方向”“例外不同”三类测试。先人工核对，再把最多三条相似规则作为独立参考传给现有评审器。它们不能出现在可反馈的召回列表中。完全相同的规则继续走现有指纹逻辑；语义相似的只给出建议，未经核实不把 observed 计到旧规则。不得自动删除、转移历史反馈或改变稳定状态。

## 发布、验收与回退

每个 PR 都运行现有测试和新增用例。

```bash
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

| 验收阶段 | 操作 | 通过条件 |
| --- | --- | --- |
| 隔离集成测试 | 在临时 home 用会话 A 建立一条有外部依据的规则。会话 B 调用 inject 两次，再用带时间戳的日志和固定评审响应走自动评审 | 只有一条 recalled，一条外部 helped 正确指回它。独立会话满足原条件时变为 stable。把结果时间改到召回前，必须拒绝 |
| 真实试点 | 在正常受限工作环境执行一项确实相关的任务。任务前后比较 status，并在会话结束后核对评审记录 | 有命中时，正式记录与返回的 usage_id 一致。核对会话、项目与时间。若只读降级则记录为接入未通过。真实结果允许无反馈，无需凑出 helped |
| 扩大范围 | 人工跟踪首批 10 个非平凡任务，包含至少一次自然的重复查询或另做受控重试 | 单列未调用、零命中、只读、已记录、已评审及外部结果。每次声明 tracked 的命中均可在正式库核对，重试无重复。人工复核所有外部归因，若有错配即暂停扩大范围 |

回退时移除试点指令区块，恢复原 CLI 与评审代码。第一版不更改表结构，合法新增历史保留。若发现错误反馈已影响状态，暂停相关规则的使用并逐条核查，不能用代码回滚代替证据纠正。试点期间不自动批准或发布 Skill。
