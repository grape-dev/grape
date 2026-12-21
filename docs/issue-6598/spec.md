# Issue #6598 — A2A 鉴权失败信封区分「任务终态 token 撤销」与「token 不对」

## 目标

24 小时三台主控 32 次 `A2A: unauthorized` 里 29 次是「同仓任务终态后会话 token 按宽限被撤销」，调用方把 403 当可恢复错误继续轮询（单任务 13 次 403、空转 4 分 13 秒）。终态场景的第一个 403 必须自带「不必再等」的语义。

## 范围

### In

- `_authorize_a2a` 末段 `invalid_token` 分支：同仓 `tk_` 会话 token 复用 `inspect_session_token` / `classify_session_token_failure` + `runtime.public.task_status_by_id`；任务终态 → `auth_code=TOKEN_REVOKED_OR_TASK_FINISHED`、`action=stop_task_no_recovery`、`retryable=false`、`reason_code=token_revoked_task_finished`。
- `/api/a2a/status` 复用 `_authorize_a2a`，自动继承该分类。
- 终态告警日志带「任务已终态」，不回显 token。
- 回归用例 `tests/runtime/test_issue_6598_a2a_auth_classification.py`。

### Out

- 不改鉴权判定、白名单与 HTTP 403 结论。
- 不新增平行字段体系（复用 `deps.py` 的 `auth_code` / `action` / `retryable` 约定）。
- 终态后 `/api/a2a/status` 直接 200 返回交接结果（C 方案）本期不做。
- 消费侧「首个 403 即停」由运行域-任务编排按本契约改造，不在本仓库。

## 关键约束

- `error_code` 与 HTTP 状态保持 `invalid_token` / 403，旧调用方零感知；新字段仅附加。
- 只有**同仓** `tk_` token 可被提升为停机语义：跨仓 token 或查无此行都没有本仓任务归属，一律保持不可区分的 `invalid_token`（否则拿错仓凭据的调用方会误判自己的任务已结束）。
- `agent_tasks` 归 runtime 域，kernel 不直查（check-arch A11）：状态由本域经 `runtime.public.task_status_by_id` 取值后传给分类器。
- 终态判定只发生在鉴权失败分支，正常请求零额外 DB 往返。

## 验收

- AC1：同仓 `tk_` + 任务终态 → `/api/a2a` 与 `/api/a2a/status` 均 403，含 `auth_code=TOKEN_REVOKED_OR_TASK_FINISHED` / `action=stop_task_no_recovery` / `retryable=false` / `reason_code=token_revoked_task_finished` 且 `error_code=invalid_token`。
- AC2：跨仓 `tk_`（即便其自身任务已终态）→ `reason_code=invalid_token`，不出现 `TOKEN_REVOKED_OR_TASK_FINISHED`。
- AC3：该仓有效 bot token → 两端点 200，行为与现状一致。
- AC4：终态场景 WARNING 含「任务已终态」，且无 token 明文。
- AC5：现有测试通过（`test_issue_2508_terminal_replay_and_auth.py::test_redispatch_reissues_expired_task_token` 在基线即 `JSONDecodeError` 失败，与本改动无关）。