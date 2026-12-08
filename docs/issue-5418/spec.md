# Spec: Issue #5418 — A2A queue=true 目标引擎离线事件入队与自动续投

## Objective
`a2a handoff queue=true` 在目标引擎物理不可达时，不再同步返回 `a2a_dispatch_failed` 并丢弃事件，而是把事件原地转为持久 `queued`，响应返回 `queued_count>0` / `queue_seq`；引擎恢复后由巡检自动续投。队列事件带 TTL、去重键与退避时点，`events` 可观测 `queued → delivered` 状态流转。`queue=false` 即时失败语义与 admin redispatch 兜底保持不变。

## Tech Stack
Python 3 / FastAPI / SQLite（本地）与 MySQL（部署）双栈；事件存储 `src/domains/runtime/event_store.py`；派发链路 `src/api/a2a_dispatch.py`、`src/domains/runtime/routes/webhook.py`；排队续投 `src/domains/runtime/pipeline/event_pipeline.py`。

## Commands
- 新增回归：`python3 -m pytest tests/runtime/test_issue_5418_a2a_queue_unreachable.py -q`
- 关联回归：`python3 -m pytest tests/runtime/test_issue_329_cross_pipeline.py -q`
- 编译检查：`python3 -m py_compile src/api/a2a_dispatch.py src/domains/runtime/event_store.py src/domains/runtime/pipeline/event_pipeline.py src/domains/runtime/routes/webhook.py`
- lint / 架构：`make lint`、`python3 scripts/check-arch.py`

## Project Structure
- `src/domains/runtime/event_store.py`：排队事件持久化、TTL/去重键、queued→delivered/retry/expired 元数据。
- `src/api/a2a_dispatch.py`：引擎不可达预判、同步失败转排队、listener 异步失败转排队。
- `src/domains/runtime/routes/webhook.py`：A2A 入口传 queue 语义、跨流水线 handoff 排队响应、status 查询暴露队列字段。
- `src/domains/runtime/pipeline/event_pipeline.py`：巡检 reconcile 续投、失败退避、TTL 过期。
- `tests/runtime/test_issue_5418_a2a_queue_unreachable.py`：入队/续投/退避/TTL/queue=false 回归。

## Code Style
沿用仓内事件存储风格：薄函数 + `db_lock` 内读改写、失败只告警不抛、payload `_a2a_queue` 承载队列元数据。

## Testing Strategy
pytest；新增用例覆盖 queue=true 入队、queue=false 失败不变、恢复续投、仍不可达退避、TTL 过期、dedup_key。测试仅写测试库，不改历史事件。

## Boundaries
- Always：只改 Issue 范围内派发/排队链路；提交前过 lint/架构检查与增量敏感扫描。
- Ask first：新增数据库列/迁移、改动 queue=false 与 redispatch 语义。
- Never：提交真实凭据、全历史扫描、直推基线分支。

## Success Criteria
- [x] queue=true + 无可用引擎 → 事件 `status=queued`，响应 `queued_count>0` / `queue_seq`。
- [x] queue=false → 保持 `failed` 即时失败，不产生排队行。
- [x] 队列行含 TTL / `dedup_key` / `expires_at` / `next_attempt_at`。
- [x] 引擎恢复后 reconcile 自动续投成功并记录 `queued → delivered`。
- [x] 续投仍不可达 → 回 queued + 退避；超过 TTL → `failed` + `a2a_queue_ttl_expired` 留痕。
- [x] 现有 queue/redispatch 语义不回归（关联既有测试）。

## Open Questions
无（TTL 默认 24h、退避默认 30s，均可用 `GRAPE_A2A_QUEUE_TTL_SECONDS` / `GRAPE_A2A_QUEUE_RETRY_BACKOFF_SECONDS` 调整）。