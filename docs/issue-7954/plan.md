# Issue #7954 — 方案设计

1. `src/domains/runtime/vcs/api_client.py`：`list_prs` GitLab 分支新增
   `open → opened` 归一化，其余 state 透传。
2. `src/domains/runtime/engine/repogit.py`：`resolve_issue_open_pr_base` 查询失败时返回
   `open_pr_precheck_unavailable: <真实原因>` 并记录 warning 日志，不伪装成只有 VCS 错误。
3. `src/domains/runtime/engine/a2a_sha_authority.py`：同 Issue open PR 预检失败不作为
   `ERROR_VCS` 覆盖分支 tip 错误；分支 tip 成功仍正常返回 sha。
4. `src/kernel/sha_snapshot.py`：`classify_base_sha_error` 保留
   `target_branch_unresolved`（有关联 PR 时仍归 `pr_base_missing`），使未声明目标分支的
   建 PR 卡按既有闸门语义放行。
5. 测试：新增 GitLab state 映射、其他平台透传、预检 200 不产生 vcs_error、预检失败降级
   与分支 tip 成功的回归用例，并同步既有原因码断言。
