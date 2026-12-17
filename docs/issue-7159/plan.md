# Plan: Issue #7159

## 判据：`liveness.enforcement_due`（唯一入口）

`classify_progress` 继续给出「stalled / reasoning_idle / progress」三态，新增的
`enforcement_due` 只回答「心跳豁免到期没有」——不另立阈值入口：

```
enforcement_due(...) = classify_progress(...) ∪ { due, trigger, observed_stall_streak }
```

到期条件（三者取合）：

| 条件 | 语义 | 缺省 |
|---|---|---|
| `progress_verdict == stalled` | 前提：判据已判死；`reasoning_idle`（豁免窗内的真长推理）不算 | — |
| 连续 `N` 次巡查判 stalled | 单次 stalled 可能只是采样落点 | `NO_PROGRESS_ENFORCE_STREAK`=3 |
| 距最后一次有效进展 ≥ 执法硬上限 | 心跳存活也不能无限期无进展的兜底 | `NO_PROGRESS_ENFORCE_MAX_SECONDS`=`max(阈值, 1800)` |

为什么硬上限不复用 `reasoning_exemption_max`：后者只约束 reasoning 空转（`reasoning_active`
为真才生效），心跳存活的 `engine_heartbeat_without_progress` 根本走不到它。硬上限是独立
一档，且始终 ≥ 进展阈值，避免「阈值还没到就执法」。

为什么默认 1800s 而不取 3×阈值：`#6049` 的既有口径（心跳存活的长构建不误杀）要求心跳
存活的静默期有天级别的量级，3×短阈值（60s→180s）会把 15 分钟的长构建打死。
1800s 与 reasoning 豁免默认值同档，`#6679`（2h+）远在窗外。

## 任务侧（`scheduler._sweep_no_progress_tasks`）

- 执法门改为「心跳缺失 → 立即执法（原口径）；心跳存活 → 由 `enforcement_due` 决定」
  （`src/domains/runtime/engine/scheduler.py` 心跳双轨判活段）。心跳缺失路径的行为完全
  不变，`#6049`/`#2793` 等既有用例的语义保持。
- 进度判断本身也换成 `enforcement_due`（内含 `classify_progress`），判据只调一次：
  `progress_verdict`/`stall_kind` 仍是权威判死结论，`due`/`trigger` 是执法门输入。
- 连续计数落在 `agent_tasks.errors` 诊断槽（`error_code=NO_PROGRESS_STALLED`），
  **就地替换**同名条目（不占额外槽位），`_record_stall_streak` 负责读改写；
  进度恢复时删除该条目，「残留计数把一次新停摆直接判成到期限」的坑由此堵住。
- 回炉（`_requeue_no_progress`）时清掉该条目：新一轮执行从 0 起算，硬上限按新的
  有效进展重新计时；动作本身仍复用既有 CAS（`started_at` 代次）+ `_finalize_no_progress`，
  没有第二条回收路径。
- 诊断新增 `enforce_trigger`/`stall_streak`/`heartbeat_alive`/`task_heartbeat_age`：
  「心跳在、进展没了」是回收依据，必须可事后核对，不能只看 `reason=no_activity` 猜。

## 事件侧（`cleanup._pending_self_report_live_seqs`）

- 同一判据入口：未判 stalled → 活跃；判 stalled 后心跳存活只在**判据未到期**时豁免。
- 连续计数不从任务侧继承：本侧面对的是 `pending_self_report`（执行权在 worker，可能正在
  重启），拿运行期旧计数直接判死会重演 `#1071`「活着却被判死」；本侧只认硬上限。
- `sweep_stuck_events_once` 的 `running` 事件由任务侧执法经
  `update_task_status` 的同事务级联收敛（`#5166`），事件侧不另写第二套判死逻辑。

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
`cleanup._pending_self_report_live_seqs` 打真实测试库，不桩判据。新增
`tests/runtime/test_issue_7159_stall_enforcement.py`。