# Plan: Issue #5443 跨流水线移交默认指令按目标场景节点语义适配

## 设计
新增 `src/kernel/handoff_instruction.py`，集中维护映射与尾句生成，供两条移交路径共用：

- `_SKILL_INSTRUCTION_MAP`：`(技能前缀, 类别, 动作短语)` 元组，单一来源。
- `classify_skill(skill)`：技能归一到 `(dev|review, phrase)`；支持 `issue-cli` / `issue-cli-1` 前缀匹配。
- `issue_node_skill(nodes)`：取 `tag|id == "issue"` 节点的 `skill`（id 优先）。
- `resolve_issue_handoff_instruction(nodes)`：返回 `{skill, kind, instruction, mentions_spec}`。

放 kernel 域：不 import 任何 domains 模块，避免 R5 模块级环；路由可直接 import。

## 落点
1. `src/domains/runtime/routes/issues.py::handoff_issue`
   - 解析目标场景 cfg 的 nodes，按 issue 节点技能生成尾句替换固定文案。
2. `src/domains/runtime/routes/webhook.py::_cross_pipeline_handoff`
   - 空 context 兜底改用同一映射；仅开发类追加「Spec 参考」，复盘/兜底不再预设 Spec。
3. `src/api/frontend/shell/locales/{zh,en}/issues.json`
   - `a2a_context` 改为条件化措辞，不再固定「确认 Spec」。

## 不变项
- 路由、目标场景解析、vod 校验、幂等/防重复、事件留痕。
- 目标场景节点技能解析复用现有 `target_cfg["nodes"]`。

## 测试
- `tests/runtime/test_issue_5443_handoff_instruction.py`
  - 映射单测：dev / review / fallback。
  - `handoff_issue`：目标场景 issue 节点技能决定 context。
  - `_cross_pipeline_handoff` 空 context 兜底：review 不含 Spec、dev 保留 Spec。
  - i18n 词条不含无条件「确认 Spec」固定断言。