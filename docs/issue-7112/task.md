# Task: Issue #7112 — 编码工作区 pre-push 依赖探测与可降级门禁

- [x] `dependency_check`：`probe_pre_push_dependencies` 探测 pnpm / PostgreSQL / 数据库凭据，返回 `(ok, missing[], repair_hint)`
- [x] `dependency_check`：`pre_push_degrade_report` 统一诊断文案（缺什么 / 怎么补 / 降级后失去什么）
- [x] `dependency_check`：`record_env_degrade` 回写 env_degrade（结构化日志 + `agent_tasks.errors` 诊断槽）
- [x] `branch_guard`：pre-push 装配点接入门禁分流（`--probe` / `--env-degrade`），环境缺失降级、依赖齐全硬失败
- [x] `branch_guard`：严格模式开关 `GRAPE_PRE_PUSH_ENV_STRICT=1` 恢复硬失败；模板版本递增到 `2028-12`
- [x] `.env.example`：登记严格模式开关与探测超时
- [x] `tests/runtime/test_issue_7112_prepush_env_gate.py`：三类缺失降级、严格模式、依赖齐全硬失败、齐全回归、缺失但不记降级、探测分支、诊断槽落库
- [x] 回归：`tests/runtime/test_issue_993/2028/2292/2314/2933/3579/5986/6189` 相关套件通过（`2028-11 → 2028-12` 的版本断言随模板递增更新）
- [x] `docs/issue-7112/`：spec / plan / task