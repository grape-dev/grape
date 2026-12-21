# Task: Issue #6873 — worktree 分支名对齐 PR head ref

- [x] `repogit._ensure_issue_worktree_impl`：PR head 模式把工位分支名对齐为 head ref
- [x] `repogit.remove_issue_worktree_if_pushed`：按真实分支判定推送状态
- [x] `a2a_sha_authority` / `a2a_dispatch`：派发卡片携带 `pr_head_ref` 并注入 env
- [x] `prompt_builder`：coding 派发卡片渲染 PR head ref 一致性锚点与 push 指引
- [x] 更新/新增测试：分支同名化、直推回写、卡片字段
- [x] lint 门禁（undefined-name / duplicate-defs / F811）通过
- [ ] QA 复核：直接 push 后 PR head 前进、多仓场景