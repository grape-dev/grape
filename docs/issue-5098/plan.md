# Issue #5098 — 方案与任务拆解

## 方案

0. 派发入口（`event_pipeline.run_pipeline` / `api/a2a_dispatch` / `api/pipeline_executor`）：
   场景池解析为 None 且原始绑定集合仅含瞬时不可达原因时，用原始绑定 id 入队
   （`engine_select.scene_transient_retry_engine_ids`），不立即 `_fail_event`；
   永久错误仍保留 #259 立即失败语义。
1. `engine/service._fail_task_pool_unreachable` 判死前二分：
   - 读任务 `status/errors/queue_parked_until/event_seq`（`_dispatch_retry_state`）；
   - 瞬时桶（offline/stale_heartbeat/backend_degraded）→ 第 attempt 次：写
     `DISPATCH_TRANSIENT_RETRY` 记录 + `queue_parked_until`（`sandbox_queue.park_backoffs()`
     梯度），刷新 900s 硬窗口基线，事件置 pending；
   - 停放窗口内重复扫描直接跳过；attempt 超过上限 → 写
     `DISPATCH_TRANSIENT_RETRY_EXHAUSTED` + 判死 + ERROR 告警；
   - 永久桶（no_tag/scope_mismatch/engine_missing/unclassified）→ 立即判死。
2. `engine/transient_retry`：新增 `dispatch_unreachable`（可重试）与
   `dispatch_unreachable_permanent`，并入 `_RETRYABLE`/`failure_hints`/摘要读取键。
3. `kernel/config`：新增运行期读取的 `dispatch_transient_retry_max()`。
4. `_fail_task_with_reason`/`_sync_event_failed` 支持显式 `failure_info` 与
   `errors_value`，宿出机器可读失败体、保留结构化重试记录。

## 任务拆解

- [x] 原因二分：新增 engine_missing 桶
- [x] 瞬时重试/停放/耗尽告警
- [x] failure_info（error_class/retryable/suggested_action）
- [x] 运行期配置
- [x] 单元测试（分流/停放幂等/耗尽/永久/混合/运行期配置/关闭退化）
- [x] 既有测试适配（瞬时桶默认重试后，验证立即判死文案的用例显式关闭重试）

## 不在范围

- 自动改派到同标签其他健康机；
- 派发选择算法 / health_scorer 阈值；
- 前端重试交互。