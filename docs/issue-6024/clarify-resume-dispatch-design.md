# Issue #6024 — clarify 续跑派发设计

## 1. 背景与缺陷

`issues clarify` 受理开发者澄清后只做三件事：写任务会话、发 VCS Issue 评论、把
`issue.status` 从 `awaiting_input` 翻回 `processing`。它**没有创建并派发续跑任务**，
于是 awaiting-input 多轮链路会长期停在 `processing`，必须人工 `pipeline trigger`
（A2A）才能续跑。

`#846` 实证：

- round2 完成（`seq=171213`）→ 任务进入 awaiting-input；
- 普通评论 6 分钟无反应；
- `issues clarify` 返回 `ok:true`，`awaiting_input → processing`；
- 之后约 20 分钟 `events_count` 不增长、无新事件/新任务、observability 仍指向
  已 completed 的旧任务；
- 人工 `pipeline trigger` 后秒级派发成功。

结论：A2A / pipeline trigger 通道正常，缺陷局限在 clarify 的续跑派发环节。

## 2. 目标与范围

### 目标

1. clarify 受理续跑后**复用 A2A 同一派发入口**创建并派发新任务。
2. clarify 返回**可判定**的派发结果（`event_seq` / `task_id` / `status`），失败显式报错。
3. resume 与 re-run 语义分离并文档化，消除 `stage_not_advanced` + stalled 的错配。
4. 统一普通 Issue 评论对 awaiting-input 的唤醒口径。

### 不在范围

- 不改 A2A / pipeline trigger 通道本身；
- 不重构任务状态机整体；
- 不新增第二套派发循环或影子派发表。

## 3. 实现

新增 `src/api/a2a_dispatch.py::dispatch_issue_continuation()`：

1. 读取 Issue 当前阶段（`stage/owner_agent`）与场景（`get_issue_scene`），以
   **当前阶段节点**为续跑目标（等用户输入的是这个节点，不是下一个节点）。
2. 用 `append_guarded_a2a_event()` 落 `a2a_event`——与 `POST /api/a2a` 共用同一
   派发门禁（活跃重复/时间窗/跨通道阶段守卫），避免 clarfy 再造一套幂等逻辑。
   clarify 传 `window_seconds=0` 关闭时间窗去重：上一轮 completed 仍在默认 120s
   窗口内时，`find_window_duplicate` 不看 message context 会把秒回误判重复（#846
   快答）；同阶段在跑的阶段守卫（`claim_stage_guard` → `cross_channel_active`）仍保留。
3. 用 `run_a2a_dispatch()` 派发——与 `POST /api/a2a`、排队 drain 共用同一实现。
   派发抛异常或返回 failed 时，显式把已落 running 的事件收口 failed 并释放阶段守卫，
   不留长期 running 事件/被占守卫。本路径固定 `allow_queue=False`，不存在排队分支：
   `run_a2a_dispatch` 的 `{"status":"ok","seq":0}` 是「已 `_fail_event`、无任务」的
   失败约定（auto-select 无可用引擎/异常），必须按 failed 返回，不能当作已派发。
4. 返回结构化结果：

| `status` | 语义 |
|----------|------|
| `dispatched` | 已真正派发（`run_a2a_dispatch` 返回 seq>0）；`event_seq` 为新建事件号，`task_id` 尽力反查 |
| `busy` | 同阶段已有活跃执行持有阶段守卫，本次未建事件/未入队，需终态后重试 |
| `skipped` | Issue 非可续跑态（终态/active 等），未派发 |
| `failed` | 建事件或派发失败（含 ok/seq=0 的无任务失败），事件已收口 failed，`error` 显式给出原因 |

`routes/issues.py::clarify_issue` 在完成「发评论 + 写会话 + 恢复 processing」后调用
该 helper，把 `dispatch` / `event_seq` / `task_id` 回传；`failed` 返回 HTTP 502，
`busy` 返回 HTTP 409（未真正派发，提示终态后重试），不再 `ok:true` 静默卡住或伪报
`resumed=true`。

## 4. resume / re-run 语义（分离并固定）

| 入口 | 适用状态 | 语义 | 是否派发 |
|------|----------|------|----------|
| `POST /api/issues/{id}/resume` | `cancelled` / `failed` | 从最后已完成节点的**下一节点**重跑 | 是（既有 re-dispatch） |
| `issues clarify` | `awaiting_input` / `pending_review` / `processing` | 在**当前 owner 节点**带上用户答复重跑 | 是（本 Issue 新增） |
| 事件页 redispatch / a2a-redo | 终态事件 | 原事件重放，不改 Issue 状态 | 是（事件级重放） |

约定：clarify **只重跑当前节点**，不推 stage；resume **只用于 cancelled/failed**，
不用于 awaiting-input。`stage_not_advanced` 是“任务完成但需求仍在途”的诊断项，
clarify 立刻建出新的 running 任务后，旧任务的该诊断不再表现为链路 stalled。

## 5. 普通 Issue 评论唤醒口径（统一）

统一为**人类真实回复可唤醒**：

- 普通 `issue_comment`（人类作者）命中 awaiting_input 时，webhook 路径
  `_resume_issue_waiting` 恢复为 processing，并由该评论事件本身走主派发链路建任务；
- clarify 评论经平台 VCS 代理发出时台账会命中，但恢复动作优先于台账抑制
  （`_resume_applied` 放行），故同样能派发；
- 为避免“只翻状态不派发”的半唤醒，clarify 作为显式 API 入口额外走
  `dispatch_issue_continuation()`，并回传可判定结果；
- 前端 awaiting-input 任务卡统一提供 clarify 应答入口，普通评论区提示“需续跑请用
  澄清应答”。本 PR 仅改后端派发契约（`dispatch/status/event_seq/task_id/busy`），
  `src/api/frontend/app/src/views/IssuesView.vue` 的应答框展示作为后续前端改动，
  不阻塞本次后端缺陷修复。

## 6. 验收与回归

- `tests/runtime/test_issue_6024_clarify_dispatch.py`
  - helper 落 `a2a_event` 并调用 `run_a2a_dispatch`，返回 `dispatched` + `event_seq`；
  - 派发失败返回 `failed` 且 `error` 非空；
  - clarify 端点回传 `dispatch/event_seq/task_id`，失败返回 502；
  - `#846` 链路：awaiting-input → clarify → 新 `a2a_event` 产生、`events_count` 递增、
    observability 指向新事件。
- 现有 `tests/runtime/test_issue_comment_resume_ledger.py`（普通评论唤醒）保持绿。
