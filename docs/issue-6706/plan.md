# Plan: Issue #6706 — 卡片节点重派的有界重试

## 现状（读代码后的实证）

- 所有节点派发（issue / PR 订阅 / fallback / vod / 订阅）收敛到唯一漏斗
  `src/domains/runtime/pipeline/event_pipeline.py::_enqueue_pipeline_task`。
- PR 订阅卡片的第二次及之后派发有两条入口：主链路 `run_pipeline`（伪 id
  `#pr_<PR号>_<scene_id>`）与 `_dispatch_pr_subscription_extra` /
  `_dispatch_pr_subscription_redispatch`（重派）。三条路径都落到上面的漏斗。
- 漏斗内没有任何「该卡片该节点已经连败几次」的判定：`event_active_guard` 只在**并发**上
  互斥（同 (repo, issue, agent) 同时只允许一个活跃事件），事件终态后守卫释放，下一次
  同卡片事件照常派发 → 失败即重派，无计数/退避/熔断。
- #6694 已为 autopilot 执行实现「同因计数归一 + 指数退避 + 上限熔断」
  （`scheduler._next_consecutive` / `_compute_backoff_next_run` /
  `_record_failure_state`，常量 60s 基数 / 1800s 封顶 / 阈值 3），但只作用于
  `autopilot_tasks` 的 `(task_id)` 维度，卡片节点派发读不到。

## 方案

### 1. 失败记账内核提取（与 #6694 同源）

新增 `src/domains/runtime/engine/failure_accounting.py`：

- `next_consecutive(prev_error_code, prev_consecutive, error_code) -> int`
- `compute_backoff_seconds(consecutive, base_seconds, cap_seconds) -> int`（`base × 2^(n-1)` 封顶）
- `compute_backoff_until(consecutive, base, cap, now)`（ISO 字符串）
- 默认常量 `DEFAULT_BACKOFF_BASE_SECONDS=60` / `DEFAULT_BACKOFF_CAP_SECONDS=1800`

`scheduler._next_consecutive` / `_compute_backoff_next_run` 改为委托该模块（纯委托，不改
autopilot 行为；#6694 用例保持全绿）。这是「一个实现两处域共用」的唯一做法，避免两套
计数漂移。

### 2. 卡片节点重派策略

新增 `src/domains/runtime/pipeline/card_node_retry.py`：

- **计数来源（单一来源，不加表）**：`events` 表同 `(repo_key, issue_id=卡片, agent_type=节点)`
  的终态行，按 `seq` 倒序扫：遇到非 `failed` 终态即停（成功/取消自然复位），同因
  （`failure_info.error_code` 相同）才连加。扫描窗口上限按上限 N 加若干余量，避免全表扫。
- **自回吐防护**：本策略自己拦下派发时写的事件带专用 `error_code`
  （`CARD_RETRY_BACKOFF` / `CARD_RETRY_CIRCUIT`），计数时显式跳过——否则拦截事件会被当成
  又一次失败，逼着计数自增、把卡片永久锁死。
- **回执行不参与计数**：失败回执/审计事件（`runtime_blocked` / `admin_action`）带着
  `completed` 终态写进同一 (卡片, 节点) 维度，若参与连败链会把链误判成「已复位」让熔断
  永不触发——按事件类型显式跳过且不打断链。
- **异因断链**（Spec「连续 N 次同类失败」）：失败类别变化即从 1 起重算，不把新故障算进
  旧连败链；退避与熔断都读同一条链。
- **判定 `evaluate()`**：
  - `consecutive == 0` → 放行（首派不受任何延迟影响）；
  - `consecutive < limit` 且当前时刻已过 `last_failed_at + backoff(consecutive)` → 放行；
  - 未过退避窗口 → 拒绝派发，`reason=backoff`，带 `retry_after_seconds`；
  - `consecutive >= limit` → 熔断，`reason=circuit`。
- **配置**（环境变量，带默认值）：`GRAPE_CARD_NODE_RETRY_LIMIT`（默认 3）、
  `GRAPE_CARD_NODE_BACKOFF_BASE_SECONDS`（默认 60）、
  `GRAPE_CARD_NODE_BACKOFF_CAP_SECONDS`（默认 1800）。

### 3. 熔断/退避落地（可观测 + 可人工恢复）

在 `_enqueue_pipeline_task` 判定前调用 `evaluate()`：

- 拒绝时把本次事件收口为 `failed`，`failure_info` 带 `error_code` / `consecutive_failures`
  / `limit` / `backoff_until` / `retry_after_seconds`，并写事件侧可见回执
  （`pipeline_failure_notify.record_terminal_receipt`）——卡片状态与熔断原因在事件流可查，
  不再静默排队烧引擎。
- 熔断时对真实卡片（`issue_id` 为非伪 id）额外落 `awaiting_input`
  （`issues_center.declare_issue_awaiting_input`，已有唯一实现）保留人工恢复入口；
  伪卡片无 issue 行，走回执 + 通知。
- **人工恢复不被拦**：手动重派的两条分支都在策略之外——带任务快照的事件走
  `routes/events._redispatch_event → service.enqueue_task`，不经本漏斗；无任务快照的 PR
  订阅伪卡片事件走 `_dispatch_pr_subscription_redispatch`，经漏斗但带 `card_retry_bypass=True`。
  因此熔断后运维仍可手工重派；自动派发（PR 订阅派发、队列补派、接管回收）才受策略约束。
- `failure_info` 的字段集由 `agents.failure_info` 收口重建（自定义键会被丢弃），所以计数/
  退避明细随 whitelisted 的 `recovery` 字段与人类可读 `result` 一起落库。
- 通知恰好一次（同一熔断窗口内不重复 IM 刷屏），复用既有 `notify_repo_group` 通道。

### 4. 成功复位

不需要额外写状态：计数从 `events` 终态行现算，最近一条终态不是 `failed`（或不是同因失败）
即为 0，成功执行天然复位；退避窗口只在前序失败链有效时生效。

## 测试策略（先红后绿）

`tests/runtime/test_issue_6706_card_node_retry.py`，走 sqlite 测试库播种 `events` 行，
断言公开行为（`evaluate()` 结论 + 漏斗拒绝时的收口字段），不测内部细节：

1. 计数累加：同卡片同节点两次同因失败 → `consecutive=2`；中间插入一次成功（`completed`）
   → `consecutive=0`（成功复位）。
2. 退避序列：`consecutive=1/2/3/…` → `60/120/240/…` 封顶 1800；未过窗口 → `allow=False`，
   过了窗口 → `allow=True`。
3. 熔断触发：`consecutive >= limit`（默认 3）→ `circuit=True`；上限可配置（`limit=5` 时
   3 次不熔断、5 次熔断）。
4. 自回吐防护：计数时跳过 `CARD_RETRY_*` 事件。
5. 漏斗集成：熔断状态下 `_enqueue_pipeline_task` 不建任务、事件收口带熔断字段。

## 影响面

| 模块 | 改动 |
|------|------|
| `src/domains/runtime/engine/failure_accounting.py` | 新增（共享内核） |
| `src/domains/runtime/engine/scheduler.py` | 两处函数委托共享内核（行为不变） |
| `src/domains/runtime/pipeline/card_node_retry.py` | 新增（计数/退避/熔断策略） |
| `src/domains/runtime/pipeline/event_pipeline.py` | 派发漏斗接入判定 + 收口 |
| `tests/runtime/test_issue_6706_card_node_retry.py` | 新增用例 |