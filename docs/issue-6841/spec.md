# Spec: Issue #6841 — opencode V2 配置读取兼容

> 来源：用户反馈 39860（页面 #runtimes）。基线 `dev-zj`。

## Objective
让 `read_opencode_model_config()` 同时读取 opencode V1 与 V2 配置格式，V2 引擎不再因 provider 读空被预检判为不健康。

## 现状
`read_opencode_model_config()` 只读 V1：`cfg.get("provider")`（单数）+ `provider.options.baseURL/apiKey`；`_resolve_opencode_key()` 只认 `{env:VAR}` / `${VAR}`。

V2 配置用 `providers`（复数），端点与密钥在 `providers.<id>.settings.baseURL/apiKey`，密钥可用 `{file:path}` 引用文件内容。因此 V2 下 `targets` 为空 → `provider_check` 报 `provider not found` / `no (base_url, api_key) target` → 引擎被标不健康，约每 5 分钟一条 ERROR。

## Scope
### In Scope
- 读取层 V2 优先、V1 回退：`providers` 优先于 `provider`；`baseURL`/`apiKey` 先取 `settings`，再回退 `options`。
- `_resolve_opencode_key()` 新增 `{file:path}`：读文件内容去首尾空白作密钥；读取失败降级为 warning，不抛错。
- `targets[0]` 仍是 default 模型所在网关（探活最小调用固定打 `targets[0]`）。

### Out of Scope
- 探活/健康评分算法与告警阈值。
- 其它引擎（hermes 等）的配置读取。

## Acceptance Criteria
- [ ] V2 配置下 `targets` 非空，`provider_check ok=True`。
- [ ] `{file:...}` 可解析（相对路径按配置文件目录解析）；文件缺失只产生 warning。
- [ ] V1 配置（`provider` + `options` + `{env:VAR}`）行为不变。
- [ ] 不再出现 V2 下的 `provider not found` 误判告警。
- [ ] 现有测试全绿，新增 V2 / V1 用例。