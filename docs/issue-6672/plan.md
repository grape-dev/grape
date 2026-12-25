# Plan: Issue #6672

## 根因

- 边缘 403 的响应是 HTML 规则拒绝页，`_probe_business_issues` 只回 bool，`_probe_health` 用的 `_http_get_json` 甚至丢弃状态码 → 失败无归因，denied 与前端接管不可区分。
- 全候选失败时 `preferred` 从（刚失败的）候选里回选 → 回退目标可与被拒候选相同，注入继续打 403 基址，no-op 掩盖故障。
- guard 失败日志去重键是 `(runtime_id, base)` → 每个 runtime 各自刷一条，多 runtime 下 ERROR 刷屏。

## 方案

1. **归因**：新增 `_StageOutcome`（`ok` + `attribution`，实现 `__bool__` 以兼容现有 bool patch/断言口径）。`_probe_health` 改用 `_http_json_status`；两个 stage 函数返回 `_StageOutcome`；`_probe_business_api` 把 `attribution` 写进 stage 明细与候选级 detail（denied 优先于 frontend_takeover）。
2. **回退去重**：`_resolve_business_base` 收集 `attribution == "denied"` 的候选集合；回退仅在非 denied 候选中选 preferred；无可用候选（全部 denied）→ 记 degraded 日志并返回 `("", "degraded")`，strict 模式照旧抛 `BusinessApiGuardError`。
3. **采样**：模块级 `_guard_log_deduper = WindowDeduper(60s)`，guard 失败日志按 `guard-failed:<base>` 键采样（`emit_full` 才输出）；`_clear_business_probe_cache` 同步 reset；删除旧 `_should_log_probe_failure`/`_business_probe_fail_log_cache`。
4. **运维**：`deploy/issue-6672-worker-egress-allow.md` 给出 WAF/ACL 最小 allow 规则、内网直连 `task_business_api_url` 备选、回滚与验证步骤，交 sre 节点落地。

## seam

- 单测直接测 `prompt_builder` 公开行为缝：`_probe_business_api` 的 detail、`_resolve_business_base` 返回值、caplog 的 guard 日志。
- 复用现有 patch 缝：`_http_json_status`（真实响应原语）、`_probe_business_api`（resolve 层）。

## 分支复用评估

未合并分支 `fix/worker-business-base-reachable`（3705d893）解决的是「worker 侧对 server 下发基址的纠偏」，依赖 `src/kernel/business_base_sources.py` 等本基线不存在的模块，cherry-pick 实测冲突（prompt_builder 内容冲突 + 测试 modify/delete）。其候选探测判定口径与本单一致（2xx JSON / 401/403 鉴权结构为业务端点，3xx/404/5xx/HTML 为接管），本单按同一口径实现 403 归因细分，不整体搬移。
