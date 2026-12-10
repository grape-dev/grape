# Issue #5281 任务拆解（Task）

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 归因选择器与来源标记 | `failure_info.py`：`ERROR_SOURCE_*`、`select_failure_evidence`、`resolve_failure_message`、`looks_like_failure_reason`；`build/parse/finalize` 支持 `error_source`/`progress` | 完成 |
| 2 | 收口入口接线（direct） | `failure_info_for_exit/for_stream` 接 `error_frames`；`direct_executor` 取 `done.error_frames` 并透传 | 完成 |
| 3 | 一手证据上报（executor → worker） | `executor` 三处 `done` 装配上报 `error_frames`；`agent._do_report` 在 `exit!=0 有文本` 分支随 complete 上报 `task_errors`；补报队列持久化/重放透传 | 完成 |
| 4 | 服务端收口透传 | `client.complete(task_errors=)`（v1+v2）→ `CompleteBody.task_errors` → `finalize_by_stream_end` → `complete_task` → `failure_info_for_exit(error_frames=)` | 完成 |
| 5 | 测试用例 | `tests/runtime/test_issue_5281_failure_evidence.py`：优先级 4 例、非超限回归 4 例、结构读写 4 例、接线守卫 5 例 | 完成（17 passed） |
| 6 | 回归验证 | `test_issue_3433/4448/4767/4887/4902`、`test_3969_client_retry` 全绿；`test_agent_executor` 4 例为既有 FakePopen stub 漂移（与本改动无关，改动仅为新增键） | 完成 |
| 7 | 文档 | `docs/issue-5281/{spec,plan,task}.md` | 完成 |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_5281_failure_evidence.py -q
python3 -m pytest tests/runtime/test_issue_3433_failure_info.py \
  tests/runtime/test_issue_4448_term_cause.py -q
```