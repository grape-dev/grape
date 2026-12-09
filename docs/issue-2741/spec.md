# Spec: Issue #2741 — A2A 幂等键被 failed 终态永久占用

## 目标

A2A handoff 的幂等键（`(repo_key, idempotency_key)` 唯一）在命中 `failed` / `cancelled`
终态事件后，不再永久吞掉后续重派：

1. 未带 `force` / `queue` 时默认重派：派生新键新建事件，旧事件标记 `superseded` 留痕。
2. `force=true` 命中 `failed` / `cancelled` / `superseded` 键时重派，并补 superseded 留痕。
3. `queue=true` 命中上述终态键时入队重派，不返回旧事件。
4. `GET /api/a2a/status` 输出 `replayable` / `suggested_idempotency_key` / `reason`。
5. `event_store` 撞键回退按 status 分流，唯一索引与键命名规范不变。
6. `completed` / `running` / `queued` 等既有幂等语义不回退。

## 范围

- In scope：`src/domains/runtime/routes/webhook.py` 幂等命中分支、`src/api/event_store.py`
  撞键回退与 superseded 迁移、`a2a status` 输出、契约与文档、单测。
- Out of scope：幂等键命名规范变更、唯一索引变更、`completed` 默认重派。

## 设计要点

- 可重派状态集合：`failed` / `cancelled` / `superseded`（`completed` / `running` /
  `dispatched` / `queued` / `timeout` 保持原语义）。
- 重派一律派生新键（`-fr-<seq>` 后缀，沿用 #2248 约定），避免唯一索引冲突。
- 旧事件置 `superseded` 并记录 `payload.superseded_by_seq`；查询链可沿
  `superseded_by_seq` 找到最新一次尝试，保证重复请求不产生并发重派。
- `queue=true` 将重派事件落为 `queued`，以旧事件为阻塞前序，旧事件置
  `superseded` 后由终态钩子自动补派。

## 验收

- 同键 failed/cancelled 事件：默认重派成功，旧事件 `superseded` 带 `superseded_by_seq`。
- `force=true` 命中 failed 键时新建事件成功，旧事件 superseded。
- `queue=true` 命中 failed 键时返回 queued（不返回旧 failed 事件），对账后派发。
- `a2a status` 对 failed/cancelled/superseded 键输出 `replayable=true` 与建议键。
- completed/running 幂等回归通过，全量相关测试通过。