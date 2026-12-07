# 插件安装事实源设计说明（Issue #5431）

> 适用：插件能力清单（`plugin_state`）、捆绑技能来源标注（`plugin_skill_source_map`）、
> 任何需要回答「某插件是否已安装」的读路径。
> 本文是三条判定纪律的单一事实源；两个模块头部注释同步固化了同样的纪律。

## 1. 两张表的分工

| 表 | 语义 | status 枚举 | 能回答 | 不能回答 |
|----|------|-------------|--------|----------|
| `grape_t_plugin` | 插件市场（在架清单/版本族/软删台账） | `active` / `superseded` / `revoked` | 是否在架、版本、详情、认证 | **是否已安装** |
| `grape_t_plugin_registry` | 安装注册表（install/uninstall 链路维护） | `installed`（安装期） | **是否已安装**、捆绑技能映射 | 市场在架状态 |

安装写入点：`src/domains/mgmt/plugins/registry.py::install_plugin` upsert
`grape_t_plugin_registry`（`status='installed'`）并重建 `grape_t_plugin_skill`
映射；卸载删除注册表行。市场同步只写 `grape_t_plugin`，不写注册表。

`grape_t_plugin_skill.plugin_id` 指向**安装注册表 id**，因此来源标注 JOIN 必须
用 `grape_t_plugin_registry`。

## 2. 三条判定纪律（改查询前先读）

1. **市场表不答安装（在架≠已装）**
   市场表 `grape_t_plugin` 的 status 枚举不含 `installed`（仅
   active/superseded/revoked）。任何 `WHERE status='installed'` 的市场表查询
   都恒不命中——这是 #5431 两处缺陷的共同根因。安装事实只查安装注册表。

2. **引擎自报不答事实**
   `agent_runtimes.installed_plugins` 是设备侧自报（JSON），只作健康/可用性
   信号与线索，不得当作平台侧跨引擎的安装事实结论；平台安装事实以
   `grape_t_plugin_registry` 为准。

3. **健康不翻状态**
   探测失败、心跳异常只降健康分/健康态，不得翻转安装状态。安装状态的增删
   只由 install/uninstall 链路改写，读路径不得因探测结果改写 `status`。

## 3. #5431 修复点（回归锚点）

- `src/domains/runtime/engine/plugin_state.py::_read_registry_plugins`：
  兜底链第 ③ 步由 `grape_t_plugin` 切到 `grape_t_plugin_registry`；
  install 后能力清单兜底非空。
- `src/domains/mgmt/plugins/registry.py::plugin_skill_source_map`：
  JOIN 由 `grape_t_plugin` 切到 `grape_t_plugin_registry`；
  `/api/plugins/{name}/skills` 的 `annotated` 恢复为 true。
- 回归：`tests/mgmt/test_issue_5431_plugin_fact_source.py`
  （install → 兜底命中 / 市场表行不算安装事实 / source_map 命中 / API annotated=true）。