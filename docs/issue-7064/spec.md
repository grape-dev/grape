# Spec: Issue #7064 — GRAPE_GIT_DIR 指向 gitdir 而非 worktree 根，检出校验易误判

## 目标
会话工作区装配层注入的检出根必须可直接用于 worktree 判定：`git -C
"$GRAPE_GIT_DIR" rev-parse --is-inside-work-tree` 返回 `true`，下游不再把有效
检出误判为 absent、不再误入物化降级。

## 现状
装配层把 `GRAPE_GIT_DIR` 注入为 git admin 目录（只有 `HEAD`/`index`/`commondir`），
下游 runbook 按 worktree 根使用该变量，探针返回 `false`。

## 范围
- In scope：runtime workspace 环境装配（`inject_git_write_context`）的检出根注入；
  装配后自检与告警降级；两变量语义文档；对应单测。
- Out of scope：下游 skill 的判定逻辑、仓库托管/凭据注入/派发。

## 技术方案
- `GRAPE_GIT_DIR` 与新增 `GRAPE_WORKTREE_DIR` 都注入为 worktree 根（单点出口
  `_inject_worktree_env`）。`GRAPE_GIT_DIR` 保留历史键名供既有调用方继续使用，
  `GRAPE_WORKTREE_DIR` 显式命名检出根；真实 gitdir 仍由 status / `GRAPE_GIT_DIR_MODE`
  表达。
- 装配后执行 `worktree_checkout_selfcheck`：探针 `true` → `ok`；探针 `false` 但
  case 目录解析出有效 worktree（HEAD 存在）→ `recovered`（告警，不判 absent）；
  否则 → `missing`，写 `GRAPE_GIT_WORKSPACE_MISSING`、`GRAPE_GIT_WRITABLE=false` 并
  清空检出根变量。
- 自检结论落 `GRAPE_GIT_WORKTREE_CHECK`（ok/recovered/failed）与
  `GRAPE_GIT_WORKTREE_CHECK_REASON`。

## 验收
- [ ] worktree 会话中 `git -C "$GRAPE_GIT_DIR" rev-parse --is-inside-work-tree` 为 true，
      `GRAPE_WORKTREE_DIR` 指向同一有效 worktree。
- [ ] 下游检出校验不再误判 absent / 误入物化降级。
- [ ] 装配自检上线，异常注入可被告警捕获（recovered/failed）。
- [ ] 现有测试通过，新增测试覆盖两变量注入与自检通过/失败路径。