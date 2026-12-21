# Task: Issue #6989

> Issue #6989 | 配套: spec.md / plan.md

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 引用标记拆分 + 降级说明正文单一来源 | `src/domains/runtime/engine/skill_materialize.py` | ☐ |
| 2 | 云沙箱技能物化：标记识别、完整性判定、路径校验、失败降级 | `src/domains/runtime/agents/materializer/skill.py` | ☐ |
| 3 | search_skills 取数覆盖 official/repo/user + 复用读授权谓词 | `src/domains/mgmt/routes/skills.py` | ☐ |
| 4 | 命名查询登记（可移植 + `%s` 双档） | `src/domains/runtime/public/__init__.py` | ☐ |
| 5 | 物化链路测试 | `tests/runtime/test_issue_6989_skill_scope_materialize.py` | ☐ |
| 6 | 检索链路测试（含鉴权边界） | `tests/api/test_issue_6989_skills_search_scope.py` | ☐ |
| 7 | 回归：既有 skills 授权/资产解耦/技能分类用例 + lint + 查询名门禁 | — | ☐ |

## 验收对照

- AC1 工作区技能文件实际存在且与注入变量一致 → 任务 1/2/5
- AC2 失败携带可读降级原因 → 任务 1/2/5
- AC3 repo/user 可被 search 命中（含鉴权边界）→ 任务 3/4/6
- AC4 定时任务场景无需 ZIP/skills API 兜底 → 任务 2/5
- AC5 现有测试通过 + 新增覆盖 → 任务 7
