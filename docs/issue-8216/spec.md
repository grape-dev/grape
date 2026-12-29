# Spec: Issue #8216 — 技能详情按名称/仓库作用域解析与可行动错误

## Objective

让 `grape skills detail --skill_id <技能名>` 在会话绑定仓库上下文内把技能名解析为数字 skill_id（如 `issue-cli-1` → 5138），无需显式携带 `--repo`；解析失败返回包含补 `--repo` 或改用数字 skill_id 指引的可行动 404。

## Scope

### In Scope

- `src/domains/mgmt/routes/skills.py` `get_skill_detail_by_id`：`repo` 缺省时回退会话绑定仓库（`bound_repo_key(user)`），显式 `repo` 始终优先；保持 `resolve_skill_id` 的 user > repo > official 口径与归属/可见性校验。
- 恢复 `#4260` 对空值/`undefined`/`null` 哨兵的 400 拦截，避免落成名称解析 404。
- 名称解析失败返回 404，文案包含「补充 --repo <owner/repo> 或改用数字 skill_id」指引。
- 回归用例覆盖绑定仓库按名命中、跨仓同名隔离、显式 repo 优先、无绑定仓库维持现状、可行动 404。

### Out of Scope

- #7874 已交付的技能物化完整性校验、zip 源重拉与 Notice skill_id。
- grape CLI 侧改动（联动跟踪 grape-cli #868）。
- 非技能查询类接口的通用名称解析改造。

## Acceptance Criteria

- [ ] 绑定仓库会话省略 `repo` 按技能名查询命中仓库级技能并返回 200。
- [ ] 显式 `repo` 参数优先于会话绑定仓库；无绑定仓库时保持本人 user 技能优先与 official 兜底。
- [ ] 跨仓同名技能不会误命中非绑定仓库，归属/可见性校验保持不变。
- [ ] 名称解析失败返回 404（不返回 422），文案含 `--repo` 与数字 `skill_id` 指引。
- [ ] 新增回归用例与相关现有测试通过。
