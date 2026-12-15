# Plan: Issue #2741

## M1 终态分流默认重派

- `event_store.py`
  - 新增 `REPLAYABLE_EVENT_STATUSES = ("failed", "cancelled", "superseded")` 与
    `is_replayable_status()`。
  - 新增 `next_replay_idempotency_key(repo_key, base_key, occupied_seq)`（`-fr-<seq>`
    派生，冲突递增），`find_event_by_seq()`、`mark_event_superseded()`。
  - `append_event()` / `append_queued_a2a_event()` 撞键回退按 status 分流：命中可重派
    状态时派生可用键重试插入，否则维持返回已存在事件。
  - `update_event_status()` 终态保护集合纳入 `superseded`。
- `webhook.py`
  - `_A2A_REPLAYABLE_STATUSES`，沿 `superseded_by_seq` 解析最新尝试。
  - 幂等命中 `failed`/`cancelled`/`superseded` 且无 force/queue → 派生新键继续派发，
    成功后旧事件置 superseded。

## M2 force / queue 生效

- `force=true`：沿用派生键重派，成功后补 superseded 留痕。
- `queue=true`：以旧事件为阻塞前序入队，返回 queued，不返回旧事件；旧事件置
  superseded 触发 drain 补派。

## M3 a2a status 建议键

- `GET /api/a2a/status` 顶层追加 `replayable` / `suggested_idempotency_key` / `reason`；
  事件列表补 `idempotency_key` 列值。

## M4 回归、契约、文档

- `contracts/a2a_handoff{,_response}.schema.json` 同步语义与字段。
- `help/api/12-a2a.md`、`docs/openapi/12-a2a.md` 判定表与示例同步。
- 新增 `tests/runtime/test_issue_2741_a2a_terminal_replay.py` 覆盖 failed/cancelled
  默认重派、force、queue、status 建议键、completed/running 回归。