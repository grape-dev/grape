# Task: Issue #7701

- [ ] 为 `compose.e2e.yaml` 的 `scheduler2`、`mock` 补真实 healthcheck 并移除 `disable: true`
- [ ] 为 `scheduler_loop.py` 增加 `/health` 端点与心跳新鲜度判定
- [ ] 更新 `README.md` Prerequisites 的 Compose 版本区间与健康检查方案
- [ ] 新增 `tests/test_e2e_compose_healthcheck.py` 契约测试
- [ ] 本地运行契约测试与语法检查
- [ ] 提交、推送分支 `feat/issue-7701`，创建 PR（base `dev-liufei`）并通知 QA