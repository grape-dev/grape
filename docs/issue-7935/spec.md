# Spec: Issue #7935 — 文件编辑落盘前被注入 session tmpdir 日志行并误报写入校验失败

## 目标
- 修复 worker 文件编辑链路：session tmpdir 运行时事件不得进入命令 stdout/stderr 或被编辑文件首行，替换模式写回校验不再误报 `content hash differs`。
- 关联同域 #7877：worker CLI `--json-out` 标准输出保持纯 JSON。

## 范围
- `src/domains/runtime/engine/session_tmpdir.py`：shell 守卫事件改写入专用 sink（`<workspace>/.tmp/<task-key>/.grape-session-tmpdir-events.jsonl`），sink 不可写时才回落 stderr；切换事件按状态变化去重。
- `src/domains/runtime/agents/file_bytes.py`：写回前保留原内容副本，写后字节级校验；失败返回期望/实际 hash、字节数、是否混入运行时事件并回滚原内容。
- `src/domains/runtime/agents/acp_client.py`：`fs/write_text_file` 保持纯内容入参，校验失败回执携带结构化诊断字段。

## 验收标准
- [ ] 事件并发时编辑后文件首行不含 `session tmpdir switched` 事件 JSON，stdout/stderr 无事件行。
- [ ] 替换模式写回正常，不再误报 `content hash differs`。
- [ ] 校验失败返回期望/实际 hash 与混入判断，并完成无损回滚。
- [ ] 新增回归测试覆盖并发切换、事件去重、写回失败回滚与诊断。
