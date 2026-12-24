# Issue #7172：分支守卫 delivery_sha 不可解析导致 merge-base 恒 rc=128

## 目标

修复 `branch_guard._ancestor_relation` 在交付 SHA 不在本地对象库时直接执行 `git merge-base` 返回 rc=128 的问题，使不可达 SHA 给出显式、可检索、可节流的结论。

## 范围

- `_ancestor_relation` 在 `merge-base` 前用 `git cat-file -e <sha>^{commit}` 校验 ancestor/descendant 两端对象。
- 对象缺失时按目标分支 ref（无分支则按 sha）向 origin fetch 一次并复检。
- 仍缺失时返回 `None`，输出 `guard_sha_unavailable repo=<repo> sha=<sha> target=<target>` 告警。
- `repo_dir` 为空或目录不存在时快速返回 `None`，不 spawn git，输出 `guard_worktree_unavailable repo=<repo> path=<path>`。
- 同一 `(repo_dir, ancestor, descendant)` 的告警经 `src.kernel.log_dedupe.WindowDeduper` 按 60s 窗口节流，窗口滚动先补 `folded=<N>` 汇总。
- 回滚开关 `GRAPE_BRANCH_GUARD_SHA_PRECHECK=off` 跳过预检与 fetch，恢复改动前行为。
- 保持既有 `None` → fail-closed 语义不变。

## 非范围

- A2A payload 交付引用契约（二期另单）。

## 验收标准

- SHA 存在：不触发 fetch，祖先关系判定与现网一致。
- SHA 缺失但 fetch 可得：fetch 一次后判定成功，无 `guard_sha_unavailable`。
- SHA 缺失且不可得：返回 `None`，日志含 `guard_sha_unavailable` 与 repo/sha/target 三元组。
- `repo_dir` 不存在：快速返回 `None`，不调用 git，日志含 `guard_worktree_unavailable` 与路径。
- 同 `(repo_dir, ancestor, descendant)` 窗口内 WARNING 仅 1 条，窗口滚动补汇总计数。
- `reconcile_pending`、`check_push_allowed`（有/无 `local_sha`）、`check_target_base_snapshot` 调用点均有断言。
- 回滚开关行为与改动前一致。
- 现有相关测试全过。