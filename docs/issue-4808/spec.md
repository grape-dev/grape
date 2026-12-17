# Issue #4808：生产前端 RUM 环境/版本恒为 dev

> 需求来源：Issue #4808 正文 + Issue Agent 已发布 Spec（评论）。本文件只记录 Coding 侧
> 落实口径与取舍，不重复 Issue 的现象与证据。

## 目标

生产 shell 页面渲染出真实运行环境与发布版本，使 Faro 事件的 `app_environment`、
`app_version` 不再恒为 `dev`；`localhost` 访问仍上报 `local`。

## 现状（代码事实）

- `src/api/frontend/shell/js/faro.js`：`ver = window.GRAPE_VERSION || documentElement[data-version]
  || 'dev'`；`env` 取 `<meta name="grape-env">`，为空时按 `location.hostname` 判 `local`，
  其余一律 `dev`。
- `src/api/frontend/shell/index.html`：`<head>` 只有 viewport 一条 meta，`<html>` 无 `data-version`。
- 服务端在 `src/api/server_common.py`（`attach_frontend`，生产 `/` 的响应路径）与
  `src/api/spa.py`（A 进程复用）渲染 shell HTML，历来只注入 OAuth/i18n/功能开关/Faro 开关。

## 范围

- In：服务端渲染期注入 `grape-env` meta 与 `<html data-version>`；环境与版本的判据与回落链。
- Out：不改前端读取逻辑与回退顺序；不按内部域名硬编码环境（QA §1.1-1-5）；不改 Faro SDK。

## 验收

- 生产页面 HTML 含 `<meta name="grape-env" content="prod">` 且 `data-version` 非空；
- `localhost` 访问含 `content="local"`；
- 发版后 `app_version=dev` 占比 0（版本恒非空）；
- 现有测试通过。