# 需求与验收（Issue #8029）

- 目标：把 13 处硬编码角色语义特判改为 `to_role(x)` 归一后按 `src/kernel/agent_roles.py` 属性集合判定。
- 行为：默认保持旧命中集合；仅 #2/#11 采用追加式匹配，保留原词法子串并追加 `DEPLOY_TARGET` 角色路径。
- 红线：不改 SQL 字面量、不改对外值格式（stage 名/旧名输出经 `role_to_legacy` 回写）、不改展示层。
- 交付：代码改动、`tests/runtime/test_b2_semantic_parity.py` 对照测试、`docs/issue-8029/value-set-matrix.md`。