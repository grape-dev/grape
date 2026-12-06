# Spec — Issue #5009 sandbox provider 健康检查返回可定位失败原因

## 目标

`grape settings sandbox provider health` 在 `healthy=false` 时必须返回非空 `reason`，
并能区分三类失败：

| 类别 | 前缀 | 触发条件 |
|------|------|----------|
| 检查侧异常 | `checker_error:` | SDK 未安装/导入失败、endpoint(api_url) 缺失、凭据/endpoint 解析失败 |
| 平台不可达 | `unreachable:` | 连接超时、DNS 失败、连接被拒、网络栈错误 |
| 平台返回异常 | `platform_error:` | HTTP 非 2xx、平台返回非 ok 状态 |

分类优先级（同一条异常命中多类时）：`checker_error` > `unreachable` > `platform_error`（Spec 约定）。

## reason 结构

`<类别>: <详情>`，详情至少含以下之一：异常类型、目标 URL（`@ <url>`）、HTTP 状态码（`HTTP <code>`）、SDK 原始错误信息。

示例：

- `checker_error: sdk_missing @ http://cube.example.com:3000: cubesandbox SDK not installed (ModuleNotFoundError: ...)`
- `unreachable: ConnectTimeout @ http://cube.example.com:3000: health probe failed (...)`
- `platform_error: ApiError HTTP 503 @ http://cube.example.com:3000: upstream unavailable`

## 契约

- `health()` 仍返回 `HealthStatus`；`healthy` 布尔语义不变（True 时 reason 恒为空串）。
- `PlatformAdapter.health_check(config)` 仍返回 `(bool, str)`；HTTP 路由 `/sandbox-providers/{id}/health` 输出 `{"healthy": bool, "reason": str}` 不变。
- `_do_health_check()` 兼容返回 `bool` 或 `(healthy, reason)` 两种形态（旧子类零改动）。

## 范围外

- #4880 滞留沙箱回收、#4888/#4848 健康分口径。
- 不侵入 cubesandbox SDK。

## 验收

- `healthy=false` → reason 非空且可定位（类别前缀 + 异常类型/URL/状态码至少一项）。
- 4 组单测：可达（healthy=true）/ 连接超时或拒绝 / HTTP 非 2xx / SDK 或配置缺失。
- 异常路径不再被静默吞掉。
- 现有测试通过。