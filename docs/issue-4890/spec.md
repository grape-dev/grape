# Spec: Issue #4890 — 观测告警幽灵 firing：已开事件在指标键缺省时永不复位

> 权威 Spec 已由 Issue Agent 发布于 Issue 评论 id=204761240；本文件为开发侧落盘存档（与该评论一致）。
> 基线：`dev-liufei@87d1cdfba`（2026-12-27 恢复 QA 通过实现）；受影响文件：`src/domains/insight/observability/alerts.py`、`src/api/db_setup.py`、`tests/insight/`。

## Objective
让 `task_timeout` / `task_model_config_alert` 两类 user 面告警在指标无命中（键缺省）时正常复位，
消除 4–25 天的幽灵 firing（已 firing 事件 `last_seen_at` 停更、`resolved_at` 永空）。

## Root Cause（dev-liufei 实测）
1. `_repo_metrics()` 六处 `out.setdefault(...)` 的默认维度字典只有 8 键，
   `task_timeout`（②b）/`task_model_config_alert`（②c）仅在 SQL 计数 >0 时写入 → 本轮无命中即**键缺失**（非 0）。
2. `evaluate_rules()` 的 `val is None` 分支只 `_pending.pop` + `skipped`，不 resolve 已存在 open 事件。
3. 仓库整体静默（维度从 `repo_m` 消失）时维度不再被遍历，open 事件同样无人收口。

## Scope
### In
- `_repo_metrics()`：六处重复的默认维度字面量收敛为 `_default_repo_dims()` 助手，补
  `task_timeout=0.0` / `task_model_config_alert=0.0`（对齐 #3750 `webhook_token_mismatch` 口径；
  ②b/②c 累加语义不变）。
- `evaluate_rules()` `val is None` 分支：除清 pending 外，对已存在 open 事件按「本轮无命中」收口
  （与 else 分支同口径：置 resolved + last_seen_at + 更新缓存），pending 清理语义保持。
- 仓库整体静默路径：user 面开放维度本轮未出现 → resolve；受 `_repo_metrics_ok`（采集成功）保护，
  任一步采集失败（含单项指标异常、部分结果已写入 out）即禁用本轮收口
  （`val is None` / `else` 未命中 / 静默兜底三条路径同样跳过），采集失败一轮不误 resolved。口径收窄：该静默收口仅对白名单
  `_SILENCE_RESOLVE_USER_METRICS = {task_timeout, task_model_config_alert}` 两键生效，
  其余用户面指标维持原语义（开放事件的升级/复推不因指标缺失被提前收口）。
- 存量清理：注册式幂等迁移（版本号 202612270001，domains=insight；历次取号 202612010001→
  202612040002→202612090001→202612250002 均在旧基线通过 QA，本次恢复至最新 dev-liufei 后
  基线已占至 202612260003，按 AGENTS.md §7 重新取号 202612270001），仅按事件 id
  1009/1933/3350 + status='firing' 精确匹配置 resolved，不改 first_fired_at。
- 行为级用例：①有活动仓库 + 键缺省 → 下一轮 resolve；②仓库整体静默 → resolve；
  task_model_config_alert 同口径；采集失败一轮不误收口。

### Out of Scope
- notify_channels 全空「只记录不推送」（另单）。
- user 面新增引擎健康分/拒派维度判据（#4848/#4888 域，另开单）。

## Acceptance Criteria（同评论 id=204761240）
- [ ] 仓库有活动且 task_timeout 本轮无命中 → 已 firing 事件下一轮求值 `resolved_at` 落值、status 非 firing
- [ ] 仓库整体静默 → 已开事件同样 resolve
- [ ] task_model_config_alert 同口径
- [ ] 无命中时不留永久 firing；pending 清理语义保持
- [ ] 存量 alert:1009/1933/3350 已 resolved（幂等迁移）
- [ ] 现有测试全部通过 + 新增行为级用例通过

## Risks
- 默认写 0.0 扩大维度集合：现有 user 面相关规则均为 `gt` 且阈值 ≥ 0，全 0 不触发；沿用文件内注释约定。
- val=None 分支改动影响其它 user 面指标：限定「已存在 open 事件的收敛」，未开事件 pending 语义不变。
- 存量清理误伤：仅按三条已核实事件 id 精确匹配 + firing 状态限定。
