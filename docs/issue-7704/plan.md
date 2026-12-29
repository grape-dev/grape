# Issue #7704 方案设计

## 改动点
1. `src/api/git_repo_api.py`
   - `PRMergeBody` 增加 `allow_cross_issue` 字段（默认 `false`）；`merge_pull` 透传给
     `_release_guard_reject`，合入成功后回显 `cross_issue_override`、`cross_issue_targets`、
     `cross_issue_audit`。
   - `_release_guard_reject` 在 `pulls_merge` 且 `target_issue` 为空的跨单分支中，以 PR 原生
     关联列表为跨单目标，逐个复用 `authorize_cross_issue`（同仓 scope + 目标存在性探测 +
     审计，探测失败 fail-closed）；复用失败错误体补 `param`/`parameter`/`required_role`/
     `required`/`next_step`。
   - `pulls update` 拒绝 `allow_cross_issue` 的 403 保留既有错误码/凭据字段，`next_step` 指向
     `pulls merge`/`pulls issues unlink` 专用通道。
   - `unlink_pull_issue` 增加会话 token 受控分支：仅本会话仓且 PR 可证明属于当前任务
     （建单台账 / 显式关联 / 任务分支 / 任务 PR 绑定）时放行，异动落跨单审计；否则 403。
2. `src/api/auth_caps.py`
   - 新增动作 scope `PR_UNLINK`，仅登记给 `session_token`；`DELETE .../pulls/{n}/issues/{m}`
     接入治理写白名单。
3. `src/domains/runtime/vcs/release_guard.py`
   - `authorize_cross_issue` 增加可选 `audit_sink`，回传每个跨单目标的审计落库结果供响应回显，
     保持原三元组返回契约不变。
4. 契约与测试
   - 再生 `src/api/frontend/shell/openapi.json` 反映 `PRMergeBody.allow_cross_issue`。
   - 新增 `tests/runtime/test_issue_7704_pulls_merge_cross_issue.py` 覆盖放行/拒绝/审计回显/
     unlink 受控通道；同步既有 release_guard 测试到当前调用点与正文只追加口径。

## 安全与回退
- 跨单放行沿用 #4446/#4844：同仓会话 + 目标 Issue 在本仓存在，探测失败 fail-closed；跨仓仍走
  `CROSS_REPO_DENIED`。审计写失败不阻断业务但响应 `recorded=false` 如实回显。
- unlink 仅允许本任务 PR，越权和证据不足即 403，且不触达上游 PATCH。
