# Plan: Issue #4809 实现方案

## 三层防线

### 第 1 层：终态上报可靠性
- `RuntimeClient.complete/fail` 增加**业务回执核验**：只有响应为 2xx 且业务体确认落地
  （`status ∈ {completed, failed, ok}`，或 2xx 空体/204 视为已落地）才返回 ack；否则返回 `None`。
- 补报队列 `WorkerReportQueue` 现有「add → 上报 → ack 才 remove」逻辑不动；回执核验使
  「HTTP 200 但业务未落地」不再误出队。`_report_replay_loop` 已按 10s 周期重放，天然指数退避
  （client `_request` 内 4→8→…→64s 退避）。
- 纯函数 `kernel/sandbox_orphan.terminal_ack_ok()` 承载核验判据，便于行为级单测。

### 第 2 层：回收与上报解耦（cloud_worker，核对既有实现）
`_cloud_execute_task` 的 `finally` **已**按「先 kill sandbox → 上报 killed → 再返回结果供
`_do_report(failed)`」执行（kill 3 次重试、killed 上报内部 retries=2 + 幂等占位），本单
未改动该文件；本单只把终态上报改成回执核验（未确认落地则返回 `None` 保留补报）。
「kill 先于 fail」顺序沿用既有实现，不新增顺序测试（由本单第 3 层 sweeper 对账兜底）。

### 第 3 层：双向对账 sweeper
新增 `kernel/sandbox_orphan.py`（纯判据）+ `engine/sandbox_orphan_sweep.py`（DB/平台动作），
由 `cleanup.sweep_tasks_loop` 每轮调用：
- **A. task 侧 desync**：`grape_t_cloud_sandboxes` 行已进入**异常**终态
  （killed/lost——沙箱确实死了但任务还在跑的真实信号）而 `agent_tasks` 仍
  dispatched/running → 收敛 task 为终态（`task_state_desync`）。queued（#4888
  infra 回队、runtime_id=0 待重新认领）**不触发**；stale（被同 task 新沙箱取代的
  正常态，setup 失败 requeue 复用同一 task_id 重建箱即命中）与 kill_failed（杀箱待
  重试）也不触发，且同 task 存在更新 open 沙箱行时一律豁免——否则会把重试后真实
  在跑的任务误杀（#4371 反向误判；QA 复审 CS3-08）。
  收敛写与任务侧 sweeper 同口径：命中行才计指标，同事务 `release_busy_slot` +
  `note_claim_outcome`，避免引擎离线期间 busy_slots/会话半开占位成僵尸（CS4-21）。
- **B. sandbox 侧孤儿**：台账 live（creating/running）且（task 终态/缺失 + last_refresh 超阈值）
  → 杀平台箱（best-effort，幂等）+ 台账置 killed（归还槽位）+ `orphan_sandbox_running`。
- **#4371 反向风险豁免**：真实在跑任务（task 非终态且 `last_refresh` 仍在窗口内）一律不动；
  task 非终态 + refresh 陈旧不在 B 直接杀，必须先由 task 侧 sweeper 收敛，避免误杀。
- **判死集合与写入集合同源**（REQ-D14）：B/desync 两条判定只取 `DESYNC_TASK_STATES`
  （dispatched/running）；`queued`（#4888 回队待重新认领）与 `pending_self_report`
  （主控重启等 worker 自报，工作区仍在使用）交任务侧收口——调度侧对后者一律不判死，
  超时由 `_sweep_pending_self_report_timeouts` 处理。派生全集 ≠ 判定集合。
- **续租回写活性信号**（REQ-D03）：`CloudSandboxBase.refresh` 每次续租同上报
  `running`，主控 `/sandbox-status` 端点据此推进台账 `last_refresh_at`——该字段此前只在
  创建/状态迁移时写一次，双条件会退化成「执行消息静默」单条件。上报端点带
  `state != 'killed'` 守卫，已被判死的行不会被续租线程复活。上报同带
  `agent_installed=1`：端点无条件覆盖该列，缺省值会每轮把建箱后的安装态抹成 0（CS3-08）。
- kill 失败 → `sandbox_slot_leaked` + 行留 `kill_failed` 下轮重试（不静默放手）；
  `last_error` 追加走应用层读-改-写，SQL 不用 `||`（MySQL 下是逻辑 OR，会把原因写成
  0/1；QA B1）。孤儿窗口/扫描上限/告警窗口收敛为单一来源并 env 可覆盖（QA B2）。
- **状态词表单源**（QA F1 / REQ-D14）：任务态由 `kernel/task_states.py` 派生
  （`TERMINAL_TASK_STATUSES`/`ACTIVE_TASK_STATUSES`，含 `blocked`），沙箱态落
  `kernel/sandbox_states.py` 供 worker 账本 `ledger.py` 与 sweeper 共用——两侧不再各写一份
  字面量集合，任一侧新增状态都同时出现在另一侧。
- **desync 写入边界**（QA F2）：写入 SQL 的状态集合与决策层同一份（`DESYNC_TASK_STATES`
  = dispatched/running）。读快照后任务被 #4888 回队成 queued 时写入命中 0 行，不误杀。
- **执行分段**（QA F3）：读+决策 → **锁外杀箱** → 写入，各段短事务。持锁时长只随
  「本轮条目数 ≤ 扫描上限」的 SQL 次数增长，不随远程杀箱耗时增长（#3726 事故形态）。
- **杀箱前复核续租**（QA CS7-10）：决策与杀箱之间隔着别的箱的远程调用，期间 worker 续租的
  箱子仍是活的。**每个箱 kill 前单独回读** `state` / `last_refresh_at`，与决策快照不一致即
  放弃该箱的杀箱与台账写（续租行计入 `renewed_skipped`）；逐箱复核而非批量预筛，避免结论
  被前面箱的 kill 耗时拖旧。续租放弃是**整项**跳过——同一决策项的任务/事件收敛与台账写
  共用同一复核结论，避免活任务被单侧判 failed（QA F1）。复核本身读不到的**那个箱**本轮
  不动，但不中止整段：已杀成功箱的台账照常落账，避免下轮对已销毁箱重杀伪报泄漏（QA F2）。
- **审计留痕**（QA C3）：`task_state_desync_converged` / `sandbox_orphan_reclaimed` /
  `sandbox_slot_leaked` 三个事件在提交后 best-effort 写 `mgmt.public.log_audit`，detail 含
  task_id、沙箱行 id/sandbox_id、reason、from/to 状态；事件名登记进 `EVENT_TYPES` 白名单
  （未登记的 `log_audit` 直接 return，审计会静默为零）。
- **段级失败可见**（QA CS3-02）：读、任务读、复核、写四段失败各自计入返回值 `failed` 与
  `grape_orphan_sweep_failure_total{segment}`，轮次结果固定落一行日志——「对账连续失效」不再
  与「本轮无孤儿」同形（全零统计）。
- **数值定标**（QA B2）：进入限额/窗口的数字按数值五源闸门登记来源，无测量依据的转
  `<undecided: 需要何种测量>` 并入下文待决策清单。
- **扫描窗口**（QA F4）：live 态（creating/running）与终态（kill_failed/killed/lost）分两条
  查询——live 按 `created_at` 升序（最老孤儿优先，行数受并发箱数约束），终态按
  `last_refresh_at` 时间下界 + 降序（只回看最近进入终态的行）。终态行无删除路径、随任务量
  累积，分窗后不会再占满窗口把最老 open 孤儿挤出去。终态查询直接比较
  `last_refresh_at`（不包裹比较列）并配 `(state, last_refresh_at)` 复合索引
  （迁移 202612160003）：包裹列会让索引失效、下界与排序双双退化成整表扫描（CS4-15）。

### task 侧扫描修正
`sweep_stuck_agent_tasks_once`：`running/dispatched` **有会话**（`runtime_session_id`）且
`started_at` 为空时，idle 分支回退用 `created_at` 计龄（配合 `task_messages` 空闲阈值），
修复「`started_at=null` 恒跳过 → 卡 running 超 1h」；无会话的本机 direct 任务仍保守跳过，
`started_at=null` 的云沙箱卡死由第 3 层沙箱侧双条件对账兜底。

## 可观测
`kernel/sandbox_orphan_metrics.py` 定义 3 个计数器 + install/record（与
`kernel/sandbox_status_metrics.py` 同口径），由 `insight/observability` 启动注册。

## 影响面
- `src/kernel/sandbox_orphan.py`（新）、`src/kernel/sandbox_orphan_metrics.py`（新）、
  `src/kernel/sandbox_states.py`（新，沙箱台账状态单一词表）
- `src/domains/runtime/engine/sandbox_orphan_sweep.py`（新）
- `src/domains/runtime/agents/sandbox/ledger.py`（状态词表改由 kernel 派生）
- `src/domains/runtime/public/__init__.py`（僵尸台账判据的任务终态集合改由 kernel 派生）
- `src/domains/runtime/engine/cleanup.py`（task 计龄回退 + 挂接对账）
- `src/domains/runtime/engine/client.py`（回执核验）
- `src/domains/runtime/agents/sandbox/backends/cloud_base.py`（续租回写台账 last_refresh_at）
- `src/domains/insight/observability/__init__.py`（安装指标）
- `src/domains/mgmt/public/__init__.py`（按 provider_id 取解密 kill 配置，供平台杀箱）
- `tests/runtime/test_issue_4809_*.py`（新）

## 测试 seam
- 纯判据：`sandbox_orphan.sandbox_orphan_reason / terminal_ack_ok`（无 IO）。
- sweeper：注入 `cursor_factory` + `kill_fn` + `commit`（行为级，不连真库/真平台）。
- `_default_kill_fn` 配置链路：mock `sandbox_provider_kill_config`（原始 DB 形状
  `endpoint` + 嵌套 `extra_config`）+ fake adapter 断言 `normalize_db_config` /
  `build_provider` 被复用、Provider 收到 `api_url` + 展平字段，且 kill 返回值被如实采纳。
- client：替换 `_request` / `_request_raw` 断言 ack 与保留语义。
- cleanup：真实 DB 种子断言行有会话但 `started_at=NULL` 时按 `created_at` 计龄回收并释放槽位。

## 待决策清单（数值五源闸门 · INSUFFICIENT DATA TO VERIFY）

以下数值无本项目测量或既有记录支撑，按数值五源闸门以 `<undecided: …>` 占位登记，不冒充已定标：

| 数值 | 位置 | 需要的测量 |
|------|------|-----------|
| `CLOUD_SANDBOX_ORPHAN_MAX_ROWS`（5000） | `sandbox_orphan_sweep._DEFAULT_MAX_ROWS` | 台账行增速、单轮扫描耗时（p95/p99） |
| `DEFAULT_TERMINAL_LOOKBACK_S`（86400） | `kernel/sandbox_orphan.py` | killed/lost 终态行的保留量与归档量、新鲜行入窗延迟 |
| `ORPHAN_WINDOW_MIN_S`（60） | `kernel/sandbox_orphan.py` | 沙箱续租间隔与抖动分布 |
| `TERMINAL_LOOKBACK_MIN_S`（600） | `kernel/sandbox_orphan.py` | 终态行扫描耗时、新鲜行入窗延迟 |

已有来源、不属待决策：孤儿窗口 `DEFAULT_ORPHAN_WINDOW_S`（1800 = 2× 扫描周期 900s，验收标准
「无存活 >30 分钟无进展」）、告警窗口 20m（覆盖 900s 扫描周期）。