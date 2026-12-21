# Plan: Issue #7255 — head.sha 来源标注与派发锚点二次校验

## 方案概述
把「来源」与「新鲜度」拆开：`head.sha` 只在确证取到远端 tip 时重写，否则保留记录值并标
stale；PR 审查任务在 claim 前对 head 锚点再做一次取号与一致性校验，用 #4385 去重键作为
第二道闸。

## 实现路径

### 1. vcs/pr_resync.py — 来源语义
- `_provider_branch_tip` 区分 `push`（权威推送 tip）、`cache`(读侧缓存快照)、
  `branch`/`branches`/`commits`（实时）。`cache` 不再直接冒充远端 tip。
- `head_sync_fields(..., tip_source)`：`cache` 且与记录值不一致 → `provider_snapshot_stale`；
  实时/推送来源不一致 → `head_sha_mismatch`。
- `apply_head_sync(..., tip_source)`：
  - `head_sha_mismatch` → 重写 `head.sha` 为远端 tip，`head_sha_source=remote_branch_tip`；
  - `provider_snapshot_stale` → 保留 `head.sha`，写 `recorded_head_sha` /
    `remote_head_sha` / `head_stale_reason=provider_snapshot_stale`。
- `mark_head_unresolved` 标 `head_tip_unresolved`（远端 tip 完全不可解析，既非实时
  tip 也非缓存快照，不误标 `provider_snapshot_stale`）。

### 2. api/git_repo_api.py — 回源确认
- `_provider_branch_tip(..., use_cache)` 支持跳过缓存直查实时分支。
- `_pull_head_context`：tip 来自缓存快照（无论是否与记录 head 相等）→ 跳过缓存查实时 tip 确认；实时不可用
  则保留 `cache` 来源（fail-open），由 `head_sync_fields` 标 stale。
- `get_pull` / `refresh_pull` 把 `ctx.source` 传入 `apply_head_sync`。

### 3. pipeline/event_pipeline.py — claim 前二次校验
- 新增 `revalidate_pr_review_anchor(repo_key, evt, event_type, qa_skill, live_sha, seq)`：
  - 取事件锚点 + 实时 head（`resolve_pr_head_from_api`）；
  - 一致 → `aligned`；无法取号 → `anchor_unresolved`（fail-open）；
  - 锚点过期 → 用 `_pr_review_dedupe_key(repo,pr,live,target_branch,skill)` 查窗口：
    - 已有其它活跃/完成事件在审该 live head → `superseded`（应由调用方终止旧任务）；
    - 否则刷新 `evt` 锚点为 live head 并把新键登记到账本 → `refreshed`。
- `_revalidate_queued_pr_review_anchor`：从 `_a2a_queue.dispatch` 取 evt/skill，仅对 qa 生效。
- `_claim_and_dispatch_queued`：claim 后、派发前调用二次校验；`superseded` → `event_skipped`
  留痕 + 事件置 `superseded`，不再派发。

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 缓存快照是否覆盖 head | 覆盖 / 保留记录值 | 保留记录值 + 标 stale | 缓存可能本身滞后，不冒充权威 tip |
| 二次校验时机 | 仅派发期 / 派发+claim | 两处都有 | 排队延迟客观存在 |
| 过期锚点处置 | 继续跑 / 终止 / 刷新 | 优先刷新；已被覆盖才终止 | 覆盖不丢且不重复出报告 |

## 测试
- `tests/api/test_issue_5204_pr_head_resync.py`：cache 来源 stale 标注、回源确认、实时不可用降级。
- `tests/runtime/test_issue_7255_pr_review_anchor.py`：aligned / unresolved / refreshed /
  superseded / 排队期 head 前移不重复审查 / completed 复用。
- 回归 `test_issue_4385_pr_review_dedupe.py` 去重窗口。