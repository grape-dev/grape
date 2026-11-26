# Issue #4328 需求文档（Spec）

> 来源：Issue #4328（songspace）+ issue agent 深度可开发性分析（评论 203577551，评级 ready）。
> 现网证据：2026-11-25 00:00–01:00 CST，`grape-worker` 4 台主控各 5min 一轮共 48 条
> `Pipeline advance loop failed: invalid literal for int() with base 10: 'IKXR3C'`，
> 同小时 `Pipeline advance loop: advanced=` / `pipeline-advance:` 明细均为 0 条，
> 「任务 completed 但 issue.stage 未前进」的确定性兜底推进 100% 失效。

## 1. 问题陈述

1. **崩溃点**：`src/domains/runtime/engine/pipeline_reconcile.py:183`
   `state = _issue_state(repo_key, int(issue_number))`。第 172 行
   `native_issue_number()` 对 gitee ident（`#IKXR3C`）明确返回 str，第 176 行
   `is_actionable_issue_number()` 已按 #3055 新口径放行，第 183 行又把同一结果塞回
   `int()`，与 `src/kernel/issue_ident.py`「业务代码禁止再自行 `isdigit`/`int(issue_id)`」
   的约定自相矛盾。`_issue_state(repo_key, issue_number: int)` 形参注解同样写死 int。
   取值口径：`native_issue_number()` 的 `str | int` 原样透传即可，**不依赖列亲和**——
   SQLite 侧 `issue_number` 为 INTEGER 亲和（`src/domains/runtime/schema_ddl.py:271-282`
   #3055 B 口径），MySQL 侧由注册迁移 202611172020 MODIFY 成 VARCHAR(191)（即
   `src/kernel/issue_ident.py:29` 所称 TEXT 亲和）；两侧都按参数原值做等值比较，
   ident 文本在 SQLite 动态类型下原样存储，无需也不应强转。
2. **故障域过大**：异常抛至最外层 `src/api/server_tasks.py:599` 的 `except Exception`，
   一次失败即中断整轮；候选按 `completed_at DESC` 排序，窗口内只要有一条字符串 ident 的
   完成任务，其后所有仓库/单号都不再被推进 → 跨仓库连带故障。
3. **同族残留**：`src/domains/runtime/routes/tasks.py:385/392`（`_resolve_issue_task_id`）
   仍有 `int(issue_number)`，第二处位于 `except` 之后，记录告警后仍会外抛 `ValueError`。
4. **缺守卫**：既有守卫 `tests/runtime/test_s76_ident_and_display_closure.py` 覆盖
   routes/tasks.py，但未覆盖 `pipeline_reconcile.py`，且当前因 385/392 残留本就红。

## 2. 期望行为

1. 推进循环对字符串 ident 与数字 ident 同构处理：`native_issue_number()` 产出的
   `str | int` 直接作为 SQL 参数透传，不再出现 `int()` 转换异常。
2. 循环体按任务粒度隔离异常：单条任务异常计入 `errored` 后 `continue`，整轮不中断；
   谓词不满足仍计入 `skipped`（区分「数据跳过」与「执行异常」）。
3. 连续多轮「有异常且零推进」升级为 `log.error`，使可观测面能区分「单条脏数据」与
   「循环整体故障」（当前循环无 dead-letter 队列）。
4. 同族残留一并清理，并加静态守卫（单测扫描源码）禁止新增 `int(issue_number)`。

## 3. 验收标准

- [ ] `pipeline_reconcile.py:183` 无 `int()`，`_issue_state` 形参注解为 `str | int`；
      构造 `issue_id='#IKXR3C'` 候选不再抛 `ValueError`。
- [ ] 循环体按任务粒度 `try/except`：脏 ident 任务抛错 + 正常数字任务，正常任务仍被推进，
      `errored` +1，`scanned=2`，整轮不中断。
- [ ] 用例覆盖「候选含 `issue_id='#IKXR3C'` + 一条正常数字单 → 正常单仍被推进」。
- [ ] 清理 `routes/tasks.py:385/392` 同类残留（含 `except` 之后的外抛路径）。
- [ ] 新增/扩展守卫禁止 `int(issue_number)`（含 `pipeline_reconcile.py`）。
- [ ] 所有现有测试通过。
- [ ] 部署后现网 1h 内 `Pipeline advance loop failed` = 0 且 `advanced ≥ 1`
      （部署窗口由运维观测）；盘点 completed 但 stage 未前进的滞留单。

## 4. 范围外

- 不重构 ident 解析规则本身（#3055 已定口径）。
- 不新增 dead-letter 队列，仅要求可观测面可区分单条脏数据与循环整体故障。
- 不改 `issue` 表 schema（SQLite 侧 `issue_number` 保持 INTEGER 声明、MySQL 侧由注册迁移
  为 VARCHAR(191)；取值口径是原样透传，不依赖列亲和）。
- 不改造 `TaskSelfCompleteBody.issue_number: int` 的外部结论上报入口（该入口模型本身
  为 int，与本次兜底循环崩溃点无关）。