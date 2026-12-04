# Plan: Issue #6038 — PR head 锚定 coding 工位

## 设计
1. `repogit.ensure_issue_worktree` 新增 `author_pr_head` 开关：
   仅当 `agent_type=="coding"`、存在 PR 维度目录键、`strict_delivery` 且调用方声明
   PR 场景（或已带 delivery_sha/ref）时启用，避免仅借 `pr_number` 定目录的旧调用被改变。
2. 新增 `_align_author_pr_delivery`：
   - 取 head sha：`delivery_sha` 优先，缺失用 `resolve_pr_head_from_api`；
   - `ensure_delivery_commit` 按 sha → head ref → `refs/pull/<n>/head` 补取；
   - `_align_author_worktree_to_sha` 在干净工位上 `reset --hard` 当前 PR 维度分支
     （不 detach，保留继续提交/推送能力；忽略 `.skills` 等平台物化文件）；
   - `verify_inspector_head` 校验 HEAD == head.sha；非只读不一致显式抛
     `WorkspaceBaselineError`，只读走 `_readonly_degrade`。
3. author PR 工位跳过基线预检/rebase 与基线闸门：HEAD 与基线本就不同，
   再按基线 rebase 会抹掉 PR 提交；#5139 基线检出逻辑不作用于 coding。
4. 三条派发入口（direct / worker / requeue preflight）在 PR 场景传 head 并置
   `author_pr_head=True`。

## 风险与回滚
- 风险：PR 工位历史未推送改动被 `reset --hard`。缓解：仅干净工位对齐，脏工位
  沿用 #2514 拒绝复用并重建；只读 gitdir 不重置。
- 回滚：移除 `author_pr_head` 传参即恢复旧行为（目录隔离不变）。

## 测试
- 新增 `tests/runtime/test_issue_6038_coding_pr_head_worktree.py` 覆盖 head 对齐、
  API 补取、复用再对齐、不可刷新/不可解析 fail-closed、无 PR/关联仓不变。
- 回归：`test_repogit`、`test_issue_3482_workspace_order`、
  `test_issue_2245_git_writable`、`test_issue_4842_pr_head_worktree`。
