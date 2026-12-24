# Spec: Issue #7864 — 运行域-任务编排前端慢接口治理

## 目标

治理运行域-任务编排 54 个前端慢接口。以 Issue 评论给出的 24h faro 基线为准，逐接口完成根因定位与措施落地，复测口径保持一致，核心接口 p95 降至 1s 目标或给出可验证约束与阶段目标。

## 基线（2026-12-23 09:23 ~ 2026-12-24 09:23 CST）

累计等待 803,854 秒 / 161,036 次调用。

| 接口 | 调用 | 累计等待 | p50 | p95 | >3s |
|---|---:|---:|---:|---:|---:|
| `/api/issues/{owner}/{repo}` | 54,050 | 652,207s | 1.4s | 28.2s | 35.0% |
| `/api/takeover/sessions` | 2,555 | 58,643s | - | 4.9s | - |
| `/api/issues/mine` | 56,149 | 50,023s | 415ms | 3.0s | - |
| `/api/scenes/with-pipeline` | 21,451 | 15,987s | - | 2.8s | - |
| `/api/pipeline/{owner}/{repo}` | 3,219 | 4,977s | - | 5.2s | - |
| `/api/scenes/branches/{owner}/{repo}` | 925 | 3,671s | - | 23.7s | - |
| `/api/issues/{issue_id}/pipeline` | 2,003 | 3,343s | - | 4.2s | - |
| `/api/events/detail/{id}` | 3,926 | 3,243s | - | 3.0s | - |

## 范围

### 本单改动

- `/api/takeover/sessions`：批量统计忽略派发数，列表读查询走只读免锁通道（过期会话清理 `UPDATE` 仍在写锁路径）。
- `/api/scenes/with-pipeline`：作用域计数合并单 SQL，节点技能判定与显示名请求级复用。
- `/api/pipeline/{owner}/{repo}`：窗口、事件、issue 批量、任务表、执行态、留痕解析全部走只读免锁通道。
- `/api/scenes/branches/{owner}/{repo}`：多页分支拉取改滚动窗口并发，保持串行停止/截断语义（短页/错误即停，不再提交后续批次）。
- `/api/issues/{issue_id}/pipeline`：issue 回读与留痕解析走只读免锁通道。
- `/api/events/detail/{id}`：agent logs 读取支持免锁只读通道。
- `/api/runtime/tasks/{task_id}/status`：状态轮询主体改窄列查询，不解密 `env_extra`、不 join runtime 表（前置鉴权锚点查询保留 join）。

### 边界

- `/api/issues/{owner}/{repo}` 与 `/api/issues/mine` 的列表主链四类根因由姊妹单 #7868 专项承载；本单不重复实现，保持响应字段契约与复测口径一致。
- 不改前端调用契约，不做 SSE 长连接，不重写架构。
- 在途 PR #4512 / #4523 / #4546 已覆盖部分只补差异；本单不回退其改动。

## 验收

- [ ] 慢接口根因表与逐项处置记录（`docs/issue-7864/slow-endpoints.md`）
- [x] 代表性 P0/P1 接口修复与回归测试落地
- [x] 响应字段契约不变，相关回归测试通过
- [ ] 上线后同口径 24h 复测（由平台/用户执行，PR 附复测口径与预期）
