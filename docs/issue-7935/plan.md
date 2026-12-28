# Plan: Issue #7935

## 根因
`render_session_tmpdir_guard` 渲染的 shell 复校验段在每次 shell 工具调用触发切换时把事件 JSON 输出到 stderr。工具输出采集会把 stderr 并入 stdout 或命令结果，编辑链路将该输出写回文件时事件行进入首行，随后写校验因内容与期望不符而失败。此外声明的 tmpdir 位于 tmpfs 时每次调用都重复触发切换并重复输出事件。

## 方案
1. `session_tmpdir.py`：新增 `_EVENTS_NAME` 与 `session_tmpdir_events_path(env)`；守卫事件通过内部 shell 辅助函数追加到专用 sink 文件，sink 写入失败（如回退目录不可建）才回落 stderr。状态文件内容未变化时不重复发射 switched 事件。
2. `file_bytes.py`：`write_text_exact` 写入前保留 `before` 字节，写后按字节比对；异常或不一致时尝试恢复 `before`（原文件不存在则删除新建文件），`FileByteMismatch` 暴露期望/实际 sha256、字节数、`foreign_event` 判断与 `rolled_back` 状态。
3. `acp_client.py`：`_serve_fs_write_text_file` 保持 content 原样传入 `write_text_exact`；捕获 `FileByteMismatch` 时在 JSON-RPC error.data 返回上述诊断字段。
4. 测试：更新 #6872/#7320/#7492 对事件通道的断言到专用 sink；新增 #7935 回归套件覆盖并发切换不污染文件、重复调用事件去重、写回失败诊断与无损回滚、ACP 结构化错误回执。
