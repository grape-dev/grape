# Plan: Issue #5415

## 实现路径
1. `lib/stage-meta.js`：`STAGE_ORDER`、`TAG_COLORS`、`TAG_CLASSES`、显示名/i18n key、`nodeStatusKind`、`stageIndexOf` 等纯函数。
2. `Pipeline.vue`：改用共享常量；`focus(num, stage?)` 记录 `focusStage`，命中节点加 `.focus` 内联主题色描边；`selPipe` 手动选择时清除高亮；保留 `focus(num)` 行为。
3. `entries/pipeline.js`：`renderPipeline(data, num, stage)` 透传 `stage`。
4. `app.js`：`nav(view, param, opts)` 接收 `{repoKey, stage}`；`_ensureRepoForNav` 比对/切换工作区，无法解析时提示中止；pipe 分支调用 `renderPipeline(d, param, stage)`。
5. `EventView.vue`：阶段徽标 + 迷你进度 + 非流水线标签 + 入口；复用 `/scenes/with-pipeline` 解析实际节点，失败退化五阶段；`goPipeline` 携带 repo/stage。
6. `AgentView.vue`：`HUES` 由 `STAGE_ORDER` 派生（仅引用共享常量）。
7. locale 新增键、缓存版本棘轮同步、新增 JS 测试。

## 风险与缓解
- 与 PR #2877 同文件冲突：先抽共享模块，合入前 rebase 核对。
- EventView 无场景节点：复用既有场景接口，失败退化标准五阶段。
- 跨仓库切换副作用：切换前比对 repo_key，无法解析即中止。
