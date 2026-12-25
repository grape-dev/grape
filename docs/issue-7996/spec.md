# Issue #7996 — 修复 14 个前端 tests/js/ 回归用例

Target Branch: dev-liufei

## Objective
在 dev-liufei 上修复 14 个已接入 CI 的 tests/js/ 回归用例，使门禁恢复全绿；不删除、不 skip 原有用例。

## Scope (In)
- 逐一复现 14 个用例并定位失败断言对应的当前源码。
- 真实行为回退修复前端源码；模板/样式/导航重构后的过时断言按等价语义同步。
- 覆盖：test_app_deeplink、test_issue_3733_autopilot_not_dispatchable、test_issue_4707_agent_status_card、
  test_issue_5415_event_stage_badge、test_issue_5483_repo_org_scope、test_issue_6099_chat_pr_issue_linkify、
  test_issue_6765_default_tasks、test_issue_6916_skills_tab_restore、test_issue_7037_half_hosted_beacon、
  test_issue_7037_repo_managed_single_source、test_org_scope_repo_dropdown、test_runtimes_row_click_detail、
  test_sandbox_platform_buttons_manifest、test_scene_display_name_and_pin。

## Out of Scope
- 不删除/skip 原有用例；不削弱安全与组织范围守卫。
- 不改 CI workflow 配置。

## Acceptance Criteria
- 14 个用例逐一 `node tests/js/<file>` 退出码 0。
- 逐项说明「修复真实代码回退」或「同步重构后等价断言」。
- 改动前端源码后，缓存版本棘轮与语法门禁通过。