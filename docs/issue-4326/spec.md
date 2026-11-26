# Issue #4326 需求文档（Spec）

> 来源：Issue #4326 提交描述 + VOD 收敛评论（203571637）+ issue agent 深度可开发性分析（评论 203571571，评级 ready）。
> 生产实测（2026-11-24 23:52–23:59 CST，`grape-mgmt`）：24h 内 14 条
> `OpenAPI: contract dump failed: OpenAPI contract degraded: missing command groups [plugin, plugins, sandbox, tasks]`；
> live `/openapi.json` 367 paths / 28 groups（缺四组），`contracts/openapi_baseline.json` 401 / 32 groups。

## 1. 问题陈述

四进程（mgmt/event/worker/insight）拓扑下，mgmt 是契约 owner。当前契约链路：

`server_tasks._dump_contract_bg` → `openapi_merge.dump_contract` → `build_contract(own_app)` →
`custom_openapi(own_app)`（默认 `check_baseline=True`）→ `contract_integrity` → `ContractDegradedError`。

三处缺陷叠加，使 `/static/openapi.json` 永远停在旧版本：

1. **完整性门禁作用在合并前的单进程 spec 上**：mgmt 单进程天生不含 worker 的 `tasks` 组，也不含
   legacy 入口（`src/api/main.py`）独有的 `plugin` / `plugins` / `sandbox` 三组 → 必判 degraded，
   `merge_specs` 根本走不到。
2. **peer 渲染同样带默认门禁**：`_RENDER_TPL` 直接调 `custom_openapi(m.app)`（`check_baseline=True`），
   worker/event/insight 局部渲染必抛 → `render_peer_spec` 恒 None → `peers` 恒空。
3. **dump 失败不落盘、`_DUMPED` 语义只覆盖成功**：`_dump_contract_bg` 用 `except Exception` 只打 WARNING，
   无第二次调用点 → 「一次失败 = 永久冻结」。

实测合并面（本次核对，sqlite 测试库逐进程渲染）：

| 来源 | paths | 组 |
|------|-------|----|
| mgmt（`src.api.grape_server`） | 367 | 28（缺 plugin/plugins/sandbox/tasks） |
| worker（`src.api.grape_worker_server`） | 59 | a2a/chat/obs/runtime/tasks |
| event（`src.api.grape_event_server`） | 51 | a2a/events/issues/obs/pipeline/runtime |
| insight（`src.api.grape_insight_server`） | 60 | a2a/dashboard/obs/runtime/search |
| 四进程并集 | 371 | 29（仍缺 plugin/plugins/sandbox） |
| legacy 专属 router（plugin_exec/plugins/plugins_agent/plugin_market/sandbox_admin） | 30 | plugin/plugins/sandbox |
| 并集 + legacy 补齐 | **401** | **32（= baseline 全量）** |

结论：合并后契约可以精确等于基线 401/32，因此「门禁上移到合并后」是可实现的，无需改基线。

## 2. 期望行为

1. 契约完整性门禁（组集合双向钉死 + 端点数精确相等 + 登记清单在场）只作用于**合并后的对外契约**；
   mgmt 单进程渲染与 peer 局部渲染一律 `check_baseline=False`。
2. 合并源 = 四进程入口 spec + legacy 单进程入口专属路由的 schema 片段（`plugin/plugins/sandbox`
   三组只注册在 legacy `src/api/main.py`，四进程入口均未注册）；仅合并 schema，不注册真实路由
   （沿用 `_side_process_openapi_paths` 既有口径）。
3. 合并后重算 `x-endpoint-count` / `x-groups`（当前落盘契约的 x-groups 停在 28 是本 Issue 症状之一）。
4. mgmt 的 `/openapi.json` 与 `/static/openapi.json` 同源（同一份合并契约），仅 schema，不新增端点。
5. dump 失败 **fail-open**：仍正常落盘，并在契约根标 `x-contract-missing-groups`；
   `_DUMPED` 不因失败永久锁存，后台有上限重试（默认 3 次，间隔可配），成功后锁存。
6. 健康启动不再出现 `contract dump failed` 日志。

## 3. 范围

- **In**：`src/api/openapi.py`（门禁/局部渲染/legacy 补齐片段）、`src/api/openapi_merge.py`（合并后校验 +
  fail-open + 落盘结果结构）、`src/api/server_tasks.py`（有上限后台重试）、`tests/`。
- **Out**：不新增业务端点、不改 legacy `src/api/main.py` 路由注册、不改 #3756（deprecated 登记表降级）
  与 #1934（运行时 CLI 命令组缺失）、不重写历史提交。

## 4. 验收标准

- [ ] 四进程 mgmt 启动后 `/static/openapi.json` 的 `x-groups` 含 `tasks`/`plugin`/`plugins`/`sandbox`，
      paths = 401（与 baseline 精确一致）
- [ ] `curl 127.0.0.1:8081/openapi.json` 的 `x-groups` 含四组（与静态契约同源）
- [ ] 连续 3 次重启，`{service_name="grape-mgmt"} |= "contract dump failed"` 计数 0
- [ ] `grape refresh` 后 `grape tasks complete/wait` 可用（#1931 不回归）
- [ ] 用例覆盖：peer 渲染 `check_baseline=False`、合并后校验（degraded 抛错 / 完整通过）、
      dump fail-open 标注 + `_DUMPED` 未锁存的后台重试
- [ ] 既有测试无新增失败

## 5. 风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| peer 暂不可达致契约不全 | 中 | fail-open 落盘 + `x-contract-missing-groups` 标注 + 有上限重试 |
| 放宽门禁掩盖真实缺失 | 中 | 保留标注与 WARNING；重试仅解决可达性，缺失组仍红 |
| 契约声明 mgmt 不服务的 legacy 端点 | 中 | 沿用既有 a2a/runtime/obs schema-only 合并口径，不注册真实路由 |