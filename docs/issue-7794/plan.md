# Plan: Issue #7794

## 后端
- `src/domains/runtime/engine/payload_guard.py`
  - `blocked_review` 单次 `_analyze` 同时返回 hard kinds 与命中详情；检测归一化复用标准 `unquote`，原文区间仅用于定位，映射不可靠返回 `null`。
  - 保持 `scan`、`is_blocked`、`blocked_kinds`、`blocked_reason` 行为与返回形态不变。
- `src/domains/mgmt/routes/autopilot.py`
  - `_payload_rejection` 在现有 400 出参追加 `findings_detail`；日志仍只输出 kinds 与 payload hash。
  - `_row_to_task` 在载荷拦截状态下追加 `payload_kinds`（仅类别）。

## 前端
- `src/api/frontend/shell/locales/{zh,en}/autopilot.json`
  - 新增 `payload_guard.kinds.<kind>.title/.fix`（9 类）及表单/详情/列表展示词条；同步语言包缓存版本与 i18n 指纹守卫。
- `src/api/frontend/app/src/views/AutopilotView.vue`
  - 保存载荷 400 时写入常驻错误状态并同步 toast；输入变更/成功保存清除；弹窗保持打开。
  - 详情/列表读取 `payload_kinds` 展示类别；详情展示改法与恢复派发说明；未知 kind 回退通用文案。

## 测试
- 运行时：`tests/runtime/test_issue_7794_payload_guard_feedback.py`
- 路由：`tests/mgmt/test_issue_7794_payload_rejection_feedback.py`
- 前端静态契约：`tests/js/test_issue_7794_payload_guard_feedback.js`
- 回归：payload guard 与 autopilot dispatch state 既有套件、i18n/中文棘轮守卫。
