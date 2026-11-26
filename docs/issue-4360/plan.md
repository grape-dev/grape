# Issue #4360 Plan — allow_queue 接管 + F11 窗口治理

## Modules
| 模块 | 改动 |
|------|------|
| `src/domains/runtime/engine/takeover_window.py`（新增） | 开关/阈值解析、active_key、placeholder 查询与 CAS、派发前 hold 决策 |
| `src/domains/runtime/engine/service.py` | `claim_by_tag` 新增 `allow_queue`；默认排除 placeholder；认领前 stage/窗口/单通道校验 |
| `src/domains/runtime/engine/local_claimer.py` | 认领调用透传 `allow_queue`（env 控制，默认关） |
| `src/domains/runtime/pipeline/event_pipeline.py` | `_enqueue_pipeline_task(takeover_placeholder=...)` 生成绑定本机的占位 task |
| `src/api/a2a_dispatch.py` | `allow_queue` 入参 + 派发前 hold 钩子；held/hold_running/window_passed 响应 |
| `src/domains/runtime/routes/webhook.py` | A2A body 新增 `allow_queue` 并透传 |
| `src/domains/runtime/routes/runtime.py` | claim body 新增 `allow_queue` 并透传（v1/v2） |
| `src/api/a2a_terminal_guard.py` | `window_passed` / `hold_running` 语义与响应构造 |
| `src/api/a2a_dispatch_guard.py` | hold/window_passed 审计留痕 |
| `tests/runtime/test_issue_4360_takeover_window.py`（新增） | 验收用例 |

## Data model (no schema change)
- placeholder 复用 `agent_tasks` 行：
  - `status='queued'`、`runtime_id=0`、`pool_tag=agent_type`、`pool_agent_type=agent_type`、
    `pool_engine_ids='[<local_engine_id>]'`、`event_type='__takeover_placeholder__'`。
- 窗口起点 = placeholder.created_at，终点 = 起点 + `window_seconds`。
- `active_key = tkwin:sha256(repo|issue|agent|event_seq)`，确定性可重算，不落新列。
- 单通道依赖两条原子 UPDATE：
  1. claim：`UPDATE agent_tasks SET status='running' WHERE id=? AND status='queued'`；
  2. 过期清理：`UPDATE agent_tasks SET status='cancelled' WHERE id=? AND status='queued'`。
  任一先成功，另一方 rowcount=0 自然放弃。

## Config
- `GRAPE_ALLOW_QUEUE_TAKEOVER`（默认 `0`）：本地 claimer 接管开关（认领端闸门，循环内热读取）。
- `GRAPE_TAKEOVER_HOLD_WINDOW_SECONDS`（默认 `60`，下限 `10`）：派发前 hold 窗口。
- 请求级 `allow_queue=true`：仅控制是否创建派发前 hold 占位（请求显式闸门）。
- 组合语义：请求级 `allow_queue` 决定「建不建占位」，环境开关决定「本机 claimer 认不认领」；
  两者同时开启才真正本机接管；仅请求开启而 env 关闭时，占位窗口过期后回落原派发路径。

## Flow
1. 请求带 allow_queue → `run_a2a_dispatch` 先判断节点绑定是否命中本机。
2. 命中 → `pre_dispatch_plan` 决策（terminal/running/queued/expired/needs_hold）。
3. needs_hold → 通过 `_enqueue_pipeline_task(takeover_placeholder=True)` 落占位 task。
4. 本地 claimer 周期性 `claim_by_tag(allow_queue=env)`（`GRAPE_ALLOW_QUEUE_TAKEOVER`，默认关）；placeholder 通过 stage/窗口/单通道校验后原子置 running。
5. 未接管且窗口过期 → 清理 placeholder，回到原派发路径。

## Risks
| 风险 | 缓解 |
|------|------|
| 双通道 | placeholder 状态原子 CAS + active_key 确定性 + 创建端幂等去重 + 先到先得认领（更早非 cancelled 占位阻断后建者） |
| 默认误开 | 默认 false；测试断言默认路径不变 |
| hold 积压 | 窗口有下限、可配置；过期即放行 |
| placeholder 抢单 | 默认 SQL 显式排除，只有 allow_queue 才纳入 |
