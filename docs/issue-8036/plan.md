# Plan: Issue #8036

## 设计要点

- `endpoint_guard` 新增 `PinnedTarget`、`resolve_pinned_target`、`PinnedHTTPSConnection`、`open_pinned_connection`、`default_ssl_context`，复用现有 `_BLOCKED_NETWORKS` / `assert_public_host` 口径。
- `resolve_pinned_target` 对公网模式使用 `validate_endpoint_url` + `assert_public_host` 返回钉扎 IP；显式内网模式仍解析并钉扎，但跳过公网拦截。
- `PinnedHTTPSConnection` 连接已解析 IP，TLS `server_hostname` 与 `Host` 头保留原主机名。
- `plugin_market/validator.py` 公开的 `PinnedHTTPSConnection` / `probe_ssl_context` 改为复用 kernel 实现，删除本地重复连接类。
- `attachment_materialize._download_url(url, max_bytes=...)` 使用 `resolve_pinned_target` + `open_pinned_connection` 直连钉扎 IP，3xx 显式拦截，按 `io.DEFAULT_BUFFER_SIZE`（Python 标准库默认缓冲 8 KiB）分块读取并在超限时立即中断；外层降级原因保留 size limit 语义。
- `deploy_evidence._is_blocked_target` 复用 `resolve_pinned_target` 返回布尔拦截结果；`_check_health` 直接复用同一钉扎目标与 `open_pinned_connection`，3xx 不跟随。
- 三处出网防护统一接入 `feature_span` / `feature_profile` 低基数标签（仅 `feature` / `operation`）与 `grape_outbound_guard_events_total`，允许路径与拦截/降级路径均输出结构化接口日志（`feature` / `operation` / `status`，不记录凭据与完整 URL）。
- `plugin_runner/adapters.py::_pinned_request` 在读取响应体前判断 3xx 并返回空 body；`call_http` / `call_mcp_remote` 支持可选 `max_bytes` 并补充 docstring 写明 3xx 契约差异。

## 改动文件

- `src/kernel/endpoint_guard.py`
- `src/kernel/endpoint_guard_metrics.py`
- `src/domains/runtime/engine/attachment_materialize.py`
- `src/domains/runtime/engine/deploy_evidence.py`
- `src/domains/mgmt/plugin_runner/adapters.py`
- `src/domains/mgmt/plugin_market/validator.py`
- `tests/runtime/test_issue_4555_attachment_materialize.py`
- `tests/runtime/test_issue_8036_outbound_guard.py`
- `tests/runtime/test_issue_8036_deploy_evidence_guard.py`
- `tests/mgmt/test_issue_8036_plugin_runner_guard.py`
- `docs/issue-8036/spec.md`
- `docs/issue-8036/plan.md`
- `docs/issue-8036/task.md`
- `.github/workflows/lint.yml`

## 验证

- `python3 -m pytest tests/runtime/test_issue_4555_attachment_materialize.py tests/runtime/test_issue_8036_outbound_guard.py tests/runtime/test_issue_8036_deploy_evidence_guard.py tests/runtime/test_issue_537_pending_self_report.py tests/mgmt/test_issue_8036_plugin_runner_guard.py tests/mgmt/test_llm_endpoint_guard.py tests/mgmt/test_plugin_market_l0.py -q`
- `python3 -m pytest tests/arch -q`
- `python3 -m py_compile <changed py files>`
- `python3 scripts/check_duplicate_defs.py` 与 `python3 scripts/check-arch.py`
