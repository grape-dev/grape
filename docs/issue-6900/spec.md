# Issue #6900 Spec：cancelled/failed 续办 resume 派发复用统一 A2A 解析

## 目标
`POST /api/issues/{id}/resume` 的重派改走 #4345 统一派发解析：`resolve_a2a_dispatch_target(0)` → verified 校验 → `dispatch_a2a`。`verified=False` 短路不发 POST；阶段仅在派发成功后推进；失败回滚原终态并返回 422/502 结构化 detail。

## 现状（缺陷）
- `src/domains/runtime/routes/issues.py` resume 路径：`set_issue_stage(..., "resume")` 在派发之前先行推进；随后裸 `resolve_a2a_base()` + `urllib.request.urlopen(POST /api/a2a)`。
- 回退基址 `runtime_server_url_fallback`（公开 www 域）对 `/api/a2a` 恒 403，被 except 吞成 WARNING → 阶段已前移但无下游事件。

## 需求行为
1. resume 派发与 events.py `_redispatch_a2a_event` 同源：`a2a_dispatch.resolve_a2a_dispatch_target(0)`；`verified=False` 短路不发 POST。
2. 失败（含短路）时：Issue 状态回滚原终态（status/completed_reason/completed_at 快照）、不写 stage、HTTP 422/502 带 `candidate_base_url/source/upstream_status/reason`。
3. `set_issue_stage(..., "resume")` 移到派发成功之后。
4. 失败记 ERROR 并计数 `issue_resume_redispatch_failed_total{status,source}`（幂等注册）。
5. 派发经 `asyncio.to_thread`，timeout 用 `_dispatch_timeout_seconds()`。

## 验收标准
- fallback 公开域不可达：不发 POST、stage 不前进、回滚原终态、422 detail 四字段。
- 可用 base_url：取消 Issue 续办产生新派发并由目标节点接管。
- 上游 4xx → ERROR + 计数（422）；5xx/传输异常 → 502 同样计数。
- events.py 重派既有用例通过 + 新增双入口同源一致性用例；ruff/pytest 通过。

## 范围外
评论 /resume 指令路径（#6845）；events.py 重派改造（#4345 已收敛）；DDL/Schema 变更。
