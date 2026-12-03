# Spec: Issue #5269 工作区仓库列表查询优化

## 目标

优化侧边栏「仓库」选择下拉的查询交互，与「选择引擎」弹层保持一致：

1. 搜索框内嵌到下拉弹层内部，打开即可输入、实时过滤；
2. 新增仓库来源标签（gitcode/github/gitee 等）多选筛选，并与搜索关键字取交集；
3. 交互与视觉样式对齐「选择引擎」弹层（圆角弹层、药丸标签、平台分组列表）。

## 范围

- In scope：`src/api/frontend/shell/index.html`（弹层结构与样式）、
  `src/api/frontend/shell/js/app.js`（过滤/渲染/交互）、对应 i18n 文案与回归用例。
- Out of scope：后端仓库接口与数据模型不变；仓库列表仍在已加载数据上前端本地过滤。

## 技术方案

- 原生 `<select id="repoSelect">` 保留但隐藏，继续作为状态与兼容存储（`app.js` 多处读 `options`）；
- 新增触发器 `#repoPickerBtn` 与 body 级弹层 `#repoPickerPanel`（避免侧栏 collapsed/mobile transform 裁切）；
- 弹层内搜索框 `#repoSearch` 复用 `window.grapeRepoMatchesQuery`；
- 来源判定沿用 `repo_key` 前缀（无前缀回落 `provider`，再回落 `gitcode`），与既有平台分组同口径；
- 来源标签多选状态保存在 `_sidebarProviders`，过滤顺序「关键字 → 来源 → 组织作用域」。

## 验收标准

- [x] 打开仓库下拉后搜索框在弹层内部，输入即时过滤；
- [x] 来源标签可多选，与搜索组合过滤结果正确；
- [x] 列表按平台分组、当前项高亮，样式对齐「选择引擎」弹层；
- [x] 原仓库选择/切换行为无回归，前端加载冒烟通过。