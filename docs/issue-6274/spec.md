# Issue #6274 — Autopilot 纯指令定时任务执行边界 + 调度补强（实现版 Spec）

> 来源：Issue #6274 既有平台侧 Spec（评论 207981231）与 Issue Agent 承接确认（评论 207984239）。
> 目标合入分支：`weekly-mys`。本 Issue 只落地问题 3/4；问题 1/2 为非开发需求，仅落文档。

## 问题 1/2（非开发，结论入文档）

- 纯指令定时任务（留空 Skill）默认没有 git worktree，不能 clone → 改 → commit → push → 建 PR；
  具备评论 / 标签 / 关闭 / 卡片评审等 API 级写。
- `grape issues cancel` 不存在，正确命令是 `git-repo issues close` / `issues review-reject` /
  `issues review-pass`；`issues cancel` 未生效的根因是命令不存在（Agent 静默跳过）。

## 问题 3：coding 同段在途 PR 阻塞判定 + 告警 + 可配超时解除串行

目标：为「同段恒 1 个在途 PR」补上**可观测的阻塞判定**与**可配的超时解除串行**，避免后序
issue 因前序 PR 长期待 review 而永久无 PR。

实现口径（平台侧）：

- 数据源：`events` 表 PR 生命周期事件（`pull_request_opened` / `pull_request_merged` /
  `pull_request_closed`），按 `(repo_key, pr_number)` 取**最新一条**事件状态；最新态为
  `opened` 且已持续超过阈值 → 判定为「在途阻塞 PR」。
- 阈值：`GRAPE_SERIAL_PR_BLOCK_HOURS`，默认 `4` 小时（可配）。
- 告警：复用既有告警基础设施（`obs_alert_rules` / `obs_alert_events` 的阈值+去重+静默生命周期），
  新增应用内指标 `serial_pr_blocked` 与种子规则 `serial_pr_blocked`（warning，仓库维度，
  带 `for_sec` 去抖）。事件值 = 该仓库超过阈值的在途 PR 数，详情含 PR 号与最长阻塞时长。
- 超时解除串行：`GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT`，默认关闭。
  - 关闭（默认）：超阈值在途 PR 计入 `serial_pr_blocked` 并告警，后序 issue 保持串行等待。
  - 开启：超阈值后不再判为阻塞（指标归 0，告警自动 resolved），后序 issue 可先建 PR。
  - 平台通过 `serial_pr_release_allowed()` 暴露判定，coding 侧据此放行。

## 问题 4：Autopilot 定时任务复用 repo 级技能

目标：定时任务技能候选支持当前仓库 repo 级技能，并明确「纯指令模式」与 `agent_type=auto` 的关系。

现状根因：前端技能选择器固定请求 `/skills?agent_type=auto`，后端 `skill_search` 对
`agent_type` 做**严格等值**过滤；全平台 `agent_type='auto'` 技能为 0，所以下拉恒空，
repo 级技能选不到。

实现口径：

1. 新增 Autopilot 专用候选接口 `/api/autopilot/skill-candidates`，候选集合 =
   当前仓库 repo 级技能（`scope='repo'`，`owner_id=当前 repo_key`，**不限 agent_type**）
   ∪ 通用技能（`scope` 为 official 或本人 user，且 `agent_type ∈ {'', 'auto'}`）。
2. 前端定时任务技能选择器改调该接口；留空 Skill 仍等价纯指令模式（仅 API 级写）。
3. 选中 repo 级技能后按该技能声明的流程执行：调度器入队前的 `resolve_skill_id`（repo → official，
   禁个人档）与工位物化链路已按 repo scope 解析，本次补测试固化该行为。
4. 文档增加「定时任务技能选择」一节，说明 auto 类型 ≠ 纯指令模式。

## 验收

- [x] 超过阈值的在途 PR 可被判定并进入 `serial_pr_blocked` 指标（含 repo / PR / 时长）
- [x] 告警复用时序去重/静默（既有 `obs_alert_events` 生命周期），不重复轰炸
- [x] `GRAPE_SERIAL_PR_RELEASE_ON_TIMEOUT` 可配，开启后超时不再判阻塞
- [x] 定时任务技能下拉可见当前仓库 repo 级技能（新候选接口覆盖 repo scope）
- [x] 选中 repo 级技能后调度器按 name 解析到 repo scope（测试固化）
- [x] 文档写明纯指令模式可用写操作清单与 `grape skills list --agent_type auto` 为空的原因