# Task: Issue #5970

- [x] T1 `_tool_input_fingerprint` 语义空入参（空串 `""`/`{}`/`[]`/`null`/JSON 空串 `'""'`）返回空指纹
- [x] T2 `repeated_tool_steps` 空指纹步跳过、不计入连续计数，返回 `skipped`
- [x] T3 `scheduler.py` 诊断补 `repeat_skipped`，`NO_PROGRESS(repeated_step)` 文案带跳步数
- [x] T4 扩展 `tests/runtime/test_issue_3741_no_progress_stall.py`（空入参 + 跳步 + 真空转对照）
- [x] T5 新增 `tests/runtime/test_issue_5970_atomcode_repeated_step.py`（31 步 atomcode 回归）
- [x] T6 新套件接入 CI（`.github/workflows/lint.yml`）
- [x] T7 自审查 / lint / arch check
- [x] T8 建 PR → Issue 评论 → A2A QA → tasks complete

## 门禁结果

| 门禁 | 结果 |
|------|------|
| `pytest tests/runtime/test_issue_5970_atomcode_repeated_step.py tests/runtime/test_issue_3741_no_progress_stall.py` | 57 passed |
| 受影响套件批量回归 | 226 passed / 6 failed（全在 `test_ghost_running_started_at.py`，基线 worktree 复跑一致 → 基线既有红） |
| `python3 scripts/check-arch.py` | RESULT: PASS（R5 无新增环） |
| `make lint` | exit 2，20 条分布于 mgmt 16 / insight 3 / api 1，均不在本单变更文件 |
| 增量敏感扫描（`origin/dev-zj-atomCode...HEAD`） | 0 命中 |
| 无关内容拦截 | 0 个（6 个待提交路径全在白名单） |

## Follow-up（本单不做）

- F1 atomcode 上游 `tool.started` 回填结构化 `tool`（如 `terminal`）与完整 `arguments`，
  不再把命令前缀拼进工具名后截断、不再落 `{}`（Spec §9 范围外）。
- F2 「全空入参步数」单独观测（独立 metric/log）：`repeat_skipped` 只在 `repeated_step`
  命中时落库，全空入参不命中形态不可见（Spec §8.1）。

## 兜底口径（QA 复审纠正）

入参全空的真空转**不由** `no_activity` / `heartbeat_missing` 兜底：空入参 `tool_use`
仍计入 `last_progress_epoch`（`no_activity` 恒 False），心跳在时 `heartbeat_alive` 恒 True。
实际兜底只有**总任务超时**（`DEFAULT_TASK_TIMEOUT` 默认 3600s，coding=7200s）。
