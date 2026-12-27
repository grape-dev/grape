# Plan: Issue #4890

## 切片拆解（TDD 红/绿分提交）
1. **test 红**：`tests/insight/test_issue_4890_ghost_firing_resolve.py` 五条行为级用例
   （默认维度补键 / 键缺省 resolve / val=None resolve / 仓库静默 resolve / 采集失败保护）。
2. **实现绿**：`alerts.py`
   - `_default_repo_dims()` 助手（10 键，含 task_timeout/task_model_config_alert 默认 0.0），
     替换六处重复字面量；②b/②c 累加不变。
   - `_repo_metrics()` 增加 `_repo_metrics_ok` 成功标记（对齐 `_platform_dim_metrics_ok` 模式）。
   - `evaluate_rules()` `val is None` 分支：open 事件同 else 分支口径收口。
   - `evaluate_rules()` user 面规则增加「开放维度本轮未出现 → resolve」兜底（`_repo_metrics_ok` 保护）。
3. **存量迁移**：`src/api/db_setup.py` `register_migration(version="202612270001", ...)`，
   幂等置 alert:1009/1933/3350 为 resolved（字面量登记；基线已占用至 202612260003）。

## 测试 seam
- 公开 seam：`alerts.evaluate_rules()` / `alerts._repo_metrics()`（同 test_obs_alerts.py 既有口径）。
- 迁移 seam：`register_migration` 字面量（`tests/api/test_migration_track_guard.py` 守卫）。

## 回归
- `python3 -m pytest tests/insight/ -q`（含既有 test_obs_alerts.py / test_obs_task_timeout_metric.py）
- `python3 -m pytest tests/api/test_migration_track_guard.py -q`
- `make lint` + `python3 scripts/check-arch.py`
