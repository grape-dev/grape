# Issue #4041 · Plan — 实现方案

## 判定层（单一判官）

`src/api/scene_skill_scope.py`
- `evaluate` 显式 `skill_id` 分支：`scope == "user"` 时 `ok=True`（唯一放行通道），
  回填 `actual_scope/owner_id`；`_result` 统一投影 `skill_scope`/`owner`/`is_user_skill`。
- 按名分支维持拒绝（`get_skill_scope_info` 对 user 返回 `matched=False`），产出 `rebind_candidates`。
- 四入口（保存/apply/audit/dispatch/precheck/detail）继续只调用 `evaluate`，不复制判定。

## 保存 / 派发

`src/domains/mgmt/routes/scenes.py`
- `_scene_node_scope_check`：detail 节点与 `scope_check` 补 `skill_scope`/`owner`/`is_user_skill`。
- `_validate_scene_skill_scope` / `_persist_scene_skill_ids` 无需分叉：判官放行后按 id 固化。

## 跨仓剥离

- 新增 `_strip_personal_skills`：以 `evaluate` 探测节点实际 scope，`user` 档清
  `skill_id`/`skill` 并把原名写入 `skill_pending`，返回回执清单。
- `copy_scene`、`apply_market_scene`、`experience_market_scene` 在 rebase 后、校验前调用。
- 市场应用响应增加 `cleared_skills`；复制复用既有 `cleared_skills` 回执。

## 前端 / 文档

`DashboardView.vue` + `shell/locales/{zh,en}/dashboard.json`
- user 分组风险条、个人技能徽标、选中二次确认（`skillConfirm`）、场景卡聚合徽标。
- 嵌套 i18n key `dv2.skill_user_*`；按 i18n ratchet 规则 bump 四页 cacheVer + 指纹。
- `help/api/06-scenes.md` 与 OpenAPI（`regenerate_openapi.py` → `shell/openapi.json`）同步。

## 测试

- Python：判官显式/按名、detail 投影、派发门禁、剥离、复制。
- JS：源码级断言前端风险条/确认/徽标/i18n。
- 既有 #1758/#1564/#1721 用例按新口径更新。