# Plan: Issue #4502 — 场景解析入口统一

## 方案
`scenes detail` 与 `a2a handoff` 已共用节点解析函数
`scene_targets.resolve_scene_targets`（`get_pipeline_config` + `enabled/resolvable`
过滤），差异只在「如何定位 Issue 绑定场景」与「失败如何表达」。本次只补解析入口与失败语义，
不改判定逻辑。

## 实现
1. 新增 `_resolve_issue_scene_context(repo, repo_key, user, issue_number)`：
   - 显式 `issue_number` 优先；未显式时按会话 token → `agent_tasks` → Issue 推导
     （与 `a2a handoff` 的 `get_issue_scene` 同源）；
   - `get_issue_bound_scene`（真实绑定）→ 无绑定时 `get_issue_scene`（仓库默认场景）。
2. `_session_task_issue_repo` 抽取会话→Issue/仓库查询，`_resolve_session_bound_scene`
   复用（消除重复 SQL）。
3. `get_scene_detail` 增加 `issue_number` 入参：`scene_id=auto|current|issue` 或
   直查未命中时取 Issue 生效场景；直查命中优先（既有语义保留）。
4. 失败语义：`_scene_error` 统一 `{code, error_code, message, alternative}`；
   - `scene_no_binding`(409)：Issue 无绑定且仓库无默认场景；
   - `scene_forbidden`(403)：显式 Issue 上下文下，Issue/场景属同 provider 其它仓库；
   - `scene_not_found`(404)：真不存在 / 仅命中 pipelines.json default 兜底。
5. a2a handoff 的 `_scene_node_check` 与 409 报文不动。

## 风险
| 风险 | 处理 |
|------|------|
| 改变既有 404 语义 | 仅显式 `issue_number` 时启用 forbidden/no_binding；无新入参路径保持 404 |
| nodes 口径漂移 | 复用同一 `resolve_scene_targets`，两处 `valid_targets` 断言一致 |
| 权限放松 | 会话 token 仅信任自身绑定仓库；跨仓库返回 403，需显式 `--repo` |

## 测试
`tests/mgmt/test_issue_4502_scene_detail_issue_context.py`：正例（会话 token / 显式
issue）、无绑定、不存在、跨仓库无权、直查语义保留、409 行为与同源一致。