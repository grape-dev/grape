# Issue #7526 — 方案设计

## 决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 回执承载位 | `session/update` / `result._meta` | `result._meta` | 写回执是 Client→Agent 响应，`_meta` 是 ACP 允许的响应扩展位 |
| 探活能力 | 声明并服务 / 不服务就不声明 | 不服务就不声明 | 探活无任务上下文，不应允许 worker 主机任意落盘 |
| 守卫范围 | 仅 `agents/*_acp.py` / 全仓 AST | 全仓 AST | 声明位点可在任意模块（如探活），失败信息带 `file:line` |

## 实现

- `acp_client.py`：`_serve_fs_write_text_file` 回
  `result: {"_meta": {"grape": {"bytesWritten": n, "change": kind}}}`。
- `engine/agent.py`：探活 `initialize` 的 `clientCapabilities` 置空；`_rpc` 与
  prompt 读取循环对带 `method` 的入站请求回 `-32601`，通知忽略。
- 测试：回执断言只认 `_meta.grape` 且覆盖四类 `change`；守卫遍历 `src/**`、
  `apps/**` 检查声明位点与同模块服务引用；注入 `agent.py` 声明复现红灯；假 CLI
  端到端验证探活声明面与 `-32601` 应答。
