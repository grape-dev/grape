# Issue #8014 — API Key「最近使用」时间显示修复

## 目标

用户设置 → API Keys 列表的「最近使用」不再显示裸 Unix 秒级时间戳（如 `1798169949`），统一显示为与「创建」一致的 UTC+8 日期时间（`YYYY-MM-DD HH:mm:ss`）；从未使用时显示「从未使用」；`GET /api/settings/api-keys` 的 `last_used_at` 与 `created_at` 统一为 UTC ISO8601。

## 范围

### In Scope

- `src/api/frontend/app/src/views/AccountView.vue`：`fmtKeyTime()` 优先 `G.fmtTimestamp8`，回退 `G.fmtLocalTime`，再失败原样；空值/0 不出现 1970；模板补 `v-else` 渲染「从未使用」，补 `last_used_never` 中文兜底文案。
- `src/api/frontend/shell/js/app.js`：桥接 `window.fmtTimestamp8 = fmtTimestamp8`。
- `src/kernel/auth_sdk/auth_token.py`：`verify_api_token` 写入 `last_used_at` 改为 `_utc_iso()`，与 `created_at` 同口径。
- `src/kernel/time_utils.py`：`_parse_to_utc` 兼容纯数字秒级/毫秒级 epoch 串，`normalize_event_time` 输出 UTC ISO；0/负值、坏值保持原样返回。
- `src/domains/mgmt/routes/settings.py`：`list_api_keys` 将 0/负值 `last_used_at` 归为 `None`，与空值同为未使用。
- 回归测试：前后端覆盖 ISO / epoch 秒 / 空值（及 0、毫秒、失败回退）三态。

### Out of Scope

- 不改其他业务模块的时间字段口径。
- 不改 API Key 签发/吊销/授权范围业务逻辑。
- 不重做账户设置页整体 UI。
- 不涉及 `dev-ch` 已不存在的 legacy `static-vue` 路径。

## 验收标准

- [x] API Keys 列表「最近使用」显示本地日期时间，不出现裸 Unix 时间戳整数。
- [x] ISO8601 与 epoch 秒/毫秒均正确展示；空值显示「从未使用」，不出现 1970/0。
- [x] `GET /api/settings/api-keys` 的 `last_used_at` 与 `created_at` 同为 UTC ISO8601。
- [x] 新增回归测试覆盖三态，现有前后端测试通过。