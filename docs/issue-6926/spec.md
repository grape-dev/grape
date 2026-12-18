# Issue #6926 — QA 合入门禁文本分类误判

## 目标

结论文本中描述被修对象的「失败」字面（如「解析失败文案」）被 `_QA_FAIL_TERMS`
裸子串命中判 `verdict=fail`，使 QA 实为「审查通过」的干净 PR 被合入门禁 409
拦截。修复后描述性失败字面不参与质量失败判定，真实失败项仍拦截。

## In Scope

- `src/api/qa_gate.py`：描述性失败字面在**全部**失败语义规则前统一剔除，覆盖
  「失败/错误/报错/异常 + 文案/提示/信息/描述/原因/日志/截图/消息/报告等」及英文
  「failure/error + message/log/output」；项数汇总规则逐段剔除，避免「N 项（解析
  失败文案）」绕过豁免。
- `src/api/qa_gate.py`：抽取失败词命中明细 `hit_terms`，随 `qa_gate_check`
  结果透出；项数汇总、否定式通过、汇总词、失败词表等各失败路径均给出命中片段。
- 合入门禁 409：`detail` 带 `hit_terms`，message 给出命中词。
- qa 完成回执：`POST /api/tasks/complete` 接受 `verdict` 并写入事件
  `structured_output`，结构化 verdict 作为权威取值。
- 契约：`TaskSelfCompleteBody` 两份 openapi 副本同步 `verdict`，纳入请求 schema
  drift 守卫。

## Out of Scope

- 不改真实失败词（不通过/驳回/需整改/禁止合入/失败率/测试失败）的语义；
- 不动 skipped_degraded 与 infra 中断 fail-open；
- 不重构门禁调用点；
- 不在 Issue 失败标注评论中新增命中词行（命中词仅随 409 回执透出）。

## 验收

- 复现文本（含「解析失败文案」+「审查通过」）判 pass；
- 描述性失败字面置于 Standards/Spec 项数汇总行内同样判 pass；
- 真实失败项仍判 fail;
- 失败路径的 `hit_terms` 非空，`qa_gate_check` 透出、409 `detail.hit_terms` 含命中失败词；
- `structured.verdict` 优先于文本分类（显式 `verdict=` 仍最高），回执经
  `POST /api/tasks/complete` 落库；
- 既有 qa_gate 用例全绿。