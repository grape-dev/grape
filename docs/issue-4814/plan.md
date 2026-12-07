# Plan — Issue #4814

## 改动点
1. `src/domains/runtime/engine/sandbox_capacity.py`（新增）
   - `provider_id_of(runtime_info)`：解析 `agent_runtimes.runtime_info.provider_id`。
   - `claim_capacity_block(runtime_id, runtime_type, runtime_info, active_reader=..., max_reader=...)`：
     纯判定入口，非 cloud / 无 provider 锚 / 配置缺行 / 读取异常 → `(False, "")` fail-open。
   - `provider_active_count` / `provider_max_sandboxes`：默认读 `runtime.public.cloud_sandboxes_active_count`
     与 `mgmt.public.sandbox_provider_max_sandboxes`（惰性 import，可按注入替换便于单测）。
   - `apply_cloud_max_concurrent(cursor, rid, runtime_type, runtime_info)`：B 派生。
   - `reconcile_cloud_max_concurrent()`：存量校正（reap 循环 10min 一次）。
   - 进程内拒绝计数（`note_capacity_rejection` / `recent_rejections`）供看板/排障。
2. `src/domains/runtime/engine/service.py`
   - `_claim_reject_reason(..., sandbox_capacity_full=False)` → `sandbox_capacity`。
   - `_log_claim_reject_throttled`：容量原因单独文案（`sandbox capacity full`）。
   - `_claim_capacity_gate(runtime_id, cursor)`：读引擎 `runtime_type`/`runtime_info` → 判定 → 计数 + 限频日志。
   - `claim()` / `claim_by_tag()`：在引擎并发槽检查后、任务查询前调用；满 → `return None`。
   - `_engine_claimable_now()`：容量满的引擎不算「可接取」（优先级闸不压制低优引擎）。
   - `_release_capacity_pinned_tasks()`：C 定向任务超时回池，由 `reap_stale_runtimes` 每轮调用。
3. `src/kernel/claim_metrics.py`：`reason` 枚举补 `sandbox_capacity`（标签基数仍有限）。
4. `src/domains/runtime/public/__init__.py`：`sandbox_provider_capacity_snapshot(provider_ids=None)`。
5. `src/domains/mgmt/public/__init__.py`：`sandbox_provider_capacity_rows()`（enabled provider 的 max）。
6. `src/domains/runtime/routes/runtime.py`
   - 注册路径云引擎派生 `max_concurrent`（B）。
   - `provider-configs/{pid}/active-sandboxes` 增加 `at_capacity`（D）。
7. `src/domains/insight/routes/dashboard.py`：`runtimes.sandbox_providers` 段（D）。
8. `tests/runtime/test_issue_4814_sandbox_capacity_claim.py`（新增）。

## 失败语义
- 容量读取失败/缺行 → fail-open（放行），`log.warning` 只在异常时打一次，不抛。
- 容量满 → 拒绝认领（`None`），任务行零改动；指标与限频日志落地。

## 验证
`python3 -m pytest tests/runtime/test_issue_4814_sandbox_capacity_claim.py tests/runtime/test_issue_1208_claim_selector.py -q`、
`make lint`、`python3 scripts/check-arch.py`。
