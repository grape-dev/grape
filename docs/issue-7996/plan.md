# Issue #7996 — 方案设计

## 分类处置

| 用例 | 分类 | 处置 |
|------|------|------|
| test_app_deeplink | 同步等价断言 | 无 hash 默认视图已改为对话页 chat，同步 7i 断言 |
| test_issue_3733_autopilot_not_dispatchable | 同步等价断言 | 启停圆点类名重构为 apv-state-off |
| test_issue_4707_agent_status_card | 同步等价断言 | 详情收敛为单挂载点，挂载点计数同步为 1 |
| test_issue_5415_event_stage_badge | 同步等价断言 | 事件页阶段徽标保留、迷你进度条已随重构移除，断言改为徽标与阶段派生 |
| test_issue_5483_repo_org_scope | 修复真实代码回退 + 同步等价断言 | 恢复 app.js 个人空间只保留个人仓库与选仓反向对齐组织；触发器件显示短仓名、大厅入口 nav('chat') 同步 |
| test_issue_6099_chat_pr_issue_linkify | 同步等价断言 | 会话头标题改为内联 linkifyIssueNumbers(esc(...), conv.repo_key) |
| test_issue_6765_default_tasks | 同步等价断言 | 无 hash 默认视图改为 chat，静态高亮改为 nav 动态设置 |
| test_issue_6916_skills_tab_restore | 修复真实代码回退 | 恢复 app.js 失焦恢复时跳过 skills 视图重渲染 |
| test_issue_7037_half_hosted_beacon | 同步等价断言 | A2A 派发守卫已随重构迁至 runtime/a2a_dispatch.py，断言改查该模块 |
| test_issue_7037_repo_managed_single_source | 同步等价断言 | 卡片别名包装 is_local_demo 后仍委托 isRepoManaged，断言允许包装并保留单一来源约束 |
| test_org_scope_repo_dropdown | 修复真实代码回退 | 同 app.js 个人空间组织作用域过滤恢复后通过 |
| test_runtimes_row_click_detail | 同步等价断言 | 引擎表行重构为卡片网格，断言改为卡片行点击与内联控件 .stop |
| test_sandbox_platform_buttons_manifest | 同步等价断言 | 扫描按钮增加 scope 条件；写死平台名守卫收窄到扫描能力区块，新增 cubesandbox 提示卡不属能力判定 |
| test_scene_display_name_and_pin | 同步等价断言 | 置顶状态由 badge 改为切换按钮 :class/aria-pressed 绑定，断言同步 |

## 前端资产版本
修改 src/api/frontend/shell/js/app.js：
- shell/index.html app.js?v= 394 → 395
- tests/api/test_frontend_cache_version_ratchet.py FROZEN 与 APP_JS 同步更新