# Spec: Issue #4809 — silent timeout 后终态回报丢失 / 僵尸沙箱占槽

## 背景（现状）
88-sandbox（`credential_id=1000677`, `max_sandboxes=1`）上 QA 任务 `t_02b2ad3dc435`
（event seq 129601）在 worker 侧已于 08:58 UTC 以 `silent timeout 1203s` 判失败（exec_error/fail
日志在案），但直至 10:12 UTC（>1h）：
- `GET /api/runtime/tasks/t_02b2ad3dc435/status` 仍 `running`（`started_at=null`）；
- `GET /api/events/detail/129601` 仍 `running`；
- 沙箱 `1a5a9210…` 台账行仍计为 active，占死唯一并发槽，后续 3 个任务全部 `throttle: active=1 max=1` 判 failed。

## 根因（实现侧确认）
1. 终态上报缺「2xx 回执核验」：HTTP 200 但业务体未确认落地时仍被当作 ack，补报队列提前出队 → 静默丢失。
2. 异常收尾分支「回收与上报」耦合时任一失败会拖住另一侧（沙箱已 kill 但 fail 上报丢失 → 台账/任务双错位）。
3. 缺双向对账：task 侧 sweeper 只用 `started_at` 计龄（`started_at=null` 恒跳过），sandbox 侧只按 task 终态判活（task 卡 running → 沙箱永远计活）→ 互相等死。

## 目标
- 终态上报可靠：幂等 + 指数退避重试 + 2xx 回执核验 + 本地待重发队列（未确认落地不出队）。
- 异常收尾顺序解耦：先 kill sandbox + 上报 `sandbox-status(killed)`，再上报任务 failed，二者独立重试。
- 双向对账 sweeper：修复两类孤儿（sandbox 异常终态但 task 非终态；sandbox 台账 live（creating/running）但 task 终态/缺失且 last_activity 超阈值），判终态 + kill sandbox + 归还槽位。状态词表单源：任务态由 `kernel/task_states.py` 派生，沙箱态在 `kernel/sandbox_states.py` 单点定义、worker 账本与 sweeper 共用。
- **主控直连平台杀箱的显式例外（REQ-D12 裁决登记）**：孤儿箱的属主 worker 按定义已失联（对账触发条件即「无人续租/无人上报」），「写操作委托在线 worker」的下发链对孤儿场景无对端可走——sweeper 在主控进程内经 provider 配置直连平台执行 kill 是本设计明示的兜底写路径，不是越权。约束与代价：①仅限已判死的孤儿行（逐箱复核台账最新态后才 kill，活行不动）；②失败不得静默——kill 失败归因进 `sandbox_slot_leaked` 的 reason 标签（`provider_config_error:*` 与平台不可达可分），下轮重试；③走 `mgmt.public.sandbox_provider_kill_config` 公共缝取配置，api_key 仅进程内解密、不落日志。人工强杀端点（`DELETE /cloud-sandboxes/{id}`）为既有同形态先例。
- 可观测：`orphan_sandbox_running` / `task_state_desync` / `sandbox_slot_leaked` 三个计数指标（告警窗口 ≥1.3× sweeper 扫描周期，默认 900s 周期下取 20m；待实测定标）。

## 验收标准
- [ ] 注入 silent timeout：≤5 分钟内 task/event=failed、sandbox=killed、provider active 归零（终态上报重试路径）。
- [ ] `/api/runtime/cloud-sandboxes` 无存活 >30 分钟无进展的 running 行（真实在跑且持续续租者除外）。
- [ ] 同一 provider max=1：僵尸沙箱回收后新任务立即建箱，不再 throttle→failed 级联。
- [ ] 三指标注入后可查；`sandbox_slot_leaked` 在 kill 失败/槽位泄漏时递增。
- [ ] 现有测试全绿；新增测试覆盖回执核验/重试幂等、回收顺序、双向对账（含 #4371 反向风险豁免）。