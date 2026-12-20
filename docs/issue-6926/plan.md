# Issue #6926 — 方案设计

## 判定链路

qa 事件 `structured_output` → `_qa_verdict_with_source` → `_classify_qa_text_detail`
→ `qa_gate_check` → 合入端点 409。

## 实现点

1. `_qa_strip_descriptive`：合并中文 `_QA_DESCRIPTIVE_FAIL_RE`（失败/错误/报错/异常
   + 文案/提示/原因/日志/截图/消息/报告等缺陷产物名词）与英文
   `_QA_DESCRIPTIVE_FAIL_EN_RE`（failure/error + message/log/output）。
   - 规则 1 内由 `_qa_summary_verdict` 逐段剔除：描述性缺陷且段内无其它硬失败词、
     且有通过语义时不计为质量失败项（覆盖汇总行旁路）。
   - 规则 2 起对整段 `_qa_strip_descriptive` 前置剔除，替代原来仅在规则 5 生效。
2. `_qa_fail_hits(text) -> list[str]`：列出命中的失败词（去重保序）。
   `_classify_qa_text_detail` 在规则 1/4/6/7 的失败分支分别返回实际命中片段
   （`_qa_regex_hits` 包装对应正则，项数汇总无关键词时回退汇总行文本），规则 7
   单次扫描词表后复用结果。`_qa_verdict_with_source` 以第四元透出，
   `qa_gate_check` 落到 `_result["hit_terms"]`。
3. `_pre_merge_qa_gate` 的 409：`detail.hit_terms` 与 message `(..., hit: ...)`
   同时携带命中词；门禁日志一并记录。
4. `TaskSelfCompleteBody.verdict` + `_compose_structured_result`：仅显式给出时落
   `verdict` 键，避免改变旧回执结构；qa_gate 既有 `_normalize_verdict_token`
   即可取权威值。两份 openapi 契约副本同步字段并纳入 drift 守卫。

## 回退路径

无结构化 verdict / 无命中词时字段为空，判定与旧行为一致；描述性剔除只匹配
「失败+缺陷名词」组合，真实失败词（失败率、测试失败、失败（N 项阻塞））不命中；
infra_error、skipped_degraded、terminal 分支不受影响。

## 测试

`tests/runtime/test_issue_6926_qa_gate_descriptive_fail.py`：叙述句/汇总行豁免、
真实失败不放行、各失败路径 hit_terms、409 detail、结构化 verdict 权威。
`tests/runtime/test_task_complete.py`：`verdict` 经 `POST /api/tasks/complete`
落库、缺省不落键。`tests/api/test_openapi_request_schema_drift.py`：契约副本一致性。