# Spec: Issue #4385 — PR 订阅 fan-out 按 (repo, pr, head_sha, target_branch, skill) 短窗去重

> 目标分支：weekly-mys | 来源：Issue #4385 Spec 评论（comment 203802925）+ 任务分解评论（comment 203869734）

## 目标
PR 更新事件被多个 scene 并行订阅时，同一 `(repo, pr, head_sha, target_branch, skill)` 在去重窗口内只产生一次审查任务；
命中去重/缓存时写入 skip 记录（原因 + 命中任务 seq/报告 id），禁止静默丢派发。

## 范围
- In：fan-out 派发前按四元组键短窗去重；窗口内同键已 completed 报告复用（skip 留痕）；skip/reuse 观测字段固定；
  并发同键派发用 DB 唯一约束原子抢占。
- Out：skill 内部审查逻辑、head 变化重审语义、第二套去重语义。事件账本仍是窗口/状态权威来源，
  仅新增一张小守卫表补「判重 SELECT → 事件落库」竞态窗口（与 #4088 评论派发守卫同模式）。

## 关键设计
- 键：`prrev:{repo_key}|{pr_number}|{head_sha}|{target_branch}|{qa_skill}`（可读前缀便于排查）；
  `target_branch` 取 PR base ref / GitLab target_branch，缺失时为空串（键退化为原四元组）。
  R6-2（#4185 交叠）：同 head_sha 的 retarget 改目标分支 → 新键，不会被旧分支窗口登记吞掉。
- 账本：键写入事件 payload 字段 `_pr_review_dedupe_keys`（skill→key 映射），随事件落 events 表即完成登记。
  判重扫描近期事件：event_type 覆盖 **全部 `PR_EVENT_TYPES` + `a2a_event`**（与闸门生效面一致，
  note_hook_pr/pull_request_review 首派登记同样可扫到）；payload LIKE 粗筛时对 `!`/`%`/`_` 转义
  （`ESCAPE '!'`），命中判定再以 payload 结构化字段精确比对键值，杜绝通配符/子串误命中。
- 原子抢占：`grape_t_pr_review_dedupe_guard`（PK `repo_key + dedupe_hash`，dedupe_hash=键 sha256）
  以 INSERT OR IGNORE 抢占；并发同键仅一方 claimed，抢不到按 duplicate_pr_head 留痕。
  同一事件两通道复用 `claim_token`，自身登记不重复留痕；既有登记均为 failed/cancelled/timeout
  终态时按旧 token+created_at 条件窃取守卫，保持失败立即重派口径。
- 闸门位置：`_match_pr_subscription` + `_filter_pr_sub_matches` 之后、派发之前，覆盖两条通道：
  1.5 bot 预派发（主路由前）与人类主路由（含首场景主事件与 `_dispatch_pr_subscription_extra` 补派）。
- 窗口：`PR_REVIEW_DEDUPE_WINDOW_SECONDS`，默认 600s，允许 300–600 区间（越界收敛 + 告警）；
  守卫 TTL 兜底清理同口径。
- 命中处置：已有 pending/queued/dispatched/running/completed 事件 → skip；
  completed 记 reason=reuse_pr_report（复用=event_skipped 记录 report_id 供追溯，按 Spec 不做二次投递），
  其余记 duplicate_pr_head；failed/cancelled/timeout 允许立即重派（与 a2a_dispatch_guard 口径一致）。
- head_sha 缺失（老 webhook/无 sha payload）→ 闸门关闭，行为与现状一致（回归保障）。
- head_sha 变化 → 新键 → 正常触发一次新审查；窗口过期 → 键过期可重派。
- 目标分支变化（同 head_sha，retarget）→ 新键 → 按新目标分支重新触发一次审查（#4185）。

## 验收标准
- 同一 (repo, pr, head_sha, target_branch, skill) 窗口内只派发一次（含跨 scene 并行订阅）
- retarget（同 head_sha、改目标分支）不被旧目标分支的去重登记吞掉，且同新分支重复 webhook 仍去重
- 命中记录含 key/reason/existing_task_seq/report_id（event_skipped + 日志）
- head 变化正常重审不受影响；现有 a2a 派发/事件路由回归通过
- 并发相同 webhook 同时到达时仅一方派发（DB 唯一守卫原子抢占），另一方差 dedupe skip 留痕
- skill/repo 名含 `_`/`%` 时不发生 LIKE 通配符误命中；note_hook_pr/pull_request_review 首派登记可被后续同族事件扫描
