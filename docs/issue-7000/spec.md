# Issue #7000 · v1 认领 POST 落 mgmt 恒 405（网关分流漂移）

来源：Issue #7000 的 Spec 与 VOD 分析。本文件只收敛「仓库侧要交付什么」，不复述事故时间线。

## 目标

生产 v1 数字 id 认领（`claim` / `claim-by-tag` 及 bound 变体）恢复可用：网关把 4 条
认领 POST 送到 worker 进程；同一约束在「网关模板 / 路由契约探针 / mgmt 兜底」三处
一致，任何一处漂移都要红灯，而不是掉到 `location /` 收一段 31 字节的裸 405。

## 成功判据

- 生产 Loki：v1 `claim` 与 `claim-by-tag` 的 405 归零、出现 200；v2 uid 认领 200 基线不降。
- `python3 scripts/probe/route_contract_probe.py --conf <生产 conf>` 退出码 0；修复前同一命令退出码 1。
- 构造「认领规则缺失」的坏 conf → 探针退出码 1，并逐条点名 4 条认领路径。
- mgmt 已具备结构化 405 兜底时，坏 conf 探针**仍**退出码 1（角色断言不被 GET-405 掩盖）。
- mgmt 打 4 条认领路径返回结构化 405（含 worker 上游地址与 v2 替代入口），openapi 无新增认领路径。

## 本 PR 交付（仓内）

| 入口 | 交付 |
|---|---|
| `scripts/probe/route_contract_probe.py` | 4 条 v1 认领路径显式角色断言（`claim-route-drift`），不依赖 GET 存在性；补集群模板短名上游角色 |
| `deploy/nginx-grape.conf` | 认领规则改为 4 条显式锚定的独立 location |
| `src/api/grape_server.py` + `src/kernel/runtime_claim_hint.py` | mgmt 结构化 405 兜底（hidden 路由，不新增 operationId） |
| `tests/api/test_route_contract_probe.py`、`tests/runtime/test_issue_7000_mgmt_claim_redirect.py` | 坏 conf 红灯 / 四套模板绿灯 / 兜底不失明 / 4 路径结构化 405 |

## 留置跟踪（本 PR 不含，见 Issue 评论）

- `deploy/alerts.yml` 认领 405 告警：同基线在途 PR 已占用该文件（Step 5b 同段判定），合入后按
  `nginx_upstream_requests_total{path=~"/api/runtime/runtimes/[0-9]+/tasks/claim.*", status=~"405|404|501"}` 补。
- `deploy/install-nginx-grape-gateway.sh` 的 reload 后探针 + 失败回滚：同上（在途 PR 占用）。
  当前门禁已由 `scripts/check-all.sh` 调用探针覆盖，缺的是 reload 后自动回滚。
- 生产 `/etc/nginx/conf.d/grape.conf` 补认领规则 + `nginx -t` + reload（sre 现场执行）。