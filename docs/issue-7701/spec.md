# Spec: Issue #7701 — grape-context 容器化 E2E 在 Compose v2.29 起栈失败

## Objective

- 让 `e2e-tests/grape-context` 的 E2E 在 README 声明的前置环境（Docker + Compose v2，含 v2.29 线）下稳定起栈，不再于 `up -d --wait` 阶段因“无健康检查配置”而失败。
- 保留 `run_e2e.py` 的 `compose("up", "-d", "--wait")` 语义，不改动 E2E 用例与断言。

## Scope

### In Scope

- `e2e-tests/grape-context/compose.e2e.yaml`：为 `scheduler2`、`mock` 补真实 healthcheck，移除 `healthcheck.disable: true`。
- `e2e-tests/grape-context/scheduler_loop.py`：为常驻轮询进程提供最小健康端点。
- `e2e-tests/grape-context/README.md`：Prerequisites 标注支持的 Compose 版本区间与所选健康检查方案。

### Out of Scope

- 不修改 mysql / mgmt / event 三个已具备健康检查的服务。
- 不改动 E2E 的具名检查与 final-integrity 断言。
- 不调整 CI 流水线或 compose 镜像构建方式。
- 不改 `src/` 业务代码。

## Technical Approach

- `mock`：复用 `mock/server.py` 的 `LlmHandler` 在 8000 端口已有的 `GET /health`（返回 200），healthcheck 为 `curl -fsS http://127.0.0.1:8000/health`。
- `scheduler2`：`scheduler_loop.py` 启动只读 HTTP 线程监听 `127.0.0.1:18080`，`GET /health` 在主循环最近一次 `due_scan()` 成功且未超过新鲜度阈值时返回 200，否则 503；healthcheck 为 `curl -fsS http://127.0.0.1:18080/health`。镜像与 mgmt 相同，已具备 curl。
- `run_e2e.py` 不变，继续使用 `up -d --wait`。

## Affected Modules

| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `e2e-tests/grape-context/compose.e2e.yaml` | 修改 | mock/scheduler2 用真实 healthcheck 替换 `disable: true` |
| `e2e-tests/grape-context/scheduler_loop.py` | 修改 | 增加最小 `/health` 端点与心跳新鲜度判定 |
| `e2e-tests/grape-context/README.md` | 修改 | Prerequisites 补充 Compose 版本区间与方案说明 |
| `tests/test_e2e_compose_healthcheck.py` | 新增 | 锁住 compose 服务 healthcheck 契约 |

## Acceptance Criteria

- [ ] Compose v2.29.7 + Docker 26.1.4 下 `python3 e2e-tests/grape-context/run_e2e.py --skip-build` 起栈成功，`up -d --wait` 不再报 `has no healthcheck configured`。
- [ ] mock / scheduler2 不再使用 `healthcheck.disable: true`。
- [ ] 完整 E2E 跑通（rc=0，具名检查 + final-integrity 全过）。
- [ ] README Prerequisites 写明支持的 Compose 版本区间与所选方案。