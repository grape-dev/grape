# Issue #6004 任务拆解（Task）

基线分支：`weekly-mys`；开发分支：`feat/issue-6004`。

- [ ] T1 `lib/repo-provider.js` 新增 `createPlatformChoices(providers, labelOf, order)`（去重 / 排序 / 取名）。
- [ ] T2 `ReposView.vue` 新增 `/auth/platform-links` 数据源与 `createPlatforms` computed。
- [ ] T3 移除弹窗平台选择区 `platforms.length > 1` 门槛，改为 `createPlatforms.length`；单平台高亮。
- [ ] T4 无可选平台空态（未绑定 / 凭据失效 / 不支持建仓）+ 去绑定凭据动作 + 提交禁用。
- [ ] T5 接口失败回退本地绑定 ∪ 仓库前缀；打开弹窗 / 创建成功后刷新链接。
- [ ] T6 `locales/{zh,en}/repos.json` 新增词条并保持 zh/en key 对齐。
- [ ] T7 新增 `tests/js/test_issue_6004_create_platform_set.js`（源级断言 + 纯函数行为）。
- [ ] T8 自审查（5 轴 + 敏感增量扫描）→ 建 PR → A2A QA。