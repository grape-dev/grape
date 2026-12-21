# Plan: Issue #6530

## 实现路径

1. `src/api/qa_gate.py`
   - `_QA_EXPLICIT_VERDICT_RE` / `_explicit_text_verdict`：解析结论正文首处
     `verdict=PASS|FAIL|skipped`（含 `QA verdict=PASS` 前置修饰）。
   - `_qa_verdict_with_source`：在既有 `_qa_verdict_source` 前插入显式文本判据，返回判定来源
     （status/explicit/structured/text/skipped/next_step/unknown）；`_qa_verdict_source`
     保留两元组兼容签名。
   - `_verdict_consistent_reason`：正文含显式 verdict 时不再被文本否定词扫描改写。
   - `latest_qa_event` / `_qa_event_pr_number`：从 qa 事件 payload 取被审 PR 号。
   - `_issue_inflight_pr`：扫 Issue 唯一 open PR（结构化关联 + 被审 head 收敛），不唯一返回 0。
   - `annotate_qa_failure`：PR 关联优先显式 PR / 被审 PR，其次唯一在途 PR，否则输出「未关联」。
   - `override_qa_conclusion`：写入人工 QA 结论事件（pass/fail/clear），事件即审计留痕。
2. `src/domains/runtime/routes/issues.py`
   - `POST /{issue_id}/qa-conclusion`，qa/sre 会话调用，校验 verdict/reason，落事件并写审计。
3. `src/api/git_repo_api.py`
   - pre-merge QA 409 文案与 detail 增加 `verdict_source`。
4. `src/api/frontend/shell/openapi.json`
   - 重新生成，登记新端点。

## 关键决策

- 显式 verdict 是 QA 自身结论，优先于文本否定词扫描；旧格式无显式标记时仍回退文本判定并标注来源。
- 门禁评论 PR 关联改为「被审 PR → 唯一在途 PR → 未关联」，杜绝任取最近 PR。
- 重登记/解除复用 events 表作为唯一真源与审计载体，不新增表。

## 测试

`tests/runtime/test_issue_6530_qa_verdict_authority.py` 覆盖 PASS 含否定词、显式 FAIL、多轮覆盖、
PR 关联错挂、未关联、解除/重登记。