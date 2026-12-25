# Issue #8077 方案设计

## 落点
`src/api/frontend/app/src/views/ObservabilityView.vue`：模板新增页头入口与反馈面板，脚本新增状态、纯函数（`buildObsFeedbackPageUrl`、`buildObsFeedbackPayload`、`canSubmitFeedback`）、打点与提交逻辑，scoped 样式沿用页面既有变量。

## 关键决策
- 反馈通道复用 `POST /api/feedback`，不新增后端接口。
- 文案复用 `observability.fb.*` 14 个键，不改语言包。
- 登录态以 `localStorage.token` 判定；未登录不渲染入口，打开/提交时仍提示登录。
- 曝光打点按会话去重（`globalThis.__obsFbExposed`），faro 异常捕获降级。
- `page_url` 基于当前 hash 拼接 view/section/tab/range/repo/user，超 500 字符截断并剥离尾部不完整 percent-encoding 单元。

## 测试 seam
- 纯函数 seam：`buildObsFeedbackPageUrl` / `buildObsFeedbackPayload` / `canSubmitFeedback` / `trackFeedback`。
- 源码级断言覆盖入口显隐、窄屏媒体查询、面板绑定、提交调用、打点与 i18n 键齐备。
- 缓存棘轮：构建后使用 `scripts/recompute_frontend_bundle_ratchet.py` 重算 `observability-view.js` 页面键与源指纹，并同步 `all-views.css` 指纹。