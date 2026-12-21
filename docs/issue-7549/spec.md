# Issue #7549 Spec — PR 详情/评论读路径永久 404/410 失效判据与 PR 轮询台账

## 目标
- 已不存在的 PR 号停止被每 5 分钟轮询：`/pulls/` 1h 404 由 212 收敛到 <20，24h 持续下降。
- `get_pull` / `list_pull_comments` 建立 `(repo_key, pr_number, caller_subject, operation)` 资源级永久失败判据/退避，200 立即清除。
- 不误伤同仓其它 PR/Issue：不写仓库级 `vcs_missing`，不并入 `issue_poll_breaker` 的 `(repo_key, operation)` 凭据域键。

## 行为
- 404/410 连续失败按 5min → 15min → 60min 退避；达到默认 3 次（`GRAPE_PR_MISSING_THRESHOLD` 可配）标 `pr_missing`，读取短路返回原状态码并带 `X-Grape-PR-Missing: 1` / `error_code=PR_MISSING`，轮询停止。
- 重置/重绑入口沿用 `POST /api/repos/{owner}/{repo}/vcs-health/reset`（可选 `pr_number`），按仓库的平台候选键清理资源台账后恢复读取；清理失败在响应 `pr_ledger_reset.error` 暴露，不静默返回 `removed=0`。
- 401/403/422 仍由 `issue_poll_breaker.note_caller_error(operation="issue_read")` 记凭据域退避，状态码原样透传。
- 指标 `grape_pr_read_fail_total{repo_key,pr_number,operation,status_code}` 按实际上游 `/pulls/` 404/410 请求计数（短路不计）。

## 验收
- [x] 404/410 资源级退避、200 恢复、多 PR/caller/operation 隔离
- [x] 连续 N 次失败标 `pr_missing` 并停轮询；重置后恢复
- [x] 两条读路径（`get_pull`、`list_pull_comments` asc/desc）一致
- [x] 401/403/422 不回退；不写仓库级 `vcs_missing`
- [x] 指标可按 repo/PR/operation/status 复算
- [ ] 现网 LogQL 指标观测收敛（部署后验证）