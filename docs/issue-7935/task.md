# Task: Issue #7935

1. `session_tmpdir.py` 事件输出从 stderr 迁到专用 sink，并做切换事件去重。
2. `file_bytes.py` 增加写回失败诊断（期望/实际 hash、字节数、foreign_event）与无损回滚。
3. `acp_client.py` 在 `fs/write_text_file` 失败回执中带回结构化诊断。
4. 更新既有守卫矩阵/锚点/跨调用测试的事件通道断言。
5. 新增 `tests/runtime/test_issue_7935_session_tmpdir_write_isolation.py` 并登记 CI 白名单。
6. 运行相关测试与自审查后提交 PR、通知 QA。
