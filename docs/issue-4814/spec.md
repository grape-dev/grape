# Spec — Issue #4814 沙箱容量判断前移到认领准入

## Objective
`runtime_type='cloud'` 的引擎在认领池任务前，按 `runtime_info.provider_id` 读取 provider
`max_sandboxes` 与活跃沙箱数（`creating`/`running`）；容量满则本轮不认领（不写 `runtime_id`、
不增 `attempts`），任务保持 `queued` 由池内其它有容量引擎认领。

## Scope
- A（主）认领准入容量闸：`claim()` / `claim_by_tag()` 增加 provider 容量判定，拒绝原因并入
  `_claim_reject_reason` 枚举新增 `sandbox_capacity`，复用 `(runtime, reason)` 每窗口 1 条
  WARNING 限频与 `grape_claim_rejected_total` 计数。
- B（配套）云引擎 `max_concurrent` 由 provider `max_sandboxes` 派生（取 `min(现值, max_sandboxes)`），
  注册路径即收敛 + 探活循环每 10 分钟校正存量行。
- C（配套）`runtime_id>0` 的定向任务：绑定的云引擎容量满且 `queued` 超过阈值（默认 300s）→
  释放回池（清 `runtime_id`、`pool_agent_type` 兜底为 `agent_type`），事件保持 `pending`，不判 failed。
- D（配套）provider 容量可观测：`active / max / at_capacity` 进运营看板与 provider 活跃沙箱接口，
  拒绝次数沿用 `grape_claim_rejected_total{reason="sandbox_capacity"}`。
- 僵尸 `creating` 沙箱 TTL：容量闸直接复用 `runtime.public.cloud_sandboxes_active_count` 的
  活性三态判据（`CLOUD_SANDBOX_ACTIVE_WINDOW_S`，默认 1800s），不复制 SQL、不新增第二套判据。

## Out of Scope
- 不改 #4695 / #4460（throttle 后的错误归类与退避）。
- 执行层 `cloud_worker` 容量预检保留为兜底，逻辑不变。
- 不改非 cloud 引擎认领路径。

## 关键设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 容量判定位置 | 认领准入（`claim` / `claim_by_tag`） | 避免落单后被 throttle 判 failed |
| 计数判据 | 复用 `runtime.public.cloud_sandboxes_active_count` | 与吊销门禁/流控同源，含僵尸 TTL |
| 读取异常 | fail-open 放行且不抛错 | 宁可派出去由执行层兜底，也不卡死整池 |
| 拒绝表达 | 复用 `_claim_reject_reason` + `claim_metrics` | 与既有 claim_metrics / 限频口径一致 |
| `max_concurrent` | `min(现值, max_sandboxes)`，注册收敛 + 10min 校正 | 消除准入 20 vs provider 1 错配 |

## Acceptance Criteria
- [ ] provider max=1 已占一槽 → 第二个池任务 `claim` 返回空、任务 `queued`、`runtime_id=0`、`attempts` 不增。
- [ ] 不出现执行层 `result='throttled'` 的 failed；`claim_metrics` 出现 `sandbox_capacity`。
- [ ] 云引擎 `max_concurrent` 与 provider `max_sandboxes` 一致（≤）。
- [ ] 非 cloud 路径回归不变；provider 缺行/计数异常 fail-open 且不抛错。
- [ ] 僵尸 `creating` 行不永久占满 active 计数（同判据验证）。
- [ ] 新增单测覆盖容量闸 / fail-open / 定向回池 / 拒绝原因限频。
