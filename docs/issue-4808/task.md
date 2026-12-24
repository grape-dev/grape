# Issue #4808 任务拆解

- [x] `src/api/frontend_rum.py`：环境/版本判据与 `apply_rum_env` 注入
- [x] `src/api/server_common.py`：shell 渲染链注入 + 路由传 `request.url.hostname`
- [x] `src/api/spa.py`：同一注入点（A 进程复用）
- [x] `tests/api/test_issue_4808_rum_env.py`：生产 prod / localhost local / 开发 dev /
      版本优先级 / 幂等
- [x] `help/usage/server-environment-variables.md` + `.env.example`：登记 `GRAPE_VERSION`
- [ ] 发版后按 Issue 验收标准观测 `{app_name="grape-web"}` 事件（30 分钟窗口）