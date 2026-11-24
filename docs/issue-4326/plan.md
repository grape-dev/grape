# Issue #4326 方案设计（Plan）

## 1. 设计目标

把「契约完整性门禁」的作用域从**逐进程、合并前**上移到**合并后**，并让 dump 失败从
「永久冻结」变成「fail-open 落盘 + 有上限后台重试」。

## 2. 分层改动

### 2.1 `src/api/openapi.py`（渲染层单一事实源）

1. **门禁提取为可复用函数** `enforce_contract_integrity(schema)`：
   - 内部调 `contract_integrity`，`complete=False` → `raise ContractDegradedError(report)`；
   - `custom_openapi(check_baseline=True)` 保持既有判定口径（missing groups / missing operations /
     degraded），行为不变——legacy 单进程入口与 CI 门禁脚本仍沿用它；
   - 合并后校验（`openapi_merge.build_contract`）用 `enforce_contract_integrity` 的严格口径
     （`complete`：组集合 + 端点数 + 登记清单）。
2. **渲染缓存带「门禁已过」标记**：`app.openapi_schema` 命中时，`check_baseline=True` 不能因缓存
   直接放行——仅在 `_contract_baseline_ok` 为真时直接返回，否则对缓存 schema 重新过门禁后置位。
   避免「先用 False 渲染并缓存，之后 True 调用被静默绕过」。
3. **legacy 专属路由片段** `legacy_only_contract_spec()`：`plugin_exec` / `plugins` / `plugins_agent` /
   `plugin_market` / `sandbox_admin` 五个 router 只在 legacy `src/api/main.py` 注册，四进程入口都没挂；
   用既有 `_side_process_openapi_paths(router, prefixes)` 生成 schema 片段（含 security /
   `x-token-scope` / components.schemas），**只并 schema，不注册真实路由**。
   同时修 `_side_process_openapi_paths` 冷分支返回值与解包不一致（`{}` → `{}, {}`）。

### 2.2 `src/api/openapi_merge.py`（聚合器）

1. `_RENDER_TPL` 改为 `custom_openapi(m.app, check_baseline=False)`：peer 是**局部渲染**，不校验全局基线；
   否则 `render_peer_spec` 恒 None、`peers` 恒空。
2. `compose_contract(own_app)`（无门禁的纯合并）：
   - `own = custom_openapi(own_app, check_baseline=False)`；
   - 非 mgmt 角色直接返回自身 spec（沿用既有语义）；
   - 合并 `ENTRY_MODULES` 其余三进程 spec + `legacy_only_contract_spec()`；
   - `attach_contract_meta(merged)` 重算 `x-endpoint-count` / `x-groups`（修复「契约 x-groups 停在 28」）；
   - mgmt 下把合并结果装回 `own_app.openapi_schema`：`/openapi.json` 与 `/static/openapi.json` 同源，
     仅 schema、不新增真实端点（与既有 a2a/runtime/obs 合并口径一致）。
3. `build_contract(own_app, check_baseline=True)` = `compose_contract` + `enforce_contract_integrity`
   （合并后校验的严格入口，degraded 直接抛 `ContractDegradedError`）。
4. `dump_contract(app) -> ContractDumpResult`（结构化结果，替换裸 int）：
   - `_DUMPED` 已置位 → `skipped=True`；
   - 合并 → 保留磁盘既有 path（防契约缩水）→ 严格门禁；
   - 门禁抛 `ContractDegradedError` → **fail-open**：契约根标
     `x-contract-missing-groups` / `x-contract-missing-operations` / `x-contract-complete=false`，
     仍落盘，`_DUMPED` 不置位（保留重试）；
   - 完整 → 清掉降级标注、`x-contract-complete=true`、落盘成功才锁存 `_DUMPED`。

### 2.3 `src/api/server_tasks.py`（启动后台任务）

`dump_contract_with_retry(app, attempts, delay)`（模块级、可测）：
- 有上限重试（`GRAPE_CONTRACT_DUMP_RETRY_ATTEMPTS` 默认 3、`GRAPE_CONTRACT_DUMP_RETRY_DELAY_SECONDS` 默认 20s）；
- 结构化结果 `complete=True` 立即结束；
- 降级日志用 `contract dump degraded`（不再刷 `contract dump failed`）；
- 彻底失败时打一条最终 WARNING，指向已落盘的 `x-contract-missing-groups`。

`_dump_contract_bg` 收敛为调用该 helper（不再只 `except` 打一条日志）。

## 3. 关键决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 门禁作用域 | 逐进程合并前 / 合并后全局 | 合并后 | 四进程下任何单进程都不含全量组，逐进程必失败 |
| peer 渲染 | check_baseline True / False | False | 局部渲染不该校验全局基线 |
| legacy 三组补齐 | 注册真实 router / schema-only 合并 / 改基线 | schema-only | 注册真实 router 越界（不新增端点）；改基线会让 CI 全量门禁失效 |
| dump 失败 | 仅告警 / fail-open + 重试 | fail-open + 重试 | 消除「一次失败=永久冻结」 |
| 落盘结果 | 裸 int / 结构化 | 结构化 | 调用方需要 complete/missing_groups 决定是否重试 |

## 4. 验证策略

1. 单测（`tests/contracts/test_issue_4326_merged_contract_gate.py`）：
   - peer 渲染模板 `check_baseline=False` + 命令形态；
   - 合并后校验：合并结果喂给门禁（断言组含 tasks/plugins），degraded 抛 `ContractDegradedError`；
   - `x-groups` / `x-endpoint-count` 按合并结果重算；
   - dump fail-open：落盘 + 标注 + `_DUMPED` 不锁存 + 第二次（完整）才锁存；
   - 后台重试：降级 → 重试 → 完整即停；attempts 上限。
2. 实测（本地 sqlite，逐进程渲染）：合并后 paths=401、groups=32 含四组；`/static/openapi.json`
   与 `/openapi.json` 同源。
3. 回归：`tests/api/test_openapi.py`、`tests/contracts/`（1934/2081/command_groups/deprecation）、
   `tests/api/test_write_openapi_contract_no_shrink.py`。