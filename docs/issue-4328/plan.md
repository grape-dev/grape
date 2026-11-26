# Issue #4328 方案设计（Plan）

## 1. 变更概览

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/pipeline_reconcile.py` | 去 `int()`、`_issue_state` 注解 `str \| int`、单任务逻辑抽为 `_advance_task` 并由循环 try/except 隔离、新增 `errored` 计数与连续全错升级 |
| `src/domains/runtime/routes/tasks.py` | `_resolve_issue_task_id` 去 `int(issue_number)`（含 except 之后外抛路径）、注解 `str \| int` |
| `src/api/server_tasks.py` | 推进循环日志补 `errored=` 便于可观测（不改变 `failed` 语义） |
| `src/kernel/org_metrics.py` | `errored` 进 `grape_pipeline_advance_items_total`，轮次结果补 `errored` 分支（PR #2149 复审 Optional） |
| `tests/runtime/test_pipeline_reconcile.py` | 字符串 ident 用例、真表字符串 ident 推进用例、脏单隔离用例、hook 异常隔离用例、`int(issue_number)` 守卫、指标与告警去重用例 |
| `tests/runtime/test_s76_ident_and_display_closure.py` | 守卫文件清单补 `pipeline_reconcile.py` |
| `.github/workflows/lint.yml` | 新增 pytest 步骤执行 `tests/runtime/test_pipeline_reconcile.py`（PR #2149 复审 Required R1） |

## 2. 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| ident 转换 | 保留 int() 加 try / 直接透传 str\|int | 直接透传 | 平台原生 `str \| int` 原样作为 SQL 参数，**不依赖列亲和**：SQLite 列是 INTEGER 亲和（`schema_ddl.py:271-282` #3055 B 口径）、MySQL 列由迁移改成 VARCHAR(191)，两侧都按参数原值等值比较，无需强转；强转即 #4328 崩溃点 |
| 异常隔离粒度 | 整轮 / 单任务 | 单任务 try/except | 单条脏数据不拖垮全局；把循环体抽成 `_advance_task` 后在外层统一兜住 |
| 计数 | 复用 skipped / 新增 errored | 新增 errored | 区分「谓词不满足的数据跳过」与「执行期异常」，便于告警定位 |
| hook 异常归属 | skipped / errored | errored | hook 抛错属执行异常而非候选不合规，语义归 errored；仍记录任务级 warning |
| 全错升级 | 无 / 连续 N 轮 | 连续 3 轮（errored>0 且 advanced=0） | 循环无 dead-letter，用日志级别区分单条脏数据与整体故障 |
| 守卫方式 | lint 插件 / 单测源码扫描 | 单测源码扫描 | 仓库既有 `test_s73`/`test_s76` 即此模式，零新增工具依赖 |

## 3. 实现要点

1. `_reconcile_locked`：
   ```
   stats = {scanned, advanced, skipped, errored, actions}
   for task in _candidate_tasks(limit):
       stats["scanned"] += 1
       try: _advance_task(task, now, cutoff, stats)
       except Exception as e:
           stats["errored"] += 1
           log.warning(f"pipeline-advance: task {id} errored, continue: {type(e).__name__}: {e}")
   _escalate_all_error_rounds(stats)
   ```
2. `_advance_task`：原循环体（缺字段/stage/在途/重试闸 → skipped；hook 异常 → errored；
   成功 a2a/recheck → advanced）。`_issue_state(repo_key, issue_number)` 不再强转。
3. `_escalate_all_error_rounds`：模块级连续计数，`errored>0 and advanced==0` 累加，
   第 3 轮首次 `log.error`，其后每 12 轮（约 1h @5min）重复一次，避免持续脏数据逐轮刷屏；
   其余分支清零。
4. `span.set_attribute` 增加 `errored`。
5. `routes/tasks.py`：`(repo_key, issue_number)` 查询参数与 `ensure_issue_task(repo_key,
   issue_number, ...)` 透传（两处注解均为 `str | int`）；外层 `int(...)` 仅用于任务 id（合法）。
6. `org_metrics.observe_pipeline_advance`：`errored` 计入 items 指标，轮次结果
   `busy > advanced > errored > idle > empty`。

## 4. 测试策略（TDD）

- RED：新用例在未修复代码上按预期红（`_issue_state('#IKXR3C')` 触发 `int()` 崩溃 /
  守卫命中 385/392 与 183）。
- GREEN：
  - `test_string_ident_candidate_skips_without_int_crash`
  - `test_string_ident_real_db_row_advances`（`issue.issue_number` TEXT 列存 `IKXR3C` +
    `agent_tasks.issue_id='#IKXR3C'` → 真表查询命中并 `advanced=1`；恢复 `int()` 即变红）
  - `test_dirty_task_error_isolated_normal_task_still_advances`
  - `test_hook_exception_counted_as_errored_and_round_continues`
  - `test_consecutive_all_error_rounds_escalate_once_per_window`
  - `test_observe_pipeline_advance_counts_errored`
  - `test_no_bare_int_issue_number_cast_in_reconcile_sites`
  - 扩展 `test_s76_no_ident_int_crash_sites` 文件清单含 pipeline_reconcile.py
- 回归：`tests/runtime/test_pipeline_reconcile.py`、`test_s76_*`、`test_s73_*`；
  `test_pipeline_reconcile.py` 已接入 `lint.yml` CI 门禁（s76 待基线阻塞点修复后一并纳入）。

## 5. 风险与缓解

| 风险 | 影响 | 缓解 |
|------|------|------|
| 字符串查询 issue 表命中不到数字单 | High | 参数原样透传、不依赖列亲和；既有 `test_reconcile_reads_real_db_rows` 数字单与新增真表字符串 ident 用例双向覆盖 |
| 异常隔离吞掉真实故障 | Med | `errored` 计数 + 连续 3 轮 `log.error`，单条脏数据可定位 |
| 删除 int() 影响其他调用方 | Low | 仅两处业务残留，附源码守卫防回潮 |
| 现网验证依赖部署窗口 | Med | 验收口径 `failed=0 && advanced≥1` 交运维部署后 1h 观测 |