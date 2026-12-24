# Plan: Issue #4133 — issue_comment 派发按 comment id 幂等去重

## 方案概述
新增「评论派发账本」：一张按 `(repo_key, issue_id, agent_type, comment_id, source_comment_id)`
唯一的表，同时承载两类事实：

- **入口观察行**（`agent_type=''`, `decision='observed'`）：每条 `issue_comment` 到达即
  登记平台评论时间、作者、来源 comment id、是否止链声明。自循环/终态抑制等提前返回
  的事件也登记，这样「更晚的评论」在派发判定时一定可见。
- **派发行**（真实 `agent_type`, `decision='dispatched'|'stale'`）：幂等抢占与陈旧件
  判定结果。

账本**不设过期**：comment id 在平台上不可变，同一条评论对一个 Agent 只应派发一次；
已派发事件处于 `failed/cancelled/timeout` 时允许本事件接管（与 #4088/#5480 的
可重试口径一致）；事件行已不存在按「已派发」处理。这样 #4088 的 1h 窗口过期后旧件不再被重新派发。

## 判定流程（`claim_comment_dispatch`）
1. 键不全（无 repo/agent/comment/seq）→ `no_key`，放行。
2. 精确行存在：
   - `decision='stale'` → 返回 stale，并回显真正的更晚评论（`stale_by_comment_id`）及其
     已派发事件 seq（不把旧件自身 id/seq 当取证字段，不复活旧件）；
   - `decision='dispatched'` 且绑定事件非可重试终态 → `duplicate`；
   - 绑定事件可重试终态/行不存在 → 删旧行后重新抢占（接管）。
3. 同链观察行（按 `source_comment_id` 回溯到根评论判定同链）中存在 `comment_ts` 更晚、
   且（同作者 或 止链声明）的评论 → 经竞态插行记 `decision='stale'` 并保存
   `stale_by_comment_id` 返回 stale（撞行按 stale/duplicate 短路）；跨链评论不参与陈旧判定。
4. 否则记 `decision='dispatched'` 并绑定本次 `event_seq` → `claimed`。
5. 台账异常 → `degraded`，放行（fail-open，由 #4088/#5480 窗口闸门兜底）。

账本所有读写统一使用 canonical issue_id（空串 → `#0`），与事件落库口径一致；重派侧按
事件行 issue_id 与来源 comment id 查询账本，空 issue_id 不再绕过闸门。时间戳缺失时
不判陈旧（放行，不乱杀）。

## 止链识别（保守）
`is_chain_terminal_comment(text)`：正文包含链语义标记（止链/止环/链路终点/链终点/
链路终止/end of chain/chain end/no further reply）**且**不含问号（`?`/`？`）时为真。
标记逐字匹配、问句一律不判止链；不确定按正常派发。

## 接入点
- `_stage_admit`：actor 解析之后、终态/自循环守卫之前登记观察行（`issue_comment`）。
- `_stage_dispatch_2`：接管守门之后、#5480 闸门之前做账本判定；命中 `duplicate` /
  `stale` → `mark_comment_dispatch_skipped` + `append_skipped_event`（detail 带
  `comment_id` 与 `decision`）并短路，不建任务段。
- `_redispatch_self_loop_and_dedup_guards`（`pipeline/redispatch_flow.py`）：在 #4088
  重派闸门之后加账本闸门；已派发/stale 的评论拒绝重派并回显命中事件 seq（同 seq
  自身恢复放行）；stale 回显真实更晚评论 `newer_comment_id` 与更晚评论已派发事件
  seq（未派发回显 unknown）。

## 迁移
`src/domains/runtime/migrations/comment_dispatch_ledger.py`（202612230002，kind=safe，
domains=("runtime",)）建表 + post_check 探列；`src/api/db_setup.py` 注册。存量库（已盖
legacy stamp）只跑登记迁移，仅进 `_NEW_TABLES` 无效——与 #4088/#6880 同型教训。

## 影响与风险
- 只在 `issue_comment` 生效；`note_hook_pr` 沿用 #6880 台账，不叠加。
- 误伤面：同评论同 Agent 才判重；陈旧件需要更晚同作者或止链评论，且时间戳可读。
- 账本读写单次查询/写入，异常 fail-open，不阻断主派发链路。