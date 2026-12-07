# Plan: Issue #5990

1. `src/api/a2a_dispatch_idempotency.py`
   - `_vcs_issue_state` 改用 VCS client 三态读取（open/closed/unknown），不再把读失败当 open。
   - `check_issue_lifecycle` 组合平台 status/stage 与 VCS state，输出双态 + drift/recoverable。
   - 新增只读 `check_issue_state_consistency`（无写副作用）。
2. `src/domains/runtime/routes/webhook.py`
   - 生命周期门禁回填 platform_status/vcs_state/drift/recoverable，message 回显双态。
   - `force=true` 只越过 recoverable 漂移；真实关闭继续拒绝；重复 cancelled guard 同步放行漂移。
3. `src/domains/runtime/routes/issues.py`
   - `GET /api/issues/{id}/status?include_consistency=true` 暴露只读一致性校验。
4. `src/kernel/repo_key.py`
   - 新增 `A2A_ISSUE_STATUS_DRIFT` 错误码。
5. 测试与文档：`tests/runtime/test_issue_5990_a2a_state_drift.py`、`docs/issue-5990/spec.md`。
