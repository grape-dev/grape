# Plan: Issue #7726

1. `issue_ref_filter.py`：
   - `extract_pr_issue_nums(pr_detail, comments=None)` 统一来源：结构化信号、标题（声明式/`/issues/N` 保留同号，`fix:` 约定式前缀不算声明式，裸 `#N` 弱信号排除同号）、描述声明式与 `/issues/N`、评论显式关联（仅由 `comments` 参数传入）。
   - `unique_linked_issue(pr_detail, comments=None)` 复用统一解析，0/多候选返回 `None`。
2. `git_repo_api.py`：
   - `_resolve_pull_linked_issue` 读取 PR 详情与 PR 评论（best-effort）后调用 `unique_linked_issue`。
   - `_post_merge_verdict_comment` 失败结果带 `merge_succeeded=true` / `affects_merge=false`，message 明确合并成功仅终裁评论未写入。
   - `merge_pull` 响应始终附带 `verdict_comment`，与 `merged` / `landed_sha_*` 并列。
3. 测试：新增正反例覆盖同号、描述/评论关联、无关联/多候选 fail-closed、回执字段分离。
4. `event_pipeline.py`：`_post_result_to_pr` 的 405 回退读取 PR 详情与 PR 评论（best-effort）后调用 `unique_linked_issue`。