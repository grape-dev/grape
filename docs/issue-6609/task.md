# Task: Issue #6609

1. [x] `sha_snapshot`：新增解析来源常量、显式错误码、命中清标记 helper。
2. [x] `repogit`：新增 `resolve_branch_tip_sha()`（ls-remote，显式错误）。
3. [x] `a2a_sha_authority`：新增 `resolve_target_base_sha()`；build 支持 pr_number=0。
4. [x] `a2a_dispatch`：pr_number=0 解析/刷新快照、重派标记、env 覆盖。
5. [x] `webhook`：新增 `POST /api/a2a/base-sha/resolve` + 事件回写。
6. [x] 契约：`a2a_handoff.schema.json` / `required_operations.json` / 端点基线。
7. [x] 测试：`tests/runtime/test_issue_6609_base_sha_resolve.py`。
8. [ ] 自审查 + PR + A2A QA。