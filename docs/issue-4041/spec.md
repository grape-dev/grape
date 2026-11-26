# Issue #4041 · Spec — 场景节点允许显式绑定个人级技能

> 基线：`weekly-mys`。需求来源：Issue #4041 / 已发布 Spec 评论 #204186934。

## 目标

repo 级场景节点允许**显式**绑定 `scope=user` 的个人技能，并显式告知「全仓共享依赖个人资产」风险；
跨仓复制/市场应用剥离他人个人技能。按名解析永不隐式回退 user 档。

## 范围

1. `scene_skill_scope.evaluate`：有效 `skill_id` + `scope=user` 放行；按名仍拒绝；
   `detail`/`scope_check` 返回 `skill_scope`/`owner`/`is_user_skill`。
2. 保存、`apply_scene`、派发门禁一致走同一判官；按名冲突仍 400 + `rebind_candidates`。
3. 前端：user 分组风险条、选中二次确认、节点/详情/场景卡「个人技能·所有者」徽标、zh/en i18n。
4. 跨仓复制/市场应用：user 档清 `skill_id`、原名进 `skill_pending`，回执列剥离节点。
5. `help/api/06-scenes.md` 与 OpenAPI 描述同步。

## 非目标

技能包格式、场景 scope 改 user、按名回退 user、chat/agent 会话口径、手改 static-dist。

## 验收

- 显式 user 场景 `resolvable=true`，`is_user_skill=true` 且 owner 可见；非所有者派发放行。
- 按名同名场景仍 400 + `rebind_candidates`。
- 跨仓复制/市场应用 user 节点剥离为 `skill_pending`，目标仓无他人 `skill_id`。
- 双主题 1440x900 前端提示/确认/徽标 + zh/en 文案。
- `tests/mgmt/test_issue_4041_scene_user_skill.py` 与 `tests/js/test_issue_4041_scene_user_skill.js` 覆盖。