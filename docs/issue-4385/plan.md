# Plan: Issue #4385 实现方案

## 改动面（全部位于 src/domains/runtime/pipeline/event_pipeline.py）

### 新增（PR 订阅节，`_filter_pr_sub_matches` 之后）
1. `PR_REVIEW_DEDUPE_WINDOW_SECONDS` 读取函数：默认 600，clamp [300,600]，非法值告警回退。
2. `resolve_pr_head_sha(evt)`：兼容 `pull_request.head.sha` / `pull_request.sha` /
   `object_attributes.last_commit.id|.sha` / `object_attributes.sha` / `commits[-1].id`；
   结果缓存 `evt["_pr_sub_head_sha"]`。
3. `_pr_review_dedupe_key(repo_key, pr_number, head_sha, skill)`：四元组键（可读）。
4. `_find_pr_review_dedupe_hit(repo_key, key, window)`：扫描近期事件行
   （event_type ∈ {a2a_event, pull_request_opened, pull_request_updated}，seq DESC LIMIT 200），
   payload LIKE `%"<key>"`（带引号闭合，避免 skill 前缀误命中）；
   created_at 经 normalize_event_time 归一 UTC 后比对窗口；命中返回 {seq, status, created_at}。
5. `_record_pr_review_skip(...)`：reason=reuse_pr_report（completed）/duplicate_pr_head（其余活跃），
   detail 固定 `key=... reason=... existing_task_seq=... report_id=... status=...`；
   report_id 优先取 agent_tasks.id（event_seq 关联），取不到回退事件 seq；
   写 event_skipped（issue_id=`#pr_{pr}`）+ log.info。
6. `_gate_pr_review_matches(repo_key, evt, event_type, matches)`：
   head_sha/pr 缺失或窗口非法 → 原样放行（闸门关闭）；
   逐 match 计键查询，命中丢弃并留痕，未命中登记键到 `evt["payload"]["_pr_review_dedupe_keys"]`。

### 接线（两个调用点，均在派发前）
- 1.5 bot 预匹配：`_filter_pr_sub_matches` 过滤留痕之后、预派发循环之前。
- 主路由：bound-issue 过滤留痕 + `_pr_sub_early_dispatched` 兜底去重之后、
  `if _pr_sub_matches:` 派发分支之前。

### 登记即落库
键写入 evt payload（同一 dict 引用），主路由主事件（append_event）与
`_dispatch_pr_subscription_extra`（`_payload_with_account` 复制）落库时自然携带 → events 行即账本。

## 语义边界
- 不改 `_filter_pr_sub_matches`（同事件同 skill 去重）、merge/no-commit 不订阅、head 变化重审。
- failed/cancelled/timeout 不算命中（允许重派），与 a2a_dispatch_guard `_WINDOW_DEDUP_STATUS` 口径互补。

## 测试计划（tests/runtime/test_issue_4385_pr_review_dedupe.py）
T5 用例：同 head 重复 webhook 窗口内跳过并留痕；跨 skill 多 scene 单次派发后重复 webhook 全跳过；
换 head 正常派发；窗口过期可重派（回溯 created_at）；completed 复用 reason=reuse_pr_report + report_id；
skip detail 字段齐全；无 head_sha 行为不变（回归）；既有 multiscene/#318 用例回归。

### 审查修复轮（Round 2）
- LIKE 通配符：`_pr_review_like_escape` 转义 `!`/`%`/`_` + `ESCAPE '!'`，命中判定改用
  `_payload_has_exact_dedupe_key` 结构化精确比对（粗筛只缩小候选集）。
- 非原子竞态：新增 `grape_t_pr_review_dedupe_guard`（PK `repo_key + dedupe_hash`）+
  `claim_pr_review_dedupe_guard` INSERT OR IGNORE 原子抢占；同事件复用 claim_token；
  failed/cancelled/timeout 登记按旧 token+created_at 条件窃取守卫（保持立即重派）。
- 生效面/扫描面统一：扫描 event_type 覆盖 `PR_EVENT_TYPES + a2a_event`。
- evt 内去重留痕改为 list（不再放 set），避免 evt 浅拷贝进事件 JSON 时的序列化风险。
- 测试新增：LIKE `_`/`%` 不误命中、note_hook_pr/pull_request_review 族命中、守卫唯一抢占、
  并发 in-flight 第二事件拦截、failed 登记窃取守卫重派。

### 审查修复轮（Round 3，QA 第二轮复审遗留 Required）
- 条件窃取期望值改为「账本登记记录」：claim_token 随派发事件 payload 落库
  （`_pr_review_dedupe_claim_token`）；终态重试用登记事件记录的旧 token 作
  expected，**禁止读当前守卫行**——SELECT 与 UPDATE 同锁恒相等，旧实现
  「读守卫行→传 expected」等于无条件窃取：W2 抢到守卫但事件未落库时，W3
  读到 W2 新 token 仍能窃走 → 两方都派发。
- 当前守卫 token ≠ 登记记录 = 并发 in-flight → 不窃取，claim 失败走 skip 留痕
  （status=in_flight）；登记无 token（升级前旧事件）同样不窃取（fail-closed，
  窗口后自愈）。`claim_pr_review_dedupe_guard` 的 expected_created_at 留空
  （token 已精确）。
- 孤儿守卫（抢到守卫后主路由前异常）：补测锁定行为——窗口内 fail-closed 拦截
  并留痕，窗口过后 claim 前先删过期守卫行自愈放行。
- 测试新增：failed 登记+守卫被另一 token 抢占 → 第二闸门必 skip；无 token
  旧登记 fail-closed；孤儿守卫拦截+窗口自愈。

### 审查修复轮（Round 4，QA 第六轮复审 Required）
- R6-1 前端棘轮半同步：dashboard-view 源清单/指纹已变但页面 `?v=` 仍停 95、注入 CSS
  `?v=` 停 75、i18n cacheVer 与登记值脱节 → 用 `scripts/recompute_frontend_bundle_ratchet.py`
  按真实树抬页面版本到 96、同步 FROZEN/SHIPPED；注入 CSS `?v=` 抬到 76；四页 cacheVer
  抬到登记值（index 98 / admin 20261125-6 / register+forgot 77）。
- R6-2 retarget×dedupe 交叠：去重键从四元组扩为 `(repo, pr, head_sha, target_branch, skill)`。
  新增 `resolve_pr_target_branch(evt)` 兼容 `pull_request.base.ref` / GitLab target_branch /
  `object_attributes.target_branch`；target_branch 缺失时为空串保持旧键语义。同 head_sha
  改目标分支（#4185 retarget）产生新键，窗口内旧分支登记不再吞掉新分支审查。
- 测试新增：retarget 同 head 新目标分支正常派发、retarget 后同新分支重复 webhook 仍去重。
