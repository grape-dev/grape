# Plan: Issue #5173

## 实现路径
1. 解析层：新增 `_registered_worktree_locks`，解析 `git worktree list --porcelain` 的 `locked [reason]` 行，返回 `{realpath: reason}`（按 `locked` 前缀匹配，兼容带/不带 reason）。
2. 判定层：`classify_worktree_target` 在目录缺失分支先查 locked 登记；仅当前目标路径命中 → `locked_missing`（registered=True），否则维持 absent。
3. 处置层：新增 `_unlock_worktree_registration`——仅对当前目标路径 `git worktree unlock`（未 locked 时空操作，`not locked` 回显视为成功）。`prepare_worktree_target` 新增 locked_missing 分支：留证日志 → unlock → prune → 放行重放。
4. 重放层：`_is_already_exists_collision` 同时匹配 `already exists` 与 `missing but locked worktree`；`_recover_worktree_already_exists` 在 prune 前先 unlock 当前路径，保持幂等。
5. 失败层：新增 `WORKSPACE_WORKTREE_LOCKED`；unlock 失败时 prepare 返回该 error_code，调用方 `mark_degrade_refused`/`_record_worktree_failure` 使用它，并在错误面附人工恢复命令。
6. 观测层：处置成功输出 `workspace.worktree_target_locked_cleaned decision=locked_missing unlocked=<path> registered=…`。

## 误清防护
- unlock 前先经 `classify_worktree_target` 确认登记 realpath == 当前 `(repo, issue, pr, agent)` 目标路径，且 `_unlock_worktree_registration` 内部再次按目标路径命中锁定集合才执行，绝不批量解锁无关登记。

## 测试
- 新增 `tests/runtime/test_issue_5173_locked_missing_worktree.py`（真实本地 git，零网络）：
  - 分类：missing+locked → locked_missing；missing+unregistered → absent；
  - 自愈：ensure_issue_worktree unlock/prune/重放成功后建树可写、登记只剩一条、结构化日志存在；
  - 幂等：二次触发走合法复用不报错；`_recover_worktree_already_exists` 对 locked 登记直接重放成功；
  - 失败码：unlock 失败 → `WORKSPACE_WORKTREE_LOCKED` + 人工恢复指引；
  - 重放匹配：两种 git 原文均命中。

## 兼容性
- 仅新增第五类决策与内部辅助函数，不改既有 legal/residual/conflict 触发条件与对外接口；新错误码独立于 `WORKSPACE_WORKTREE_CONFLICT`，下游按 code 聚合不受影响。