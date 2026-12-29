# Issue #8014 任务拆解

## Task 1: 前端时间格式化与空值占位

- 文件：`src/api/frontend/app/src/views/AccountView.vue`、`src/api/frontend/shell/js/app.js`
- 验收：`fmtKeyTime` 兼容 ISO/epoch 秒/毫秒，空值/0 显示占位，`window.fmtTimestamp8` 可用。

## Task 2: 后端时间口径统一

- 文件：`src/kernel/time_utils.py`、`src/kernel/auth_sdk/auth_token.py`、`src/domains/mgmt/routes/settings.py`
- 验收：`last_used_at` 写入 UTC ISO，列表接口历史 epoch 归一为 UTC ISO，0/空返回 `None`。

## Task 3: 回归测试

- 文件：`tests/api/test_time_utils.py`、`tests/mgmt/test_api_key_lifecycle.py`、`tests/js/test_issue_8014_apikey_time_format.js`
- 验收：ISO / epoch 秒 / 空值三态覆盖，现有测试通过。

## Task 4: 前端缓存键棘轮同步

- 文件：`src/api/frontend/shell/index.html`、`tests/api/test_frontend_cache_version_ratchet.py`、`tests/api/test_frontend_bundle_source_ratchet.py`
- 验收：构建产物与冻结表一致，缓存版本守卫测试通过。