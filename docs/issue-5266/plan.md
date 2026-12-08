# Plan: Issue #5266 — dirty.patch 自动对账

## 切入点
`src/domains/runtime/engine/repogit.py::ensure_issue_worktree` 在红线 commit 回放
（`restore_worktree_from_bundle` / 分支 ref 复用）之后、平台物化目录恢复之前，
调用 `worktree_guard.reconcile_archived_dirty_patch`。仅作者类 agent 的新建基线
worktree 执行，不动 inspector 审查基线。

## 对账流程（`worktree_guard.reconcile_archived_dirty_patch`）
1. 定位 archive dirty.patch（重置记录 → 扫描 archive/{issue}/* 取最新）。
2. 无补丁 / 空补丁 / 工作区缺失 → `skipped`（幂等零副作用）。
3. `git apply --reverse --check` 成功 → 改动已在工作区 → `skipped`（already_applied）。
4. `git apply --check` + `git apply` 成功 → `clean`。
5. 否则 `git apply --reject` 保留 `.rej`/冲突标记 → `conflict` + conflict_files。

回执字段：`status / reason / patch_path / file_count / files / conflict_files /
applied_at`，写回重置记录 `dirty_patch_reconcile` 与归档 `manifest.json`。

## 上下文注入（`worktree_guard.inject_reset_context`）
- env：`GRAPE_WORKTREE_DIRTY_PATCH_INFO`（回执 JSON）、
  `GRAPE_WORKTREE_DIRTY_PATCH_ACTION`（clean/conflict 行动项 JSON）。
- prompt：clean 提示「已 auto-apply，勿重写」；conflict 显式告警「现场已保留，
  先解决冲突再继续」；already_applied 提示无需重复 apply。
- 不再依赖 Agent 解析 `GRAPE_WORKTREE_RESET_INFO` 的一次性 notice。

## 风险
- 自动 apply 与红线提交冲突 → 保留现场 + 告警，交 Agent 决策。
- 二次 apply 污染 → 反向 check 幂等跳过。
- 核心恢复链路回归 → 仅在回放后追加一步，失败不阻断建树。