# Issue #7172：实现方案

## 落点

单点修改共享祖先判定助手 `src/domains/runtime/engine/branch_guard.py::_ancestor_relation`，新增可选关键字参数 `repo_key`、`target`、`token` 供日志与 fetch 定位；三个直接调用点透传参数：

- `reconcile_pending`：`repo_key=repo_key, target=head_branch, token=token`
- `check_push_allowed`：有/无 `local_sha` 两条路径同样透传
- `check_target_base_snapshot`：`repo_key=repo_key, target=branch, token=token`

外部直接调用点同样透传 `repo_key` 与目标 ref：`issue_closed_autoclose._is_merge_commit_ancestor_of_baseline`（`target=baseline`）与 `qa_review_dispatch_guard.evaluate_reviewed_head_dedupe`（`target=refs/pull/<pr>/head`）。

## 流程

1. `GRAPE_BRANCH_GUARD_SHA_PRECHECK=off` 时按原逻辑直接 `merge-base`。
2. 开关开启：
   - `repo_dir` 为空、不存在、不可读/不可进入或非 git 仓库 → `guard_worktree_unavailable` 告警并返回 `None`，不调用 git。
   - 对 ancestor/descendant 逐项 `cat-file -e <sha>^{commit}`（复用 `_object_present`）。
   - 存在缺失 → 按目标 ref / PR ref / sha 多目标依次执行 `fetch --no-tags origin`，透传 `token` 与 `repo_key`，命中对象即止。
   - 仍缺失 → 经 `WindowDeduper` 节流输出 `guard_sha_unavailable repo=... sha=... target=...`，返回 `None`。
3. 预检通过后执行原 `merge-base --is-ancestor`，返回值语义不变。

## 兼容性

- 既有 `None` → 调用方 fail-closed 处理逻辑不改。
- 新增函数均为模块内部助手；窗口状态由 `WindowDeduper.reset` 重置。
- 节流器使用 `WindowDeduper(60s, max_keys=4096)`，复用 `src/kernel/log_dedupe.py`。