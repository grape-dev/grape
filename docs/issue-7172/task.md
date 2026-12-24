# Issue #7172：任务拆解

- [x] 实现 `_ancestor_relation` 可达性预检、鉴权多目标 fetch、`guard_sha_unavailable` 告警、`guard_worktree_unavailable` 快速失败（含不可进入与非 git 仓库）与 `WindowDeduper` 节流。
- [x] 透传 `repo_key` / `target` / `token` 到三个直接调用点（`reconcile_pending`、`check_push_allowed` 两条路径、`check_target_base_snapshot`）及两个外部直接调用点。
- [x] 新增 `tests/runtime/test_issue_7172_branch_guard_sha_unavailable.py` 覆盖：
  - SHA 存在不 fetch
  - 缺失但 fetch 可解析
  - 缺失不可解析的三元组告警与 fail-closed
  - `repo_dir` 缺失/非 git 目录不调用 git
  - fetch 透传 token/repo_key 与多目标兜底
  - 同三元组告警节流与窗口滚动汇总
  - `GRAPE_BRANCH_GUARD_SHA_PRECHECK=off` 回滚
  - 调用点断言与 `hook_main` 阻断/放行
- [x] 运行本次新增用例与既有分支守卫回归用例。