# Issue #7181 — 任务拆解

1. `src/domains/runtime/agents/file_bytes.py`：字节语义与原子写、写后校验、变更分类。
2. `src/domains/runtime/agents/acp_client.py`：共用 `fs/read_text_file`、`fs/write_text_file` 服务 helper。
3. `src/domains/runtime/agents/hwcloud_acp.py`：两个 handler 委托 helper。
4. `src/domains/runtime/agents/aishell_acp.py`：补上已声明能力对应的 handler。
5. `tests/runtime/test_issue_7181_file_byte_semantics.py`：三态契约测试 + 两客户端矩阵。
6. `docs/issue-7181/`：需求文档、方案设计、任务拆解。