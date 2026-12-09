# Issue #5222 需求文档：引擎执行流「有效进展」指标与无进展判据口径

> 来源：Issue #5222（评论中的 Spec 由 issue Agent 发布）｜目标分支 `weekly-codearts-acp`

## 1. 现象与证据

- 事件 `seq=151404`（Issue #5215 / 任务 `t_dced35fac340` / `runtime_id=17789`，
  运行时 `worker-1`）被写入
  `NO_PROGRESS_REQUEUE: 无进展假死，已自动重派一次（静默 831s / 阈值 600.0s）`。
- `task_errors`：`error_code=NO_PROGRESS_REQUEUE, reason=no_activity, silent_sec=831,
  threshold=600.0, attempt=1, limit=1, superseded_started_at=2026-12-01T06:45:26Z`。
- `agent_logs`：06:48:56–06:49:01Z 持续输出 reasoning 后中断，直到 06:59:24Z 新会话
  `ses_dcf992ddeffeCe0TTjQaJMtUDZ` 续跑，实际静默约 620s（判死时刻静默 831s）。
- 同窗口 codearts 另外 2 条事件（151401、151259）completed/exit=0，atomcode 1 条 completed
  → 引擎侧孤例，不是平台不可用。

## 2. 目标

1. 定位 seq=151404 静默根因，指明代码路径（引擎流读取 / 子进程管理 / worker 上报）。
2. 为 ndjson 引擎（codearts / atomcode）补「最后工具调用时间 / 最后有效进展时间」两类指标，
   使看门狗能区分「reasoning 空转」与「真实卡死」。
3. 明确 600s 阈值对推理型引擎的口径（豁免条件 + 上限），并让任务侧/事件侧判据同源。

## 3. 范围

In：`engine/liveness.py`、`engine/task_activity.py`、`engine/scheduler.py`、
`engine/cleanup.py`、`engine/health_scorer.py`、`engine/agent.py`（worker 流消费处）、`tests/runtime/`。

Out：重派后工作区重建/旧执行终止（#5161/#4903）、会话未建立（#5057）、技能脚本周期输出
（#4877）、引擎选型与 failover。

## 4. 验收标准（对应实现）

| # | 验收 | 落点 |
|---|------|------|
| ① | seq=151404 静默根因定位与代码路径 | 见 plan.md §1（结论：模型流中断，非工具执行卡死——全程无工具调用、reasoning 在起跑后 215s 停止后无任何事件） |
| ② | 两类指标可观测 + 区分判据 | `liveness.DIAGNOSTIC_FIELD_NAMES`（`last_tool_call_sec` / `last_effective_progress_sec` / `progress_verdict` / `stall_kind` …）写入 `task_errors`；worker 侧 `[progress]` 日志 |
| ③ | 持续 reasoning 不误判、真实卡死仍检出 | `tests/runtime/test_issue_5222_progress_signal.py::TestSweepJudge`（双向） |
| ④ | 回放 seq=151404 | 同上 `TestReplay151404`（真静默仍重派但细分 `stream_silent`；反事实的持续 reasoning 不再误判） |
| ⑤ | 600s 口径写入注释与运维文档 | `liveness.py` 模块 docstring + `docs/issue-5222/ops-threshold.md` |
| ⑥ | 现有测试通过 | `tests/runtime` 相关套件全绿（8 条 `test_cleanup.py`/`test_issue_587` 失败为基线既有，已在基线复现确认） |