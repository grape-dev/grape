# Issue #7244 方案：失败语义可判别 + 5xx 记录恰一条 + 启动自检

## 实现路径

1. **失败语义（不变量一）**：`src/domains/mgmt/routes/scenes.py`
   - 新增路由依赖 `_require_hosted_repo_read`：JWT / takeover 通道的显式 `repo` 若
     `managed_repos` 无记录，抛既有 `UnhostedRepoError` → `exception_handlers.py:171`
     的专用 handler 返回 `403 {"detail": {"code": "unhosted", ...}}`，与
     `/api/settings/gitcode-repo` 同一通道。
   - session_token / api_key 不掺和（其 403 语义由作用域校验独占，`deps.check_repo_access`
     同一口径）；`is_repo_hosted` 探针异常时按已托管放行，避免把「本进程繁忙」误报成
     不可重试的 403。
   - `_resolve_repo_key` 的静默回落补结构化 warning（`repo` / `repo_key` / `exc_type`）。
2. **5xx 记录恰一条（不变量二）**：`src/api/middleware.py` + `src/api/server_common.py`
   - 根因：`build_app` 已装 request-log 中间件，`main.py/grape_server.py` 入口又调
     `install_request_middleware`，两层都对同一次 5xx 落 `status=500` ERROR（计成两条）。
   - 装配幂等：`install_request_middleware` 在 `build_app` 已装后 no-op；#4087 的
     git-repo 畸形路径守卫随日志中间件收敛到唯一生效的 `server_common._attach_request_log`。
   - 全局 handler 继续只落一条 `API error`（诊断字段），access-log 只落一条计数。
3. **启动自检**：新增 `src/api/startup_selfcheck.py`
   - 装配点登记布尔位，`install_exception_handlers` 启动日志显式声明
     `request_log_middleware=<bool> exception_handlers=<bool>`。
   - `server_common.attach_health` 与 `health_endpoints.install_health_endpoints` 的
     `/healthz` 暴露 `observability_install` 布尔位与 `checks.observability_install`；
     漏装降 `ok → degraded`（非阻断，不改 503）。

## 关键决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 非托管仓返回语义 | 403 `unhosted` | 与 #4246 既有通道一致；200 空列表会让用户误以为场景已配置 |
| 是否改 `_resolve_scene_repo_key` | 否，新增路由依赖 | 依赖仅在 HTTP 装配期执行，不影响直接函数调用与既有 scene 解析链 |
| access-log 去重方式 | 安装幂等 | 单一生效中间件，保留 #4087 守卫与结构化日志字段 |
| 自检强度 | 非阻断信号 | 漏装是观测缺口，不应让进程不可用；但必须可见 |

## 兼容性

- session_token / api_key 读语义不变。
- 已托管仓 200 与分页 `total` 不变。
- 403/404/401 分级不变（仅 5xx access-log 去重）。
- `_resolve_repo_key` 返回值不变，仅补告警。