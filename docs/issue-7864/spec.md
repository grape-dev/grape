# Spec: Issue #7864 — 运行域-任务编排前端慢接口治理

## Objective
治理运行域-任务编排域 54 个慢接口，优先压降高累计等待、高 p95 与 >3s 占比的核心接口；响应字段契约不变。

## Scope
- P0/P1 核心接口：`/api/issues/{owner}/{repo}`、`/api/takeover/sessions`、`/api/issues/mine`、`/api/scenes/with-pipeline`、`/api/pipeline/{owner}/{repo}`、`/api/scenes/branches/{owner}/{repo}`、`/api/issues/{issue_id}/pipeline`、`/api/events/detail/{id}`、`/api/runtime/tasks/{task_id}/status`。
- 与姊妹单 #7868 分工：本单负责整体治理与非列表链接口；`/api/issues` 列表链四类根因由 #7868 专项承载，本单不重复改动列表聚合实现。

## Root causes and measures
| 接口 | 根因 | 措施 |
|---|---|---|
| `/api/takeover/sessions` | 列表逐会话调用 `skipped_dispatch_count`，每个会话 2 次串行持锁查询（2N 往返） | 新增 `skipped_dispatch_counts` 批量计算，2 次查询覆盖整页；路由按批回填 |
| `/api/pipeline/{owner}/{repo}` | 窗口查询、事件查询、issue 批量、执行态集合、失败场景收口、系统留痕解析均在 `db_lock` 内串行读 | 统一走 runtime 只读游标 `read_cursor_for`/`cursor_for`（按持锁情况回落），留痕解析传 reader 免锁 |
| `/api/scenes/with-pipeline` | 每场景重复创建节点 scope 判定缓存；每节点 skill_id 重复解析显示名 | 请求级共享 scope 判定缓存与 skill 显示名缓存 |
| `/api/events/detail/{id}` | 读路径存在重复组装调用；多次独立只读连接 | 去除重复 self-service 组装调用（维护主流程单次读取） |
| `/api/scenes/branches/{owner}/{repo}` | 外部 VCS 分页串行请求（p95 长尾） | 已有 90s 进程内缓存 + refresh 穿透；受外部 API 分页约束，保留现状 |
| `/api/issues/mine`、`/api/issues/{issue_id}/pipeline`、`/api/runtime/tasks/{task_id}/status` | 共享 `_query_tasks` / 详情读取 / 任务状态单条读取 | 沿用现有批量富化与只读通道，无新增契约改动 |

## Acceptance
- 现有单测与相关回归通过；优化点补充回归断言。
- 接口响应字段契约保持不变。
- 复测以同口径 faro 数据为准，受限项说明外部依赖约束。
