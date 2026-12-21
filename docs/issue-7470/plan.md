# Issue #7470 — 方案设计

## 心跳分级（health_scorer）

`_heartbeat_state(runtime_id)` 把可达性从布尔升级为三态并给原因码：

| 条件 | alive | state | reason |
|------|-------|-------|--------|
| 远端 status 非在线 / healthy≠1 / last_seen 未知 | False | offline | `heartbeat_lost` |
| 远端 last_seen 超过 `_heartbeat_stale_threshold()` | False | offline | `heartbeat_expired` |
| 探活失败且 `probe_fail_count` 未达阈值 | True | degraded | `probe_transient` |
| 探活失败原因是并发占用 | True | degraded | `concurrent_occupied` |
| 探活失败且 `probe_fail_count` 达到阈值 | False | offline | `probe_failed` |
| 其余 | True | online | — |

- 本机 direct 引擎不按远端心跳阈值判死，真值看 `installed`/`healthy`，探活失败同样先降级。
- 旧库 3 列快照保留 `status==online` 口径；6 列缺 `probe_fail_count` 时按结构性失败处理，
  保持 #5126「探活失败优先于心跳」不被静默放宽。
- `_fetch_heartbeat` 返回 `alive`，计分不变；`degraded` 的 `heartbeat_alive=True` 保留原分。
- 响应新增 `health_degraded` / `health_degrade_reason`，跃迁写 `runtime_health_transition`
  结构化日志（`health_zeroed` / `health_recovered` / `health_degraded`）。

## 并发占用（单一判据）

- 判据、状态值与文本标记单一登记在 `health`：`is_concurrent_occupied(status, reason, error)`
  与 `PROBE_CONCURRENT_STATUS` / `PROBE_CONCURRENT_MARKERS`；`probe_status_allows_claim` 复用同一判据。
- `probe_dispatch._classify_probe_failure` 命中并发占用文本（busy / occupied / at capacity /
  in use / already running）→ `concurrent_occupied`，先于启动/网络/超时分类；端口/地址冲突
  （`address already in use`）等结构性故障排除在外。
- 心跳落库按同一判据把观测归一为 `concurrent_occupied` 落库；该观测只刷新探活列，
  不递增 `probe_fail_count`、不改 `healthy`，也不驱动后端能力闸（既不开冷却也不清已有熔断）。
- backend 能力闸 `status_from_probe`、认领闸 `_has_verified_executor` / `_claim_reject_reason` /
  池可达性判定同读该判据：并发占用不落 degraded、不拒认领，认领后由真实任务成败给出证据。

## 恢复入口

- `POST /api/runtime/admin/machine-health/{runtime_id}/recalc`：按现状强制重算，
  用于心跳恢复后把粘死的 0 分立即拉回；不写 `health_reset_at` 赦免点。
- 历史失败赦免仍走既有 `POST /api/settings/agent-runtimes/{rid}/health-reset`。

## 重注册可观测

- 既有 `_reregister` 幂等 upsert 不变；成功/失败与触发时刻写
  `runtime_reregister_event` 结构化日志，心跳连败触发时带 `reason=heartbeat_expired`。

## 数值

- `HEALTH_PROBE_TRANSIENT_FAILS`（默认 2）：与心跳落库 `probe_fail_count+1>=2 → healthy=0`
  同尺，env 可覆盖。