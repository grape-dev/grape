# Spec: Issue #7255 — pulls get head.sha 口径与 PR 订阅派发锚点过期

> Status: ready | Baseline: weekly-mys | Source: Issue Agent Spec (comment 211147318)

## Objective
1. `git-repo pulls get` 的 `head.sha` 必须与分支真实 tip 一致；只能取到缓存快照时显式
   标注来源为 `provider_snapshot_stale`，并给出 `recorded_head_sha` / `remote_head_sha`
   与作用原因，不得标 `remote_branch_tip`。
2. PR 审查任务在 claim/启动前对 head 锚点做二次取号与一致性校验；锚点过期时刷新重派
   或终止旧任务，杜绝以旧 head 产出重复审查。

## Scope
- `src/domains/runtime/vcs/pr_resync.py`：来源/stale 标注语义。
- `src/domains/runtime/pipeline/event_pipeline.py`：claim 前二次校验 + `_pr_review_dedupe_key` 第二道闸。
- `src/api/git_repo_api.py`：把 tip 来源透传到 head 同步（只要 tip 来自缓存快照就回源实时确认，不限于与记录 head 冲突时）。

## Out of Scope
- 不改 CLI 子命令与参数形态；不重写 QA 报告结论口径；不改 mergeable 采集链路。

## Acceptance Criteria
- [x] 只要 head.sha 仅来自缓存快照（无论是否与记录 head 相等）都回源实时 tip；实时不可得时
      保留记录值并标注 `provider_snapshot_stale`，`head.sha` 与真实分支 tip 一致
- [x] 只能取到缓存快照时 `head_sha_source != remote_branch_tip`，并给出
      `recorded_head_sha` / `remote_head_sha` / `head_stale_reason`
- [x] 排队期 head 前移：claim 前二次校验刷新锚点或终止旧任务，不再以旧 head 出报告
- [x] 锚点刷新后成为交付 head 权威来源：provider 详情滞后时，派发 env 的
      交付 head（`GRAPE_REVIEW_HEAD_SHA` / `delivery_sha`）取刷新锚点而非旧快照，
      避免以旧 head 出报告、又让真实 live head 因新键已登记被误判 superseded
- [x] #4385 `(repo,pr,head_sha,target_branch,skill)` 去重窗口回归不破
- [x] 新增测试覆盖 stale head 与排队期 head 前移两场景

## Risks & Mitigations
| Risk | Impact | Mitigation |
|---|---|---|
| 终止旧任务丢审查覆盖 | Med | 仅当 live head 已有其它活跃/完成事件在审时才 superseded 终止 |
| 二次取号误伤非 PR 任务 | Med | 无锚点/无技能/取号失败一律 fail-open 放行 |