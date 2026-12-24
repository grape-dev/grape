# Untrusted Prompt Boundary 待决策数值（pending-values）

落地来源：MR !4341 QA/架构守护 3.0 审查 B2（新增审计/扫描限额缺少数值来源）。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `AUDIT_TEXT_MAX_LEN = 500`（`src/domains/runtime/agents/common/audit.py`）：
  `<undecided: 需要单条审计记录可接受体积与请求/异常文本长度分布测量>`。
  当前 500 为临时工作值；`anonymize_text` 已保证截断后长度不超过 `max_len`。

- `AUDIT_TASK_ID_MAX_LEN = 200`（`src/domains/runtime/agents/common/audit.py`）：
  `<undecided: 需要任务标识最大长度规定或生产长度分布测量>`。
  当前 200 为临时工作值。

- `SCAN_HTTP_TIMEOUT_SECONDS = 60`（`scripts/scan_prompt_corpus.py`）：
  `<undecided: 需要语料扫描外部接口时延实测（大仓库分页 P99）>`。
  当前 60 为临时工作值；语料扫描脚本为仓库维护工具，非服务对外接口。

- `_UNTRUSTED_ATTACHMENT_NAME_MAX_CHARS = 300`（`src/kernel/prompt_builder.py`）：
  `<undecided: 需要附件名长度分布测量>`。当前 300 为临时工作值，过短会截断附件引用。

- `_UNTRUSTED_ACTOR_MAX_CHARS = 200`（`src/kernel/prompt_builder.py`）：
  `<undecided: 需要操作者显示名长度分布测量>`。当前 200 为临时工作值。

- `_UNTRUSTED_COMMENT_ID_MAX_CHARS = 80`（`src/kernel/prompt_builder.py`）：
  `<undecided: 需要评论 id 格式与最大长度契约/生产长度分布测量>`。当前 80 为临时工作值。

- `DEFAULT_MEDIA_ANALYSIS_MAX_CHARS = 100000`（`src/kernel/prompt_untrusted.py`，
  `src/kernel/prompt_builder.py` 以 `_UNTRUSTED_MEDIA_ANALYSIS_MAX_CHARS` 引用）：
  `<undecided: 需要媒体/OCR 分析文本长度分布测量与模型上下文预算评估>`。
  当前 100000 为临时工作值；必须不小于既有 2000 字符 clip 以保持原有截断语义。

- `DEFAULT_INLINE_FIELD_MAX_CHARS = 400`（`src/kernel/prompt_untrusted.py`）：
  `<undecided: 需要字段长度分布测量>`。takeover 的 `project_files` / `knowledge_files`
  路径注入已改为引用该常量，不再裸写 400；当前 400 沿用既有字段截断口径。

- `DEFAULT_HISTORY_ITEM_MAX_CHARS = 500`（`src/kernel/prompt_untrusted.py`）：
  `<undecided: 需要历史消息长度分布测量>`。takeover 原任务历史日志单条截断已改为引用该常量；
  当前 500 沿用既有回放长度口径。

- `POLICY_BLOCK_STDERR_MAX_CHARS = 500`（`src/domains/runtime/agents/executor.py`）：
  `<undecided: 需要 stderr 回执长度分布与事件体预算评估>`。用于云沙箱策略不可用/启动失败
  的 stderr 及错误回执截断，原三处裸写 500 已收敛到同一常量。
