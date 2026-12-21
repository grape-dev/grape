# Issue #6851 任务拆解

| # | 任务 | 文件 | 验证 | 状态 |
|---|------|------|------|------|
| 1 | 统一事件类型解析（evt → events → chat） | src/domains/runtime/pipeline/event_pipeline.py | tests/runtime/test_issue_6851_event_type_dispatch.py | done |
| 2 | 派发入口任务行与 env 快照同源写入 | src/domains/runtime/pipeline/event_pipeline.py | 同上 | done |
| 3 | executor 取值收敛（入参 → 快照 → seq）+ 缺值告警 | src/domains/runtime/agents/executor.py | 同上 | done |
| 4 | 任务启动日志记录 env 键集合（无敏感值） | src/domains/runtime/agents/executor.py | 同上 | done |
| 5 | 会话 env + VOD 会话派发注入真实来源 | src/api/chat_session_env.py, src/domains/runtime/im/vod_handler_async.py | 同上 + 既有 chat 测试 | done |
| 6 | 构建/回归验证（导入门禁 + 相关套件） | — | pytest 通过 | done |

每步为原子提交（全英文 commit message）。