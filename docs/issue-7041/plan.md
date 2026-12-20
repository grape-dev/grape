# Issue #7041 方案设计

## 根因

两处口径分叉：
1. 注册写入把 display 名（`AISHELL`）与运行实例标识（沙箱 uid 串）直接写进
   `agent_runtimes.name`；`name` 又是 upsert 键，读侧无法可靠还原引擎。
2. `settings agent runtimes` 出口没有 canonical 引擎字段，且 `name` 经 `to_display`
   变成展示名，精确归属只能靠 `instance_name` 字符串，非 canonical 值落「未归因」。

## 设计

归一真值源统一取 `engines meta`（descriptor 注册表的 canonical + aliases），
不做前缀推断、不看 `page_type`。

1. `engine/descriptor.py`：新增 `resolve(name)` —— 仅精确命中 canonical 或声明的 alias
   时返回 canonical，否则返回 `""`；alias 键加载时统一小写。
2. `engine/instances.py`：
   - `canonical_engine_exact`：复合名取冒号前引擎段做精确归一；
   - `normalize_engine_name`：写侧把引擎段替换为 canonical，保留复合尾段；未命中返回原值；
   - `canonical_engine_of_runtime`：读侧优先取 `runtime_info.engine_type`（经 meta 校验），
     再回退 `name`；无法归一时返回空（fail-closed）。
3. `runtime/routes/runtime.py`（注册写入）：
   - `name` 落 canonical（`aishell`/`AISHELL` → `hwcloud`），`_raw_name` 仅用于
     `display_name` 兜底与 upsert 的别名行匹配；
   - `engine_uid` 种子取归一的 `name`（即落库值），与回填/重派生迁移（按库中
     `name` 派生）同源；命中行存量 uid 与派生值不同时按映射 rebase 引用轨道；
   - upsert 查询同时匹配 canonical 与原值（优先 canonical），UPDATE 回写 canonical
     `name`，存量别名行随注册原地收敛，不另插重复行。
4. `mgmt/routes/settings.py`（runtimes 出口）：
   - 每行补 `engine`（canonical）；
   - `name` 收敛为 canonical 键，复合名身份段保留在 `instance_name`；
   - `display_name` 仍经 `to_display`（`hwcloud` → `AISHELL`）；
   - 未命中时 `engine=""` 且 `name` 保持原值；
   - 沙箱平台判定先把复合名首段归一到 canonical 再比对白名单（白名单同时登记
     canonical 与箱内 CLI 名），`hwcloud:{tpl}:{plat}:{prov}` 行三字段不再失配。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 归一真值源 | `engines meta` | 单一真值源；alias 变更只改 descriptor |
| 匹配方式 | 精确 canonical/alias | 前缀推断会把实例名/uid 误归因 |
| 写归一 vs 读兜底 | 写侧归一 + 读侧兜底 | 只读留脏源，只写旧行仍错 |
| name vs engine 字段 | name 归 canonical，另加 engine | 消除 name 字符串依赖，兼容前端可读字段 |
| `engine_uid` 种子 | 归一的 `name`（落库值） | 与回填/重派生按库中 `name` 派生同源，一行只得一个 uid |

## 风险

- 前端/巡检按 `name` 取值：`name` 变 canonical，展示名仍在 `display_name`；变更需在 PR 说明。
- 复合名身份段：仅从 `name` 收敛，`instance_name`/`engine_uid` 不变，任务归属不受影响。
