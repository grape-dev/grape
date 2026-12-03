# Issue #5339 Plan

| 改动点 | 说明 |
|------|------|
| `_a2a_dedup_suggested_actions()` | 统一生成 queue / allow_queue / idempotency_key 建议 |
| `_a2a_skip_response()` | 新增 `suggested_actions` / `dedup_reason_code`，可选把 message 等镜像进 `detail` |
| `_duplicate_a2a_skip_response()` | 活跃同 agent 去重响应补可读 message、原因码与建议 |
| `_a2a_guard_skip_response()` | downstream_running / active_dispatch / cross_channel_active 等可排队冲突补建议与 detail 镜像 |
| 新增测试 | 409 结构化字段 + 按建议 queue=true 返回 skipped=queued + detail.message 兼容 |

保持既有字段与状态码不变，仅新增字段，避免与 #4811/#5050/#4854 冲突。
