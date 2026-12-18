# Issue #7549 Plan

## 实现
1. 新增 `src/domains/runtime/vcs/pr_read_ledger.py`：
   - 键 `(repo_key, pr_number, caller_subject, operation)`（sha256 定长 id）；
   - 退避 300/900/3600s，`NOTE_MIN_INTERVAL_SECONDS=30` 写节流 + 30s 进程缓存；
   - 状态 `ok|pr_missing`；`note_pr_recovery` 读到 200 以库内行为准删除（跨 worker 生效）；
   - `is_pr_missing` / `pr_poll_should_skip` 按已给 `caller`/`operation` 过滤台账行，
     `list_pr_read_ledger` / `reset_pr_read_ledger`（删除失败抛出，不返回 `removed=0` 成功）。
2. 新表 `grape_t_pr_read_ledger` 落 runtime 域：
   - `schema_ddl._PR_READ_LEDGER_DDL` + `db_setup._NEW_TABLES`；
   - 迁移 `202612190001`（`CREATE TABLE IF NOT EXISTS` + 列存在 post_check）；
   - `configs/table_ownership.json` 登记 runtime 归属。
3. `src/api/git_repo_api.py`：
   - `_pr_read_precheck` 在 `get_pull`、`list_pull_comments`（含 desc 全量分页）前短路资源退避/`pr_missing` 与 caller 凭据域退避；
   - 失败按 404/410 入资源台账、401/403/422 走既有 `note_caller_error(operation="issue_read")`；200 调 `note_pr_recovery` 并清退 `issue_read` 凭据域退避（同 `get_issue`）。
4. 重绑/清理入口：扩展现有 `POST /api/repos/{owner}/{repo}/vcs-health/reset`，支持可选 `pr_number` 清理 PR 读台账；按仓库的平台候选键逐键清理，删除失败在响应 `pr_ledger_reset.error` 暴露。
5. 指标：`src/kernel/pr_read_metrics.py`（`grape_pr_read_fail_total`），在 insight observability 注册。

## 轮询方对接
本仓内未发现每 5 分钟节拍的 PR 详情轮询落地代码（外部轮询方经 `/api/git-repo/.../pulls/{n}` 读取）：外部轮询方据 `error_code=PR_MISSING` / `X-Grape-PR-Missing: 1` 或 `pr_poll_should_skip()` 跳过即可；持续短路期无上游 `/pulls/` 请求。