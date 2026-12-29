# Plan: Issue #7714

## 实现路径

### 1. 接收查重与过程单收尾（`src/domains/runtime/issue_intake.py`）
- `normalize_title`：NFKC 归一、casefold、去除全部空白与常见标点。
- `extract_intake_refs`：解析反馈号（`反馈ID：N` / `feedback #N` / `fid`）、需求号
  （`需求 #N` / `demand` / `source_issue`）、目标单号、PR 号（`原 PR: #N` / `PR #N` / `/pull/N`）。
- `find_open_duplicate`：按 open issue 台账匹配归一化标题或 feedback/demand 交集；
  统一入口 `handle_incoming_ticket` 判定并入（自动/转交来单命中即 `merge_ticket_into`）。
- `classify_process_issue` + `attach_process_followup`：本地 `issue` 行落库后由
  `ensure_issue_task` 挂靠 `parent_issue_id` / `parent_issue_number`；无目标单时仍保留
  PR 号引用供终态匹配。
- `close_process_followups_for_pr`：PR merged/closed 时按 PR 引用或 parent 关联筛选
  过程单，`confirm_issue_done` + VCS close（幂等）。
- 接线：`issues_center.create_task_via_issue`（统一建单入口）、`git_repo_api.create_issue`
  （agent/转交建单入口）、`event_pipeline._stage_normalize`（PR merged/closed 终态）。

### 2. 建 PR 基线校验
- 新增 `src/domains/runtime/vcs/pr_base_guard.py`：仅当 worker 会话能解析本任务 Issue 时
  生效，取 Issue 场景快照 `work_branch`，依次回落仓库默认场景与智能推荐 fallback。
- `git_repo_api.create_pull` 在触达上游前调用 `check_pr_base`，不匹配抛 409
  `PR_BASE_WORK_BRANCH_MISMATCH` 并记审计 `pr_base_work_branch_rejected`；发版场景可显式传
  `allow_base_override=true`。

### 3. dashboard dev_scene 一致性
- `dashboard.get_dashboard` 读取 `get_repo_scene`，为空时回落
  `scene_recommend_config.fallback_scene`，返回 `dev_scene_source` 标明来源；前端按
  `dev_scene` 高亮当前默认场景。

## 测试
- 新增 `tests/runtime/test_issue_7714_gates.py`：纯同题/反馈号并入、本地建档后挂靠与
  PR 终态自动关闭（merged/closed）、PR base 拒绝/放行/override、dashboard 真实默认与
  recommend fallback 来源。