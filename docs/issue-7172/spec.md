# Issue #7172：分支守卫 delivery_sha 不可解析导致 merge-base 恒 rc=128

## 目标

修复 `branch_guard._ancestor_relation` 在交付 SHA 不在本地对象库时直接执行 `git merge-base` 返回 rc=128 的问题，使可达性预检、缺失 fetch 与不可解析告警在全部入口一致生效，并给出确定、可审计、可检索的结论。

## 范围

- `_ancestor_relation` 在 `merge-base` 前用 `git cat-file -e <sha>^{commit}` 校验 ancestor/descendant 两端对象。
- 对象缺失时按目标分支 ref / PR ref / sha 依次向 origin fetch 并复检；fetch 通过 `_run_git` 传递 `token` 与 `repo_key`，覆盖私仓与需鉴权远端。
- 仍缺失时返回 `None`，输出 `guard_sha_unavailable repo=<repo> sha=<sha> target=<target>` 告警并保持 fail-closed。
- `repo_dir` 为空、不存在、不可进入或非 git 仓库时快速失败，不 spawn git，输出 `guard_worktree_unavailable repo=<repo> path=<path>`。
- 同一 `(repo_dir, ancestor, descendant)` 的告警经 `src.kernel.log_dedupe.WindowDeduper` 按 60s 窗口节流，窗口滚动先补 `folded=<N>` 汇总。
- 回滚开关 `GRAPE_BRANCH_GUARD_SHA_PRECHECK=off` 跳过预检与 fetch，恢复改动前行为。
- 保持既有 `None` → fail-closed 语义不变。
- 直接调用点 `reconcile_pending`、`check_push_allowed`（有/无 `local_sha`）、`check_target_base_snapshot` 透传 `repo_key` / `target` / `token`；外部直接调用点 `issue_closed_autoclose._is_merge_commit_ancestor_of_baseline` 与 `qa_review_dispatch_guard.evaluate_reviewed_head_dedupe` 透传 `repo_key` / `target`。

## 非范围

- A2A payload 交付引用契约（二期另单）。

## 验收标准

- SHA 存在：不额外 fetch，祖先关系判定与现网一致。
- SHA 缺失但 fetch 可得：按目标 ref / PR ref / sha 多目标兜底 fetch 后判定成功，无 `guard_sha_unavailable`；fetch 调用携带 `token` 与 `repo_key`。
- SHA 缺失且不可得：返回 `None`，日志含 `guard_sha_unavailable` 与 repo/sha/target 三元组，调用入口按 fail-closed 阻断。
- `repo_dir` 缺失、不可进入或非 git 仓库：快速返回 `None`，不调用 git，不出现 `cannot change to`；日志含 `guard_worktree_unavailable` 与路径。
- 同一 `(repo_dir, ancestor, descendant)` 窗口内 WARNING 仅 1 条；窗口滚动先补折叠计数。
- 调用点回归断言：`reconcile_pending`、`check_push_allowed`（有/无 `local_sha`）、`check_target_base_snapshot`；`hook_main` 阻断与放行两条路径（权威 Spec 中 `_degraded_verify_ref` 在当前基线已不存在，其验证路径已并入 `hook_main`）。
- 回滚开关行为与改动前一致。
- 现有相关测试全过；新增 `tests/runtime/test_issue_7172_branch_guard_sha_unavailable.py`。