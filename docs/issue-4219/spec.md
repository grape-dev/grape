# Spec — Issue #4219：本机直连引擎单次探活失败即封锁认领一整轮

## 目标

1. 本机直连引擎（`credential_id=0`）**单次**软探活失败不得立即把 `healthy` 覆写为 0 并封锁认领一整轮（10 分钟）。
2. `claim_by_tag` 的「no verified executor」WARNING 不再按候选评估次数刷屏（现场 2,353 条 / 10 分钟，3.9 条/秒）。
3. 「在线但降级 / 不可认领」对运维可见（计数器指标 + 落库字段），不再只靠 grep 日志。

## 现状（代码基线 `arch-weekly-11-ljt`）

| 环节 | 位置 | 现状 |
|---|---|---|
| 探活 | `src/domains/runtime/engine/local_probe.py:56` `_probe_one` | `--version` + ACP 握手 + 最小模型调用三段串联，任一段失败即 `healthy=False, probe_status="failed"`，**不区分硬/软失败** |
| 落库 | `src/domains/runtime/public/__init__.py:1470` `upsert_local_runtimes` UPDATE 分支 | `healthy=?`、`probe_status=?`、`probe_ok_streak=CASE WHEN ? THEN +1 ELSE 0 END` **无条件覆写**，单次失败即归零 |
| 闸门 | `src/domains/runtime/engine/service.py:2455` `_has_verified_executor` | 本机行 `return bool(installed) and bool(healthy)`；`probe_status="degraded"` 在黑名单里直接拒 |
| 日志 | `src/domains/runtime/engine/service.py:2575` `claim_by_tag` | 每个候选评估点无条件 `log.warning`，无去重/无退避，一个 10 分钟周期内重复 2,353 次 |
| 观测 | 无 | 无计数器、无落库「最近拒绝」字段 |

## 方案要点

1. **探活失败分级**：`_probe_one` / `probe_local_engines` 结果增加 `probe_fail_class`（`not_installed`/`version`/`spawn`/`model_not_found`/`acp`/`exception`/`budget_timeout`）与 `hard` 布尔。
   - 硬失败：未安装、`--version` 非 0、spawn 失败（含挂死超时）、`model_not_found`（404）→ 首轮即 `healthy=0`。
   - 软失败：ACP 握手失败、总预算超时、未分类异常 → 连续计数达阈值前 `probe_status="degraded"` 且 `healthy` 保持。
2. **落库阈值口径**：`upsert_local_runtimes` UPDATE 分支改为「先读当前 `probe_fail_count`/`healthy`/`probe_last_ok_at`，在 Python 侧算阈值后写入」，阈值 `RUNTIME_PROBE_FAIL_TRIP`（默认 2，与远端心跳 `probe_fail_count+1>=2` 同尺）。新增列 `probe_last_ok_at`；老库缺列时整段降级回原 SQL（保守，不阻断）。
   - 新引擎首次发现（INSERT 分支）同样走 `_local_probe_verdict`，视新行为健康起点 `(fail_count=0, healthy=1, last_ok_at="")`：首次软失败落库 `healthy=1` + `probe_status="degraded"`、仍可认领，硬失败或连续达阈值才 `healthy=0` + `failed`。
   - 不变量：最终 `healthy=0` 时 `probe_status` 必须为 `failed`（历史 unhealthy 行 / 自定义阈值场景同样成立）。
3. **闸门识别 degraded**：`_has_verified_executor` 对本机直连行放行 `probe_status="degraded"`（仍需 `installed`）；远端/其它硬状态黑名单原样保留。`_check_pool_selector_reachable` 同步放行本机 degraded。
4. **拒绝日志限流**：`_log_claim_reject_throttled(runtime_id, reason)` —— 同 `(runtime_id, reason)` 每窗口（`CLAIM_REJECT_LOG_WINDOW_S`，默认 600s）首条即时 WARNING，窗口内只累加计数，到期打 1 条带 `suppressed=N` 的摘要；闸门恢复时打 1 条 INFO。
5. **可观测**：新增 `src/kernel/claim_metrics.py`（`grape_claim_rejected_total{runtime_id,reason}` / `grape_claim_degraded_total{runtime_id,reason}`），在 `src/domains/insight/observability/__init__.py` 注册；`ObservabilityView.vue` 探活状态图标/文案支持 `degraded`。

## 验收标准

- [ ] 软失败 1 次：`healthy` 保持 1、`probe_status="degraded"`、`probe_fail_count=1`、仍可认领。
- [ ] 软失败连续第 2 次（默认阈值）：`healthy=0`、`probe_status="failed"`。
- [ ] 硬失败首次即 `healthy=0`、`probe_status="failed"`。
- [ ] 恢复 ok：`healthy=1`、`probe_fail_count=0`、`probe_ok_streak` 重新累加、`probe_last_ok_at` 更新。
- [ ] 同 `(runtime_id, reason)` 拒绝日志每窗口 ≤1 条 WARNING + 到期 1 条摘要（`suppressed` 计数准确）。
- [ ] `/metrics` 可查 `grape_claim_rejected_total` / `grape_claim_degraded_total`。
- [ ] 回归不回退：未安装、`spawn_failed`、远端 `probe_status=failed` 仍必被拒。

## Out of Scope

- 不改远端 worker 上报契约、不改 `status` 唯一真源口径。
- 不在 `grape-admin`（关联仓）新增 settings 页面可视化：本单只保证数据（`probe_status=degraded` + `probe_fail_count` + `probe_last_ok_at`）可读，页面展示另单跟进。