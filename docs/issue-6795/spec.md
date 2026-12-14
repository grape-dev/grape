# Spec: Issue #6795 — scene_skill_scope 在 db_lock 超时下静默 fail-closed

> 来源：Issue #6795 评论中的 Issue Agent Spec（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
只读技能 scope 查询与派发解析不再把 DB 瞬时可用性异常（db_lock acquire timeout）误判为技能 scope 冲突；DB 抖动期 A2A 派发的 `valid_targets` 不塌缩。

## 现状（根因）
`scene_skill_scope.evaluate()` 的 except 分支把全部查询异常一律按 `on_error`（默认 deny）fail-closed，`source=db_error` 与真实 `scope_mismatch` 不可区分；派发入口 `scene_targets._node_scope_check` 调 `evaluate()` 不传 `on_error` → 全局 db_lock 超时期间 7 场景全节点被记 `skill_unresolvable`，`valid_targets=[]`，A2A 派发批量 409/阻断（约 167 条/小时 `policy=deny` 刷屏）。

## 成功标准
- db_lock 超时承载的 `scene_skill_scope: lookup failed` 显著下降；DB 抖动期派发 `valid_targets` 不塌缩。
- 真实 `scope_mismatch` 冲突仍 deny（fail-closed 不放松）。
- 锁超时降级放行分支、真实冲突 deny 分支均有单测。
- `source=db_error`/policy 计数器指标可见并可配置告警。

## 范围
- In：`src/api/scene_skill_scope.py`（瞬时异常分类 + 显式降级通道 + 计数）、`src/api/scene_targets.py`（`_node_scope_check` 对锁超时传降级）、指标注册与告警规则、运维手册兜底开关。
- Out：全局 db_lock 锁机制改造（#6735/#6717/#6711 承载）；真实 scope 冲突判定口径不变。

## 设计决策（来自 Spec）
- 降级触发条件：仅锁超时类瞬时异常；避免掩盖真实配置错误。
- 降级位置：派发入口显式传参，不改全局默认（保存/体检入口口径不变）。
- 只读锁争用改造归 #6735，本单联动不重复改锁。
