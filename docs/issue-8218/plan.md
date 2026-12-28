# Issue #8218 — 方案设计与任务拆解

## 方案
1. `RuntimesView.vue`：删除自动归档状态条模板、`archivePolicy` / `archivedTotal` 状态变量、两处响应赋值与 `archivePolicyText` 函数，保留接口返回值不做消费。
2. `shell/locales/zh|en/runtimes.json`：删除 `archive_policy` 文案段。
3. 语言包内容变化：同步抬升四页 i18n cacheVer，并更新 `tests/api/test_i18n_locale_cache_ratchet.py` 的 `LOCALE_FINGERPRINT` 与 `CACHE_VER`。
4. `tests/js/test_issue_8062_status_i18n.js`：移除已删 `archive_policy` 词条断言，保留其余状态映射检查。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 接口字段 | 保留 | 维持后端契约与现有调用方兼容 |
| 文案范围 | 中英文同删 | 避免残留死键与英文误导 |

## 任务拆解
- [x] 删除运行时页自动归档状态条及相关状态/函数
- [x] 删除中英文 `archive_policy` 词条
- [x] 更新前端测试与 i18n 缓存版本棘轮
- [x] 前端构建与相关测试验证
