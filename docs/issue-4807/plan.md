# Issue #4807 方案设计

## 根因

- 本机探测刷新链路只把 `installed=True` 的引擎写入 `agent_runtimes`（手动刷新过滤、周期循环 `if probed`）。
- 引擎被卸载后，其 runtime 行不会被更新为 `installed=0`；当本机一台引擎都没有时，
  快照为空导致 prune 分支不执行，残留 runtime 行永久保留。
- `_build_runtime_devices` 无条件用 credential_id=0 的 runtime 行合成「本机直连」设备，
  于是残留行变成一张离线设备卡片。
- 真实部署里本机同时自注册了 host 凭据（`runtime_credentials.device_name = engine_host()`、
  `status=active`）：该凭据设备以 `runtimes=[]` 走过「空设备过滤」的 active 豁免，仍展示空卡片；
  引擎列表 `credential_id=0` 分支也未按 `installed` 过滤，未安装本机行/种子锚行进入引擎列表。

## 改动点

| 文件 | 改动 |
|------|------|
| `src/domains/mgmt/user/local_runtimes.py`（新增） | 共享编排 `probe_and_persist_local_runtimes`：发现 → 探测 → 扫描已安装引擎技能 → 完整快照落库（含未安装引擎），返回 `{"probed", "installed"}`。手动刷新与周期循环共用，消除本单根因级的口径重复 |
| `src/domains/mgmt/routes/settings.py` | `_build_runtime_devices` 仅用 `installed` 的本机引擎合成设备；尾部整卡剔除：设备为本机 host（复用 `engine_mounts_to_credential`/`local_engine_device_name`）且无任何 `installed=1` 引擎 → 剔除（`refresh_agent_runtimes` 改调共享 helper，响应仍只回已安装引擎）；`get_agent_runtimes` 的 `credential_id=0` 分支补 `installed` 过滤 |
| `src/api/server_tasks.py` | 10 分钟本机探测循环执行体提为模块级 `probe_local_runtimes_once()` 并改调共享 helper（完整快照落库、返回值只计已安装） |
| `tests/runtime/test_issue_4807_local_device_visibility.py` | 12 例：隐藏、恢复无重复、已安装但离线仍展示、凭据设备不受影响、手动刷新完整快照、周期循环共用落库口径、自注册 host 凭据卡隐藏/恢复/离线保留、远端 worker 不受影响、引擎列表 `cid=0`/`installed=0` 行不展示 |
| `.github/workflows/lint.yml` | 登记本单 pytest step（逐文件列举、无全量兜底，不登记则合入后不可复算） |
| `src/api/frontend/app/src/views/RuntimesView.vue` | 无改动，直接消费后端过滤结果 |

## 恢复路径

- 新增引擎被探测 → 既有幂等 upsert 命中同一 runtime 行（name + scope + owner + host）→ `installed=1`、健康回正
  → 设备卡片重新出现，无重复设备记录。

## 风险与缓解

- 过滤口径使用 `installed`（非在线态）：本机发现引擎但引擎离线（`installed=1`、`healthy=0`）时，
  引擎卡片与 Worker 设备卡片均保留、仅标离线，不因健康态隐藏（用户补充口径）。
- 完整快照只在探测返回非空时落库；未安装条目不 insert，避免凭空生成设备。
- 整卡剔除只认「本机 host 设备 + 无任何 installed=1 引擎」：远端 worker 凭据设备（device_name
  非 `engine_host()`）不受影响；本机 host 判定复用 `engine_mounts_to_credential`/`local_engine_device_name`
  单一来源，不新增裸字符串比较；凭据行与 runtime 行一律保留（不物理删除）。