# Plan: Issue #6777 — 归档回放 stale_baseline_dirty 自愈

## 现状（weekly-mys 核对）
- `src/domains/runtime/engine/repogit.py::_decide_baseline_action`：`dirty>0` 且 HEAD
  未包含基线（典型 `ahead=0 behind>0`）时直接返回 `raise / stale_baseline_dirty`，
  纯落后 reset 分支永远走不到。
- `ensure_issue_worktree` 建树后先 `restore_worktree_from_bundle` 回放归档，再
  `ensure_workspace_baseline_materialized` 校验基线；回放把工作区弄脏即触发上述 raise。
- `workspace/reset` 只移除工作区，`.grape/archive/<issue>/` 旧 bundle 仍在，下一轮
  派发再次回放，重置形同无效。

## 实现
1. `_decide_baseline_action` 提前计算 `ahead`；`dirty>0` 时仅 `ahead==0` 返回新动作
   `reset_after_archive`，其余（`ahead>0` / 未知）维持 fail-closed。
2. `ensure_workspace_baseline_materialized` 对 `reset_after_archive`：调用
   `worktree_guard.archive_worktree_before_reset` 幂等归档（bundle + dirty.patch +
   untracked 快照），失败抛 `stale_baseline_archive_failed`；成功后删除已归档未跟踪
   产物并 `reset --hard origin/<base>`。归档侧沿用既有保全语义，不新增旁路。
3. `workspace/reset`：重置前记录该 Issue 该角色的历史归档快照，工作区移除/缺失后
   只删除这些旧快照（新增 `clear_issue_archives`，按 manifest.agent 过滤），保留本次
   清理产生的保全归档；新增 `keep_archive` 显式保留整份归档。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| `ahead==0` 脏树 | 归档后 reset | 无待保护提交，reset 无数据损失 |
| `ahead>0` 脏树 | 继续 raise | rebase 需干净树，不能静默丢提交 |
| reset 归档清理 | 只删重置前旧快照 | 既断回放源，又保留本次保全归档 |
| 未跟踪产物 | 删除已归档项 | `reset --hard` 不清理未跟踪，残留会继续污染 |

## 测试
`tests/runtime/test_issue_6777_stale_baseline_dirty_selfheal.py`：脏树 ahead=0 自愈、
ahead>0 fail-closed、reset 清理旧归档（保留其它角色）、`keep_archive=true` 保留。