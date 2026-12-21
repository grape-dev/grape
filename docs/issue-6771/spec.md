# Spec — Issue #6771 无 PR 任务派发基线/提交绑定/可写工作区

## 目标

让「无现存 PR 的新制作任务」从派发到执行可闭环：派发快照带权威
`target_base_sha`（含来源/解析时点），`pr_number=0` 不被当作真实 PR，
执行任务提交绑定可回读，任务工作区可写；并把「规范/基线 ready」与
「运行环境 ready」分开呈现。

## 现状缺口

- 派发载荷 `pr_number=0`（数字或字符串）在构建 sha 权威时被当成真实 PR 查询，
  得到 `delivery_sha_error=invalid_pr_number` 并跳过分支 tip 解析。
- `POST /api/a2a/base-sha/resolve` 直接以 `invalid_pr` 拒绝 `pr_number=0`，
  建 PR 卡无法用自身卡片值调用这条解析出口。
- 解析出口只按 issue/PR 锚点定位，执行任务卡没有 `task_id` 形态入口；且
  解析成功与否不区分任务提交绑定/工作区是否已就绪。

## 期望行为

- `pr_number=0`/空/`#0` 归一为「无 PR」，按目标分支远端 tip / 已有快照解析，
  不产出 `invalid_pr_number`。
- 解析出口接受 `pr_number=0`（不再 400），命中即回写快照。
- 解析出口接受可选 `task_id`：反查任务所属需求/派发事件，并回读 commit binding，
  以 `spec_ready` / `environment_ready` 两个独立字段区分「基线 ready」与
  「运行环境 ready」；`environment_ready` 仅在 `runtime_binding=verified` 时为真。

## 验收

- [x] `build_sha_authority_payload` 对 `pr_number=0`/`"0"` 走分支 tip 解析，无
  `invalid_pr_number`。
- [x] 解析端点接受 `pr_number=0` 并回写 `target_base_sha`。
- [x] 携 `task_id` 时返回 `runtime_binding` / `environment_ready`，且与
  `spec_ready` 独立；仓库不一致显式拒绝。
- [x] 既有测试通过，新增测试覆盖上述路径。

## 范围外

- 不关闭沙箱、不放宽只读保护；不自动合并 PR；不改写历史 unresolved 事件。
- 不调整 VCS 平台侧分支/SHA 计算。