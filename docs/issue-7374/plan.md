# Issue #7374 方案设计：会话软删除 + 审计 + 入口可达

## 数据模型

`chat_conversations` 增加两列：

- `deleted_at`（TEXT，NULL = 存活）：列表/业务键检索据此过滤。
- `deleted_by`（TEXT）：删除操作人 user_id。

新装库由 `schema_ddl._CHAT_CONVERSATIONS_DDL` 直接带列；存量库由登记式迁移
`202612230001`（`runtime` 域）补列，`post_check` 断言两列在位才盖章。

## 软删除语义

- `DELETE /conversations/{id}`：归属校验（非本人或已删 → 404）后写 `deleted_at=now`、
  `deleted_by=user_id`，保留消息与工作目录（可恢复窗口），不再物理删除。
- 任务会话软删时同时把 `conv_type` 置为 `deleted`：`idx_chat_conv_repo_issue`
  的 `WHERE` 限定 `conv_type='task'`，置空槽位后同一 Issue 可再建新的任务会话，
  避免唯一索引挡住合法重建。该列变更仅用于释放业务键，不影响审计（`issue_number` 保留）。
- 所有列表查询（`conversations_by_user[_repo]`、mgmt 侧 `list_user_conversations`）
  与业务键检索（`conversation_by_repo_issue_type`）统一加 `deleted_at IS NULL`。

## 任务中心跳转

`conversations/ensure-issue`：若当前无存活任务会话、且该 Issue 已有软删会话，
返回 `{conversation_id: "", deleted: true}`，不重建；前端提示「该 Issue 会话已删除，
可新建会话继续」。存在存活会话时照常复用。

## 前端入口可达

`app.css` 去掉 `.conv-del` 的 `display:none` 门控改为常显，
`.conv-title` 补右内边距避免标题与按钮重叠。二次确认沿用既有 `askDeleteConv` 弹层。

## 风险与对策

- 唯一索引业务键释放依赖 `conv_type='deleted'` 哨兵值，仅软删行使用，存活行不受影响。
- 软删保留消息/工作目录，恢复能力保留；如需彻底清理另走运维路径。
- 待确认项：`RuntimeServiceLocal.get_chat_conversations` 仅按 `status!='deleted'` 过滤，
  未叠加 `deleted_at IS NULL`；IM 建档/通知路径仍按新建语义创建会话，未走
  `ensure-issue` 的 `deleted=true` 提示。两项口径需产品确认后统一。
- 后续统一项：已删会话的取消/撤回/附件读取尚未叠加存活校验；保留期与清理通道未落。