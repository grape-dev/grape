# Task List: Issue #7727

- [x] Task 1: 真实历史事件查重 helper（issue + 目标 agent + source_seq/idempotency_key；路由字段不单独判重）
  - Acceptance: 异 agent 活跃事件不命中；同 agent 在途 / 同幂等键 completed 命中
  - Verify: `python3 -m pytest tests/runtime/test_issue_7727_handoff_dedup.py -q`
  - Files: `src/domains/runtime/routes/webhook.py`
- [x] Task 2: 跨流水线 handoff 接入新判重、force 越过语义、幂等键落库与冲突诊断
  - Acceptance: 首次交办成功；重复返回 existing_seq/existing_agent/checked_dimensions；force 成功
  - Verify: 同上 + `test_issue_329_cross_pipeline.py` / `test_issue_6892_handoff_inflight_close.py`
  - Files: `src/domains/runtime/routes/webhook.py`
- [x] Task 3: 入口透传 idempotency_key 与 duplicate_handoff 诊断字段，更新契约
  - Acceptance: 响应体顶层与 detail/details 含诊断字段
  - Verify: `test_issue_729_duplicate_a2a_refs.py` / `test_issue_4811_a2a_error_envelope_and_status.py`
  - Files: `src/domains/runtime/a2a_dispatch.py`, `contracts/a2a_handoff_response.schema.json`
- [x] Task 4: 回归测试与本地门禁
  - Acceptance: 新增用例 + 相关历史用例全绿，七项电池录入
  - Verify: pytest + state battery / gate-push
  - Files: `tests/runtime/test_issue_7727_handoff_dedup.py`, `tests/runtime/test_issue_729_duplicate_a2a_refs.py`