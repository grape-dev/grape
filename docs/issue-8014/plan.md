# Issue #8014 实施方案

1. 前端展示：`AccountView.vue` 的 `fmtKeyTime` 优先调用 `fmtTimestamp8`（秒/毫秒/ISO → 固定 UTC+8），不可用或失败时回退 `fmtLocalTime`，再失败原样返回；`0`/负值输出 `—`。
2. 全局桥接：`shell/js/app.js` 在 Vue view chunk bridge 处补 `window.fmtTimestamp8 = fmtTimestamp8`，供 Vue 视图取用。
3. 空值占位：API Key 模板在 `last_used_at` 缺失时用 `v-else` 展示 `t('last_used_never')`（locale 已存在 zh/en 键，`DEFAULTS` 补中文兜底）。
4. 后端写入：`verify_api_token` 的 `last_used_at` 改写 `_utc_iso()`，与 `created_at` 一致。
5. 后端输出：`time_utils._parse_to_utc` 识别纯数字 epoch（`< 1e11` 秒，否则毫秒）转 UTC ISO；`list_api_keys` 对 0/负值 `last_used_at` 返回 `None`。
6. 测试：`test_time_utils.py` 增加 epoch 秒/毫秒/0 分支；`test_api_key_lifecycle.py` 固化 ISO 归一与使用后写入 ISO；新增 `tests/js/test_issue_8014_apikey_time_format.js` 覆盖格式化三态与桥接/占位。
7. 缓存键棘轮：改 `app.js` 抬 `390→391`，改 view 源抬 `all-views.css 459→460`，构建后按生成器更新 `account-view.js` 页面键与冻结表。