# Issue #6020 Plan — 源 Issue 关闭自动收口

## 实现
1. 新增 `src/domains/runtime/issue_closed_autoclose.py`
   - 开关解析：仓库级 meta 优先 → 场景级 meta → 默认关闭。
   - 资格判定：`issue.status` ∈ {`active`,`processing`}、`agent_tasks` 无 `ACTIVE_TASK_STATUSES`、无 PR 事件/开发分支。
   - 收口：`status='cancelled'`，`completed_reason='issue_closed_autoclose'`，经 `terminal_disposition.record_disposition` 留痕。
   - 幂等：`issue-closed-autoclose:handled:<repo>:<issue>` 存事件唯一键，重复短路。
2. 事件接入：`event_pipeline` 在阶段路由早退之前接入**单一真实入口**（canonical 归一后的 `issue_closed`；该事件无 L1 副作用规则、阶段矩阵也不路由）。命中收口/重复时短路；开关关闭或存在在跑节点/产物时继续原逻辑。
3. 配置入口：`repos.py` 新增 GET/PUT `/{owner}/{repo}/issue-closed-autoclose`，支持仓库级与场景级开关。

## 风险控制
- 代码产物探针无法判定（无 token、查询异常、分支列表截断）→ 保守视为「有产物」，不收口。
- 在跑节点查询异常 → 保守视为「有节点」，不收口。
- 开关默认关闭，未配置时路径与现状完全一致。