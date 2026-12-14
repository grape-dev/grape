# Plan: Issue #6795

## 判官侧（`src/api/scene_skill_scope.py`）
- 新增 `is_transient_db_error(exc)`：`LockAcquireTimeout` 实例 / 消息含 `db_lock acquire timed out` / sqlite3 `database is locked|busy` 瞬时锁异常 → True；其余异常 False。
- `evaluate()` 新增 `on_transient` 入参（取值同 `ERROR_POLICIES`，空/非法回落 `on_error`）：except 分支中异常被判瞬时且 `on_transient` 合法时以它为生效策略——锁超时获得独立于 `on_error` 的显式降级通道；真实 `scope_mismatch` 判定不经 except 分支，deny 语义不变。
- except 分支接入计数器：`record_db_error(policy=<生效策略>)`，deny/allow 均计数。

## 派发入口（`src/api/scene_targets.py`）
- `_node_scope_check` 调 `evaluate()` 时传 `on_transient="allow"`：仅 db_lock 超时类瞬时异常降级放行（`source=db_error`、reason 说明降级）；其余异常维持 fail-closed deny。`resolve_scene_targets` → webhook/scenes detail 的 `valid_targets` 随之在 DB 抖动期不再塌缩。

## 指标/告警
- 新增 `src/kernel/scene_skill_scope_metrics.py`（claim_metrics 同口径）：`grape_scene_skill_scope_db_error_total{policy}` Counter，install 前 no-op；在 `src/domains/insight/observability/__init__.py` 与 claim 指标一并 install。
- `deploy/alerts.yml` 新增告警 `GrapeSceneSkillScopeDbErrorHigh`：`rate(grape_scene_skill_scope_db_error_total{policy="deny"}[5m]) > 0` 持续 5m → warning。

## 运维手册
- `docs/CONFIGURATION.zh.md` / `docs/CONFIGURATION.md` 运行时开关节补 `GRAPE_SCENE_SCOPE_ON_ERROR`（进程级兜底，DB 故障期运维显式降级）与派发侧锁超时降级说明。

## 测试（tests/mgmt/test_issue_6795_scene_skill_scope_db_lock.py）
- 判官：瞬时异常默认仍 deny；`on_transient="allow"` 放行（source=db_error）；非瞬时异常传 `on_transient="allow"` 仍 deny。
- 派发入口：`_node_scope_check` 锁超时 → resolvable=True；非瞬时异常 → resolvable=False；真实 user 技能 scope 冲突 → resolvable=False。
- `resolve_scene_targets`：锁超时下 valid_targets 不塌缩；非瞬时异常下仍按 skill_unresolvable 归因。
- 指标：install 后 deny/allow 计数可读。
