# Issue #7901 Spec: IM 通知用户级偏好开关

## Objective

为 IM 主动通知卡片提供用户级接收偏好：总开关 + 7 类 kind 细分 + `(user, repo_key)` 仓库级覆盖。
默认全接收（opt-out），存量用户零感知。入口为 Web 个人设置页与 bot 私聊指令。

## In Scope

- 偏好表 `grape_t_notify_pref`：`(user_id, repo_key)` 唯一键，全局行 `repo_key=''`，全部开关列为可空三态（NULL=未指定）。
- SQLite/MySQL 双方言幂等迁移：`src/domains/mgmt/schema_ddl.py` + `scripts/migrations/013_notify_preferences.py` + `src/domains/mgmt/migrations/notify_preferences_table.py`。
- 偏好判定收口 `src/domains/runtime/im/notify_pref.py`，三处闸门：`notify_user`、`enqueue_user_notify`、outbox 接力消费。
- 偏好读写 API：`GET/PUT /api/im/notify-prefs`，`GET/PUT/DELETE /api/im/notify-prefs/repos/{repo_key}`，OpenAPI 契约副本同步再生。
- Web 个人设置页通知偏好区块（`SettingsView.vue`）+ i18n + cacheVer 棘轮。
- bot 私聊指令：`/notify` 系列 + 中文别名，帮助可见，回显合并后生效状态。
- 测试矩阵：判定矩阵、API、bot、outbox 复判、迁移幂等、无偏好回归。

## Out of Scope

- `notify_repo_group`（scope=repo 共享群）路径不动。
- IM 会话内对话回复。
- 卡片内容/渲染、`_KIND_META` 文案、`PUT /api/im/installations/{id}` 渠道启停语义、去重/租约/风控逻辑。

## Technical Approach

- 表字段：`user_id, repo_key, master, kind_task, kind_awaiting, kind_pending_review, kind_done, kind_error, kind_handoff_alert, kind_pipeline_failed, updated_at`；`UNIQUE(user_id, repo_key)`。
- 判定：一次查询取两行（全局行 + 指定仓库行），字段级合并：仓库覆盖字段 > 全局字段 > 默认收；覆盖行可反向开启全局已关类别；合并后总开关关 = 该仓库全静默。
- 表外 kind（`stalled` / `runtime_stalled` / `runtime_blocked` / `channel_unavailable`）：仅受总开关约束，不受细类开关约束。PR 描述登记此界定。
- 三处闸门调用同一判定函数；命中拒绝时 `_bump("skipped_pref_off")` 并记录日志（uid/repo_key/kind/layer）。outbox 被拒行落终态（`failed`，`last_error=pref_off`）且不重试。
- API：未传字段不写入（保持 NULL）；显式传 `null` 清空为未指定。
- 偏好查询失败 fail-open（默认接收），不阻断存量通知链。

## Bot Commands

私聊指令（帮助卡片与 `/help` 文本均展示）：

- `/notify` — 查看全局生效状态与仓库覆盖摘要
- `/notify off` / `/notify on` — 关闭 / 开启总开关
- `/notify off <kind>` / `/notify on <kind>` — 关闭 / 开启某类（`task` / `awaiting` / `pending_review` / `done` / `error` / `handoff_alert` / `pipeline_failed`）
- `/notify repo <repo_key> off|on [kind]` — 设置仓库覆盖
- `/notify repo <repo_key>` — 查看该仓库合并后生效状态
- `/notify repo <repo_key> clear` — 删除仓库覆盖
- `/notify reset` — 清空全局设置为未指定

中文别名：`通知状态`、`通知关全部`、`通知开全部`、`通知关闭 <kind>`、`通知开启 <kind>`、`通知仓库 <repo_key> ...`。

## Acceptance Criteria

仓库类型：代码类

- R1 全量测试通过；偏好表存在，SQLite/MySQL 双方言迁移幂等。
- R2 三处闸门一致；`skipped_pref_off` 与 layer 日志可查；仓库覆盖 > 全局；可反向开启。
- R3 outbox 接力复判：入队后关闭偏好不再补投，行落终态不重试。
- R4 `notify_repo_group` 零改动。
- R5 API 读写（未传字段保持 NULL），OpenAPI 契约副本再生且漂移守卫通过。
- R6 Web 设置页总开关/7 类开关/仓库覆盖增删改；i18n 与 cacheVer 棘轮同步。
- R7 bot 私聊指令可查改并回显生效状态，帮助文本可见，命令词已文档化。
- R8 判定矩阵/API/bot/outbox/迁移/无偏好回归测试。
- R9 渲染、渠道启停、去重/租约/风控零改动，无偏好行为零变化。
