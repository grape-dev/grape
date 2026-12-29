# Issue #8148 — 场景配置/场景市场越权收口 + 场景敏感自定义变量落库加密

## Objective
修复 `src/domains/mgmt/routes/scenes.py` 中仓库场景更新、场景高级选项读写、场景市场改删的跨租户越权问题，并将 `advanced_options` 中 `is_secret=True` 自定义变量值经 `src/kernel/crypto.py` 加密落库。

## Scope
- `PUT/DELETE /api/scenes/{scene_id}`：补充仓库读/写权限守卫，越权返回 403 且不写入。
- `GET /api/scenes/{scene_id}/advanced-options`：补充仓库读权限守卫，不泄露配置。
- `PUT /api/scenes/{scene_id}/advanced-options`：补充仓库读/写权限校验，越权返回 403 且不写库。
- `PUT/DELETE /api/scenes/market/{market_id}`：在拒绝 official 后校验创建者、来源仓库写权限或平台管理员，否则 403。
- `is_secret=True` 字段值写入时以 `enc:` 前缀密文落库；reveal 解密返回；运行时环境变量注入解密；存量明文兼容，解密失败时记录告警并返回空串（不下发密文，不修改库中存储值）。
- 保留路由级 `require_no_session_token` 依赖。

## Out of Scope
- 不改表结构、不做一次性迁移脚本。
- 不改变 GET 对 secret 的占位结构及 reveal 的密码确认/审计/限流。
- 不修改 `src/kernel/crypto.py` 密钥读取逻辑。