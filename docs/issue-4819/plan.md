# Plan: Issue #4819 — 仓库身份三元组一致性收敛 + 派发阶段契约告警

> Target Branch: weekly-mys

## 变更点

1. `src/kernel/repo_key.py`
   - 新增 `enforce_repo_identity_env(env: dict, repo_key: str = "") -> list[str]`：
     以 `REPO_FULL_NAME`（缺失回退 `repo_key`）派生权威三元组，改写不一致键，
     返回被改写的键名列表；无仓库上下文或派生失败时原样返回。

2. `src/domains/runtime/agents/executor.py`
   - `_apply_runtime_env_contract`：在 `_fill_repo_identity_env` 补齐之后对 devops
     任务调用一致性收敛；改写时 `log.warning("... REPO_IDENTITY_INCONSISTENT ...")`
     并写 `REPO_IDENTITY_CORRECTED=1`。
   - 保持 `_fill_repo_identity_env` 既有「逐变量补齐、不覆盖显式值」语义；
     chat 任务不跑仓库命令，跳过收敛以保留其显式值。

3. `src/domains/runtime/pipeline/event_pipeline.py`
   - 新增 `_validate_dispatch_env_contract(env, evt, repo_key, seq, agent_type)`：
     `enforce_repo_identity_env` + Issue 锚点下 `ISSUE_NUMBER` 非空校验；
     缺失/纠正时输出结构化 WARNING 与 `GRAPE_DISPATCH_ENV_MISSING` 标记。
   - 在 `_enqueue_pipeline_task` 的 env 装配末尾（`_inject_issue_pr_env` 之后）调用。

## 影响面

- 仅影响仓库身份三元组与派发快照告警；不改事件路由、不改数据库 schema。
- 一致性收敛以 `REPO_FULL_NAME` 为权威源，与既有 #1660「单一事实源」一致。
- 无仓库上下文（chat / 伪仓库）与派生失败路径保持原行为。

## 测试

- `tests/runtime/test_issue_4819_repo_identity_consistency.py`
  - `enforce_repo_identity_env`：矛盾三元组被纠正；一致三元组不变；空/伪仓库安全返回。
  - `_apply_runtime_env_contract`：矛盾三元组纠正 + 告警 + 标记；一致三元组无标记。
  - `_fill_repo_identity_env`：`REPO_NAME` 缺失仍补齐（#4363 保持）。
  - `_validate_dispatch_env_contract`：Issue 锚点缺 `ISSUE_NUMBER` 时告警与标记。

## 回滚

改动均为「有仓库上下文时收敛 + 告警」，异常路径原样返回；回滚只需还原三处函数。