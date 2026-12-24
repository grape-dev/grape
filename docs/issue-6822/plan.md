# Issue #6822 Plan：探活 404 熔断观测 + 批次可配

## 改动点

1. `src/kernel/probe_stale_observability.py`（新增）
   - `install(registry)` 幂等注册 `probe_stale_fuse_total`（Counter）与
     `probe_stale_pending`（Gauge），prometheus 缺失时 no-op。
   - `observe_fuse(pending)` 计数 +1 并刷新待处理数；`set_pending(pending)` 刷新待处理数。
2. `src/domains/insight/observability/__init__.py`
   - 启动期注册探活熔断指标。
3. `src/domains/mgmt/auth/audit.py`
   - `EVENT_TYPES` 新增 `probe_stale_fuse`。
4. `src/domains/mgmt/routes/repos.py` `_probe_stale_repos`
   - 保留基线「探活不删除托管行」语义；
   - 收集 404 不可达仓并补齐 `user_token_404` / `bot_token_404` 两路信号；
   - 批次上限 `PROBE_STALE_BATCH` 默认 2，支持环境变量覆盖并夹取 `1..PROBE_STALE_BATCH_MAX`；
   - 超过批次时 `bus.publish(Event(type="probe_stale_fuse", payload=...))` +
     指标 + 审计；未超过时仅刷新 pending。

## 测试 seam

`_probe_stale_repos(user_id)` 公共入口：mock `user_db.get_managed_repos` /
`_probe_repo_token` / `TokenResolver.read_stored_token` / `urllib.request.urlopen`；
观测 seam 用 `bus.publish`、`repos_mod._probe_stale_obs`、`repos_mod.log_audit`；
批次解析 seam 用 `repos_mod._resolve_probe_stale_batch`。
