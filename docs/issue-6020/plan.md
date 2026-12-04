# Issue #6020 Plan — 源 Issue 关闭自动收口

## 实现
1. 新增 `src/domains/runtime/issue_closed_autoclose.py`
   - 开关解析：仓库级 meta 优先 → 场景级 meta → 默认关闭。
   - 资格判定：`issue.status` 可取消、`agent_tasks` 无 `ACTIVE_TASK_STATUSES`、无 PR 事件/开发分支。
   - 收口：`status='cancelled'`，`completed_reason='issue_closed_autoclose'`，经 `terminal_disposition.record_disposition` 留痕。
   - 幂等：`issue-closed-autoclose:handled:<repo>:<issue>` 存事件唯一键，重复短路。
2. 事件接入：`event_pipeline` 的 L1 close 副作用与 3.2 closed 兜底两处先调用自动收口；命中收口/重复时跳过 `close_issue_tasks`，否则维持原逻辑。
3. 配置入口：`repos.py` 新增 GET/PUT `/{owner}/{repo}/issue-closed-autoclose`，支持仓库级与场景级开关。

## 风险控制
- 代码产物探针无法判定（无 token、查询异常、分支列表截断）→ 保守视为「有产物」，不收口。
- 在跑节点查询异常 → 保守视为「有节点」，不收口。
- 开关默认关闭，未配置时路径与现状完全一致。