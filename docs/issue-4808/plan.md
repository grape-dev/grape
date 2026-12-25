# Issue #4808 方案设计

## 决策 1：注入点 = 渲染期 shell HTML，而不是静态模板

模板 `index.html` 是静态产物，写死 `content="prod"` 会把开发/预览实例一起标成生产。
服务端渲染期注入可按实例的实际部署与请求主机名取值，模板保持零改动。

## 决策 2：环境判据 = 请求 Host 主机名 + `security_config.is_production()`

- 回环主机名（`127.0.0.1` / `::1` / `localhost` / `*.localhost`）→ `local`。判据与前端
  `location.hostname` 同源，验收「localhost 仍为 local」由服务端保证，不依赖前端回退。
- 其余主机名 → `security_config.is_production()` 为真则 `prod`，否则 `dev`。该函数读
  `configs/security.json` 的 `env=production`，与生产安全门禁同一开关，是仓内唯一既有
  环境声明，不引入新配置项。
- 不按 TCP 对端 IP 判（`server_common.is_loopback` 的语义）：生产页面经 nginx 进来时对端
  恒为 `127.0.0.1`，按对端判会把生产流量全标成 `local`，正好与验收相反。

## 决策 3：版本判据 = `GRAPE_VERSION` > `GIT_COMMIT` > 安装包版本 > `unknown`

前端把缺失版本回落成 `dev`，因此服务端必须给出**非空**值。发布 tag 最便于按发版归因，
构建号次之（`otel.py` / `observability` 已在用 `GIT_COMMIT`），`pip install -e .` 的
安装包版本是兜底的真实发布号；三者都取不到时为 `unknown`（区别于「未注入」的 `dev`）。

兜底只取**本仓引擎分发**的版本：同名 `grape` 分发可能完全无关（CLI 仓的 `grape` 同样装
`src/*.py`），把它的号报成发布版本会让看板按无关数字归因且无告警。归属判据 = 分发文件
清单含本仓独有载体（`src/api/frontend_rum.py` 或 `src/kernel/`），或 `direct_url.json`
指向 `grape-dev/grape`；都不成立回落 `unknown`。

## 决策 4：注入是幂等的，且不覆盖模板已有取值

模板若已带同名 meta / `data-version`（部署侧手改），保持原样：显式配置优先于运行时判据，
重渲染不会把它冲掉。

## 落地

- 新增 `src/api/frontend_rum.py`：`rum_environment(host)` / `app_version()` /
  `apply_rum_env(html, host)`。
- `server_common.py` 与 `spa.py` 的 shell 渲染链（`_inject_email_configured`）末尾调用
  `apply_rum_env`；SPA / 认证页路由把 `request.url.hostname` 传进来。
- 文档：`help/usage/server-environment-variables.md` 登记 `GRAPE_VERSION`；
  `.env.example` 说明生产发布如何给出该值。

## 测试 seam

公开 seam = HTTP：`GET /` 返回的 HTML。用例断言 HTML 里的 meta 与 `data-version`，
注入逻辑一旦从渲染链掉线即红。版本回落链在模块函数上单独锁优先级。