# Spec: Issue #4471 — 88-sandbox 派发→启动长延迟与排队段不可观测

> 开发基线：`dev-zj-sandbox` | 分支：`feat/issue-4471` | 上游 Spec：Issue #4471 评论（Issue Agent，2026-11-26）

## 目标

让「已派发/排队未认领」段在**超时信号、事件时长语义、观测面板**三处同时可见，
消除 66 分钟级长排队「既不判死也无信号」的静默地带；对既有事件给出可复算的
四时刻时间线（派发 / 认领 / 会话建立 / 真正启动）。

## 事故复核（Issue 内已核实）

* t_7d6938974c7a（event seq=114575）创建 09:40:47Z → 启动 10:46:43Z，排队 3955.9s（65.9 分钟），
  执行 911s；事件 `started_at` 与 `created_at` 同源、`duration=911s` —— 排队段在两个时钟上都不存在。
* 同 runtime（17954）后建任务 t_d7e9777960ff 87.8s 完成，随后该引擎连续空闲 3787.8s，排队任务未被认领。
* 900s 硬超时（`_STALE_QUEUED_HARD_THRESHOLD`）与 600s 无会话超时
  （`PENDING_NO_SESSION_TIMEOUT_SECONDS`）均未触发：候选集只覆盖「已认领」路径。

## 范围

### In Scope

1. **时间线派生（无 DDL）**：`queue_timeline.build_timeline` 统一给出
   `enqueued_at / claimed_at / session_created_at / task_started_at / queue_wait_seconds`；
   历史行允许事件侧回退并置 `estimated=True`，`claimed_at` 无专用列时显式 `None`（不伪造）。
2. **超时信号覆盖**：新增 `waiting_claim.sweep_waiting_claim_once`，候选集
   `status IN ('queued','dispatched') AND started_at` 为空：
   - `waiting_claim`（未认领）阈值 900s（`WAITING_CLAIM_TIMEOUT_SECONDS` 可调）；
   - `claimed_no_session`（已认领未建会话）阈值 600s（`WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS`）；
   - 同 `issue_session_id` 兄弟占槽 → `serial_session`，只留痕不告警（#3635 合法形态）；
   - 扫描下限 120s（`WAITING_CLAIM_MIN_AGE_SECONDS`）：刚创建的任务尚在正常派发窗口，
     立即扫描只会产生噪声；2 分钟远小于 900s/600s 真阈值，只收窄每轮候选集，不影响越界判定；
   - **默认只告警不判死**（WARN + 指标 + errors 幂等标记），`WAITING_CLAIM_FAIL_ENABLED=1` 才判死。
3. **事件时长语义**：终态收口时把 `events.started_at` 校正为 `agent_tasks.started_at`
   （与 duration 同源；仅当 started_at 为空/等于 created_at，新数据生效，不回填历史）。
4. **观测接口**：事件详情返回 `queue_timeline` + 平铺的
   `enqueued_at/task_started_at/queue_wait_seconds`；新增
   `GET /api/obs/queue-triage`（repo 可见性同 `/api/obs/overview`），返回等待任务时间线、
   空闲引擎、以及「runtime 空闲 + 任务排队」组合信号。
5. **告警**：新增指标 `grape_task_waiting_claim_total{phase,agent_type,repo_key}` 与种子规则
   `task_waiting_claim`（用户级，1 个任务卡住也告警）。告警聚合与 sweeper **同一判据**：
   基线取 `max(created_at, serial_wait_since)`（回炉/重派/兄弟终态后重新计时）、
   同 `issue_session_id` 兄弟占槽的 `serial_session` 不计、阈值随 sweeper 同源 env
   （`WAITING_CLAIM_TIMEOUT_SECONDS` / `WAITING_CLAIM_NO_SESSION_TIMEOUT_SECONDS`，默认 900s/600s）。

### Out of Scope

- 不修 #3635 判死策略本体（同会话串行槽、判死文案、600s 自动重派）；
- 不修 #4449/#4460/#4443 的沙箱容量/无候选路径；
- 不做历史事件数据回填（只读派生 + 事件侧回退标注 estimated）；
- 不新增 `claimed_at` 列（无迁移方案：读模型用 `created_at/serial_wait_since/started_at`
  与 `task_messages.min(created_at)` 派生）。

## 验收标准

- [x] 单任务四时刻时间线可计算，`queue_wait_seconds` 与 `exec_seconds` 分离，历史行回退标 estimated。
- [x] 已派发未认领 >900s、已认领未建会话 >600s 均产出显式信号（WARN + 指标 + errors 标记，幂等）。
- [x] 同会话串行等待不误报（`waiting_serialized_session=` 留痕）。
- [x] 事件终态后 `started_at` 与 `duration` 同源；详情接口返回排队三项。
- [x] `GET /api/obs/queue-triage` 可查询「等待任务 + 空闲引擎 + waiting_while_idle」。
- [x] 单元测试覆盖时间线、扫描器、阈值与串行分支。

## 待决策清单（Issue #7231 实测定值，已闭环）

> 实测环境：SQLite 单库形态（无独立 DSN），7 轮取 p50/p95。数值由 Issue #7231
> 实现阶段采集；MySQL 独立 DSN 形态的跨主机往返收益由 R1 批量化（往返次数恒定）保证。

- [x] `DEFAULT_SWEEP_LIMIT = 500`（`WAITING_CLAIM_SWEEP_LIMIT` 可覆盖）：SQLite 单轮
  `db_lock` 持有期 p95 实测，候选 200/500/1000 行 ≈76/98/80ms（约 0.06~0.1ms/行）。
  取 500 在 5s 看门狗预算内余量充足，且比 1000 单轮持锁更短。
- [x] queue-triage 分页默认 100 / 上限 500（`waiting_claim.TRIAGE_LIMIT_{DEFAULT,MAX}`，
  路由与原语共用同一控制点）：批量化后（`IN + GROUP BY` 取占槽兄弟/首条消息），
  等待 100/500 行 p95 ≈6/18ms，单请求查询往返恒定 8 次、不随行数线性增长。
- [x] `event_store` `started_at` 校正容差 1.0s：两列写入粒度最坏差（DDL 秒级截断 vs
  ISO 微秒）上界恰为 1s；超过即视为独立记录，不再校正。
- [x] 可见仓库截断上界 200（`waiting_claim.REPO_KEYS_CAP`）：空队列下 repo_keys
  200/500 的 queue-triage p95 ≈13/58ms；取 200 守住面板 p95 预算。截断对调用方
  显式回显（`repo_keys_truncated` / `repo_keys_total`），不做静默漏仓。