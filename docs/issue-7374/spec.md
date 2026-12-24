# Issue #7374 Spec：Chat Agent 会话删除能力补齐

> 用户反馈：chat agent 对话无法删除（后台 44621，页面 #chat）。
> 目标分支：`weekly-mys`（基线 `9629fa825c`）。
> 需求来源：#7374 正文 + issue agent 在基线 `weekly-mys@9629fa825c` 上复核定稿的 Spec。

## 现状（weekly-mys@9629fa825c）

- `chat_conversations` 仅 `status` 两态，无软删除字段、无操作审计。
- `DELETE /api/chat/conversations/{id}` 校验归属（非本人 404）后**物理删除**消息与会话行、清理工作目录。
- 前端 `ChatView.vue` 会话项 `✕` → 二次确认 → 调删除接口 → 刷新列表。
- `app.css` 中 `.conv-del` 默认 `display:none`，仅 `:hover` 显示 → 无 hover 的触屏设备入口永不出现。
- `conversations/ensure-issue` 按 `repo_key + issue_number` 重建已删的「Issue #N」会话 → 用户视角「删了又回来」。

## 目标

1. 删除入口在所有设备可达（常显），保留二次确认。
2. 删除留痕：软删字段 `deleted_at`/`deleted_by`（操作人、时间、会话 id），列表统一过滤已删。
3. Issue 关联会话删除后，任务中心跳转不静默重建；返回 `deleted` 标记，前端明确提示。
4. 归属校验与越权拒绝保持现状（404，不泄露他人/已删会话是否存在）。
5. 软删保留消息与工作目录（可恢复窗口），与删除语义一致。

## 验收标准

- [ ] 无 hover 的触屏设备可见删除入口并成功删除；删除后列表即时移除，刷新不复现。
- [ ] 删除写入 `deleted_at`/`deleted_by` 可查。
- [ ] 删除他人会话 404，且不影响其他会话；重复删除 404。
- [ ] Issue 会话删除后，任务中心再次进入不静默出现同名会话（提示会话已删除）。
- [ ] 软删保留消息可恢复。

## 涉及范围

- 后端：`src/domains/runtime/routes/chat.py`、`src/kernel/session_manager.py`、`src/domains/runtime/public/__init__.py`、`src/domains/runtime/schema_ddl.py`（+ 迁移）
- 前端：`src/api/frontend/app/src/views/ChatView.vue`、`src/styles/global/app.css`