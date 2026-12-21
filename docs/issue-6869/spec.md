# Issue #6869 · 需求：sweeper 无源补偿终态复发的归因透传、锁超时退避与自检口径

## 现象

生产 `grape-event` 自检持续输出：

```
cascade release check: 2 new sourceless compensation terminal(s) in last 24h
(issue #6669), 10 in window — convergence path still incomplete or fix not deployed;
new_seqs=[250571, 250380]
```

1 小时 4 次、24 小时 10 条；另有 `_cascade_event_terminal: failed for event 248225 ->
completed | stage=update reason=db_error | error=(1205, 'Lock wait timeout exceeded')`。

## 目标

「任务已终态、事件终态写被行锁（1205/1213）打断」这一类事件，在后续收敛时带着既有归因
落库；自检把「真·无源」「锁类打断」「构建信息不可得」分桶输出，不再合成一句
`fix not deployed`。

## 范围

1. `converge_event_to_task` 及同事务收敛入口把事件既有 `failure_info.phase` 带进收敛链，
   合成结论写 `未收敛原因=cascade_converge`；
2. 行锁类错误单列为可重试锁类，走独立墙钟预算；退避仍在 `db_lock` / `event_lock` 之外；
   `_persist_cascade_failure_phase` 自身重试并在最终失败时升为结构化告警；
3. `audit_sourceless_cascade_compensations` 输出 `unattributed` / `lock_aborted` /
   `deploy_lag` / `build_unknown` 四桶，仅 `deploy_lag` 允许「未部署」措辞。

## 不在范围

行锁持有时长优化（#6864）、DDL/迁移入口/蓝绿升级链、任务终态必定提交语义、
`is_sourceless_compensation` 的既有命中规则（只增加「显式未收敛归因」短路）。

## Phase 1 取证结论（平台事件 API）

`grape events detail` 取得 Issue 点名的两条 seq：

| seq | 状态 | exit | 事件标题 | failure_info |
|---|---|---|---|---|
| 250571 | completed | 0 | `Takeover requeue terminate: task t_9456e4648a46` | `error_type=CancelledByUser`、`phase=cancelled`、`message=原始回报丢失：任务异常中断，未捕获到原始报错`、`original_report_missing=true`、`original_task_id=t_6a3c9d67e38b` |
| 250380 | completed | 0 | `Takeover requeue terminate: task t_eaf4bbd81669` | 同上（`original_task_id=t_971f8c0687c7`） |

两条都带真实结论（`result` 非空、`exit_code=0`），但 `failure_info` 继承的是被
「重派前终止」的前序任务的 `CancelledByUser` + 「原始回报丢失」归因，且
`original_report_missing=true` —— 这是 H3（旁路：takeover requeue terminate 写归因），
不是 H1（1205）。H1 由 Issue 引用的 `event 248225 … (1205)` 日志单独在案（生产库不可读，
无法逐条取全 10 条 seq）。

## 结论

- 两条指名 seq 的实际原因落在自检分桶之外（真·无源 + 旁路归因继承），修复不能让它们消失，
  但必须让自检不再把它们报成「未部署」；
- 1205 分支的加固按 Issue 与 Spec 落地（独立锁类预算 + 归因自证）；
- 旁路（takeover requeue terminate 把前序任务的「原始回报丢失」写进新事件）超出本单范围，
  随本次 Phase 1 结论上报，需另立单。