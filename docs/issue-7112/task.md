# Task: Issue #7112 — 编码工作区 pre-push 依赖探测与可降级门禁

- [x] `dependency_check`：`probe_pre_push_dependencies` 探测 pnpm / PostgreSQL / 数据库凭据，返回 `(ok, missing[], repair_hint)`
- [x] `dependency_check`：`pre_push_degrade_corroborated` 校验失败侧证据（126/127 或输出命中缺失项），证据不足保持硬失败
- [x] `dependency_check`：`pre_push_degrade_report` 统一诊断文案（缺什么 / 怎么补 / 结果 + 失败侧证据）
- [x] `dependency_check`：`record_env_degrade` 回写 env_degrade（stderr 日志行 + `agent_tasks.errors` 诊断槽，含 hook_exit_code/输出尾部；写失败 marker）
- [x] `branch_guard`：pre-push 装配点接入门禁分流（`--probe` / `--env-degrade`），捕获本地钩子输出作证据、先落库后打印
- [x] `branch_guard`：严格模式开关 `GRAPE_PRE_PUSH_ENV_STRICT=1` 恢复硬失败、显式确认 `GRAPE_PRE_PUSH_ENV_DEGRADE=1`；模板版本递增到 `2028-13`
- [x] `.env.example`：登记严格/显式确认开关、PG 端点与探测超时
- [x] `tests/runtime/test_issue_7112_prepush_env_gate.py`：三类缺失降级、严格模式、证据不足硬失败、126/127 降级、真实钩子进程落库、写失败 marker、齐全回归、探测分支
- [x] 回归：`tests/runtime/test_issue_993/2028/2292/2314/2933/3579/5986/6189` 相关套件通过（`2028-12 → 2028-13` 的版本断言随模板递增更新）
- [x] CI：`tests/runtime/test_issue_7112_prepush_env_gate.py` 注册进 `windows-smoke.yml` branch_guard 步
- [x] `docs/issue-7112/`：spec / plan / task