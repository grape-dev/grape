# Issue #6187 — 任务拆解（task）

## T1（A）探针会话复用：状态持久化 + resume 优先 / new 回落

- [ ] `agent.py` 新增 `_probe_session_state_path()` / `_probe_workspace_path()`（基址经 `os_adapter.config_dir()` 取实例配置目录，测试用 `HOME`/`RUNTIME_INSTALL_DIR` 隔离）
- [ ] `_probe_session_id_load(cli_path)`：缺失/损坏/类型异常 → `""`（静默降级），`log.debug` 留痕
- [ ] `_probe_session_id_save(cli_path, sid)`：`tmp + os.replace` 原子写；失败仅 `log.debug`
- [ ] `_probe_extract_session_id(result)`：顶层 `sessionId` / `_meta.hermes.sessionProvenance.acpSessionId`
- [ ] `_probe_hermes_acp_once` 第 2 步改 `session/resume`（有持久化 id 时）→ 失败/无 id 回落 `session/new` → 成功后写回
- [ ] 复用成功路径不改变第 3 步 prompt 与 ok/fail/refused 判定

## T2（B）固定探针工作目录

- [ ] `_probe_workspace_ensure()` → `(<config_dir>/probe-workspace, is_temp=False)`；创建失败 → `(mkdtemp, is_temp=True)` + `log.debug`
- [ ] `_probe_hermes_acp_once` 用固定目录；`finally` **只对 is_temp 目录** `rmtree`
- [ ] 固定目录 `makedirs(exist_ok=True)` 幂等，并发探针不冲突

## T3（D）探针频率缺省 600 → 1800（同源）

- [ ] 新增叶子模块 `src/domains/runtime/engine/probe_defaults.py`（仅标准库，无项目 import）
- [ ] `agent.py::_PROBE_INTERVAL` 缺省/解析改用 `resolve_probe_interval_seconds()`（`RUNTIME_PROBE_INTERVAL` 覆盖不变，非法值回退告警）
- [ ] `routes/runtime.py::_resolve_probe_fresh_window` 间隔解析改用同一函数（窗口 1200 → 3600），注释/告警文案同步
- [ ] `insight/observability/engine_probe.py::_PROBE_INTERVAL` 改用同一函数（env 覆盖对 insight 驱动同样生效），注释/启动日志同步
- [ ] `cli_capability_probe.py` / `aishell_acp.py` 注释：TTL 缺省 600s 与探活间隔缺省解耦（行为不变）

## T4（C）Hermes ACP adapter 配合约定与降级说明

- [ ] `docs/issue-6187/hermes-acp-probe-session-contract.md`：探针可识别信号、C1 ephemeral / C2 hidden 二选一、字段接入纪律（未确认字段不发，opt-in env 灰度）、A/A+B/A+B+D/A+B+D+C 降级矩阵
- [ ] `agent.py` 注释指向该文件

## T5 测试（新增 + 回归）

- [ ] 新增 `tests/runtime/test_issue_6187_probe_session_reuse.py`：
  - resume 成功复用（请求序列 `initialize → session/resume → session/prompt`，prompt 用持久化 id）
  - resume 返回 error → 回落 `session/new`（写回新 id）
  - resume 无 sessionId（hermes 静默新建口径）→ 回落 `session/new`
  - 状态文件损坏 / 目录不可写 → 静默降级为每轮 `session/new`，探活仍 ok
  - 固定 cwd 生效（session 请求的 cwd == `<config_dir>/probe-workspace`），正常路径无 `/tmp/hermes-probe-*` 残留
  - `_PROBE_INTERVAL` 缺省 == 1800，`RUNTIME_PROBE_INTERVAL` 覆盖仍生效
- [ ] `tests/runtime/test_issue_700_healthy_oscillation.py`：缺省窗口断言 1200 → 3600
- [ ] 回归：`tests/insight/test_probe_hermes_session_new_441.py`、`tests/runtime/test_issue_700_healthy_oscillation.py`、`tests/runtime/test_issue_2791_probe_latency.py`、`tests/insight/test_issue_490_probe_idempotent.py` 全绿

## T6 自审查与交付

- [ ] 5 轴自审查（行为/边界/一致性/可测性/安全性）
- [ ] 开源前置增量检查：无关内容黑名单 + 敏感信息扫描（仅 `origin/dev-zj...HEAD`）
- [ ] commit（英文）+ push `feat/issue-6187` + PR（base `dev-zj`）
- [ ] Issue 评论告知 + A2A 通知 QA

## 验收（沿用 Issue Spec）

连续 24h `sessions.created_source='acp'` 新增 0（或稳态 1 条 `hidden` 探针会话）；
会话列表无新增 `Friendly greeting*`；`/tmp/hermes-probe-*` 无残留；探活判定语义
（ok/fail/refused）不变。`messages_fts`/`title_generation` 完全清零依赖 C 项
（Hermes 侧配合），本仓单 A+B+D 仅把探针噪声降到 1 条/30min，不作为本仓验收门槛
（见 `hermes-acp-probe-session-contract.md` §4 降级矩阵）。