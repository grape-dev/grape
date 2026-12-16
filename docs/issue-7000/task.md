# Issue #7000 · 任务拆解

按「先有红灯、再有交付」的切片顺序，每个切片一个提交。

## 切片 1 · 探针显式角色断言（test → feat）

- 红：`test_claim_route_drift_not_masked_by_structured_405` —— 四个桩都声明认领路径且 GET
  回 405，旧探针输出 `RESULT: PASS`；断言要求 4 条 `claim-route-drift` 且退出码非 0。
- 绿：`CLAIM_ROUTES` + `CLAIM_ROLE` 断言块、集群短名上游角色、report 增加 `claim_asserts`。
- 模板矩阵：`test_deploy_templates_route_all_v1_claim_paths_to_worker`（4 套模板各一条）。

## 切片 2 · 网关模板显式列全认领

- `deploy/nginx-grape.conf`：新增独立 location，4 条路径锚定；从 worker 协议大正则里摘掉
  两条未锚定的认领分支。

## 切片 3 · mgmt 结构化 405 兜底（test → feat）

- 红：`tests/runtime/test_issue_7000_mgmt_claim_redirect.py` —— 4 条路径结构化 405、
  openapi 无认领路径、(POST, 路径) 只注册一次、`GRAPE_WORKER_URL` 覆盖生效。
- 绿：`src/kernel/runtime_claim_hint.py`（路径清单与响应体单点维护）+
  `src/api/grape_server.py` 注册 hidden 路由。

## 验收命令与结果

```
python3 -m pytest tests/api/test_route_contract_probe.py tests/runtime/test_issue_7000_mgmt_claim_redirect.py
→ Ran 14 passed

python3 -m pytest tests/contracts/test_issue_1616_nginx_locations.py \
  tests/contracts/test_issue_3847_gateway_graceful.py tests/contracts/test_issue_3969_nginx_upstream.py \
  tests/contracts/test_issue_6292_upstream_drain.py tests/test_deploy_preflight_upstream.py
→ 130 passed, 1 skipped

python3 -m pytest（受影响模块集合：3757 路由唯一 / 596 三进程 / 699 四进程 / 6438 handoff / openapi）
→ 140 passed, 32 failed；同集合在基线 1ae8ee8 上同为 32 failed（四进程模板端口 3808x、
  feishu_card bot_manager 迁移等既有红，与本次改动无关）
```

## 未在本单执行（需可写生产环境 / 已留置跟踪）

- 生产 conf 实跑探针（修复前退出码 1、修复后 0）。
- 生产 Loki 405→200 复核。
- `deploy/alerts.yml` 认领 405 告警、`install-nginx-grape-gateway.sh` reload 后回滚挂钩。