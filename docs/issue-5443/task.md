# Task: Issue #5443 跨流水线移交默认指令按目标场景节点语义适配

- [ ] T1 新增 `src/kernel/handoff_instruction.py`：集中映射 + 尾句生成。
- [ ] T2 `issues.py::handoff_issue` 使用目标场景 issue 节点技能生成尾句。
- [ ] T3 `webhook.py::_cross_pipeline_handoff` 空 context 兜底使用同一映射。
- [ ] T4 中英文 `a2a_context` 词条同步校准。
- [ ] T5 新增单测覆盖映射与两条 handoff 路径。
- [ ] T6 运行相关测试 + lint + check-arch。