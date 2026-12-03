# Issue #4965 — 方案设计

## 现状
- `POST /api/events/{seq}/redispatch` 为 user 级接口；
- 业务层对命中 `event_skipped`（self_loop / self_loop_path_b / outbound_ledger_hit）或代发台账
  （`outbound_content_ledger`）的事件直接 409 拒绝，文案只提示「需管理台人工处置」；
- 事件详情页仅展示普通重派按钮，无 owner 自助清除能力。

## 实现
| 位置 | 改动 |
|------|------|
| `src/domains/runtime/routes/events.py` | 抽出 `_self_loop_block_info` / `_self_loop_event_meta`（与既有 1.0a 判定同源）；重派拦截点新增受控分支 `clear_self_loop + reason`：先按事件 `repo_key` 校验 `user_can_manage_repo`（托管人或 `user_repos.is_admin=1`），再要求原因非空，随后继续既有重派逻辑；被拦事件无 agent_task，重派只能走 no-task 的 `run_pipeline(replay=True)`，故仅对「确实被拦截且 owner/维护者校验通过」的清除重派向本次重放传一次性放行坐标（`repo_key + event_type`）打破「清除等重派成功 / 重派等清除标记」死锁（未拦截事件即使携带 clear_self_loop 也不放行）；**重派成功后才**由 `_finalize_self_loop_clear` 清除留痕/台账并写审计（失败不清除，无「已清除未重派」）；清除口径为事件类型级并在审计标注 `clear_scope`；未携带清除意图仍原样 409，错误体带 `self_service` 动作标识 |
| `RedispatchBody` | 新增可选请求体 `{clear_self_loop: bool, reason: str}`；不传体时保持既有语义 |
| `_run_redispatch` | 受控清除请求跳过 30s 回放缓存（避免普通重派刚写入的 409 被回放，清除分支不执行） |
| `src/kernel/outbound_ledger.py` | 新增 `forget_outbound`：清进程内 TTL + 写跨进程清除墓碑（meta）+ 删除精确台账行；`is_our_outbound` 在 TTL 命中时核对墓碑 |
| `src/domains/mgmt/public/__init__.py` | 新增 `delete_outbound_ledger_by_cid` 与对应 SQL（表归 mgmt） |
| `src/domains/runtime/routes/events.py::get_event_detail` | 详情返回 `self_loop_blocked` / `self_loop_reason` / `self_service`（含 allowed/blocked） |
| `EventView.vue` + zh/en `events.json` | owner/维护者可见入口、二次确认弹窗、风险提示、原因必填；普通重派 409 带 `self_service` 时直接打开清除确认 |
| `tests/runtime/test_issue_4965_self_loop_clear_redispatch.py` | 权限边界、原因必填、清除留痕/台账/审计、未清除仍 409、未拦截不受影响 |
| `tests/runtime/test_issue_4965_self_loop_redispatch_e2e.py` | 真实被拦事件（event_skipped + 台账 + 无 agent_task）端到端：普通重派仍 409；owner 清除重派走真实 run_pipeline 成功且留痕/台账被清除 |

## 兼容性
- 不改数据库 schema：`event_skipped` 删除与台账删除均基于现有表/列。
- 护栏不变：`_self_loop_block_info` 与原 1.0a 判定同源（event_skipped 优先，其次台账命中，异常放行）；
  仅新增受控分支，未携带清除意图的调用行为与文案保持原状。
- 权限 fail-closed：判定不出一律按无权处理。

## 风险
- 误清除导致循环复发：二次确认 + 风险提示 + 审计留痕，实际影响面为本仓该 issue 该事件类型的自循环留痕。
- 权限绕过：服务端以事件 `repo_key` 做仓库管理方强校验，前端仅展示控制。
- 清除后重派仍被评论幂等守卫拦截：属既有独立守卫，本次不改其判定；一次性放行仅覆盖自循环/台账/系统回帖标记护栏，幂等守卫命中仍失败且不清除标记（先重派成功再清除）。
- `event_skipped` 无 seq，清除为事件类型级：审计以 `clear_scope=issue_type_level` 显式留痕影响面。
