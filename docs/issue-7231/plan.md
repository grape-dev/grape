# Plan: Issue #7231

## 方案

### R1 批量化（`src/domains/runtime/public/__init__.py`、`waiting_claim.py`）

- 新增 `waiting_claim.serial_holders(cursor, task_ids)`：一次 `IN` 取任务会话标识、
  一次 `IN` 取同会话 dispatched/running 兄弟，内存按 `issue_session_id`（优先）/
  `agent_session_id`（回退）归并，语义与 `_session_serial_holder` 一致（最老兄弟、
  排除自身、查询异常返回 `None` 整体 fail-closed）。
- `queue_triage` 拆为取数（`_triage_fetch_waiting`）、判定（`_triage_build_waiting`，
  批量取兄弟 + `_triage_first_messages_at`）、聚合（`_triage_idle_runtimes`）三层。
- `alerts_task_waiting_claim` 先取候选行再批量取兄弟，替换逐行 `serial_holder`。

### R2 列探测收敛 + fail-closed

- `waiting_claim._has_column`、`queue_triage`/`alerts` 的本地探测统一委托
  `runtime.public._table_has_column`（`SELECT * ... LIMIT 0` 读描述符，后端无关，
  不触发缺列错误）。waiting_claim 以函数内 import 避免 engine→public 顶层环。
- `_converge_waiting_task` 读失败记日志并放弃本轮，不写空默认终态。

### R3 实测定值

- 用一次性脚本（不进仓）在 SQLite 单库构造候选行，测单轮扫描 db_lock 持锁分布
  与 queue-triage 延迟；据结果定值并回填 `docs/issue-4471/spec.md`。

### 维护性拆层

- `sweep_waiting_claim_once` 循环体抽 `_process_one_waiting_task`，卫语句单层返回。

## 风险

- 批量归并语义偏差 → 以 `serial_holders` 与逐行 `serial_holder` 对照用例钉住。
- fail-closed 使读失败任务停摆一轮 → 仅放弃本轮，下轮重试，并留 WARN 日志。
- 实测环境与生产形态差异 → 标注实测形态（SQLite 单库），数值附于代码与文档。