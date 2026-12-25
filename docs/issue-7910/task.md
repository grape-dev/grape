# Issue #7910 — 任务拆解

- [x] 平台卡 scheme 感知与私网 http 支持
- [x] repo_web_urls 仓库根地址与 scheme 派生
- [x] 仓库列表/托管/创建/托管结果/dashboard 返回 web_url
- [x] 前端外链改造（ReposView/DashboardView/Organizations/TemplatesView/shell app.js/platform-icons.js）
- [x] 统一子组路由 helper 并覆盖 dashboard/pipeline/repos/issues/events/scenes/git-repo/git-proxy/agents
- [x] provider 解析接入 validate_owner_repo 与 git_repo_api._provider
- [x] 新增回归测试 tests/mgmt/test_issue_7910_private_gitlab.py、更新 tests/js/test_repos_host_provider.js
