# Spec: Issue #7586 — 引擎 CLI 缺失终态识别与注册/调度状态收敛

> 权威 Spec 以 Issue 评论（id=211706536）为准，本文件为落地摘要。

## Objective

把「引擎 CLI 永久缺失」从 300s 周期熔断改为终态事件（一次性告警 + 审计 + 恢复通知），并收敛 installed/health/调度三套状态为单一派生真源 `engine_health_ok`。

## In Scope（7 项，已按依赖排序）

1. CLI 解析单一真源：`probe_engine_capability` 默认 resolver 改 `os_adapter.find_cli`；`engine_search_paths` 补 `/usr/local/bin`、npm global（`~/.npm-global/bin` 与 `npm prefix -g` 指出的 prefix/bin）、`~/.bun/bin`。
2. `cli_missing` 分类 + 终态分支改走既有 `_emit_probe_warning`（#6708 WindowDeduper）。
3. 终态窗口 `RUNTIME_BACKEND_TERMINAL_SECONDS`（默认 3600）；need_open 不再 300s 续期；首次进入终态写 `backend_unavailable_terminal` 审计；恢复沿用 `ENGINE_BACKEND_RECOVERED`。
4. 瞬时/永久常量拆分；指标 `grape_engine_probe_failure_total{reason=cli_missing}` 与瞬时分列；deploy 面板/告警区分。
5. 告警/审计补 `host_name/instance_name/credential`（`_mask_credential`：cred_uid[:8]+sha256[:8]，禁明文）。
6. installed=false 收敛：写入侧经 `apply_runtime_state` 派生 status=offline（register 与 heartbeat probe-ok 两处，保留既有 last_seen_at）；读侧 `engine_health_ok` 远端分支增 installed；列表（含 UI 消费的 `/api/settings/agent-runtimes`）派生 `install_state`/`reason`，前端按该字段标注未安装与原因。
7. 僵尸 runtime 幂等软归档：status=offline + `detached_from_scenes_at` + audit(soft_archive)，不 DELETE。

## Out of Scope

不新增状态字段/不新增并行限频器/不新增独立 installed 认领闸/不做硬删与产品化归档入口/不触碰蓝绿与迁移链/不引入 DDL。

## 硬约束 R1（D6④）

installed/healthy 现有 4 个判定入口（register、heartbeat probe、`engine_health_ok`、`_has_verified_executor`）必须收敛到 `engine_health_ok` 单点派生，其余入口只调用不复制。

## Acceptance Criteria

见 Issue Spec 验收清单（8 条），本单测试逐条覆盖。
