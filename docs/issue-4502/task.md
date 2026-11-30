# Tasks: Issue #4502

- [x] T1 抽取 `_session_task_issue_repo`，`_resolve_session_bound_scene` 复用。
- [x] T2 新增 `_resolve_issue_scene_context`（显式 issue_number / 会话推导；绑定→默认场景）。
- [x] T3 `get_scene_detail` 增加 `issue_number` 入参与 `auto/current/issue` 解析。
- [x] T4 三类失败可区分错误 + `alternative` 替代途径；直查语义保留。
- [x] T5 回归测试正例 + 三类失败 + 409 同源；既有测试通过。
- [x] T6 文档（spec/plan/task）与自审查。