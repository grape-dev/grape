# Plan: Issue #6133 — QA infra 中断 verdict 归一化

## 设计

单一归一化入口 `qa_gate.classify_qa_conclusion` 前置 infra 终止识别：

1. `detect_qa_infra_termination(status, text, structured, failure_info,
   exit_code, duration)`：仅在 failed/error 终态命中严格信号集合时置
   `infra=True`：
   - `cause ∈ {sandbox_evict, engine_crash, daemon_shutdown}`；
   - `SIGHUP/SIGKILL/SIGTERM`；
   - 负数 `exit_code`（含失败哨兵 -1）。
   工作区/仓库归档失败（#5380/#6045 口径）排除，不误判为设备驱逐。
2. `_qa_has_review_finding`：结构化 conclusion / next_step=a2a_coding，或剥离
   终止语料后文本仍可判定出审查结论 → 保留原 `fail/pass`，避免误吞整改需求。
3. `infra_error` 分支输出结构化原因码（`infra.<cause>` / `infra.signal.<sig>` /
   `infra.exit_code.<n>`）与 duration。

## 消费侧

- `qa_verdict_dispatch_guard`：`latest_qa_verdict` 读取 event 的 exit_code /
  duration / failure_info；coding 派发门禁命中 `infra_error` 时 `block`，
  reason=`qa_infra_error_retry`，A2A skip 响应带 `reason_code` 与 `retry_agent=qa`。
- `watchdog_redispatch_guard` / `patrol_compensate`：最新 QA 段为 infra_error 时
  跳过 coding 重派并留痕，建议重试 qa。
- `issues_center → qa_gate.gate_or_annotate`：qa 节点失败但归一为 infra_error
  时不落「QA 未通过」标注。
- `event_store`：负数 exit_code 空 result 兜底补齐 `duration`（cause 已由
  `killed_by=<signal> (cause=...)` 保留），供对账回溯。

## 测试

`tests/runtime/test_issue_6133_qa_infra_verdict.py`：归一化信号、finding 优先、
原因码/duration、A2A 门禁阻断与真实 fail 放行、watchdog 重试、标注跳过。