# Issue #5317 Plan：门禁入口与解释器注入

## 改动点
| 文件 | 改动 |
|------|------|
| `src/kernel/prompt_builder.py` | qa 被审 PR 锚点门禁命令 `run-checks.sh` → `check-all.sh`，新增环境问题显式报错指引 |
| `src/domains/runtime/pipeline/event_pipeline.py` | 新增 `_inject_task_python_env`；入队/重派/失败快照统一为 qa 注入 `GRAPE_PYTHON` |
| `src/domains/runtime/engine/direct_executor.py` | direct 路径同样调用注入 helper（与 worker 同源） |
| `scripts/check-all.sh` | 解释器候选补入 `/opt/grape/.venv/bin/python` |
| `tests/runtime/test_issue_5317_qa_gate_entry.py` | 模板/注入/候选回归用例 |

## 兼容与风险
- 仅 qa agent 注入，避免影响其它 agent env 契约；已有显式值不覆盖。
- 注入路径在候选不可用时被 `check-all.sh` 的 `import fastapi` 探测自动跳过，不会放大失败。
- 不改历史 Issue/QA 结论。