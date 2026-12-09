# Plan — Issue #5009

## 改动点

1. `src/domains/runtime/agents/sandbox/backends/cloud_base.py`
   - 新增失败分类器 `health_failure_reason(exc, *, target_url="")`：`checker_error` / `unreachable` / `platform_error` 三类判定 + reason 组装。
   - 新增 `split_health_result(result)`：兼容 `bool` 与 `(healthy, reason)` 两种 `_do_health_check` 返回形态。
   - `CloudProviderBase.health()`：不再把空 reason 直接落缓存——异常走分类器，子类返回「unhealthy 无详情」时兜底写 `checker_error`；healthy 时 reason 恒为空。
   - 新增 `_health_target()` 钩子供子类声明探测目标 URL。
2. `backends/cubesandbox.py`
   - `_do_health_check()` 返回 `(healthy, reason)`：api_url 缺失→checker、SDK ImportError→checker、SDK 异常→分类器、平台返回非 ok 状态→platform_error。
   - `CubeSandboxAdapter.health_check(config)`：先做 endpoint 配置校验，异常经分类器组装（替代 `health check failed, see server log`）。
3. `backends/devbox.py`
   - `_do_health_check()` 记录 ping 异常（分类器）+ 3s 超时兜底 `unreachable`；`DevBoxAdapter.health_check` 同步增强。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 分类位置 | 检查调用侧（cloud_base 公共函数） | 不侵入 SDK，cube/devbox 复用同一口径 |
| 返回形态 | `_do_health_check` 兼容 bool / tuple | 既有子类与 mock 零改动 |
| 检测方式 | 异常类型 + `status_code`/`HTTP nnn` + errno | 不依赖 SDK 内部实现细节 |

## 风险

- reason 文本被调用方解析：仅填充原本为空的字段，结构不变。
- 分类边界重叠：优先级固化并在单测断言（checker > unreachable > platform）。