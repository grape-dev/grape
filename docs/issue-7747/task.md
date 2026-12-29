# 任务拆解：Issue #7747

| # | 任务 | 产出 | 验证 |
|---|------|------|------|
| 1 | 新增结构化入队/路由错误与场景池回退入口 | service.py | py_compile |
| 2 | 事件管道识别结构化错误、缺参回退与失败码收口 | event_pipeline.py | 单测 |
| 3 | 重派失败收口保留结构化 error_code | routes/events.py | 既有重派测试 |
| 4 | 新增路由缺参回退/结构化错误/事件管道单测 | tests/runtime/test_issue_7747_enqueue_route_params.py | pytest 全绿 |
| 5 | 自审查 + 前置增量检查 + 七项门禁电池 | — | gate-push exit 0 |
| 6 | 提交推送 + 建 PR + Issue 评论 + A2A QA | PR | 链路完整 |