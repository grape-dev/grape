# Plan: Issue #7498

## 改动点

`src/domains/runtime/routes/webhook.py`
1. `_cross_pipeline_handoff` 重复交办返回体新增顶层 `existing_seq`（与
   `original_event.seq` 同源），保持 `original_event` 字段不变。

`src/domains/runtime/a2a_dispatch.py`
2. 跨流水线跳过响应按 `duplicate_handoff` 填充 `detail`/`details` 的
   `existing_seq` 与 `duplicate_of`，并经 `extra` 透出顶层同名键，与
   `duplicate_a2a` 的既有读取口径一致。

`src/domains/runtime/pipeline/event_pipeline.py`
3. `_inject_issue_pr_env`：`_pr_sub_ctx` 为真且 PR 号无法解析时，写入
   `PR_NUMBER_MISSING=1` / `PR_NUMBER_MISSING_REASON=pr_sub_unresolved` 并告警，
   与 PR 实体事件的 `PR_NUMBER_PARSE_FAILED` 区分。

## 核对（不改动）
- 45743：`auth_caps.KNOWLEDGE_WRITE` 已授予 `SESSION_TOKEN`；
  `knowledge.create_knowledge_entry` 对 worker 会话做仓库/场景绑定、
  `source=agent` 收口与 `log_audit`。由既有 #5974 用例覆盖。

## 测试
- `tests/runtime/test_issue_329_cross_pipeline.py`：重复交办返回 seq 与
  `original_event.seq` 一致。
- `tests/runtime/test_issue_528_pr_sub_env_injection.py`：伪 id 反解 PR 号；
  反解失败显式缺号标记。
- 回归：知识写入、认证能力、A2A 跳过信封相关既有用例。