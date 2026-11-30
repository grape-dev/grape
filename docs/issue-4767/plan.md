# Plan: Issue #4767

## 实现路径（源码级）
1. `src/domains/runtime/agents/failure_info.py`
   - `build_failure_info` 新增可选 `error_code`（非空才写入 key）；
   - `parse_failure_info` 复制键加入 `error_code`；`finalize_failure_info` 透传。
2. `src/domains/runtime/routes/runtime.py`
   - 新增常量 `ENV_ASSEMBLY_DB_LOCK` / `ENV_ASSEMBLY_INTERNAL` / `LLM_CRED_MISSING`、
     `_classify_env_assembly_exc`（db lock 家族文案判定）、
     `_record_env_assembly_failure`（log.error + `service.report_messages` 落
     task_messages/agent_logs，可按 task_id 检索）；
   - LLM 凭据注入段拆出 `_assemble_llm_credentials`：子阶段标记
     runtime_engine_lookup → provider_scope_resolve → select_llm_cred；
     DB_LOCK 类一次短退避重试（`GRAPE_ENV_ASSEMBLY_RETRY_BACKOFF_SECONDS`）；
     真缺凭据 payload 增 `error_code=LLM_CRED_MISSING`（文案不变）；
     组装异常 payload 增 `env_error=True + error_code + env_assembly_stage`；
   - `FailBody` 新增 `error_code`（可选）；fail-v2 / runtime_task_fail 透传。
3. `src/domains/runtime/engine/client.py`
   - `get_task_env_full` 透传 `env_error` / `error_code`；`fail` 新增 `error_code` 参数。
4. `src/domains/runtime/engine/cloud_worker.py`
   - llm_cred_missing 分支分流上报（env_assembly_error vs llm_cred_missing），
     `client.fail(..., error_code=...)`。
5. `src/domains/runtime/engine/service.py`
   - `fail_task` 新增 `error_code`：errors 写结构化条目
     `{"error_code": ..., "message": ...}`（与 TRANSIENT_RETRY_* 同构）；
     `update_event_complete` 的 failure_info 带 `error_code`。
6. `tests/runtime/test_issue_4767_env_assembly_errors.py`：9 用例覆盖
   INTERNAL 快速失败 + 结构化记录、DB_LOCK 重试后失败 / 重试恢复、
   真缺凭据文案不变、fail_task errors 回填、failure_info error_code 往返。

## 验证
- 新增单测 9 例全绿；
- 回归（AGENTS.md §6 三件套 + 失败链路相关测试）：与基线逐项比对，
  无新增失败（基线本身存在跨文件干扰失败 9 例，stash 前后一致）；
- `make lint` PASS、`scripts/check-arch.py` PASS。

## 风险与缓解
- error_code 为纯增量字段，旧 worker/旧服务端互不识别时行为不变；
- 异常分类误判落入 INTERNAL：兜底保留完整异常类名与 message，可诊断。
