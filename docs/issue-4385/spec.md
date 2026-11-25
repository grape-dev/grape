# Spec: Issue #4385 — PR 订阅 fan-out 按 (repo, pr, head_sha, skill) 短窗去重

> 目标分支：weekly-mys | 来源：Issue #4385 Spec 评论（comment 203802925）+ 任务分解评论（comment 203869734）

## 目标
PR 更新事件被多个 scene 并行订阅时，同一 `(repo, pr, head_sha, skill)` 在去重窗口内只产生一次审查任务；
命中去重/缓存时写入 skip 记录（原因 + 命中任务 seq/报告 id），禁止静默丢派发。

## 范围
- In：fan-out 派发前按四元组键短窗去重；窗口内同键已 completed 报告复用（skip 留痕）；skip/reuse 观测字段固定。
- Out：skill 内部审查逻辑、head 变化重审语义、库表迁移（复用 events 账本 + event_skipped 既有模式，不新建第二套去重语义）。

## 关键设计
- 键：`prrev:{repo_key}|{pr_number}|{head_sha}|{qa_skill}`（可读前缀便于排查）。
- 账本：键写入事件 payload 字段 `_pr_review_dedupe_keys`（skill→key 映射），随事件落 events 表即完成登记；
  判重扫描近期 PR/QA 事件 payload LIKE 匹配，无需新表（#3349 本地台账幂等查重同模式）。
- 闸门位置：`_match_pr_subscription` + `_filter_pr_sub_matches` 之后、派发之前，覆盖两条通道：
  1.5 bot 预派发（主路由前）与人类主路由（含首场景主事件与 `_dispatch_pr_subscription_extra` 补派）。
- 窗口：`PR_REVIEW_DEDUPE_WINDOW_SECONDS`，默认 600s，允许 300–600 区间（越界收敛 + 告警）。
- 命中处置：已有 pending/queued/dispatched/running/completed 事件 → skip；
  completed 记 reason=reuse_pr_report（报告复用），其余记 duplicate_pr_head；
  failed/cancelled/timeout 允许立即重派（与 a2a_dispatch_guard 口径一致）。
- head_sha 缺失（老 webhook/无 sha payload）→ 闸门关闭，行为与现状一致（回归保障）。
- head_sha 变化 → 新键 → 正常触发一次新审查；窗口过期 → 键过期可重派。

## 验收标准
- 同一 (repo, pr, head_sha, skill) 窗口内只派发一次（含跨 scene 并行订阅）
- 命中记录含 key/reason/existing_task_seq/report_id（event_skipped + 日志）
- head 变化正常重审不受影响；现有 a2a 派发/事件路由回归通过
