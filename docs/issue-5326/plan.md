# Plan: Issue #5326 实现方案

## 改动
1. **存储**
   - `src/domains/runtime/schema_ddl.py`：`agent_runtimes` 增列
     `broadcast_enabled INTEGER NOT NULL DEFAULT 1`。
   - `src/domains/runtime/migrations/broadcast_enabled_column.py`：存量库幂等补列
     （strict + raise_on_guard + post_check，对齐 202611270006 口径）。
   - `src/api/db_setup.py`：字面量登记迁移 `202611280008`（weekly-13 末号 202611280004；005/006 已被 weekly-13-sandbox 占用，007 已被 open PR #2470 占用）。
2. **读侧列序**：`src/domains/runtime/public/__init__.py` 的 `_RUNTIME_COLS` 队尾加列；
   `src/domains/mgmt/user/db.py` `_rows_to_runtimes` 缺列按 1 兜底。
3. **设置端点**：`src/domains/runtime/routes/runtime.py` 新增
   `PUT /runtimes/{runtime_id}/broadcast`，鉴权 `Depends(require_runtime_owner_or_admin)`；
   非法 id 400、缺失 404；写审计。`runtime_view.py` 注册 A 进程视图路由。
4. **回显**：`src/domains/mgmt/routes/settings.py` `get_agent_runtimes` 输出
   `broadcast_enabled`（默认 1），所有登录用户可读。
5. **认领过滤**：`src/domains/runtime/engine/service.py`
   - `_runtime_broadcast_enabled`（fail-open）；
   - `claim` 池分支（含 expected_task_id 重取）按开关门控，定向分支不变；
   - `claim_by_tag` 关闭时直接返回 None。
6. **前端**：`RuntimesView.vue` 卡片开关 + 权限只读 + 失败回滚；中英文 i18n；
   `app.js` cache 版本 48→49。
7. **契约**：重新生成 `src/api/frontend/shell/openapi.json`（新增端点）。
8. **测试**：`tests/runtime/test_issue_5326_broadcast_enabled.py` 覆盖默认值、
   池/定向、claim_by_tag、重开恢复、端点 400/401。

## 不改动
- 广播/派发模式（plugin 模式 `engine_id=0` 语义）。
- 角色标签写入与非空校验、场景标签语义。
- 注册/心跳路径：INSERT 不含该列（走默认 1），心跳只更新既有列，开关持久化。