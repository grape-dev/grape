# Task: Issue #4442 — 任务拆解

| # | 任务 | 产物 | 状态 |
|---|------|------|------|
| 1 | 需求与根因对齐（Issue 正文 + Spec 评论 + 工作树代码核对） | `docs/issue-4442/spec.md` | done |
| 2 | 方案设计：三条投递路径互斥 + 主 loop 引用解析 + 失败可观测 | `docs/issue-4442/plan.md` | done |
| 3 | 单测先行：7 例（无 loop / 有 loop / 主 loop 投递 / emit 异常 / 异步异常 / loop 解析 / 源级守卫） | `tests/runtime/test_4442_plugin_event_emit.py` | done |
| 4 | 实现 emit 调度器 `_emit_redispatch_plugin_event` + `_plugin_main_loop` / `_capture_plugin_main_loop` / `_plugin_emit_fail` | `src/domains/runtime/routes/events.py` | done |
| 5 | 指标 `grape_pipeline_event_emit_fail_total{reason}`（幂等注册） | 同上 | done |
| 6 | 重派分支接线：删除 `get_event_loop()` / `ensure_future`，失败 WARNING 补五字段 | 同上 | done |
| 7 | CI 门禁接入 `.github/workflows/lint.yml` | 同上 + workflow | done |
| 8 | 自审查（5 轴 + pre-pr 增量检查） | 本文件与 PR 描述 | done |
| 9 | 建 PR（base=`arch-weekly-11-ljt`）→ Issue 评论 → A2A QA | PR / 评论 / A2A seq | in progress |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_4442_plugin_event_emit.py -q     # 7 passed
make lint                                                             # 静态门禁
python3 scripts/check-arch.py                                         # R5 模块级环
```

## 已知环境噪声（非本单引入）

`tests/runtime/test_issue_521_redispatch_queued.py` / `test_issue_4088_comment_dispatch_idempotency.py`
等用例在本机 sqlite 缺表（`no such table: events`）下失败；**基线分支同样失败**，失败集合逐条一致
（`git stash` 前后 diff 为空），与本单改动无关。