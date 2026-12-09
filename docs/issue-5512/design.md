# Issue #5512 — 场景绑定引擎失效：unbound 显式化 / 快速失败 / 自动降级 / 巡检

## 背景
场景 c3c8f20b（PR 订阅 QA）绑定的 3 个 `engine_runtime_uid` 全部解析不到在线实例，
`GET /scenes/{id}/engine-status` 返回 `engines=[]` 却 `all_offline=false`（三态矛盾），
任务空等 900s 硬窗口、1 小时 6 次 failed + 3 次 pending，而池内引擎实际空闲。

## 方案
1. **unbound 显式化（读路径）**：`mgmt/routes/scenes.py::_scene_engine_status`
   - `runtime_ids_by_engine_uids` 对缺失 uid 以 `0` 占位，先剔除 0 再逐引擎取健康条目；
   - 声明数 > 0 且可解析实例数为 0（`classify_binding == unbound`）时记入 `unbound_nodes`，
     并入 `all_offline`；`partial`（仍有在线实例）按可用口径不记 unbound，与派发/巡检同尺。
   - 修复 `engines=[]` + `all_offline=false` 的矛盾。
2. **绑定状态单一尺子**：新增 `engine/binding_health.py::classify_binding`
   → `no_binding / bound / partial / unbound`，读路径、派发预检、巡检共用。
3. **派发后绑定失效快速失败**：`service._check_stale_queued_tasks`
   - 回查任务 `event_seq → events.scene_id`，重新解析场景绑定；
   - 状态为 `unbound` 时按 `BINDING_FAST_FAIL_SECONDS`（默认 120s，60..900）判龄，
     达到窗口即以 `[unbound]` 原因失败并告警，不再等到 900s；扫描下界取
     `min(_STALE_QUEUED_THRESHOLD, fast_fail_seconds)`，其余分支仍按原 120s 门槛放行。
   - 第二态「绑定可解析/被判可用但持续无人 claim」（issue_comment 触发的 QA 绑定的是
     任务级 engine 集合而非场景节点 uid）：以 `pool_engine_ids` 集合为键跨场景累计连续
     unclaimed 次数，达 `BINDING_UNCLAIMED_DEGRADE_THRESHOLD` 后在快速失败窗口内释放为
     全局池并留痕；首次仍走 #5360 宽限到期路径，不提前误杀。
   - 不改 `_STALE_QUEUED_HARD_THRESHOLD`，不触碰 `queue_starve.DEFAULT_CANCEL_SECONDS`，
     避免 #3635 / #5360 回归。
4. **连续 unclaimed 自动降级**：同场景同角色连续 N 次 unclaimed（默认 3，
   `BINDING_UNCLAIMED_DEGRADE_THRESHOLD`）→ 释放池绑定为全局池并置
   `pool_engine_source='degraded'`，`result_text` 留痕。
5. **绑定健康周期巡检**：`binding_health.sweep_scene_binding_health`
   由 `reap_stale_runtimes` 每轮调用（默认 600s 节流），活跃场景绑定 unbound 即产出
   收敛告警（`[binding_health]`），不依赖任务超时反查。

## 可配置项
- `BINDING_FAST_FAIL_SECONDS`（默认 120，收敛 60..900）
- `BINDING_UNCLAIMED_DEGRADE_THRESHOLD`（默认 3）
- `BINDING_HEALTH_SWEEP_INTERVAL`（默认 600s）

## 测试
`tests/runtime/test_issue_5512_binding_health.py`：三态分类、窗口配置收敛、
engine-status unbound 一致性、快速失败、连续 unclaimed 降级、巡检告警。