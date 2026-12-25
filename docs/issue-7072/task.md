# Issue #7072 任务拆解

- [x] `issues_center_repo.select_latest_event_title` 增加可选 `event_types` 过滤。
- [x] `issues_center._get_issue_title` 以 `ALL_ISSUE_EVENTS` 限定标题来源，排除运行时/派发事件。
- [x] 新增测试 `tests/runtime/test_issue_7072_a2a_title_source.py`：
  `runtime_blocked` 不污染、#3871 `skill_resolve_failed` 回归、改名取最新标题、
  无 Issue 内容事件返回空串（走模板兜底）。
- [x] 回归：issue-7048 读侧一致性、issue-7360 仓储 SQL、issue-284 会话标题、
      issue-2792 外部节点标题；`_get_issue_title` 相关用例全绿。