# Tasks: Issue #6583

- [x] 新增 `pipeline/dispatch_closure.py`：三态、回执、重试策略、收尾断言、失败分层。
- [x] `task_type_routing.py` 输出三态 decision；`issues_center.py` 在场景无匹配时落显式审计。
- [x] `event_store.py` 在 A2A 落盘/开始/失败时写入并推进 `payload.dispatch_receipt`。
- [x] `result_validity.py` 对交付类角色拒绝「仅开场白」结果。
- [x] `transient_retry.py` 将 infra 失败归入可重试类，复用退避与耗尽告警。
- [x] 新增 `tests/runtime/test_issue_6583_dispatch_closure.py` 覆盖四段闭环。
- [x] 回归相关既有测试（transient_retry / result_validity / event_store / handoff / routing）。