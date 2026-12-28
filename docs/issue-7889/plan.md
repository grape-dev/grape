# Issue #7889 方案设计（Plan）

> 目标合入分支：`dev-ch` | 相关 Spec：`docs/issue-7889/spec.md`

## 改动面

| 层 | 文件 | 作用 |
|----|------|------|
| 状态 | `src/api/frontend/app/src/views/permissions/useKeyAdmin.js` | 行内详情加载态与请求竞态保护、编辑定位序号与临时高亮状态 |
| 视图 | `src/api/frontend/app/src/views/PermissionsView.vue` | 行内展开行、未授权提示与去授权入口、编辑区 ref/滚动定位/高亮/当前 Key 名称 |
| 文案 | `src/api/frontend/shell/locales/{zh,en}/permissions.json` | 「尚未授权」「去授权」「当前编辑 Key」「加载中」「授权详情」 |
| 测试 | `tests/js/test_issue_7889_key_actions_feedback.js` | 文案、composable 行为、视图关键交互断言 |

## 关键实现

### 1. 行内展开

`useKeyAdmin` 的 `keyDetailId` / `keyDetailScope` / `keyDetail` 保持原有数据语义：
`toggleKey` 展开或收起该 Key 的全部授权，`showKeyScope` 展开或收起指定范围。
视图把共享详情区改为 `v-for` 内的第二个 `<tr>`，仅在 `keyDetailId === k.id` 时渲染。
切换 Key 或范围时先清空旧详情并进入加载态，同时用请求序号防止慢请求回写覆盖当前选择。

未授权判定复用 `keyScopes[k.id]`（已有数据，无新增接口）：为空时在展开行直接显示
「尚未授权」与「去授权」按钮；「去授权」复用 `editKey(k.id)`，不新增授权调用。
已授权 Key 仍按 `keyDetailShown` 渲染范围与能力，语义不变。

### 2. 编辑定位与高亮

`editKey(id)` 打开编辑区、选中 Key、清空行内详情后，递增 `keyEditSeq` 并置
`keyEditorHighlight = true`（具名常量 `KEY_EDITOR_HIGHLIGHT_MS = 1800`，`<undecided>` 登记见 `docs/issue-8031/pending-values.md`，自动清除；再次点击会重置计时并再次定位）。
视图通过 `watch(keyEditSeq)` 在 `nextTick` 后对 `ref="keyEditorEl"` 调用
`scrollIntoView({ block: 'start' })`，并在 `prefers-reduced-motion` 下使用即时滚动；
随后将焦点移到编辑区容器（`tabindex="-1"`），屏幕阅读器与键盘用户可直接进入。
编辑区标题旁展示 `editing_key` 文案与当前 Key 名称，标题/选择器和行内行均保留
`aria-expanded` / `aria-controls`。

### 3. 长列表与窄屏

表格外层使用既有 `.tw` 横向滚动容器；展开行使用跨列单元格并保持行内可见。
编辑区增加 `scroll-margin-top`，在固定顶栏下滚动定位后仍有可见间距；
高亮使用主题强调色描边与光晕，不改变布局尺寸。

## 风险与对策

| 风险 | 对策 |
|------|------|
| 快速连续点击不同 Key 导致详情串位 | 请求序号校验，过期响应不回写；切换时清空旧详情 |
| 连续点击「编辑」高亮计时不重置 | 每次点击清理旧计时并重新计时、递增定位序号 |
| 减弱动效偏好下仍然平滑滚动 | 检测 `prefers-reduced-motion: reduce` 后退回 `auto` |
| 窄屏表格横向溢出 | 表格包裹 `.tw` 横向滚动容器，展开行跨列渲染 |

## 验证

```bash
node tests/js/test_issue_7889_key_actions_feedback.js
node tests/js/test_authz_permissions_helpers.js
python3 scripts/check_frontend_syntax_target.py
```