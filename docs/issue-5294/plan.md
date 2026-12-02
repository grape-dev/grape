# Issue #5294 实现方案 — 不识别本机引擎开关

## 命名与载体（按用户裁定）

开关落在**引擎域既有配置文件** `configs/engine-selection.json`（不新增独立配置文件），
顶层键 `disable_recognize_local_engine`，反向命名（缺键即「不关闭」= 现状）：

| 取值 | 行为 |
|------|------|
| 缺键 / `false` / `0` / `"off"` / 空 | **不关闭**：识别本机引擎，行为与现状完全一致 |
| `true` / `"true"` / `1` / `on` / `yes` | **不识别**本机直连引擎（`agent_runtimes.credential_id = 0`） |

等价部署级入口：环境变量 `GRAPE_DISABLE_LOCAL_ENGINE`（`1/true/on/yes` 生效）。
合并规则是「**任一为真即关闭**」：环境变量为真即关闭；环境变量非真值（`0/false/off/空`）
或未设置时**回落配置文件键**（配置键为真仍关闭）——不是「env 一票否决 config 键」。
两处解析只发生在 `engine_select.disable_recognize_local_engine()`。

## 单一真源

`src/domains/runtime/engine/engine_select.py`：

- `_flag_true(value)`：取值解析（无法识别 → False，安全缺省，不因脏值误开）；
- `disable_recognize_local_engine(cfg=None)`：全仓唯一读取 env / 配置键的函数；
- `local_engine_recognition_enabled(cfg=None)`：反向读数，供写路径与读路径统一调用。

写路径、读路径、派发候选三处都调用同一函数，禁止各视图自判。

## 收敛点

| 层面 | 落点 | 语义 |
|------|------|------|
| 写（不新建/不刷新） | `runtime/public.upsert_local_runtimes` | 开关开启时整段短路（不 upsert / 不 prune / 不 dedupe），返回 `{"skipped": true}`；历史行不删不改状态 |
| 写（占位行） | `runtime/public.ensure_default_runtime` | 不复用也不新建 `credential_id=0` 占位行，返回 `{"id": 0, "created": false, "disabled": true}`（mgmt 兼容层得 None） |
| 底表 | `_all_engines_snapshot()` | 过滤 `credential_id=0`：selector 候选 / 命中预览 / 派发池底表零本机引擎 |
| 档位查询 | `query_engines(scope="local")` | 开启即返回空集（引擎列表、场景引擎候选、chat 候选同源） |
| 兜底过滤 | `_apply_filters(cfg)` | `cfg` 判定为关闭时剔除本机直连成员（任何上游组装都过不了） |
| id / uid 直查 | `_engines_by_ids` / `_engines_by_uids` | 过滤 `credential_id=0`：场景 `engine_runtime_ids` 只绑本机引擎 → 候选为空 → 严格模式显式失败 |
| 派发档位 | `_pick_local_engine` | 开启时返回 None；`resolve_chat_engine` / `resolve_local_engine` 自动落到 user/repo/global |
| 结果缓存 | `resolve_local_engine` 的 30s 缓存 | 开启时不读不写（缓存里可能是关闭态选中的本机引擎 id） |
| 设备/引擎视图 | `mgmt/routes/settings.py::get_agent_runtimes` | 出口过滤本机行（agent-runtimes / runtime-devices 同一数据源） |
| 驾驶舱 | `runtime/public.dashboard_local_runtimes` | 开启返回空集：不展示本机引擎在线态，也不追加「本机直连」设备卡 |
| 执行认领 | `engine/local_claimer.py` 的引擎发现 + 15s presence `touch`（`touch_direct_engines`） | 开启即停：不发现也不认领本机引擎、不刷新本机行心跳；`last_seen_at` 停在旧值 |
| 按名解析 | `mgmt/user/db.py::get_runtime_id_by_name` + 开关感知变体 `runtime_id_by_name_scope_owner_excl_local` / `agent_runtimes_145cfe_excl_local` | 按名解析不命中本机行，同名 worker 行仍可命中（排除本机行 ≠ 禁用按名解析）；**无调用方的同形变体不登记**（登记了只在三库拓扑才暴露 KeyError，`TestByNameQueryRegistry` 看护） |
| A2A 自动选机 | `runtime/public.first_online_runtime` | 开启时 SQL 追加 `credential_id<>0`：`a2a_dispatch` 的 `engine_id=0` 兜底不再选中本机行（否则绕过开关直接在本机执行），选不到即显式 `engine_unavailable` |
| 智能推荐广播池 | `event_pipeline` 智能推荐 opencode 池查询 | 开启时同一排除片段：本机行不进池；无远端可认领（全站仅本机在线）时显式失败，不落池等认领（避免永停 `queued`） |
| 失败文案 | `event_pipeline` engine_unavailable / 场景全离线、`scene_precheck` engine_all_offline、`a2a_dispatch` auto-select 空集 | 开关态点明 `disable_recognize_local_engine` 并给替代路径（绑定 worker 引擎），不再只报「全部离线 / 请配置本机引擎」 |
| 场景预检 | `scene_precheck._available_engines` | 复用 `hide_local_engine`，与派发池同尺：节点只绑本机引擎 → 预检不通过（不再「预检通过、派发空池」） |
| 手动重派 | `runtime/routes/events.py` 三条重派分支（dispatched/running 池分支、queued 池分支、终态重建贴证） | 开关开启时选台只认 `credential_id > 0`：去掉「远端查不到 → 回退本机直连行」的兜底，旧的本机 `runtime_id` 绑定置 0；不再触发 `start_direct_agent` 本机直跑；无远端候选时 `runtime_id=0` 并输出点名开关的 `engine_unavailable` 告警 |

## 边界（V1 不做，已在 runtimes.md 记明）

- 不删除历史 `credential_id=0` 行与历史指标（保留回退能力）；
- 不改 worker 注册协议（`credential_id > 0` 路径完全不受影响）；
- 不做按仓库/按场景覆盖；
- Chat 会话里**手工钉住**过本机引擎 id 的存量配置不改写（自动解析已不再落本机引擎）。

## 生效与回退

配置文件每次读取即生效（`load_engine_selection` 无缓存），周期探活下一轮自然收敛；
env 变更需重启。回退：删键 / 置 `false` / 移除 env → 下一轮探活刷新既有行，绑定原样生效，
无重复行、无状态残留（`test_rollback_restores_without_duplicate_rows` 看护）。

## 测试

`tests/runtime/test_issue_5294_disable_local_engine.py`：取值解析（含脏值/空串）、
config 文件真读、读路径五点、派发档位与缓存翻转、写路径短路、驾驶舱空集、回退无重复行、
A2A `first_online_runtime` 自动选机、智能推荐广播池与全本机空池显式失败、开关态失败文案；
重派入口（dispatched/running + queued + 旧本机绑定）开关态不回退本机、不直跑
（`tests/runtime/test_issue_5294_redispatch_local_fallback.py`）。