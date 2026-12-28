# Spec: Issue #8036 — 封堵 3 处服务端 SSRF 与 file:// 任意本地文件读取

> This doc contains no real IP, domain, password, account or token.

## Objective

统一复用 `src/kernel/endpoint_guard.py` 的协议白名单、DNS 解析与私网地址拦截、禁用重定向能力，封堵 `attachment_materialize`、`deploy_evidence`、`plugin_runner` 三处服务端出网链路的 SSRF、`file://` 任意本地文件读取与重定向绕过风险。

## Scope

### In Scope

- `src/domains/runtime/engine/attachment_materialize.py::_download_url`：复用 `resolve_pinned_target` / `open_pinned_connection` 校验并钉扎已解析 IP，仅允许 `http`/`https`，拒绝私网/环回/云元数据 IP 与解析到非公网地址的域名，禁止跟随重定向，改为分块流式读取并在超过 `max_bytes` 时立即中止；分块大小取 Python 标准库 `io.DEFAULT_BUFFER_SIZE`（8 KiB 默认缓冲，来源为标准库文档默认值，不引入自定义魔鬼数字）。
- `src/domains/runtime/engine/deploy_evidence.py::_is_blocked_target` / `_check_health`：复用 `resolve_pinned_target` / `open_pinned_connection`，DNS 解析后对全部地址做公网 IP 校验并直连钉扎 IP，禁止 302 跳转至内网，保留显式可配置的内网探活开关。
- `src/domains/mgmt/plugin_runner/adapters.py::call_http` / `call_mcp_remote`：请求前复用端点校验并钉扎已解析 IP，禁止跟随重定向，3xx 在读取响应体前丢弃，阻断 DNS 重绑定与 302 重定向 SSRF；`max_bytes` 可选限制响应体读取上限；`call_http` / `call_mcp_remote` 以 docstring 写明 3xx 返回契约差异。
- `src/kernel/endpoint_guard.py`：补充可复用的钉扎目标解析与钉扎连接原语；`plugin_market/validator.py` 复用同一连接实现，不保留第二份。
- 三处出网防护统一接入可观测性（A13）：低基数 `feature_span` / `feature_profile` 标签（`feature` / `operation`）、Prometheus 计数 `grape_outbound_guard_events_total{feature,operation,outcome,reason}`（由 observability registry 安装，未安装时 no-op），允许路径与拦截/降级路径均输出结构化接口日志（`feature` / `operation` / `status`），不记录凭据与完整 URL。
- 为上述 3 个模块补充 SSRF / `file://` / 重定向 / DNS 重绑定回归单测。

### Out of Scope

- 不重构 `endpoint_guard` 既有默认策略；不改变插件凭据签发与存储机制；不处理前端与文档改动。

## Technical Approach

### 方案概述

以 `endpoint_guard` 的协议白名单、DNS 解析与私网地址拦截、禁用重定向能力为统一入口，为三处出网调用补齐校验与连接钉扎，并补齐流式读取上限。

### 实现路径

1. `attachment_materialize`：`resolve_pinned_target` 校验 URL 与 DNS 全部地址并返回钉扎 IP，`open_pinned_connection` 直连已解析 IP，3xx 显式判拦截，按 `io.DEFAULT_BUFFER_SIZE` 分块累计字节数，超限立即中断并降级。
2. `deploy_evidence`：`_is_blocked_target` / `_check_health` 复用 `resolve_pinned_target` / `open_pinned_connection`，DNS 解析全部地址均须公网并直连钉扎 IP，3xx 不跟随；通过环境变量显式放行内网探活。
3. `plugin_runner`：`resolve_pinned_target` 校验并返回钉扎 IP，`open_pinned_connection` 直连已解析 IP（Host/TLS SNI 保留原主机名），禁用重定向；`_pinned_request` 在读取响应体前判断 3xx 并丢弃，`call_http` 返回 `(status, "", "HTTP 3xx")`、`call_mcp_remote` 抛 `TransportError`，契约差异写入 docstring；可选 `max_bytes` 按 `io.DEFAULT_BUFFER_SIZE` 分块读取并在超限时抛 `TransportError`。
4. 三处出网防护接入低基数 span/profile 标签与 `grape_outbound_guard_events_total` 指标，允许路径与拦截/降级路径使用结构化接口日志（`feature` / `operation` / `status`，不含凭据与完整 URL）。
5. 单测覆盖 `file://`、私网/环回/云元数据 IP、DNS 解析到私网、302 跳转内网、超限流式读取、DNS 重绑定与可观测接线场景。

### 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 统一校验 | 各模块自写 / 复用 endpoint_guard | 复用 endpoint_guard | 口径一致、易审计 |
| 重定向处理 | 跟随重检 / 禁止跟随 | 禁止跟随 | 阻断 302 绕过 |
| DNS 重绑定 | 请求前复核 / 连接钉扎 | 连接钉扎 | 消除解析与连接之间的 TOCTOU 窗口 |
| 内部端点兼容 | 硬编码禁止 / 显式环境开关 | 显式环境开关 | 保留内部部署能力，默认关闭 |

### 显式内网开关

- `ATTACHMENT_ALLOW_PRIVATE_ENDPOINT=1`：允许附件下载访问显式配置的内网/OBS 地址。
- `EVIDENCE_ALLOW_PRIVATE_ENDPOINT=1`：允许部署证据健康检查访问显式配置的内网探活地址。
- `PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT=1`：允许插件运行时请求显式配置的内网插件端点。

### 主机白名单（保留默认拒绝）

整功能私网开关粒度粗，生产应用主机级白名单替代：

- `ATTACHMENT_ALLOWED_HOSTS=<host1>,<host2>`：仅这些主机允许解析到非公网地址（例如华为云 OBS 域名在 VPC 内解析到 100.125.x）。
- `EVIDENCE_ALLOWED_HOSTS=<host1>,<host2>`：部署证据健康检查的主机级白名单。
- `PLUGIN_RUNNER_ALLOWED_HOSTS=<host1>,<host2>`：插件运行时出网的主机级白名单。

白名单按主机名精确匹配，未列出的主机仍按默认拒绝处理。
插件运行时兼容既有 exec 白名单 `PLUGIN_ALLOWED_BASE_URLS`：其中逗号分隔 base URL 的主机名并入 `plugin_runner` 主机白名单（仅这些旧白名单主机放行私网，仍要求 DNS 可解析并钉扎连接，3xx/`file://`/userinfo/未列主机继续拒绝）；新 `PLUGIN_RUNNER_ALLOWED_HOSTS` / `PLUGIN_RUNNER_ALLOW_PRIVATE_ENDPOINT` 语义与优先级不变，exec 层 base_url 精确白名单校验保留为第一道门。

## Affected Modules

| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `src/kernel/endpoint_guard.py` | 修改 | 钉扎目标解析与钉扎连接原语 |
| `src/kernel/endpoint_guard_metrics.py` | 新增 | 出网防护指标收集器（install 前 no-op） |
| `src/domains/runtime/engine/attachment_materialize.py` | 修改 | URL 校验、禁重定向、流式限额 |
| `src/domains/runtime/engine/deploy_evidence.py` | 修改 | DNS/IP 校验与禁重定向 |
| `src/domains/mgmt/plugin_runner/adapters.py` | 修改 | 运行时校验、连接钉扎、禁重定向 |
| `src/domains/mgmt/plugin_market/validator.py` | 修改 | 复用 kernel 钉扎连接实现 |
| `tests/`（对应三模块单测） | 新增/修改 | SSRF/file:// 回归用例 |

## Acceptance Criteria

- [ ] `attachment_materialize._download_url` 拒绝 `file://`、私网/环回/云元数据 IP 及 302 跳转至内网，超限流式读取即时中断，并钉扎已解析 IP
- [ ] `deploy_evidence._check_health` 拦截解析为内网/环回/云元数据 IP 的域名与 302 内网重定向，并钉扎已解析 IP
- [ ] `plugin_runner` 的 `call_http` 与 `call_mcp_remote` 拦截运行时内网目标、DNS 重绑定与 302 重定向到内网
- [ ] 三处出网防护接入 span / feature_profile / Prometheus 指标，允许与拦截/降级路径均有结构化接口日志（不含凭据与完整 URL）
- [ ] `plugin_runner` 3xx 不读取响应体且保持不跟随，`call_http` / `call_mcp_remote` 3xx 语义差异写入 docstring 并有回归测试
- [ ] 新增覆盖上述 3 个模块的 SSRF / `file://` / 重定向 / DNS 重绑定回归单测，并在 `.github/workflows/lint.yml` 登记执行
- [ ] 所有现有测试通过
