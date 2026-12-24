# Issue #7172：实现方案

## 落点

单点修改共享祖先判定助手 `src/domains/runtime/engine/branch_guard.py::_ancestor_relation`，新增可选关键字参数 `repo_key`、`target` 供日志与 fetch 定位；三个直接调用点透传 `repo_key` 与 `head_branch`：

- `reconcile_pending`：`repo_key=repo_key, target=head_branch`
- `check_push_allowed`：有/无 `local_sha` 两条路径同样透传
- `check_target_base_snapshot`：`repo_key=repo_key, target=branch`

## 流程

1. `GRAPE_BRANCH_GUARD_SHA_PRECHECK=off` 时按原逻辑直接 `merge-base`。
2. 开关开启：
   - `repo_dir` 为空或非目录 → `guard_worktree_unavailable` 告警并返回 `None`，不调用 git。
   - 对 ancestor/descendant 逐项 `cat-file -e <sha>^{commit}`。
   - 存在缺失 → 以 `refs/heads/<target>`（无 target 则用缺失 sha）执行一次 `fetch --no-tags origin`，再复检。
   - 仍缺失 → 经 `WindowDeduper` 节流输出 `guard_sha_unavailable repo=... sha=... target=...`，返回 `None`。
3. 预检通过后执行原 `merge-base --is-ancestor`，返回值语义不变。

## 兼容性

- 既有 `None` → 调用方 fail-closed 处理逻辑不改。
- 新增函数均为模块内部助手；`_reset_sha_unavailable_deduper` 供测试重置窗口状态。
- 节流器使用 `WindowDeduper(60s, max_keys=4096)`，复用 `src/kernel/log_dedupe.py`。