# Issue #6916 方案设计

## 1. 失焦恢复：技能视图不强制重渲染
`app.js` 的 `visibilitychange` 恢复分支先判定 `_currentView.split(':')[0]` 是否为 `skills`：
- 是 → 跳过 `nav` 重挂载，保留已挂载 `SkillsView` 的页签、弹窗与表单状态；仍执行 `API.scheduleProactiveRefresh()` 维持会话。
- 否 → 维持原逻辑，隐藏超阈值后 `nav` 一级视图名（`split(':')[0]`），保证其余页面数据新鲜度。`scene-market:official`、`plugins:<tab>` 等带二级标识的视图必须落到已注册的一级视图，否则 nav 无匹配分支会停留加载态。

## 2. 技能页草稿保留与回填
`renderSkills` 每次调用都会新建组件实例，组件内 `ref` 不跨实例，草稿必须落在组件外：
- **内存层**：`window.__grapeSkillsDraft[repoKey]`，同页重挂载时连同 `File` 对象一起秒回。
- **持久层**：`sessionStorage['grape.skillsView.draft:<repoKey>']`，整页刷新后回填；`File` 不可序列化，退化为文件名/大小 + 字段。
- 草稿内容：当前 `tab`、上传表单 `displayName`/`agentType`/`aiAnalyze`、`uploadStage`、`uploadedId`、文件名/大小。
- 写回时机：`tab`、`showUpload`、`uploadStage`、`uploadedId`、`uploadForm`、`uploadFileMeta` 变化。
- 回填时机：`onMounted` 非详情入口，先 `_draftRestore()` 再 `loadAll()`，草稿覆盖默认值，随后按回填页签取数。
- 已 `done` 的上传不再恢复完成态弹窗（只保留页签）；`uploading`/`ai` 的请求随实例卸载已断开，恢复为可再次操作态，避免按钮锁死。

## 3. 缓存版本与棘轮
改动 `SkillsView.vue`（其 whole-file 指纹同时进入 `all-views.css` 源集）与 `app.js`：
- `index.html`：`skills-view.js?v=112`、`all-views.css?v=220`、`app.js?v=355`。
- 同步 `test_frontend_cache_version_ratchet.py`、`test_frontend_bundle_source_ratchet.py` 的冻结/已发布表。

## 测试
- `tests/js/test_issue_6916_skills_tab_restore.js`：执行真实 `visibilitychange` 处理器，验证技能视图切回不重挂载、非技能视图维持刷新、带二级标识的非技能视图仍 nav 一级视图名、编辑态保护生效。