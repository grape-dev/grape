# Issue #8062 — 需求规格：引擎去重、僵尸 runtime 归档与模板归属可见

## 目标
消除同设备多凭据/多 runtime 行导致的同名引擎重复计数；让超阈值失联 runtime 软归档生效且列表/统计口径一致；补齐模板↔引擎摘要、重复 worker 凭据收敛、disabled 凭据口径、管理/观测面中文状态映射与云沙箱 kill_failed 账本清理。

## 范围
- A 同名引擎去重：设备与引擎列表共用后端去重出口（设备归并键 + 归一化引擎名），保留来源可展开；跨设备同名不合并；调度仍使用真实 runtime id。
- B 软归档：`ENGINE_DETACH_AFTER_SECONDS` 动态可配置（0 禁用、建议 28800），超阈值失联写 `status='offline'` 与 `detached_from_scenes_at`，默认列表过滤、心跳/注册恢复清标记，接口暴露归档策略。
- C 模板摘要：模板只读返回 `bound_engines`（引擎名、来源设备/凭据、有效/探测状态）与 `engine_count`，`engine_count==0` 展示「无引擎」。
- D 凭据收敛：设备注册复用同设备 active worker 凭据，disabled/revoked 凭据保持原状态不自动重激活（需管理员显式 enable）；提供存量重复 active worker 凭据合并 helper，保留最可信凭据，不误删 sandbox/repo 凭据，provider 引用查询失败时 fail-closed 中止。
- E 口径统一：disabled/revoked 凭据下 runtime 在设备与引擎列表一致过滤，默认计数可对账。
- F 中文映射：管理台模板源状态与观测页沙箱状态走中文标签映射，不回显 raw enum。
- G 沙箱清理：超期 kill_failed 经 orphan sweep 覆盖并转终态后清理，保留期内行不删。

## 验收
- 同设备同名引擎 1 条主行且 `sources` 展开 2 个来源；跨设备保持 2 条。
- 归档默认隐藏、`include_archived=1` 可见；default 列表/设备/统计计数一致。
- 模板 `bound_engines` 字段与页面清单/计数对应。
- 注册复用不新增 active 重复凭据；disabled 凭据重注册后仍为 disabled。
- 模板 bound_engines 仅取模板所属 provider 关联凭据且调用方可见的引擎，不跨 provider 取同名引擎。
- 两条读接口在 disabled/archived 场景计数一致。
- 中文界面无 raw source_status / sandbox state。
- kill_failed 超期行清理、保留期内与非终态行保留。
