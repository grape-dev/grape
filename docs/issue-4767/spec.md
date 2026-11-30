# Spec: Issue #4767 — env 组装异常处理拆分

> 与 Issue Agent 发布的 Spec（Issue #4767 评论）一致，此处为开发基线快照。

## Objective
task env 组装（LLM 凭据注入）阶段异常处理拆分：
- except 分支结构化记录（task_id + 异常类名 + 子阶段，日志可按 task_id 检索）；
- 返回语义拆分：真缺凭据 vs env_error + error_code；
- error_code 回填 worker 终态 task_errors / failure_info。

## Scope
In：
- `src/domains/runtime/routes/runtime.py`：LLM 凭据注入段拆出 `_assemble_llm_credentials`，异常分类（`ENV_ASSEMBLY_DB_LOCK` / `ENV_ASSEMBLY_INTERNAL`）、结构化日志（log.error + report_messages 落 task_messages）、db_lock 一次短退避重试；
- `FailBody` / `client.fail` / `cloud_worker`：error_code 全链路透传；
- `service.fail_task`：error_code 回填 `agent_tasks.errors`（结构化条目）与 `events.failure_info.error_code`；
- `failure_info.py`：build/parse/finalize 链路保留 `error_code` 字段；
- 新增单测 `tests/runtime/test_issue_4767_env_assembly_errors.py`。

Out：真缺凭据路径用户文案与行为不变（仅新增 error_code=LLM_CRED_MISSING 字段）。

## Acceptance Criteria
- AC1：env 组装异常时 master 日志可按 task_id 检索到含异常类名与阶段的记录
- AC2：events detail 的 failure_info.error_code 能区分 LLM_CRED_MISSING 与 ENV_ASSEMBLY_*
- AC3：真缺凭据路径的用户文案与行为不变
- AC4：新增单测覆盖两条分支，不依赖具体异常文案；所有现有测试通过（基线既有失败不新增）

## 关键设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| error_code 粒度 | 先两类：ENV_ASSEMBLY_DB_LOCK + ENV_ASSEMBLY_INTERNAL | 最小改动满足 AC2 区分需求 |
| 短退避重试位置 | env 组装层内一次（仅 DB_LOCK 类，backoff 可配 `GRAPE_ENV_ASSEMBLY_RETRY_BACKOFF_SECONDS`，默认 1.5s） | 瞬态 db_lock 就地消化，避免整任务重跑 |
| error_code 传递通道 | fail API 新增可选字段（旧 worker/旧服务端忽略，兼容） | 比 key=value 文本协议干净，与 TRANSIENT_RETRY_* 结构同构 |
