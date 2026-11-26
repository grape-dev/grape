# Spec: Issue #4181 — 网关通用 per-IP 限流 + 扫描拦截 + 自动封禁 + 4xx 观测降噪

> 来源：Issue #4181（[Coding Agent] 落地版，与 issue-agent 发布的 Spec 评论一致，含实现期定案修订）

## Objective

- **构建**：公网入口网关（`www.grapedev.cn`）的通用防护能力——全站 per-IP 限速、扫描特征路径直拦、高频全 4xx IP 的自动封禁模板、4xx 日志降噪并区分业务与探测 404。
- **价值**：单 IP 35 req/s 的漏洞扫描在网关层被终止；「网关 404」指标恢复趋势判读价值，为后续真实攻击留出信号。
- **用户**：平台运维（报障人 `<platform-user>`）与依赖网关可观测性的开发者。
- **成功标准**：等量扫描突发被 444/429 拦截且不落 Loki；nginx 404 1h 计数回到业务量级（<1,000）；正常流量无新增 429/444，核心接口无回归。

## Scope

### In Scope

1. 四份可部署网关配置（`deploy/nginx-grape.conf`、`-cluster.conf`、`-four-process.conf`、`-compose.conf`）增加：全站 per-IP 限速（20r/s、burst 40 nodelay）+ 扫描特征直拦（`return 444` + 记录只写 `scanner.log`）。
2. `deploy/alloy-config.alloy`：探测 444 与业务 4xx 分级——`scanner.log` 独立采集只派生计数（不写 Loki）、`nginx_gateway_status_total{status}` 状态码聚合计数。
3. `deploy/alerts.yml`：新增 `grape-gateway` 规则组（探测强度 / 限流触发 / 业务 404 突增三条），探测与真实故障分线。
4. 新增 `deploy/fail2ban/`：filter + jail + 安装验证文档，覆盖「高 QPS 且全 4xx」的扫描特征 IP。
5. `deploy/README.md` 部署衔接说明。

### Out of Scope

- WAF 产品选型、云厂商安全组策略、扫描源 IP 溯源与人工封禁工单；
- 线上 `/etc/nginx/conf.d/` 临时文件直改（以仓库可部署配置为唯一交付载体）；
- fail2ban 的线上生效（模板交付，生效由运维执行，不作为编码验收强制项）。

> 与 issue-agent 版 Spec 的差异（实现期定案，已在 PR 说明）：Spec 写「三个网关配置」，
> 实际仓库有四份在用形态（`-compose.conf` 同样对外提供网关服务），本次四份同步；
> Spec 写「扫描特征 `access_log off`」，实现为「444 只写独立 `scanner.log`」——
> 既满足「不落 Loki」，又保留封禁取证与探测强度计数（`access_log off` 会把证据一起丢掉）。

## Technical Approach

### 方案概述

nginx 原生 `map` + `error_page` + `limit_req_zone` 实现网关层拦截与限速；Alloy 从两份日志
（`scanner.log` / `access.log`）分别派生「探测强度」与「业务 4xx」指标；alerts 规则分线告警；
fail2ban 模板完成封禁闭环。

### 实现路径

1. **http 上下文**（四份配置一致）
   - `map $uri $grape_scan_path`：webshell/脚本扩展名、版本库与凭据点文件、中间件控制台、
     敏感文件直取；
   - `map $request_uri $grape_scan_raw`：`%00`、`%2e`/`../`、`file://`（`$uri` 已被 nginx
     归一，`/cgi-bin/.%2e/` 归一后等于 `/`，只能按原始串拦）；
   - `limit_req_zone $binary_remote_addr zone=grape_perip:10m rate=20r/s;` +
     `limit_req_status 429;` + `limit_req_log_level error;`。
2. **server 上下文**（每个对外 server）
   - `error_page 418 = @grape_scanner_block;` + `if ($grape_scan_path) { return 418; }` +
     `if ($grape_scan_raw) { return 418; }`；
   - `limit_req zone=grape_perip burst=40 nodelay;`；
   - `location @grape_scanner_block { access_log /var/log/nginx/scanner.log; return 444; }`。
3. **观测**（`deploy/alloy-config.alloy`）
   - `local.file_match "nginx_scanner"` + `loki.source.file` + `loki.process "nginx_scanner"`
     → 只派生 `nginx_scanner_blocks_total`，sink 为 `loki.echo`（探测行不进 Loki）；
   - 在 `loki.process "nginx_502"` 内把 `status` 单独先入 label，再落
     `nginx_gateway_status_total`（只有 job/host/status 三个 label），最后才把 `path` 入
     label——探测/404 长尾 path 一旦成为 Prometheus label，序列基数会随扫描量爆炸
     （Issue #3969 复审 R8 同一教训）。
4. **告警**（`deploy/alerts.yml`，新组 `grape-gateway`）
   - `GrapeGatewayScannerBlockBurst`：`increase(nginx_scanner_blocks_total[5m]) > 200`；
   - `GrapeGatewayRateLimitedBurst`：`nginx_gateway_status_total{status="429"} > 100/5m`；
   - `GrapeGatewayBusinessNotFoundBurst`：`nginx_gateway_status_total{status="404"} > 300/5m`。
5. **封禁模板**（`deploy/fail2ban/`）：两个 jail（`grape-gateway-scan` 读 `scanner.log`
   20 次/60s 封 1h；`grape-gateway-ratelimit` 读 `access.log` 200 次/60s 封 10min），
   `ignoreip` 放行回环与内网段（worker 经内网访问网关，误封会断派发链路）。

### 关键设计决策

| 决策 | 备选 | 选择 | 理由 |
|---|---|---|---|
| 超限响应码 | 429 / 444 | 通用限速 429、扫描特征 444 | 429 对外可见、用户可重试；444 不给扫描方任何回包 |
| 444 的记录落点 | `access_log off` / 独立 `scanner.log` | 独立 `scanner.log` | 两者都不进 Loki；独立文件保留封禁取证与探测强度计数 |
| 条件拦截写法 | `if` 内 `access_log off` / `error_page` + 命名 location | `error_page 418` + 命名 location | `if` 块内 `access_log` 的继承语义存在歧义；命名 location 行为确定（已用真实 nginx 实测） |
| 探测行是否入 Loki | 入独立 stream / 丢弃 | 丢弃（`loki.echo`） | Issue 验收要求「444 记录不落 Loki」；指标在 Prometheus 侧已足够告警 |
| 状态码计数位置 | path 入 label 之后 / 之前 | 之前 | 避免探测/404 长尾 path 造成 Prometheus 序列爆炸 |

### 里程碑

- M1（核心）：四份网关配置限流 + 扫描 444 拦截，`nginx -t` 全通过。
- M2（观测）：alloy 分级计数 + alerts.yml 三条规则。
- M3（封禁闭环）：fail2ban 模板 + 安装验证文档。

## Affected Modules

| 模块 | 改动类型 | 说明 |
|---|---|---|
| `deploy/nginx-grape.conf` / `-cluster` / `-four-process` / `-compose` | 修改 | 扫描 map、`limit_req_zone`、`error_page`+命名 location、server 层 `limit_req` |
| `deploy/alloy-config.alloy` | 修改 | `scanner.log` 独立采集（只派生计数）、`nginx_gateway_status_total` |
| `deploy/alerts.yml` | 修改 | 新增 `grape-gateway` 组三条规则 |
| `deploy/fail2ban/**` | 新增 | filter + jail + README |
| `deploy/README.md` | 修改 | 部署/验证衔接 |
| `tests/contracts/test_issue_4181_gateway_protection.py` | 新增 | 配置契约 + 正则求值 + 真实 nginx 行为 |

依赖关系：nginx conf 与 alloy/alerts 无代码级依赖、属同一验收链路；fail2ban 依赖主机安装
（模板交付，生效由运维执行）。

## Acceptance Criteria

- [x] 四份网关配置 `nginx -t` 校验通过（本机 nginx 1.21.5 实测；compose 变体因服务名 upstream
      需 DNS，仅做文本契约断言）；既有测试无回归。
- [x] 同一 IP 的扫描特征请求返回 444 且不写 `access.log`（不落 Loki）；15 条事故样本（`SCANNER_SAMPLES`）实测全拦。
- [x] 通用限速：单 IP 20 r/s、burst 40 内正常请求无 429/444；超限返回 429（120 次突发实测 86 个 429）。
- [x] 业务 404 与探测 4xx 在指标/Loki 可区分（`status=444/429/404` 分线 + path label）。
- [x] 核心接口（`/api/*`、`/static/*`、`/openapi.json`、`/health`）不被扫描特征误拦（30 条业务路径校验）。
- [x] fail2ban 模板与部署说明就绪（线上生效由运维执行）。

## Risks & Mitigations

| 风险 | 影响 | 缓解 |
|---|---|---|
| 限速误伤正常用户（SPA 首屏并发） | Med | burst=40 nodelay 一次性放行并发静态请求；`GrapeGatewayRateLimitedBurst` 触发后按 path 分布调 burst |
| 扫描特征过宽误拦合法路径 | Med | 特征避开 `/api/*`、`/static/*` 等业务前缀；测试对 30 条业务路径做「不得命中」断言 |
| `.gz`/archive 扩展名误伤（worker 安装包） | Med | 故意不拦 archive 扩展名，`/api/runtime/grape-worker.tar.gz` 列入业务路径回归 |
| 四份 conf 改动不一致 | Med | 测试断言四份 map 块完全一致 + 四份 `nginx -t` |
| `/var/log/nginx` 不存在导致 nginx 启动失败 | Med | README 与 fail2ban 文档写明需 `install -d /var/log/nginx`；测试用临时 prefix 重定向该路径 |
| fail2ban 误封内网 worker | High | jail 的 `ignoreip` 固定放行回环与内网段，测试断言四个网段必须存在 |
| 4xx 分级与 Loki 现状不匹配 | Med | 只改 alloy 既有 pipeline 的 label 顺序与新增计数，不新增日志格式 |

## Open Questions

- 无。交付载体（仓库 deploy 配置）与观测落点（alloy + alerts）已定案；fail2ban 线上生效由运维执行。
