# Issue #6780 Plan — 实现方案

## 前端

- `SceneMarket.vue`
  - 移除 `activeScope` / `setMarketScope` 与「仓库场景」子页签；列表固定 `scope=official`，
    精选不再按作用域裁剪。
  - 概览执行流程区域挂载 `introSections`：五段构建，缺数据统一占位；节点职责取
    `detail.skills[].role_desc`，变量取 `detail.preset_custom_fields`（敏感项不展示默认值）。
  - `bannerSummary` 改用 `sceneSummary`（剥离 Markdown + 书面化 + 句末收口）。
  - 概览新增评论组件：list 分页加载、create 提交、未登录提示、1000 字上限。
- `entries/scene-market.js`：`canonicalizeMarketRoute` 将 `#scene-market/repo`、
  `#scene-market:repo`、`?scope=repo` 收敛为 `#scene-market`。
- `lib/plainTextSummary.js`：新增 `professionalizeSummary` / `sceneSummary`。

## 后端

- `scene_market_detail_schema.py`：新增 `grape_t_scene_comment` DDL（单一来源）。
- `migrations/scene_comment_table.py`（202612140004）：存量库幂等建表并补 `seq`/消重/建序索引，新装库走 `_NEW_TABLES`。
- `user/db.py`：评论 count/list/create。
- `routes/scenes.py`：`GET/POST /api/scenes/market/{market_id}/comments`，默认 20、上限 50、
  纯文本 ≤1000 字、create 需登录并写 `scene_comment_posted` 审计；详情回显 `comment_count`。
- 审计白名单与表归属清单同步登记。

## i18n

中英 `skills.json` 补齐五段/变量/评论 key，删除仓库场景文案；四页 i18n cacheVer 与前端
chunk 缓存棘轮同步抬档。

## 测试

- `tests/js/test_issue_6780_scene_market.js`：入口移除、五段渲染、评论接线、摘要行为。
- `tests/api/test_issue6780_scene_comments.py`：评论读写、分页上限、校验与审计、建表幂等。
- 回归：`test_issue4230_plain_text_summary`、场景相关 JS/API 用例。