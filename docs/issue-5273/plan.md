# Plan: Issue #5273

## 现状与缺口（weekly-mys 基线）

- 已有 `takeover.abort_active_takeover_for_task`（吊销 tko_ + generation+1 + admin_action 审计），
  但仅被 `cancel_task`（外部取消）调用；非人工重派路径（`scheduler._requeue_no_progress`、
  `service.requeue_task`、`transient_retry._do_requeue`、`sweep_no_session`）在写前未显式终止旧执行。
- #5161 已在 requeue 前重建工作区/技能（`_requeue_workspace_preflight`），但只重建、不做旧实例收口。
- #5165 已有多判据 liveness/分级超时；checkpoint 续跑只在「同 worker 超时重试」路径触发
  （`_grape_resume_attempt>=2`），跨实例重派时旧 scratch 快照不被显式读取。

## 实现

### 1. 重派写前终止（takeover.py 新 `terminate_for_requeue`）

- **闸门复核**：`expected_started_at` 与当前 `started_at` 不一致 / 任务非活跃时不做任何副作用
  （不 abort 接管、不 bump generation、不广播），杜绝「回炉被跳过仍广播 terminated」假审计。
- 查询任务 active 接管会话；有则：
  - `revoke_takeover_token(task_id)`（tko_ 立即可查为失效路径）；
  - `takeover_sessions` → `aborted` + `active_key=NULL` + `generation+1`（迟到写入 409 stale_run），
    generation 以 UPDATE 后回读值为准（并发下不再用预读 +1）；
- `revoke_session_token_immediate(task_id)` 即时 DELETE 旧 worker `tk_`（不再保留 180s 宽限——
  宽限只适用于正常终态后的 A2A 收尾，不适用于被取代的旧写者）；
- 尽力终止本机旧引擎进程并等待退出（`GRAPE_REQUEUE_TERMINATE_WAIT`，默认 2s；远端 worker
  由即时 token 失效 + 回炉 `started_at=NULL` 兜底）；
- `checkpoint.record_handoff(...)` 把 scratch 交接元数据原子写入快照；旧实例后续 flush 继承
  磁盘 handoff、`clear()` 遇 handoff 不删文件，避免交接被覆盖/抹掉；
- `append_event(event_type="takeover", action="takeover_requeue_terminate")` 广播（agent_type 为空，
  不污染流水线最新态查询）；幂等键绑定执行代次（`started_at`）而非 `event_seq`，`event_seq=0`
  或不同代次重派不再互相吞事件；
- 幂等：无 active 会话时跳过会话收口，worker token 撤销为幂等；异常不阻断重派主路径；
- 单写者兜底：重派事务置 `started_at=NULL`（run_token 失效），旧实例迟到上报被判 stale。

### 2. 接线（保持 #5161 顺序：终止 → 工作区预检 → 回炉事务）

- 统一入口 `takeover.terminate_for_requeue_safe(...)`（吞异常留日志），4 条路径不再各自复制 try/except。
- `scheduler._requeue_no_progress`：回炉闸门 CAS 复核后才调用，仍早于 #5161 预检（终止 → 重建 → 回炉）。
- `service.requeue_task`：先过活跃度守卫 / `expect_started_at` 闸门，确认会回炉后再调用；
  本函数调用方就是当前实例，传 `revoke_worker=False`。
- `transient_retry._do_requeue` / `sweep_no_session.sweep_claim_without_session_once`：持锁写库前调用。

### 3. scratch 显式交接（checkpoint.py）

- `record_handoff(task_id, ...)`：读已有快照，合并/新建 `handoff` 字段，tmp+rename 原子写；
- `load_handoff(task_id)`：显式读取交接元数据（快照缺失时返回 None，不猜测）；
- `flush()` 携带 in-memory `_handoff`；`resume_context()` 输出显式 handoff 块（来源/原因/快照路径）；
- `inject_resume()`：命中 handoff 时即便非同 worker 重试也注入续跑上下文并设 `GRAPE_RESUME_CHECKPOINT`；
  复用实例按构造 `base_dir` 读取的 `handoff` 属性（含刷新），不再用 `load_handoff(task_id)` 读错默认目录。

## 跨仓依赖（semantic_batch_check）

- 归属：analysis-qa 技能（技能包/服务端 materialize 分发），本仓无该文件。
- 待办（归属仓）：`--subset`、断点续跑（进度原子写）、探测延迟 vs 整批预估延迟选档、
  网关满档不整批降级；上线后本仓调度层无需改动即可受益。

## 测试

- `tests/runtime/test_issue_5273_requeue_takeover.py`：终止语义（tko_/tk_、generation+1、幂等）、
  闸门复核跳过副作用、不同执行代次不吞审计事件、handoff 在旧实例 flush/clear 后仍在、
  自定义 base_dir 注入、`_requeue_no_progress` 调用顺序（terminate 先于 preflight）、scratch 交接注入。