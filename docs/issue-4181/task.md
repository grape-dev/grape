# Task: Issue #4181 任务拆解与执行记录

> 状态标记：`[x]` 已完成并验证 / `[~]` 已交付但线上生效需运维 / `[ ]` 未做（附原因）

## M1 核心：网关限流 + 扫描特征直拦

- [x] T1.1 四份 `deploy/nginx-grape*.conf` 增加 `map $uri $grape_scan_path`（脚本扩展名、
      点文件、中间件控制台、敏感文件直取）——四份内容完全一致（测试断言）。
- [x] T1.2 四份增加 `map $request_uri $grape_scan_raw`（`%00`、`%2e`/`../`、`file://`），
      覆盖 nginx 归一后看不见的穿越形态（`/cgi-bin/.%2e/`）。
- [x] T1.3 四份 http 上下文增加 `limit_req_zone ... zone=grape_perip:10m rate=20r/s;` +
      `limit_req_status 429;` + `limit_req_log_level error;`。
- [x] T1.4 每个对外 server 增加 `error_page 418 = @grape_scanner_block;` + 两条 `if ... return 418;`
      + `limit_req zone=grape_perip burst=40 nodelay;`。
- [x] T1.5 每个 server 末尾增加 `location @grape_scanner_block { access_log /var/log/nginx/scanner.log; return 444; }`。
- [x] T1.6 `nginx -t` 校验：三份本机上游模板全部 PASS（nginx 1.21.5）；compose 变体因服务名
      upstream 需 DNS，只做文本契约断言（已在 spec/plan 说明）。

## M2 观测：4xx 分级与降噪

- [x] T2.1 alloy 新增 `local.file_match "nginx_scanner"` + `loki.source.file` +
      `loki.process "nginx_scanner"`，只派生 `nginx_scanner_blocks_total`，sink 为 `loki.echo`
      （探测行不进 Loki）。
- [x] T2.2 alloy 把 `nginx_502` 流程的 label 拆成两步：`status` 先入 label → 新增
      `nginx_gateway_status_total{status}` 计数 → 再让 `path` 入 label（避免序列基数爆炸）。
- [x] T2.3 `deploy/alerts.yml` 新增 `grape-gateway` 组：`GrapeGatewayScannerBlockBurst` /
      `GrapeGatewayRateLimitedBurst` / `GrapeGatewayBusinessNotFoundBurst`（探测与业务分线）。
- [x] T2.4 YAML 合法性校验（`yaml.safe_load`）+ 规则阈值/指标断言进测试。

## M3 封禁闭环

- [x] T3.1 `deploy/fail2ban/filter.d/nginx-grape-gateway.conf`：按状态码 444/429 取证据
      （不按路径猜），`<HOST>` 捕获来源。
- [x] T3.2 `deploy/fail2ban/jail.d/grape-gateway.local`：两个 jail（scan 20/60s 封 1h、
      ratelimit 200/60s 封 10min），`ignoreip` 放行回环与内网段。
- [x] T3.3 `deploy/fail2ban/README.md`：安装、`fail2ban-regex` 验证、状态查看、手工封/解封、
      阈值口径与「LB 前置时封禁无意义」的边界说明。
- [~] T3.4 线上启用 fail2ban：模板交付，生效由运维执行（Issue 验收不强制）。

## 测试与门禁

- [x] T4.1 `tests/contracts/test_issue_4181_gateway_protection.py`（47 例）：
      模板一致性、http 上下文位置、正则按正则求值（15 条事故样本必拦 / 30 条业务路径不得命中）、
      真实 nginx `-t`、真实进程 444/429/透传、alloy/alerts/fail2ban 契约。
- [x] T4.2 既有网关契约回归：`#3847`/`#3969`/`#1616`/`test_deploy_preflight_upstream.py`
      基线 8 failed + 3 errors 全部为环境原因（沙箱缺 nginx 用户与 `/var/log`），
      **改动前后结果完全一致 = 零回归**。
- [x] T4.3 `make lint` 通过（rc=0，duplicate-defs / F811 / async-blocking 均未新增）。
- [x] T4.4 `python3 scripts/check-arch.py`（未改 `src/`，仍跑一遍确认无环）。

## 文档

- [x] T5.1 `docs/issue-4181/spec.md`（需求 + 验收）、`plan.md`（方案 + 取舍 + 上线回滚）、
      `task.md`（本文件）。
- [x] T5.2 `deploy/README.md` 增加「网关通用防护」小节：下发顺序、验证命令、
      阈值口径、`/var/log/nginx` 前置条件、fail2ban 指引。

## 交付记录

- 分支：`feat/issue-4181`（基线 `arch-weekly-11-ljt`）
- 变更：4 份网关配置 + alloy + alerts + fail2ban 模板 + 契约测试 + 文档
- 未改 `src/**`：安全策略全部落在网关/观测层，不进业务进程。

## 未做项与原因

- **不拦 archive 扩展名**（`.rar`/`.zip`/`.gz`）：`/api/runtime/grape-worker.tar.gz` 是
  worker 安装包的正当下载路径，拦 archive 会直接打断 worker 部署；Issue 样本里的 `/a.rar`
  因此保持 404 而不是 444（已在 spec 风险表登记）。
- **不做 WAF 选型/安全组策略/IP 溯源工单**：Issue #4181 明确排除。
- **不做全历史安全扫描**：检查范围仅本次改动（`origin/arch-weekly-11-ljt...HEAD`）。
