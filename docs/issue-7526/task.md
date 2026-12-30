# Issue #7526 — 任务拆解

1. `src/domains/runtime/agents/acp_client.py`：回执迁至 `result._meta.grape`。
2. `src/domains/runtime/engine/agent.py`：探活移除 `fs` 声明并应答未声明入站请求。
3. `tests/runtime/test_issue_7181_file_byte_semantics.py`：全仓守卫与回执/探活用例。
4. `docs/issue-7526/`：需求、方案与任务拆解。
