# Issue #5237 · 任务拆解（task）

| # | 任务 | 产出/验收 | 状态 |
|---|------|-----------|------|
| T1 | 绑定表 DDL（runtime 域）+ `_NEW_TABLES` 新装登记 | `grape_t_runtime_credential_repos` 表 + `(repo_key)` / `(credential_id)` 索引 | 待办 |
| T2 | 盖章迁移 `202612090002` + 存量回填 + `post_check` | 存量 `scope='repo'` 单仓行回填一条绑定；重复执行幂等 | 待办 |
| T3 | runtime public 原语：`credential_repo_keys` / `credential_repo_map` / `set_credential_repos` | 集合读写、主仓库同步、列表行带 `repo_keys` | 待办 |
| T4 | `_cred_visibility_where` 集合化（repo 分支绑定集合 ∪ 主仓库） | 绑定 B 的凭据在 `repo_keys=["B"]` 可见 | 待办 |
| T5 | mgmt 创建/切换作用域 API 支持 `repo_keys`，新增 `PUT /runtime-credentials/{cid}/repos` | 创建多仓、全量替换、owner/active/scope 校验 | 待办 |
| T6 | `_build_cred_map` / 列表 / `_make_visible_credential_fn` 带集合（含 autopilot 调用点） | 授权边界 = 绑定集合 ∪ owner | 待办 |
| T7 | `engine_select` repo 候选加绑定集合分支 | `repo=B` 时绑 A、B 的引擎进候选 | 待办 |
| T8 | 前端 `RuntimesView.vue`：创建/切换多仓输入、卡片绑定列表、增删绑定调用新端点 | 多选保存 + 增删生效 | 待办 |
| T9 | 新增 `tests/runtime/test_issue_5237_credential_multi_repo.py`（6 组用例）+ 既有相关测试回归 | 全绿 | 待办 |
| T10 | 五轴自审查 → 原子提交 → push → 建 PR → Issue 评论 → A2A QA | PR 创建、评论、A2A | 待办 |

## 依赖顺序

T1 → T2（表先存在再回填）；T3 → T4/T6/T7（原语先行）；T5 依赖 T3；T8 依赖 T5；T9 依赖 T2–T7。

## 断言纪律（SKILL 六·Best Practices）

- 时间字段只用范围断言或固定时钟，禁止毫秒级相等比较；
- 授权用例必须同时断言「在集合内可见」与「越界不可见」两侧；
- 迁移用例重复执行两次断言幂等（不以「已盖章」代替行为正确）。