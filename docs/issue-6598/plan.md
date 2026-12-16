# Issue #6598 — 方案与任务拆解

## 方案

把「鉴权失败原因」的判定从 `_authorize_a2a` 内联分支里抽成一个只服务该分支的私有函数 `_classify_a2a_session_failure(token, repo_key)`：

1. 非 `tk_` 前缀直接返回空串（`grape_` API Key / JWT / bot token 不走会话 token 分类）。
2. `inspect_session_token` 拿 `repo_key` / `session_key`；`repo_key` 与目标仓 `same_repo_key` 不一致 → 空串。查无此行时没有 `info`，同样落到空串——无归属即不可区分。
3. 有 `session_key` 时经 `runtime.public.task_status_by_id` 取任务状态，交给 `classify_session_token_failure` 得到 `TOKEN_REVOKED_OR_TASK_FINISHED` / `SNAPSHOT_EXPIRED`。
4. `_authorize_a2a` 末段只对 `TOKEN_REVOKED_OR_TASK_FINISHED` 构造停机信封：`reason_code=token_revoked_task_finished`、`error_code=invalid_token`、`retryable=False`、`detail={auth_code, action, repo_key}`，WARNING 带「任务已终态」。其余分类（含 `SNAPSHOT_EXPIRED`）完全保持现有 `invalid_token` 形态。

信封由既有 `_a2a_http_error` + `_grape_flat_envelope` 提升到顶层，新字段只增不改。

## 为什么不整体区分三类

`SNAPSHOT_EXPIRED` 的处置是「重读环境快照后重试」，调用方已在 401 分类里拿到该语义；A2A 面本期只解决「空转」这一条被实测证实的缺陷，多改一类就多一份信封兼容面。

## 任务

- [x] `webhook.py`：`_classify_a2a_session_failure` + `_authorize_a2a` 末段分支 + 终态日志
- [x] `tests/runtime/test_issue_6598_a2a_auth_classification.py`
- [x] 文档 spec / plan / task
- [x] 回归：`make lint`、a2a 相关 runtime 用例
- [ ] PR 创建与 QA 交办

## 验证

```bash
python3 -m pytest tests/runtime/test_issue_6598_a2a_auth_classification.py -q
make lint
```