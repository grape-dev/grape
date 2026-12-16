# Issue #6849 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 418 专用错误类型 + 响应头线索采集 | `src/domains/runtime/engine/client.py` | 已完成 |
| 2 | 418 不拆批降级 + 摘要占位 + 最小占位兜底 | `src/domains/runtime/engine/message_report.py` | 已完成 |
| 3 | 环境阻断计数收集器 | `src/kernel/waf_blocked_metrics.py` | 已完成 |
| 4 | 指标注册 | `src/domains/insight/observability/__init__.py` | 已完成 |
| 5 | 主控侧识别占位并计数 | `src/domains/runtime/engine/service.py` | 已完成 |
| 6 | 告警规则 | `deploy/alerts.yml` | 已完成 |
| 7 | 测试（418 与 413 区分、不拆批、不入队、最小占位兜底、混合 413→418、占位未送达兜底、重放出队） | `tests/runtime/test_issue_6849_waf_418.py` | 已完成 |

## 验收映射

- 验收「不再 dropped」→ 任务 1+2（占位改 `blocked`，`dropped` 为 0）
- 验收「受影响步骤可见」→ 任务 2（`types` / `affected_steps`）
- 验收「计入环境阻断并可告警」→ 任务 3+4+5+6
- 验收「只读路径降级 / 放通结论」→ 任务 2（摘要上报）+ `spec.md` 放通结论表
- 验收「测试覆盖 418 与 413 区分」→ 任务 7
