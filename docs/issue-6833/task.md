# 任务拆解 — Issue #6833

| # | 切片 | 落点 | 验收 |
|---|------|------|------|
| 1 | 数据契约：overview 段级 degraded + null 语义 | `src/domains/insight/observability/overview.py`、`src/domains/insight/routes/observability.py` | 三段源各失败一次 → `degraded` 点名且聚合值为 null；空范围仍为 0/[] |
| 2 | dashboard 任务段降级不下发误导性 0 | `src/domains/insight/routes/dashboard.py` | 任务段失败 → 计数 null、列表 `[]` |
| 3 | 展示：快照保留 + stale + 模块空态 + 数值 `—` | `ObservabilityView.vue`（overview/devices） | 单段失败只影响自身；整份失败保留旧快照 |
| 4 | 响应式断点 | `ObservabilityView.vue`（styles） | 1440/1280/960/640 四档栅格收敛 |
| 5 | 缓存版本棘轮同步抬档 | `shell/index.html`、`tests/api/test_frontend_*_ratchet.py` | 两条棘轮全绿 |
| 6 | 回归测试 | `tests/insight/test_issue_6833_obs_overview_degraded.py` | 覆盖 degraded / 空结果 / 5xx / 字段契约四类 |

## 提交顺序（TDD）

1. `test(...)`：先落 6 的用例（当前实现下 degraded 用例必红）。
2. `feat(...)`：1–4 + 5 的实现与抬档同一次提交（抬档与样式改动同源，拆开会让任一中间态棘轮红）。