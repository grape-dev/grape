# Issue #4422 任务拆解（Task）

1. [x] 共享校验模块 `src/domains/runtime/task_access.py`
   （ensure_task_access 双锚判定 + 拒绝日志 + denied/legacy 指标惰性安装）
2. [x] 红测试 `tests/runtime/test_issue_4422_task_env_access.py`
   （四拒绝分支 / 三放行分支 / 同口径端点 / 可观测性，18 用例）
3. [x] env 主目标接入（runtime_task_env 组装前 fail-closed）
4. [x] 同口径端点接入：start / progress(+v2) / messages / usage /
   complete(+v2) / fail(+v2) / requeue / skill-zip / state（保留 not_found 语义）
5. [x] 全量回归：新用例 18/18 通过；runtime 域既有测试回归
6. [ ] MR 提交（含同口径清点结论）→ QA 审查
