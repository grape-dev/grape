# Task: Issue #6133 — QA infra 中断 verdict 归一化

- [x] T1 `qa_gate`：新增 `detect_qa_infra_termination` / `_qa_has_review_finding`，
      `classify_qa_conclusion` 支持 `infra_error` 与 `failure_info/exit_code/duration`。
- [x] T2 `event_store.find_latest_qa_event_by_pr` 补取 exit_code/duration/failure_info；
      负数 exit code 空 result 兜底补 duration。
- [x] T3 `qa_verdict_dispatch_guard`：infra_error 阻断 coding 整改派发，
      输出结构化原因码与重试语义。
- [x] T4 `webhook`：新增 `qa_verdict_infra_error_retry` skip 响应与结构化 detail。
- [x] T5 `watchdog_redispatch_guard` / `patrol_compensate`：infra_error 跳过 coding
      重派、建议 retry qa。
- [x] T6 `gate_or_annotate`：节点失败为 infra_error 时不落「QA 未通过」标注。
- [x] T7 新增测试并回归 #5034/#5132/#5379/#4334、qa gate、failure_info 等既有测试。