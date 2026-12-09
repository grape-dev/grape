# Spec: Issue #2136 — 执行端工作区必须从基线重新物化并写入工作区身份

> Target branch: `weekly-mys` | Developability: ready

## Objective
执行端（worker/direct）在每个任务开工时，工作区必须可证明与仓库基线一致：
- 物化/复用工作区时比对 HEAD 与 `origin/<baseline>`，陈旧则重新物化，失败显式报错；
- submodule 状态做显式决策（`init --recursive` 或显式置空并记录策略）；
- 任务开始事件写入工作区身份（`head_sha` + `submodule_status`）。

## 背景（现象与影响）
执行端工作区是「一次性物化、跨任务复用」的旧快照。仓库侧结构性改动
（目录转 submodule、移出主仓）永远到不了已物化的旧工作区，导致执行端仍能读到
本不该存在的文件；所有「上下文注入/隔离」类实验变量不可信。

## Scope
### In Scope
- 工作区快照与 `origin/<baseline>` 比对；纯落后（ahead=0）显式 `reset --hard` 重物化；
- 无基线解析/重物化失败 → `WorkspaceBaselineError` 显式失败（禁止静默复用）；
- submodule 显式策略：默认 `empty`（deinit 清空，杜绝旧内容泄漏），可选 `init`；
- 工作区标记与任务开始事件写入 `head_sha` / `submodule_status`。

### Out of Scope
- 选择性物化/部分同步（#2052）；
- Agent 业务逻辑与上下文注入策略本身。

## Technical Approach
1. `repogit.workspace_baseline_state()` 量化 HEAD 相对 `origin/<base>` 的 ahead/behind
   与 `contains_baseline`；`ensure_workspace_baseline_materialized()` 对纯落后快照
   重物化，失败抛结构化错误。有本地提交（ahead>0）交给既有 preserve+rebase 自愈。
2. `apply_workspace_submodule_strategy()` 按 `GRAPE_WORKSPACE_SUBMODULE_STRATEGY`
   执行 `empty`（默认）或 `init`，结果与 `git submodule status` 落标记。
3. `workspace_identity()` 汇总身份；`_write_workspace_marker()` 落盘；
   direct 路径 `merge_event_payload`、worker 路径经 `client.task_start` 携带
   `workspace_identity`（单一投递路径），服务端 `/start` 并入任务开始事件 payload。

## Acceptance Criteria
- [x] 任务开始事件包含 `head_sha` 与 `submodule_status` 字段；
- [x] 工作区 HEAD 与 `origin/weekly-mys` 不一致（纯落后）时不再静默复用，重物化失败显式报错；
- [x] submodule 状态按显式决策执行并记录，无沉默沿用旧内容；
- [x] 隔离/过滤类实验可通过事件字段验证执行端实际版本；
- [x] 新增测试覆盖比对/重物化/submodule 策略/身份写入，现有测试通过。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 每任务比对/重物化耗时 | Med | 命中基线快速跳过；仅纯落后触发 |
| 有本地提交被误会重物化 | High | ahead>0 不重建，沿用既有 rebase 自愈 |
| submodule init 失败 | High | 默认 empty；init 失败显式记录策略与原因 |
| 只读 gitdir 无法重物化 | Med | 沿用 #2245 只读降级语义，标注 readonly_degraded |