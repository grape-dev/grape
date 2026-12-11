# Spec: Issue #6619 — beta /faro/collect 持续 503 与前端 RUM 采集链路降噪

> 目标合入分支：`dev-ljt` | 开发分支：`feat/issue-6619`
> 来源：Issue #6619（Loki 现场：1 小时 180 条 `POST /faro/collect` 503，单客户端每分钟重试）

## Objective

消除 beta 环境在未启用 / 未配置 RUM 上游时 `/faro/collect` 的持续 503 与前端无意义重试。
成功标准：未启用 RUM 时 1 小时窗口 0 条 503、前端无 Faro console error；启用 RUM 后上报
链路可用，失败可定位、有退避。

## 现状（目标分支 dev-ljt 核对）

- 门控已存在：`src/api/frontend_flags.py` 的 `faro_enabled()` / `apply_faro_toggle()` 在
  `GRAPE_FARO_UPSTREAM` 为空时整块移除 faro 脚本；shell HTML 注入 `__FARO_ENABLED__=false`。
- `src/api/frontend/shell/js/faro.js` 首行按该标记跳过初始化。
- `/faro/collect` 与 `/api/faro/collect`：未配上游 503 `faro relay disabled`；上游 5xx 降级
  204（#6292）；客户端中断 499（#4248）；访问日志已把该 503 降为 debug。
- 缺口：503 本身仍进网关状态码/错误率口径，浏览器缓存旧 HTML 的客户端按 5xx 重试；开关
  未并入 `window.__FEATURES__`；`GRAPE_FARO_UPSTREAM` 缺部署文档。

## Scope

### In Scope

- 未启用 RUM 时 `/faro/collect` 不再产生 5xx：回 204 + `X-Grape-Faro: disabled` + `Retry-After`，
  保留可检索的 reason 日志。
- 启用后失败（上游 5xx / 不可达）回 204 + `X-Grape-Faro: degraded` + reason header + `Retry-After`。
- RUM 开关并入 `window.__FEATURES__.rum`，保留 `__FARO_ENABLED__` 兼容。
- 文档：`.env.example`、`deploy/README.md` 说明启用 / 禁用与 beta 操作步骤；Grafana 看板与
  告警里「固定 503」的口径同步为 204。

### Out of Scope

- 不升级 Alloy / Faro SDK，不重构全局日志中间件；beta 实机发布与配置校验由 sre 执行。

## Acceptance Criteria

- [x] 未启用 RUM：`/faro/collect` 与 `/api/faro/collect` 均 204，网关 1 小时窗口 0 条 503。
- [x] 前端无 Faro 初始化 error：未启用时脚本整块不发，`__FEATURES__.rum` / `__FARO_ENABLED__` 均 false。
- [x] 启用后失败有 `X-Grape-Faro-Reason` 与 `Retry-After`，日志带 reason 可检索。
- [x] `window.__FEATURES__.rum` 与 `__FARO_ENABLED__` 取值一致（同一判据 `faro_enabled()`）。
- [x] 现有测试通过（按新契约更新断言），新增 `tests/api/test_issue_6619_faro_rum_gate.py`。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 旧缓存客户端绕过前端门控 | Med | 服务端 204 + 长 `Retry-After` 兜底 |
| 204 掩盖真实配置故障 | Med | `X-Grape-Faro*` header + `reason=` 日志供检索 |
| 看板仍按 503 口径解读 | Low | 看板/告警文案同步为「应恒为 0」 |