# Spec: Issue #7726 — PR 合并后 verdict_comment 关联 Issue 解析与回执语义分层

## Objective
PR 已显式关联 Issue 时，合并后终裁评论必须解析到该 Issue 并写入；合并成功回执与终裁评论失败结果独立呈现。

## Scope
- `src/domains/runtime/vcs/issue_ref_filter.py`：PR↔Issue 关联提取（结构化、标题、描述声明式与 `/issues/N`、评论显式关联、同号显式关联保留）与唯一性 fail-closed。
- `src/api/git_repo_api.py`：`merge_pull` / `_post_merge_verdict_comment` / `_resolve_pull_linked_issue` 的 405/404 回退解析与回执字段分层。
- `src/domains/runtime/pipeline/event_pipeline.py`：PR 结果回帖 405 回退接入 PR 评论关联解析，与统一口径同源。

## Out of Scope
- 不改合并门禁判定规则；不改变上游 merged PR 405 行为。

## Acceptance Criteria
- PR 显式关联 Issue（描述/评论引用、同号 PR#3↔Issue#3）合并后，`verdict_comment.ok=true`，写入关联 Issue 评论，不再返回 `fallback_lookup/405/no_linked_issue`。
- 结构化 `issues` 同号 Issue 不被误剔除；描述 `fixes/closes/关联 #N` 与 `/issues/N` 识别；评论显式关联识别；无关联或多候选 fail-closed。
- `merged=true`、`landed_sha_status` 与 `verdict_comment` 结果独立呈现，失败时明确不影响合并成功语义。