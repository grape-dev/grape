# Plan: Issue #7159

## 判据：`liveness.enforcement_due`（唯一入口）

`classify_progress` 继续给出进展三态（含 `tool_running`/`reasoning_idle` 两类豁免），
新增的 `enforcement_due` 只回答「心跳豁免到期没有」，不另立阈值入口：

```
enforcement_due(...) = classify_progress(...) ∪ { due, trigger, enforce_max_sec }
```

到期条件：

| 条件 | 语义 | 缺省 |
|---|---|---|
| `progress_verdict == stalled` | 前提：判据已判死；`tool_running`（长命令在飞）、`reasoning_idle`（豁免窗内的真长推理）一律不到期 | — |
| 距最后一次有效进展 ≥ 执法下限 | 唯一的时间判据 | `NO_PROGRESS_ENFORCE_MAX_SECONDS`=`max(阈值, 1800)`，env 覆盖但结果不低于阈值（阈值取任务配置的 progress 阈值，不取被心跳 stale 窗收紧后的判据窗口） |

**执法下限只认时间，不认巡查次数。** 巡查次数衡量的是扫描周期（60s 一轮），不是任务的
静默时长：按次数累加会在阈值后两轮（600s+120s=720s）就回炉，远早于任何能覆盖分钟级长
命令的边界，把仍在合法静默里的长构建打死。长命令的保护落在 `tool_running`：工具有
`tool_use` 无回执、在飞上限（4×阈值）内不进 `stalled`，本就不到期。

为什么默认 1800s：云沙箱/opencode 分支的工具在飞期间没有任何新进展，健康静默在生产里
是分钟量级；1800s 与 `#6705` 的豁免窗同档，`#6679`（2h+）远在窗外。该值为策略上界
（provisional），等长命令墙钟分布实测后再收紧。

## 任务侧（`scheduler._sweep_no_progress_tasks`）

- 判据入口换成 `enforcement_due`（内含 `classify_progress`，`progress_verdict`/`stall_kind`
  仍是权威判死结论），`tool_open_since` 一路透传，`tool_running` 因此不会被当成 stalled。
- 执法门：心跳缺失 → 立即执法（原口径不变）；心跳存活 → 只在 `due` 时进场。
- 进场后先跑**确认轮次**（`error_code=NO_PROGRESS_HEARTBEAT_ALIVE`，每轮一条诊断，轮次
  上限 `max(1, 重派上限)`：至少一次复核，单次巡查的瞬时判据不足以收口——即使
  `no_progress_retries=0` 也先留一轮诊断，下一轮再裁决），轮次用尽再交公共层
  `stall_disposition` 裁决：仍在 reasoning 流式 →
  hold；重派预算未尽 → 重派（保留 `pool_tag`/`pool_agent_type`，CAS 幂等）；
  预算用尽 → 收口 `failed(reason=heartbeat_alive_no_progress)`。
- 回炉时清掉确认轮次条目：新一轮执行从 0 起算，硬上限按新的有效进展重新计时；不清理
  会让新执行的第一次巡查直接判成「轮次用尽」。
- 诊断带 `enforce_trigger`/`heartbeat_alive`/`task_heartbeat_age`/`enforce_max_sec`：
  「心跳在、进展没了」是回收依据，必须可事后核对，不能只看 `reason=no_activity` 猜。
- 与 `#6705` 的关系：收口口径（根因 `no_progress_heartbeat_alive`、reason
  `heartbeat_alive_no_progress`）不变，中间从「确认轮次后直接收口」改为「先重派、预算用尽
  才收口」——这是 Issue #7159 要求的能力（回收并按 idempotency 重派，而不是一次判死）。
- reason 按收口依据分层：指纹重复步（`#3741`）仍是 `repeated_step`，即使心跳同时存活也不
  改写成 `heartbeat_alive_no_progress`——与同条件重派诊断的 reason 保持同一口径；
  只有 `repeated` 为空时才用心跳存活 reason。

## 事件侧（`cleanup._pending_self_report_live_seqs`）

- 同一判据入口：未判 stalled → 活跃；判 stalled 后心跳存活只在**判据未到期**时豁免。
- 在飞起点由同一次消息扫描的首条工具行给出（与 `task_activity` 的合并口径一致），长命令
  的事件侧不会被按无效进展时长判死。
- 确认轮次不跨侧继承：本侧面对的是 `pending_self_report`（执行权在 worker，可能正在
  重启），拿运行期旧计数直接判死会重演 `#1071`「活着却被判死」；本侧只认时间下限。
- `sweep_stuck_events_once` 的 `running` 事件由任务侧执法经 `update_task_status` 的同事务
  级联收敛（`#5166`），事件侧不另写第二套判死逻辑。

## `task_stuck` 告警/时间线

`task_stuck` 指标（`alerts.py`）与时间线事件（`events_view.py` 的 `task:<id>:stuck`）都是
**派生视图**：查询 `agent_tasks.status='running' AND started_at < 截止`。执法落地后该行
变成 `queued`（`started_at` 复位）或 `failed`，派生视图自然收敛为消失/`task:<id>:failed`。
因此在告警侧加写入属于给症状打补丁，本次不改——根因在执法缺口。

## 引擎无关

判据签名里没有 engine 参数，执法路径只读进度/心跳时间戳与 `exec_mode` 诊断
（`_heartbeat_trustworthy` 区分远端心跳是否可信）。用例参数化
`codearts`/`opencode`/`atomcode` 断言同一场景同一结论。

## 测试 seam

复用既有 seam：对真实 `scheduler._sweep_no_progress_tasks` /
`cleanup._pending_self_report_live_seqs` 打真实测试库，不桩判据；时间用 `now_epoch` 推进，
心跳按巡查时刻重写（等价 worker 的周期心跳）。新增
`tests/runtime/test_issue_7159_stall_enforcement.py`，其中长构建用例覆盖「下限之前一轮都
不执法、下限之后确认轮次→重派」。