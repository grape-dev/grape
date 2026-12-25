# 值域差集矩阵（Issue #8001 / M1-B1）

基线：`dev @ 7419ed645bf19bb18b7b4fb05f3306aeba5ca8a1`
内核唯一来源：`src/kernel/agent_roles.py`（`ROLES = (aligner, planner, generator, validator, releaser)`；旧名 `vod/issue/coding/qa/sre`；`NON_ROLE_AGENTS = (chat, auto, org)`）

本矩阵覆盖代码盘点得到的 16 套角色值域，作为 B2 逐处语义决策输入。B1 只改来源、不改值域；标 `收编` 的条目在本 PR 内改为 kernel 派生，值域逐成员不变，标 `待 B2` 的条目本 PR 不改。

## 16 套值域清单

| # | 符号 | 位置 | 类型/有序 | 值域成员 | vs 五旧名差集 | B1 动作 |
|---|------|------|-----------|----------|----------------|---------|
| 1 | `DISPATCHABLE_AGENTS` | `src/api/pipeline_constants.py:53` | tuple / 有序 | vod, issue, coding, qa, sre | 无 | 收编 |
| 2 | `KNOWN_AGENT_ROLES` | `src/domains/runtime/engine/engine_select.py:62` | set | vod, issue, coding, qa, sre, chat | +chat | 收编 |
| 3 | `AGENT_TYPES` | `src/domains/mgmt/routes/agents.py:26` | list / 有序 | vod, issue, coding, qa, sre | 无 | 收编 |
| 4 | `AGENT_ORDER` | `src/domains/runtime/routes/pipeline.py:85` | list / 有序 | vod, issue, coding, qa, sre | 无 | 收编 |
| 5 | `_VALID_TAGS` | `src/domains/runtime/storage/scene_sync.py:86` | set | vod, issue, coding, qa, sre, chat | +chat | 收编 |
| 6 | `VALID_AGENT_TYPES`（上传局部） | `src/domains/mgmt/routes/skills.py:1665` | set | vod, issue, coding, qa, sre, chat, auto | +chat, +auto | 收编 |
| 7 | `VALID_SKILL_AGENT_TYPES` | `src/domains/mgmt/routes/skills.py:1928` | set | vod, issue, coding, qa, sre, chat, auto | +chat, +auto | 收编 |
| 8 | `VALID_AGENT_TYPES`（知识） | `src/domains/mgmt/routes/knowledge.py:341` | set | vod, issue, coding, qa, sre, chat | +chat | 收编 |
| 9 | `_OFFICIAL_AGENT_TYPES` | `src/kernel/config.py:985` | tuple / 有序 | vod, issue, coding, qa, sre, chat, auto, org | +chat, +auto, +org | 收编 |
| 10 | `_SCOPE_AGENTS` | `src/kernel/scene_custom_env.py:76` | tuple / 有序 | all, vod, issue, coding, qa, sre | +all | 收编 |
| 11 | `STAGE_WHITELIST` | `src/domains/runtime/migrations/issue_stage_backfill.py:49` | tuple / 有序 | vod, issue, coding, qa, sre, done | +done | 收编 |
| 12 | `_GIT_AGENTS`（清理） | `src/domains/runtime/engine/cleanup.py:215` | tuple / 有序 | vod, issue, coding, qa, sre | 无 | 收编 |
| 13 | `_GIT_AGENTS`（仓库操作） | `src/domains/runtime/engine/repogit.py:33` | tuple / 有序 | coding, qa, sre | -vod, -issue（收窄） | 收编（保持收窄） |
| 14 | `_WORKSPACE_GIT_AGENTS` | `src/domains/runtime/engine/dependency_check.py:25` | tuple / 有序 | vod, issue, coding, qa, sre | 无 | 待 B2 |
| 15 | `CLI_REFERENCE_ROLES` | `src/domains/runtime/engine/skill_materialize.py:635` | frozenset | vod, issue, coding, qa, sre, chat | +chat | 待 B2 |
| 16 | `valid_agents`（场景环境探测） | `src/domains/mgmt/scene_env_detect.py:337` | set | vod, issue, coding, qa, sre | 无 | 待 B2 |

## 差集矩阵（chat / auto / org / done / all 成员资格）

| # | 值域 | 五角色 | chat | auto | org | done | all |
|---|------|--------|------|------|-----|------|-----|
| 1 | DISPATCHABLE_AGENTS | 5 | - | - | - | - | - |
| 2 | KNOWN_AGENT_ROLES | 5 | ✓ | - | - | - | - |
| 3 | AGENT_TYPES | 5 | - | - | - | - | - |
| 4 | AGENT_ORDER | 5 | - | - | - | - | - |
| 5 | _VALID_TAGS | 5 | ✓ | - | - | - | - |
| 6 | VALID_AGENT_TYPES（skills 上传） | 5 | ✓ | ✓ | - | - | - |
| 7 | VALID_SKILL_AGENT_TYPES | 5 | ✓ | ✓ | - | - | - |
| 8 | VALID_AGENT_TYPES（knowledge） | 5 | ✓ | - | - | - | - |
| 9 | _OFFICIAL_AGENT_TYPES | 5 | ✓ | ✓ | ✓ | - | - |
| 10 | _SCOPE_AGENTS | 5 | - | - | - | - | ✓ |
| 11 | STAGE_WHITELIST | 5 | - | - | - | ✓ | - |
| 12 | _GIT_AGENTS（cleanup） | 5 | - | - | - | - | - |
| 13 | _GIT_AGENTS（repogit） | 3（coding/qa/sre） | - | - | - | - | - |
| 14 | _WORKSPACE_GIT_AGENTS | 5 | - | - | - | - | - |
| 15 | CLI_REFERENCE_ROLES | 5 | ✓ | - | - | - | - |
| 16 | valid_agents（scene_env_detect） | 5 | - | - | - | - | - |

## B1 派生口径

- 五旧名：`tuple(role_to_legacy(r) for r in ROLES)`；列表型用 `[role_to_legacy(r) for r in ROLES]`。
- 含 `chat`/`auto`/`org`：在五旧名基础上追加 `NON_ROLE_AGENTS` 中对应成员。
- 含 `done` / `all`：在五旧名基础上追加该成员，保持原位置与顺序。
- `repogit._GIT_AGENTS`：只从内核 `ROLE_GENERATOR`/`ROLE_VALIDATOR`/`ROLE_RELEASER` 派生，保持 `coding/qa/sre` 收窄，不扩大为五名。