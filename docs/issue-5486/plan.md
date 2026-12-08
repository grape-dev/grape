# Plan: Issue #5486

## 方案

不改预检判定逻辑（已验证正确），改交付链路 + 发布门禁 + 报错文案 + 可见性四处。

### 1. 交付一致性（`scripts/release_pack.py`）

- 新增 `_local_skill_items()`：把仓库内 `.grape/skills/org/*` 加入 skills 子包；
- `_skill_pack_items()` = grape-skills 全量 + 本地保留技能；
- grape-skills 仓库缺失时仍打包本地 org（不再直接 `return None`）。

### 2. 发布前置校验（`scripts/deploy_preflight.py`）

- `check_org_skill_bundles()`：org 三包存在且 SKILL.md + references 完整；
- `check_pipeline_skills()`：展开 `configs/pipelines.json` 全量节点技能，逐个复用
  `verify_skill_materializable`（唯一判据），缺失项输出「场景/节点/技能/reason」；
- 默认阻断，新增 `--warn-only`、`--pipelines`、`--skills-root`。

### 3. 报错分层（`src/domains/runtime/scene_precheck.py`）

- `_skill_failure_layer()`：被 pipelines.json / skill-description 引用 → `platform`，否则 `user`；
- 仅改 `skill_unresolvable` 的 message/suggestion；fail-open 语义不变。

### 4. 场景可见性

- `scene_skill_readiness()`：复用 `evaluate` + `_skill_resolvable`，输出 `{ready, missing}`；
- `/scenes` 与 `/scenes/with-pipeline` 对 org 场景补 `ready` / `missing_skills`；
- 前端 `IssuesView.vue` 场景下拉 `:disabled="s.ready === false"` 并标注「未就绪」+ 替代路径。

## 测试

- `tests/api/test_issue_5486_pipeline_skill_gate.py`：门禁失败/warn-only/CLI 非零退出/org 包检查；
- `tests/mgmt/test_issue_5486_scene_precheck_layers.py`：报错分层 + readiness；
- `tests/mgmt/test_issue_5486_scenes_list_ready.py`：org ready=false、standard 不受影响；
- `tests/api/test_issue_5486_release_pack_org_skills.py`：skills 子包含 org 三包；
- `tests/js/test_issue_5486_scene_ready.js`：前端置灰与替代路径文案。