# Issue #6148 Plan — 会话启动按位置迁移 coding gitdir

## 方案

复用 `#6014` 已实现的按位置迁移能力（`gitdir_in_shared_base` + `prefer_session`），
把触发点从「仅复用路径」扩展到「会话启动入口」：

1. `repogit.inject_git_write_context`：
   - 仅写型会话（非 inspector，即 coding/sre）尝试提前迁移；
   - 条件：gitdir 位于共享 `codebase`（`gitdir_in_shared_base`）**且**进程写探测报告可写
     （`probe_git_write`）——此形态正是「进程可写、会话沙箱只读」的误判场景；
   - 条件命中 → `ensure_worktree_git_writable(..., prefer_session=True)`；
   - 否则维持原调用（探测已判只读时沿用既有单次迁移/降级路径，不新增重试）。
2. qa 等只读校验型会话：`is_inspector_agent` 为真时不触发提前迁移，保持原只读布局。
3. 回滚：`GRAPE_PRESET_GITDIR_SESSION=0` 关闭按位置迁移（既有开关）。

## 影响面

- `src/domains/runtime/engine/repogit.py`：会话启动入口新增按位置迁移判定。
- `tests/runtime/test_issue_6148_coding_gitdir_session.py`：新增回归。
- `tests/runtime/test_issue_6014_preset_gitdir.py`：inject 相关 mock 兼容新 kwarg。
- `docs/issue-4972/degradation-path.md`：更新新建 worktree 的迁移时机说明。

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| 迁移改变 qa 只读布局 | inspector 会话不触发提前迁移 + 回归用例 |
| 只读场景重复迁移尝试 | 仅在进程探测可写时提前迁移；只读沿用单次路径 |
| 基线被写坏 | 对象库仍经 alternates 只读共享；基线目录不变 |
| 迁移失败 | 既有 `#6014` 失败可观测路径 + `#4972` 只读降级 |