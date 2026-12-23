# Issue #7244 Spec：`/api/scenes/with-pipeline` 500 且应用侧零日志

目标分支：`weekly-mys`（基线快照 `69b16bac5af3f05a5ce907280af670c808337444`）。

## 目标

`GET /api/scenes/with-pipeline?repo=<非托管仓>&page=1&page_size=20` 不再以不可解释的
500 收场：非托管/不可见仓库返回明确的 `403 unhosted`（与 `/api/settings/gitcode-repo`
口径一致），其余内部异常保持 500 且必带结构化信封；同一次 5xx 在应用侧恰有一条
诊断记录与一条 access-log 计数，可按 `request_id` 关联。

## 范围

- `list_scenes_with_pipeline` 的非托管仓失败语义（403 `unhosted`）。
- 该路由 5xx 的落盘口径：全局 handler 的 `API error` 诊断字段与 access-log
  `status=500` 计数各恰一条、不重复。
- 启动期装配自检：request-log middleware / 全局异常处理器安装结果落启动日志，
  并在 `/healthz` 暴露布尔位。
- 覆盖上述两条不变量的回归测试。

## 非范围

- `GET /api/settings/gitcode-repo/{repo}` 500（由 #7101 覆盖）。
- 前端场景页交互改动（403 unhosted 复用既有提示）。
- Loki/Alloy 采集侧修复（若断点为采集链路，本单只补启动自检与显式声明）。

## 断点取证（H1/H2/H3）

`weekly-mys` 静态事实：`main.py:1043/1059`、`grape_server.py:819/825` 两入口均安装
request middleware 与 exception handlers；`middleware.py:73-75` 的 skip 名单不含本路由。

| 假设 | 结论 | 证据 |
|---|---|---|
| H1 生产运行版本/进程未装 middleware/handler | 否（基线代码无缺失） | 两入口安装点在位；本地按同一装配链复现，异常请求稳定产生应用侧记录 |
| H2 序列化阶段失败走 uvicorn 默认通道 | 否 | 事故响应体 92B，与结构化 500 信封 `{"code":500,"message":"服务器内部错误，请稍后重试","request_id":"<12 位>"}` 逐字节等长（实测 92B）；uvicorn 默认 500 体为 21B 的 `Internal Server Error` |
| H3 应用日志已产生但采集链路丢弃 | 是（最可能） | 92B 信封说明全局 handler 已执行（handler 必落 `API error`）；同窗口 nginx 有 500 而 Loki 应用侧零记录，只剩采集/入库链路丢失。采集侧核验归数据与测试运维域，本单补启动自检位以便区分「漏装」与「丢采集」 |

## 验收

- [ ] 原请求返回 200（`total` 与实际条数一致）或明确 4xx（`403` 带 `code=unhosted`），不再 500。
- [ ] 注入异常时应用侧恰 1 条 `API error (/api/scenes/with-pipeline)`（含 exc_type、
  exc_repr、request_id、截断栈），access-log `status=500` 恰 1 条，request_id 一致。
- [ ] 5xx 响应为结构化信封（`code`/`message`/`request_id`）且 `X-Request-ID` 一致。
- [ ] 403/404/401 不进入 5xx ERROR 计数。
- [ ] 断点结论落文档（H1/H2/H3 逐条）；启动自检位在 `/healthz` 可见。
- [ ] 现有测试通过；新增测试覆盖两条不变量。