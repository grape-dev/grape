# Task: Issue #6619

> 目标合入分支：`dev-ljt` | 开发分支：`feat/issue-6619`

- [x] `frontend_flags.feature_flags()` 新增 `rum`，与 `__FARO_ENABLED__` 同判据
- [x] `faro.js` 兼容 `__FEATURES__.rum`，bump `?v=10` 并同步缓存版本冻结映射
- [x] `spa.py` disabled 分支回 204 + `X-Grape-Faro: disabled` + `Retry-After`，保留 reason 日志
- [x] `spa.py` 上游 5xx / 不可达 204 补 `X-Grape-Faro: degraded` + reason + `Retry-After`
- [x] 删除 middleware / server_common 只为 503 存在的访问日志特判
- [x] `.env.example` / `deploy/README.md` 补 `GRAPE_FARO_UPSTREAM` 启用与禁用步骤
- [x] Grafana 看板 / 告警 / README 口径同步为 204
- [x] 新增 `tests/api/test_issue_6619_faro_rum_gate.py`，更新 #3743 / #4248 / #1077 断言
- [ ] beta 实机部署与 1 小时窗口校验（sre）