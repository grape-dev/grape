# Plan: Issue #5970

## 改动清单

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/task_activity.py` | `_tool_input_fingerprint` 新增「语义空入参」（空串 `""`/`{}`/`[]`/`null`/JSON 空串 `'""'`）→ 空指纹；`repeated_tool_steps` 空指纹步由 `break` 改为 `continue`（跳步），返回值补 `skipped` |
| `src/domains/runtime/engine/scheduler.py` | `NO_PROGRESS_REQUEUE` / `NO_PROGRESS_FAILED` 诊断补 `repeat_skipped`；`NO_PROGRESS(repeated_step)` 文案带 `skipped=` |
| `tests/runtime/test_issue_3741_no_progress_stall.py` | 扩展 `TestRepeatedToolSteps`：五类语义空入参不判空转、空入参跳步不截断后续非空重复（真空转仍命中） |
| `tests/runtime/test_issue_5970_atomcode_repeated_step.py` | 新增：31 条同前缀 `terminal`（90 字符截断标签 + `input_json="{}"`）不判空转；sweep 级不写 `NO_PROGRESS_REQUEUE`；真实重复仍命中做对照 |
| `.github/workflows/lint.yml` | 独立 CI step，不并入 #3741 文件清单 |
| `docs/issue-5970/{spec,plan,task}.md` | 需求/方案/任务文档 |

## 执行顺序

1. 判据侧改写（指纹语义空入参降级 + 跳步计数）。
2. 单测（RED → GREEN）：空入参、跳步、真空转对照。
3. 巡检侧诊断字段与文案（不改判据、不改阈值）。
4. 新套件 + CI 登记。
5. 自审查（5 轴 + 增量敏感扫描）、`make lint`、`scripts/check-arch.py`。
6. 建 PR → Issue 评论 → A2A QA。

## 风险与回滚

- 判据只改「空入参不参与指纹」，不动阈值（`no_progress_repeat_steps`）、不动窗口、不动
  `no_progress_timeout_sec`；`no_progress_repeat_steps=0` 仍可单独关闭指纹判据。
- 整体回滚：`no_progress_enabled=false` 只留诊断、不动任务（沿用 #3741 既有门禁），
  或 `no_progress_repeat_steps=0` 关闭指纹判据、保留 #2793 活跃度判据。
- 残余缺口：入参全空的真实空转不再由指纹判据识别（Spec §8 已登记），兜底只有
  总任务超时（`DEFAULT_TASK_TIMEOUT` 默认 3600s / coding 7200s）；上游 atomcode 契约回填后自然收窄。
