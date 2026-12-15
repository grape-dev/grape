# Issue #5098 —（实现说明）派发/认领期绑定引擎全不可达的可重试收敛

## 1. 需求（来源：Issue #5098 Spec 评论 207893191）

场景节点硬绑单台引擎时，该引擎在派发/认领期探活失败即整链判死（现场 46.2s
failed，同期池内 150 台 opencode 有 115 台 health≥80）。要求区分：

- 瞬时不可达（offline / stale_heartbeat / backend_degraded）→ 返回可重试错误、
  事件保持 pending、按退避梯度重试，耗尽才判死 + 告警；
- 永久错误（no_tag / scope_mismatch / engine_missing）→ 立即失败并给可操作文案。

范围边界：不做自动改派到同标签其他健康机；错误文案平台编号统一写作 `grape#253`。

## 2. 实现

| 行为 | 实现 |
|---|---|
| 派发入口不立即判死 | `event_pipeline.run_pipeline` / `api/a2a_dispatch` / `api/pipeline_executor` 在场景池为 None 时调 `engine_select.scene_transient_retry_engine_ids`：仅瞬时原因 → 用原始绑定 id 入队（事件不 failed），永久错误保持 #259 立即失败 |
| 原因二分 | `engine/service._classify_pool_unreachable_reasons` 新增 `engine_missing` 桶（引擎行缺失为永久错误；事实探测异常仍归 offline 以防 DB 抖动误杀）；`_fail_task_pool_unreachable` 按「任一瞬时桶即重试」判据分流 |
| 瞬时 → 回队列 + 退避 | `_handle_dispatch_transient_unreachable`：attempt/max/next_retry_at（`errors` 的 `DISPATCH_TRANSIENT_RETRY` 记录）+ `queue_parked_until` 停放，复用 `sandbox_queue.park_backoffs()` 梯度（默认 60/300/900s）；停放窗口内不重复消耗 attempt；事件保持 pending |
| 耗尽判死 + 告警 | `DISPATCH_TRANSIENT_RETRY_EXHAUSTED` 结构化记录 + `[DISPATCH_TRANSIENT_RETRY]` ERROR 日志；`failure_info` 含 `error_class=dispatch_unreachable` / `retryable=true` / `suggested_action=redispatch` |
| 永久错误 | `failure_info.error_class=dispatch_unreachable_permanent`、`retryable=false`、`suggested_action=manual_intervention`，文案逐引擎列桶 |
| 运行期配置 | `config.dispatch_transient_retry_max()` 每次判定读 `GRAPE_DISPATCH_TRANSIENT_RETRY_MAX`（默认 3，0=关闭），不在 import 期固化 |
| 分类接线 | `transient_retry` 新增 `dispatch_unreachable`（可重试）/`dispatch_unreachable_permanent`，并入 `_RETRYABLE` 与 `failure_hints`；摘要读取键新增 `DISPATCH_TRANSIENT_RETRY_EXHAUSTED` |
| 文案 | `Issue #253` → `grape#253` |

## 3. 兼容/降级

- `queue_parked_until` 由既有迁移 `202612020003` 提供；旧库/精简测试 schema 缺列时
  退化为「仅记 attempt、下轮直接重试」，不改 schema。
- 重试关闭（`GRAPE_DISPATCH_TRANSIENT_RETRY_MAX=0`）退化为旧「立即判死」行为，
  但失败体仍带可重试建议。

## 4. 验收对照

- [x] 瞬时不可达 → 不立即 failed；回队列停放，事件 pending，errors 含 attempt/max/next_retry_at
- [x] 达上限 → 判死，failure_info 含 error_class/retryable/suggested_action
- [x] 永久错误 → 立即 failed + 逐引擎原因码 + `grape#253`
- [x] 混合原因：任一瞬时原因即可重试
- [x] `GRAPE_DISPATCH_TRANSIENT_RETRY_MAX` 运行期生效
- [x] `tests/runtime/test_issue_5098_dispatch_transient_retry.py`