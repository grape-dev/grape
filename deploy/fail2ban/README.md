# 网关自动封禁（fail2ban 模板）— Issue #4181

网关侧的两层防护（扫描特征 `444` 直拦、per-IP 限速 `429`）在
`deploy/nginx-grape*.conf` 里，本目录交付的是**第三层：自动封禁模板**。
线上生效需要运维在网关主机执行下面的步骤，仓库里没有任何脚本会自动下发。

## 目录内容

| 文件 | 目标位置 | 作用 |
|---|---|---|
| `filter.d/nginx-grape-gateway.conf` | `/etc/fail2ban/filter.d/` | 从 nginx 日志里取 444 / 429 证据（按状态码，不按路径猜） |
| `jail.d/grape-gateway.local` | `/etc/fail2ban/jail.d/` | 两个 jail：`grape-gateway-scan`（444）、`grape-gateway-ratelimit`（429） |

## 前置条件

1. 网关配置已下发（`deploy/nginx-grape*.conf`）且 `nginx -t` 通过。
2. `/var/log/nginx/` 存在（发行版包与 nginx 官方镜像都自带；自定义 prefix 部署先
   `install -d -m 0755 /var/log/nginx`，否则 nginx 启动即
   `[emerg] open() "/var/log/nginx/scanner.log" failed`）。
3. 主机已装 fail2ban（`fail2ban-client --version`；EulerOS/openEuler：
   `dnf install -y fail2ban`，Debian/Ubuntu：`apt install -y fail2ban`）。
4. 内核有 `iptables`/`nftables` 后端可用（`action = iptables-multiport` 依赖其一）。

## 安装（幂等，可重复执行）

```bash
# 1) 下发 filter + jail
sudo install -m 0644 deploy/fail2ban/filter.d/nginx-grape-gateway.conf \
  /etc/fail2ban/filter.d/nginx-grape-gateway.conf
sudo install -m 0644 deploy/fail2ban/jail.d/grape-gateway.local \
  /etc/fail2ban/jail.d/grape-gateway.local

# 2) 先验证正则真的能命中线上日志（不通过就不要启用，避免封错 IP）
sudo fail2ban-regex /var/log/nginx/scanner.log \
  /etc/fail2ban/filter.d/nginx-grape-gateway.conf
sudo fail2ban-regex /var/log/nginx/access.log \
  /etc/fail2ban/filter.d/nginx-grape-gateway.conf

# 3) 配置自检 + 重启（重启前 fail2ban-client -t 必须通过）
sudo fail2ban-client -t
sudo systemctl restart fail2ban
```

`fail2ban-regex` 输出里 `Failregex: 2 total` 且 `Lines: N matched` 为正常；若
`Matched: 0`，说明日志格式与 filter 不匹配（例如 access_log 改成了 `json` 格式），
此时**不要启用 jail**，先把格式对齐或给 filter 补 `datepattern`。

## 验证与运维

```bash
# jail 状态与封禁列表
sudo fail2ban-client status
sudo fail2ban-client status grape-gateway-scan
sudo fail2ban-client status grape-gateway-ratelimit

# 手动封 / 解封（应急，与 jail 的 ignoreip 无关，请自行确认目标 IP）
sudo fail2ban-client set grape-gateway-scan banip 203.0.113.44
sudo fail2ban-client set grape-gateway-scan unbanip 203.0.113.44
```

## 阈值口径（改阈值前先看这里）

| jail | 证据来源 | 阈值 | 封禁时长 | 口径依据 |
|---|---|---|---|---|
| `grape-gateway-scan` | `scanner.log`（444） | 20 次 / 60s | 1h | 444 只对扫描特征路径产生（`/wls-wsat/`、`.php`、`/.env` 等），真实用户不会命中；事故 IP 为 37s 1,334 次 |
| `grape-gateway-ratelimit` | `access.log`（429） | 200 次 / 60s | 10min | 429 含正常用户突发（SPA 首屏并发），阈值取「持续 3.3 req/s 仍在被限速」才封 |

`[DEFAULT]` 的 `ignoreip` 必须保留回环与内网段（`127.0.0.1/8`、`192.168.0.0/16`、
`10.0.0.0/8`、`172.16.0.0/12`）：worker/主控经内网访问网关的 `/api/runtime/*`、
`/api/tasks/*`，误封会断掉整条任务派发链路。若网关前面还有 LB/CDN，`$remote_addr`
是 LB 地址而不是真实客户端 IP，此时封禁无意义（要把 LB 的 `X-Forwarded-For` 解析配上
`real_ip` 模块，或改在 LB/WAF 层封禁）。

## 与告警的对应关系

| 告警（deploy/alerts.yml） | 指标 | 处置 |
|---|---|---|
| `GrapeGatewayScannerBlockBurst` | `nginx_scanner_blocks_total`（444，来自 scanner.log） | 看 `scanner.log` 按来源 IP 聚合；装了本模板时封禁应自动生效 |
| `GrapeGatewayRateLimitedBurst` | `nginx_gateway_status_total{status="429"}` | 先判探测还是阈值偏紧（path 分布），偏紧则调 `deploy/nginx-grape*.conf` 的 burst/rate |
| `GrapeGatewayBusinessNotFoundBurst` | `nginx_gateway_status_total{status="404"}` | 真实路由/前端资源缺失，与封禁无关 |

## 不在本模板范围

- 云厂商 WAF / 安全组层面的封禁（Issue #4181 明确排除）。
- 扫描源 IP 的溯源与封禁工单流程（运维侧 SOP）。
