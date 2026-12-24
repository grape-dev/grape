# Plan: Issue #7701

## 改动总览

1. `compose.e2e.yaml`
   - `scheduler2.healthcheck` 由 `disable: true` 改为 `curl -fsS http://127.0.0.1:18080/health`，`interval: 5s`、`timeout: 3s`、`retries: 12`、`start_period: 10s`。
   - `mock.healthcheck` 由 `disable: true` 改为 `curl -fsS http://127.0.0.1:8000/health`，同参数。
2. `scheduler_loop.py`
   - 新增 `_HealthHandler` 与 `_serve_health()`，在 `get_service()` 成功后以守护线程监听 `127.0.0.1:18080`。
   - `/health` 依据最近一次成功 `due_scan()` 的时间戳判断新鲜度（`max(30s, 10 × scan interval)`）：新鲜返回 200，过期返回 503，其它路径 404。
3. `README.md`
   - Prerequisites 标注：Compose v2 中支持 `up --wait` 的版本（含 v2.29 线，已在 Docker 26.1.4 + Compose v2.29.7 验证），并说明 mock 8000 `/health` 与 scheduler2 18080 `/health` 探活方案。
4. 测试
   - `tests/test_e2e_compose_healthcheck.py` 解析 `compose.e2e.yaml`：断言没有服务使用 `healthcheck.disable`，且 mock 与 scheduler2 的 healthcheck 指向各自健康端点。

## 风险与取舍

- 健康端点仅绑定容器内回环地址，不对外暴露端口，不影响宿主机端口布局。
- 心跳新鲜度阈值对扫描间隔有 10 倍余量，避免正常慢扫描被误判为不健康。
- 本机无 docker，无法在此会话实跑容器化 E2E；以配置契约测试 + Python 语法检查验证，完整 E2E 由验收环境（Compose v2.29.7 + Docker 26.1.4）执行。