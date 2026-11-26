# 任务拆解: Issue #4236

- [ ] `Pipeline.vue`：表格 tbody 增加空态行与 `emptyState` 计算属性（三态区分）。
- [ ] `Pipeline.vue`：空态行样式（居中、禁用 hover/pointer）。
- [ ] `shell/locales/{zh,en}/pipeline.json`：新增 5 个空态词条。
- [ ] 同步前端缓存守卫：`pipeline.js?v=`、`all-views.css?v=`、i18n cacheVer 及对应测试登记。
- [ ] 新增 `tests/js/test_issue_4236_pipeline_empty_state.js`。
- [ ] 回归：`make test-js` + 相关前端守卫 pytest 全绿。