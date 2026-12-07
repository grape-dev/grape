# Issue #6047 Spec：a2a handoff 状态来源双轨与 cancelled force 重发

- 开发基准分支：`weekly-mys`（跨流水线基线，权威）

## 目标
`POST /api/a2a`（`a2a handoff`）失败路径准确区分「GitCode Issue 已关闭（VCS
`state=closed`）」与「平台任务 `task_status=cancelled/failed`」，返回结构化错误码 +
`state_source`（`vcs` / `platform_task`）+ 可操作 `hint`；对「平台 cancelled 且 VCS
仍 open」的组合支持 `force=true` 重发，VCS closed 一律拒绝、语义不回退。

## 现状问题
- 历史 `issue_closed` 错误码把 VCS 关闭与平台任务终止混为一谈，巡检批量交棒只拿到
  单一错误码，无法自助判断恢复路径。
- `force=true` 只对派发门禁/幂等短路生效，无法越过 cancelled 生命周期门禁。

## 期望行为
1. 平台 `issue.status=cancelled` 且 VCS open → `task_cancelled`，
   `state_source=platform_task`。
2. VCS closed（DB cancelled 但 VCS closed，或普通 closed）→ `issue_closed`，
   `state_source=vcs`，提示先 reopen。
3. `task_cancelled` 的 `hint` 显式说明 `force=true` 的用法与限制。
4. `force=true` 可对「平台 cancelled + VCS open」重发并建事件；VCS closed 仍拒绝。
5. 批量逐 Issue 调用各自返回可判别结果并逐 Issue 留痕，不整批短路。

## 范围
- In Scope：生命周期判定归一化来源、cancelled 的 force 逃生口、响应/契约/文档。
- Out of Scope：VCS 关闭语义、新批量 API、cancelled 数据清理策略。

## 验收标准
- [ ] cancelled + VCS open 返回 `task_cancelled` 且 `state_source=platform_task`。
- [ ] VCS closed 返回 `issue_closed` 且 `state_source=vcs`。
- [ ] `hint` 含 `force=true` 用法与限制，VCS closed 提示 reopen。
- [ ] `force=true` 对 cancelled（VCS open）重发成功；VCS closed 即使 force 也拒绝。
- [ ] 批量逐 Issue 可判别并逐 Issue 留痕。
- [ ] 现有测试通过 + 新增分支测试（含构造 cancelled/VCS closed 用例）。