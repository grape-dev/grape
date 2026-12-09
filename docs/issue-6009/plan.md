# Plan: Issue #6009

## 方案
1. 新增 `src/domains/runtime/engine/model_failure.py`：
   - 纯函数 `classify_model_failure` 按「额度 > 超时 > 网络 > 未知」优先级分类；
   - 提取上游响应码（42901→429）与耗时展示；
   - `format_user_message` 生成三类专属提示；
   - `log_failure` 输出固定签名 `[MODEL_FAILURE]` 结构化日志。
2. `transient_retry.classify_stream_failure` 复用三分类并附加 `category` 字段，
   保持既有 `error_class`（`upstream_transient`/`quota_exhausted`）语义与重试决策不变。
3. `service.friendly_failure_hint` / `fail_task` 与 `direct_executor` 失败摘要使用三类文案，
   并写结构化失败日志（会话 id、模型、类别、上游码、耗时）。
4. `agents/executor.py` 新增 `model_retry_max`（仅 Chat 传入）：对无文本产出的超时/网络失败
   同 session 指数退避重试；额度类与有部分文本输出不重试（交会话续跑）。
5. `chat.py` 本机直连路径透传 `error_code/category/upstream_status/elapsed_ms`；
   `ChatTaskManager` SSE 事件保留这些字段；`ChatView.vue` + `chat.json` 按类别渲染。
6. 文档 + `tests/runtime/test_issue_6009_model_failure.py`。

## 风险与缓解
- 误分类：未知形态回落 `unknown`，保留原文摘要；额度判定优先于超时/重试词。
- 重试放大：仅 Chat 显式开启、仅无文本瞬时失败、指数退避且上限默认 1；
  有写操作证据的判定仍由既有 `transient_retry` 副作用闸门负责。
- 前端兼容：无类别字段时回退服务端文案/i18n `no_reply`。
