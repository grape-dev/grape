# Task Breakdown: Issue #5132

- [x] 复用 events 状态源，新增 `find_active_coding_event_by_pr`（event_store）。
- [x] 新增 `qa_review_dispatch_guard`：同 head 去重 / 下游运行中延迟 / force 旁路 / fail-open。
- [x] 接入 `/api/a2a` qa 派发前置门禁，命中返回结构化跳过响应并留痕 event_skipped。
- [x] qa 事件 payload 写入门禁标记（allow/dedupe/delay、reason、head、seq）。
- [x] 新增四类场景测试（含 fail-open、自事件排除、标记可查询）。
- [x] 回归：`test_issue_5034_qa_verdict_dispatch_gate.py` 与 runtime 门禁测试通过。