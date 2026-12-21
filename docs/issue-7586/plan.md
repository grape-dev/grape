# Plan: Issue #7586 实现方案

## 落点（逐条已核对到代码事实）

| # | 文件 | 改动 |
|---|------|------|
| 1 | `engine/os_adapter.py` `engine_search_paths` | 非 Windows candidates 追加 `/usr/local/bin`、`~/.npm-global/bin`、`npm prefix -g` 的 prefix/bin、`~/.bun/bin`（root 形态的 `$HOME/.bun/bin`）；去重 |
| 1 | `engine/backend_capability.py` `probe_engine_capability` | 默认 resolver 由 `shutil.which` 改为 `os_adapter.find_cli`（函数级 import 防环）；保留 `which=` 注入 |
| 2 | `engine/backend_capability.py` | 新增公开 `is_cli_missing_reason()`（is_missing_cli_error ∪ 探针 not installed） |
| 2-4 | `engine/backend_health.py` | `TERMINAL_UNAVAILABLE_REOPEN_SECONDS`（env `RUNTIME_BACKEND_TERMINAL_SECONDS`，默认 3600）；`classify_probe_failure_reason` 增 `cli_missing`（优先级最高）；UNAVAILABLE 分支按 reason_class 分流：终态用终态窗口、经 `_emit_probe_warning` 限频、首次进入写 `backend_unavailable_terminal` 审计；瞬时保持 300s 指数退避但告警同样走限频通路 |
| 5 | `engine/backend_health.py` | `_mask_credential()`（cred_uid[:8]+sha256[:8]）；`_runtime_locator()`（host_name/instance_name/credential 单点取数，实例名取 `grape_t_worker_instances` 的 device_name）；`_emit_probe_warning` 增 `locator=` 可参；`audit_lifecycle()` 公开包装供跨模块软归档复用 |
| 4 | `insight/observability/__init__.py` | 新增 `grape_engine_probe_failure_total{host,reason}` Counter + `record_engine_probe_failure()`；`_emit_probe_warning` 每次分类成功即计数（含被折叠样本，保速率真实） |
| 6 | `engine/health.py` `engine_health_ok` | 远端分支增 installed 判定（None→1 fail-open 与本地分支同尺）；命中即 `insight` registry 上的 `grape_engine_install_denied_total` Counter 计数（/metrics 出口）并拒 |
| 6 | `routes/runtime.py` register installed=false 分支 | 追加 `apply_runtime_state(c, rid, "offline", <行内 last_seen_at>)` 单点派生 status/health，保留既有心跳时间 |
| 6 | `routes/runtime.py` heartbeat | probe-ok 分支 `healthy=1` 增 `COALESCE(installed,1)!=0` 前置，installed=0 时经 `apply_runtime_state` 派生 offline；runtime_ids 批量 online UPDATE 增 installed 过滤 |
| 7 | `engine/engine_select.py` `_detach_dead_engine_bindings` | 标记处同步 `status='offline'`；每 runtime 幂等写一条 `soft_archive` 审计（detached 标记即幂等闸，候选查询天然排除已处理行） |
| 6 | `contracts/local/runtime_local.py` `get_runtimes` / `mgmt/user/db.py` `_rows_to_runtimes` / `routes/settings.py` `/agent-runtimes` | 共享 `runtime.public.derive_install_state` 派生 `install_state`（installed/missing，NULL fail-open）+ `reason`（backend_reason）；`RuntimesView.vue` 按 `install_state` 标注未安装与原因 |
| 4 | `deploy/alerts.yml` | 终态 `GrapeEngineCliMissingTerminal`（reason=cli_missing，1h 窗口）与瞬时分列（reason!=cli_missing） |
| 4 | `deploy/grafana/dashboards` | engine 面板按 reason 分列 cli_missing 与瞬时 |

## R1 收敛口径

- `engine_health_ok`：唯一派生真源（远端新增 installed；本地已有）。
- register / heartbeat 写入侧：只写事实列（installed/backend_*），status/health 一律经 `apply_runtime_state` 派生。
- `_has_verified_executor` / `_engine_facts` / `_claim_reject_reason`：不新增 installed 判定，继续委托 health_ok 结果（现有代码已只消费 health_ok/probe/backend 闸）。

## 测试 seam

- 单元 seam：`classify_probe_failure_reason`、`_mask_credential`、`engine_search_paths`/`find_cli`（注入 isfile/which）、`engine_health_ok`（纯函数）。
- 集成 seam：`observe_capability` + `observe_capability`→恢复（sqlite 落库，复用 tests/probe_state_support.py 脚手架）；register/heartbeat 走公开端点（test_issue_3928 同款）。
- deduper 全局态：涉及告警断言的用例先 `reset_probe_warn_dedupe_for_tests()`。
