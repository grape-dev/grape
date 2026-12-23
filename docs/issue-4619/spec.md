# Spec: Issue #4619 — 任务超时自动重试丢失未提交的工作区改动

## Objective
coding 任务超时被自动重试时，在 worktree 被重置前把本轮未提交改动保活为
任务级 WIP 快照；同机接管/requeue 终止前同样保活。重试启动时检测快照并给出
恢复入口。干净工作区不产生空快照。

## In Scope
- 普通引擎超时自动重试边界（`_will_retry=True`）保存 WIP：`git stash create`
  产出的 WIP commit + 未跟踪文件级快照，不进入全局 stash 栈、不改工作区。
- 同机接管/requeue 终止前（`takeover.start_takeover` /
  `terminate_for_requeue`）保存同一任务级 WIP 快照；快照随工作区所在机器。
- WIP 与原任务/Issue 绑定：ref `refs/grape/wip/<task_id>`，记录
  `{archive}/{issue}/wip-<task_id>/wip.json`
  （base/base_branch/head/branch/dirty/untracked），并校验 HEAD 与 base 关系。
- 下一轮派发注入恢复提示与命令入口（`git stash apply <commit>` + 未跟踪目录），
  不自动应用，避免过期改动静默叠到新基线；恢复成功后清理 WIP ref 与归档。
- 非 issue worktree / 仓库或 agent 不匹配 / 扫描失败 / stash 失败 /
  未跟踪无法完整保全 / 写入失败时 fail-closed，不产「已保全」记录。
- 陈旧 WIP 归档由 cleanup 回收，避免无上限累积。

## Out of Scope
- 云沙箱路径：沙箱内无本地 worktree、执行函数无超时自动重试，不产生本地 WIP。
- 会话初始化阶段的 git reset 路径（#881/#916 已闭环）。
- coding 技能纪律文本（拆单）。
- 跨 worker 的文件系统级迁移（WIP 快照随工作区所在机器）。

## Acceptance Criteria
- [x] 超时重试前有未提交改动 → 重试后可从 WIP 快照恢复，diff 与上一轮一致。
- [x] 重试启动有恢复提示/入口，快照记录并校验工作区与 base 关系。
- [x] 干净工作区不产生 WIP ref/记录。
- [x] WIP 绑定原任务/Issue（ref 与元数据可查）。
- [x] 回归测试覆盖「超时接线 → 快照 → 重置丢失 → 恢复」链路。
- [x] 接管/requeue 路径与清理回收覆盖。
