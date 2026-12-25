# Issue #7901 Plan

## Modules

| Module | Change |
| --- | --- |
| `src/domains/mgmt/schema_ddl.py` | 新增 `_NOTIFY_PREF_DDL`（偏好表 DDL） |
| `configs/table_ownership.json` | 登记 `grape_t_notify_pref` 归 `mgmt` |
| `src/domains/mgmt/migrations/notify_preferences_table.py` | 备份登记式迁移的 ensure/post_check |
| `scripts/migrations/013_notify_preferences.py` | 幂等迁移运维脚本（SQLite/MySQL 双方言） |
| `src/api/db_setup.py` | `_NEW_TABLES` 登记 + `register_migration` 注册 |
| `src/domains/mgmt/public/__init__.py` | 具名查询 + 读写原语（跨域走 owner public） |
| `src/domains/runtime/im/notify_pref.py` | 两行读取、字段级合并、`allow()`、读写 facade |
| `src/domains/runtime/im/notify.py` | `skipped_pref_off` 计数 + `notify_user`/`enqueue_user_notify` 闸门 |
| `src/domains/runtime/im/outbox.py` | 接力消费复判 + `mark_dropped` 终态 |
| `src/domains/runtime/public/__init__.py` | 偏好读写 public 包装 |
| `src/domains/mgmt/routes/im.py` | 偏好 API + OpenAPI operation_id/summary |
| `src/domains/runtime/im/handler_async.py` | `/notify` 私聊指令 + 中文别名 |
| `src/domains/runtime/im/engine/egress.py` / `feishu_async.py` | 帮助文本/快捷按钮纳入 `/notify` |
| `src/api/frontend/app/src/views/SettingsView.vue` | 通知偏好区块 |
| `src/api/frontend/shell/locales/{zh,en}/settings.json` | 偏好词条 |
| `shell/{index,admin,register,forgot}.html` | cacheVer 抬档 |
| `tests/` | 判定/API/bot/outbox/迁移/回归测试；契约与 i18n 棘轮同步 |

## Design Notes

- 偏好表归 `mgmt`；runtime 通过 `mgmt.public` 具名查询读取，满足跨域读约束。
- API 路由挂载在 `src/domains/mgmt/routes/im.py`（`main.py` / `grape_server.py` 实际挂载的路由；`runtime/routes/im.py` 为未挂载的陈旧分叉）。
- 合并语义：`master` 与 7 类 kind 各自字段级合并；最终生效 = `master && kind`。
- 表外 4 类只受 `master` 约束。
- outbox 复判：仅对 `payload.user_id != 0` 的用户通知生效（群通知 `user_id=0` 不受个人偏好管辖）。
- 拒绝行状态用现有终态 `failed` + `last_error=pref_off`，不新增 CHECK 枚举。

## Verification

- `python3 -m py_compile` 受改模块
- 相关 pytest：notify pref 测试 + 既有 im notify/outbox/routes 测试 + 契约测试 + i18n 棘轮 + migration guards
- `scripts/regenerate_openapi.py` + `--update-baseline`
- `scripts/check-arch.py`、`scripts/magic_number_audit.py`、敏感增量扫描
