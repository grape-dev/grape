# Issue #8077 需求文档

## 目标
在 Vue 驾驶舱页 `ObservabilityView.vue` 恢复「找不到你想看的内容？」就地反馈入口，完成 #1916 旧 shell 实现的 Vue 现状重写。

## 范围
- 页头 `.obv-head` 左侧入口：登录态显示、未登录不显示、≤768px 收成图标。
- 轻量反馈面板：三类单选（缺指标默认、想看某类内容、其他）、500 字计数与上限、空内容禁提交、提交中禁用、成功 toast 关闭、失败保留内容重试、未登录提示。
- 复用 `POST /api/feedback` 与 `observability.fb.*` 文案键，自动附带 `page_url` 上下文与 `repo_key`。
- `obs_feedback` 曝光/点击/成功/失败打点，faro 不可用时 console 降级。
- 同步前端缓存棘轮（`index.html` 版本键、`test_frontend_cache_version_ratchet.py`、`test_frontend_bundle_source_ratchet.py`）。

## 验收
- 入口显隐与窄屏收成图标；面板校验与提交状态完整。
- 提交参数 `category=suggestion`、`title=t('fb.title')`、`description` trim 后非空且 ≤500、`feedback_kind` 取选项、`page_url` 含 view/section/tab/range/repo/user 且超 500 截断不切断 percent-encoding、`repo_key` 取当前仓库。
- 打点各一次且异常不影响业务；前端构建通过；相关棘轮测试与新增测试全绿。