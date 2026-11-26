# Plan: Issue #4181 实现方案（网关限流 + 扫描拦截 + 降噪 + 封禁模板）

> 与 `spec.md` 配套：spec 定「做什么/验收」，本文定「怎么切、怎么验、怎么上线」。

## 1. 分层与落点

```
客户端 ──► nginx 网关（本 Issue 主战场）
             │  rewrite 阶段：map 命中扫描特征 ──► error_page 418 ──► @grape_scanner_block
             │                                                  └─ 写 scanner.log + return 444
             │  preaccess 阶段：limit_req zone=grape_perip（20r/s, burst 40）──► 超限 429
             ▼
        mgmt / event / worker（本次不改代码）
             │
             ├─ access.log ──► alloy(loki.process "nginx_502") ──► Loki + nginx_gateway_status_total{status}
             └─ scanner.log ──► alloy(loki.process "nginx_scanner") ──► 只派生 nginx_scanner_blocks_total
                                                                        行本身 → loki.echo（丢弃）

alerts.yml ──► 三条分线告警（探测强度 / 限流触发 / 业务 404）
fail2ban（模板）──► 读 scanner.log(444) 与 access.log(429) ──► iptables 封禁
```

设计要点：**拦截在网关、取证分文件、指标分线路、封禁靠模板**。四件事互不耦合，任一层
失效都能被其余层兜住（例如 alloy 未加载时 nginx 仍拦截；fail2ban 未装时仍有 429 限速）。

## 2. 关键取舍（实现期定案）

### 2.1 为什么是 `error_page 418` + 命名 location，而不是 `if` 里写 `access_log off`

`if` 在 server 上下文允许 `return`，但 `access_log` 写在 `if` 块里是否生效依赖嵌套 loc conf
的继承细节，不同版本表现不一致。改用 `error_page 418 = @grape_scanner_block;` +
`if (...) { return 418; }`：命名 location 是确定性的 location 上下文，`access_log` 与
`return 444` 都在其中，行为可实测、可回归（测试用真实 nginx 断言「444 在 scanner.log、
不在 access.log」）。

### 2.2 为什么扫描特征要看 `$request_uri` 而不是只看 `$uri`

`$uri` 是 nginx 归一化（解码 + 折 `..`）后的结果：`/cgi-bin/.%2e/` 归一后就是 `/`，只看
`$uri` 会把这类穿越请求当作正常根路径转发（2019 年那批 cgi-bin 漏洞的同一形态）。因此
编码/穿越类特征（`%00`、`%2e`、`../`、`file://`）比对原始串 `$request_uri`，其余路径特征
比对 `$uri`（不含 query，扩展名锚点 `$` 才准确）。

`//etc/passwd%00` 不需要 map：nginx 在 URI 解析阶段就以 400 拒绝 `%00`；map 里的 `%00`
只是纵深防御，测试单独记录了这一事实。

### 2.3 为什么 444 写独立 `scanner.log` 而不是 `access_log off`

两者都不进 Loki（Loki 只采集 `access.log` / `error.log`）。差别在取证：`access_log off`
会把「谁在扫」的证据一起丢掉，导致 `GrapeGatewayScannerBlockBurst` 与 fail2ban 都没有数据源。
独立文件既满足「记录不落 Loki」，又留下按 IP 聚合封禁的依据。

### 2.4 为什么 `nginx_gateway_status_total` 必须在 `path` 入 label 之前计数

`path` 已经是 Loki 流 label（Issue #3969 复审 R8 为其做过 id 归一）。再让状态码计数继承
`path`，等于给每个被扫描的随机路径建一条 Prometheus 序列（事故是 5 分钟 1,181 条路径）——
这正是 #3969 R8 复盘过的基数爆炸。因此先把 `status` 单独入 label → 计数（只有
job/host/status 三个 label）→ 之后才把 `path` 入 label 供 Loki 查询。

### 2.5 阈值口径

| 项 | 取值 | 依据 |
|---|---|---|
| `limit_req rate` | 20r/s | 事故扫描 ≈35 req/s，需低于其均值才能截断 |
| `burst` | 40 nodelay | 单页 SPA 首屏并发静态请求一次放行（不排队、不 429） |
| 444 告警 | >200/5m | 事故基线 1,334/37s ≈ 216/5m，正常爬虫/监控远低于此 |
| 429 告警 | >100/5m | 持续 0.33 req/s 以上被限速即异常，先看 path 分布判误伤 |
| 404 告警 | >300/5m | 修复前 888/h ≈ 74/5m（其中 55% 是探测），4 倍即异常 |
| fail2ban 444 | 20 次/60s 封 1h | 444 只对扫描特征产生，真实用户不会命中 |
| fail2ban 429 | 200 次/60s 封 10min | 429 含正常突发，须「持续被限速」才封 |

## 3. 改动清单与原子提交切分

| # | 提交 | 文件 | 内容 |
|---|---|---|---|
| 1 | `feat(issue-4181): add gateway rate limit and scanner block templates` | 四份 `deploy/nginx-grape*.conf` | map / limit_req_zone / error_page+命名 location / server 层 limit_req |
| 2 | `feat(issue-4181): split probe and business 4xx metrics in alloy` | `deploy/alloy-config.alloy` | scanner.log 计数（不写 Loki）+ `nginx_gateway_status_total`（path 之前） |
| 3 | `feat(issue-4181): add gateway probe and rate-limit alert rules` | `deploy/alerts.yml` | `grape-gateway` 组三条规则 |
| 4 | `feat(issue-4181): add fail2ban ban templates for gateway scans` | `deploy/fail2ban/**` | filter + jail + README |
| 5 | `test(issue-4181): cover gateway protection config and nginx behaviour` | `tests/contracts/test_issue_4181_gateway_protection.py` | 配置契约 + 正则求值 + 真实 nginx 行为 |
| 6 | `docs(issue-4181): document gateway protection delivery and verification` | `docs/issue-4181/**` + `deploy/README.md` | spec/plan/task + 部署验证衔接 |

> 实际提交可按审查需要合并，但每个提交保持「一个可解释的原子变更」。

## 4. 验证计划（可执行）

```bash
# 1) 配置契约 + 真实 nginx 行为（缺 nginx 时行为类用例 skip，不阻塞 CI）
python3 -m pytest tests/contracts/test_issue_4181_gateway_protection.py -q

# 2) 既有网关契约无回归
python3 -m pytest tests/contracts/test_issue_3847_gateway_graceful.py \
  tests/contracts/test_issue_3969_nginx_upstream.py \
  tests/contracts/test_issue_3969_observability.py \
  tests/contracts/test_issue_1616_nginx_locations.py \
  tests/test_deploy_preflight_upstream.py -q

# 3) 线上/预发手工验证（运维执行）
nginx -t && nginx -s reload
curl -s -o /dev/null -w '%{http_code}\n' https://www.grapedev.cn/jmx-console/HtmlAdaptor   # 000（444 断连）
tail -n 5 /var/log/nginx/scanner.log        # 出现 444 行
curl -s http://127.0.0.1:12345/metrics | grep -E 'nginx_scanner_blocks_total|nginx_gateway_status_total'
promtool check rules deploy/alerts.yml
# 限速：并发 120 次打 /api/issues/1，应出现 429 且 /api/issues/1 仍可用
```

实测结论（本机 nginx 1.21.5，cluster 模板 + 空上游）：`SCANNER_SAMPLES` 15 条事故样本
全部 444 且只写 `scanner.log`；`BUSINESS_PATHS` 30 条正则以正则求值零命中，真实进程 4 条
业务路径全部透传（502 表示已到达上游）；120 次突发 = 34 个 502 + 86 个 429；
`access.log` 无 444 行。

## 5. 上线顺序与回滚

1. 先下发 nginx 模板（`nginx -t` → `reload`），观察 `nginx_gateway_status_total{status="429"}`
   与业务错误率 10 分钟；异常则把 `limit_req zone` 行注释掉 reload（扫描拦截可保留，它不依赖限速）。
2. 再下发 alloy 配置（`systemctl restart alloy`），确认
   `nginx_scanner_blocks_total` / `nginx_gateway_status_total` 出现在 alloy `/metrics`。
3. 最后加载 `alerts.yml` 与 fail2ban 模板（fail2ban 先 `fail2ban-regex` 验证再启用）。

回滚：nginx 配置回滚到上一版 `.conf` 并 reload（无状态）；alloy 回滚配置；fail2ban
`fail2ban-client unban --all` 后停用两个 jail。三者互相独立，可单独回滚。

## 6. 不做的事

- 不改应用层（`src/**`）代码：拦截与降噪都在网关/观测层完成，避免把安全策略写进业务进程。
- 不做 WAF 选型、安全组策略、IP 溯源工单（Issue 明确排除）。
- 不做全历史安全扫描与历史提交评审（检查范围仅本次改动）。
