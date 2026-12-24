"""前端 chunk 源指纹棘轮：chunk 的构建输入变了、缓存键却没跟着变时必须红。

守卫把「chunk 的真实构建输入 + 源内容指纹」与两套缓存键绑在一起：

  · 真实构建输入 = `vite.config.js` 的 rollup entry（`src/views/entries/<name>.js`）
    及其递归 import 的相对 / `@/` 别名 `.js`/`.vue` 文件；
  · entry 运行时注入的 `assets/bridge.css`、`assets/ag-ui.css`（AG 组件样式聚合）、
    `assets/viewcss/<name>.css` 同样是该 chunk 的输入，另算一条 CSS 指纹；
  · 页面 `<script src=...?v=K>` 与 entry 运行时注入的 CSS `?v=K` 是两套缓存键，
    各自绑指纹：源变要抬页面键，注入的 CSS 变要抬注入键。

两张冻结表：
  · `FROZEN`  = 当前树的（页面键, 注入键, 源指纹, 源清单）——源一变更就红；
  · `SHIPPED` = 浏览器手上可能已有的那一版（页面键, 注入键, 源指纹, CSS 指纹）。
    FROZEN 的源已变、页面键却仍是 SHIPPED 里的值 → 红；注入 CSS 的指纹变了、
    注入键没抬 → 红。它堵的是「改了源、只重冻指纹、`?v=` 原地不动」。
    健康树上两张表逐字段相同；抬档时一起更新，这是唯一被允许的更新方式。
    「两表同抬版本再一起重冻指纹」属越权重写：浏览器实持的 tuple 是仓外事实，
    守卫不设防（显式登记为不设防项）。

解析口径与缓存键摘要口径在 `scripts/frontend_bundle_source.py`，抬档生成器
`scripts/recompute_frontend_bundle_ratchet.py` 复用同一份实现。
"""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from frontend_bundle_source import ENTRIES, NO_PAGE, bundles, entries  # noqa: E402

# 冻结：chunk -> (页面 ?v=, 注入 CSS 的 ?v=（未注入为 None）, 源内容指纹前 16 位, 源清单)
# 任一键或源头（源指纹/源清单）变化，都必须同步改冻结表与对应页面的 ?v=。
FROZEN = {
    "account-view.js": ("8ff8066b", None, "f9e2a4b497ad8e2b", ["components/BindDialog.vue", "components/CredRepoRow.vue", "components/PatDialog.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/TinyLoadingTip.vue", "lib/onboard.js", "views/AccountView.vue", "views/ImChannel.vue", "views/LlmCredManager.vue", "views/entries/account-view.js"]),
    "admin-view.js": ("b3fa45fa", None, "4089409aa8f03983", ["components/GwIconSprite.vue", "components/ui/AGButton.vue", "components/ui/AGHelp.vue", "components/ui/AGModal.vue", "components/ui/AGPill.vue", "composables/useAdminApi.js", "composables/useGlobalWorkersActions.js", "composables/useGlobalWorkersApi.js", "composables/useGlobalWorkersData.js", "composables/useGlobalWorkersState.js", "composables/useI18n.js", "lib/bot-summary.js", "views/AdminAuthz.vue", "views/AdminChannels.vue", "views/AdminGlobalWorkersTabs.vue", "views/AdminPlatforms.vue", "views/AdminSystemLlm.vue", "views/AdminView.vue", "views/components/AdminGlobalWorkers/CommandModal.vue", "views/components/AdminGlobalWorkers/OverviewLanding.vue", "views/components/AdminGlobalWorkers/ProviderDetail.vue", "views/components/AdminGlobalWorkers/ProviderForm.vue", "views/components/AdminGlobalWorkers/ProviderList.vue", "views/components/AdminGlobalWorkers/ProviderOverview.vue", "views/components/AdminGlobalWorkers/RiskPopover.vue", "views/components/AdminGlobalWorkers/RowMenu.vue", "views/components/AdminGlobalWorkers/SandboxPanel.vue", "views/components/AdminGlobalWorkers/TemplatePanel.vue", "views/components/AdminGlobalWorkers/WorkerForm.vue", "views/components/AdminGlobalWorkers/WorkerList.vue", "views/components/AdminGlobalWorkers/display.js", "views/components/AdminGlobalWorkers/global-workers.css", "views/components/ProviderTable.vue", "views/components/ValidationBadge.vue", "views/components/WorkerTable.vue", "views/entries/admin-view.js"]),
    "agent-view.js": ("692f1aa2", None, "982e41a099378beb", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/engineMeta.js", "lib/event-receipt-status.js", "lib/stage-meta.js", "views/AgentView.vue", "views/entries/agent-view.js"]),
    "autopilot-view.js": ("b6416c5d", 'b86391f1', "bac92043a87ccec6", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/pollGuard.js", "lib/repo-key.js", "lib/repo-provider.js", "styles/bridge.css", "views/AutopilotView.vue", "views/entries/autopilot-view.js"]),
    "chat-view.js": ("9b3eccf4", None, "c084a7af8761cf82", ["components/ui/TinyLoadingTip.vue", "lib/constants.js", "lib/features.js", "lib/onboard.js", "views/ChatView.vue", "views/entries/chat-view.js"]),
    "dashboard-view.js": ("007834e8", '4d21cc3e', "6e7167697bbd6c45", ["components/AGSearchSelect.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/branchFilter.js", "lib/credential-health.js", "lib/features.js", "lib/linked-repo.js", "lib/repo-key.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "lib/ringArc.js", "styles/bridge.css", "views/DashboardView.vue", "views/entries/dashboard-view.js"]),
    "event-view.js": ("b73b4412", 'b165335d', "52c02906597891cd", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/constants.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/pollGuard.js", "lib/stage-meta.js", "styles/bridge.css", "views/EventView.vue", "views/entries/event-view.js"]),
    "feedback-dialog.js": ("1ae3f8fb", None, "06a085e6d368285b", ["views/FeedbackDialog.vue", "views/entries/feedback-dialog.js"]),
    "forgot-view.js": ("9a7dc5b3", None, "127d7af7aacb43f7", ["views/ForgotView.vue", "views/entries/forgot-view.js"]),
    "im-channel.js": ("a80d8ef4", None, "dac650523c5dc256", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/onboard.js", "views/ImChannel.vue", "views/entries/im-channel.js"]),
    "issues-view.js": ("9aebfad2", None, "6dc3c1cb0d126557", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/agentStatusCard.js", "lib/boardRound.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/personalOrg.js", "lib/pollGuard.js", "lib/qaVerdict.js", "lib/repo-key.js", "lib/repo-scope.js", "views/IssuesView.vue", "views/entries/issues-view.js"]),
    "knowledge-view.js": ("233cb180", None, "0ccc1aefb1f16b74", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "views/KnowledgeView.vue", "views/entries/knowledge-view.js"]),
    "login-view.js": ("d2bee52d", '1737f541', "a7357f40989710c1", ["views/LoginView.vue", "views/entries/login-view.js"]),
    "my-feedback-detail.js": ("f2bc0e2a", None, "e7efc2dbf769f8ca", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedbackDetail.vue", "views/entries/my-feedback-detail.js"]),
    "my-feedback.js": ("ab1be5a4", None, "6b92cc4fc6dd3328", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedback.vue", "views/entries/my-feedback.js"]),
    "observability-view.js": ("937937cc", None, "a6d3d0c6ac286d63", ["components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "views/ObservabilityView.vue", "views/entries/observability-view.js"]),
    "onboarding-view.js": ("b6dc49c6", 'f1928125', "283d8fea7d17641b", ["components/BindDialog.vue", "styles/bridge.css", "views/OnboardingView.vue", "views/entries/onboarding-view.js"]),
    "organizations.js": ("6a9fc6f8", None, "6813862d3d809257", ["components/BindDialog.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/authzProjection.js", "views/Organizations.vue", "views/entries/organizations.js"]),
    "permissions-view.js": ("cb3daad6", None, "938433b45143650b", ["lib/authzProjection.js", "views/PermissionsView.vue", "views/entries/permissions-view.js", "views/permissions/helpers.js", "views/permissions/useKeyAdmin.js", "views/permissions/useRoleAdmin.js"]),
    "pipeline.js": ("ca81f1ad", None, "92647ae205ec57dc", ["lib/repo-key.js", "lib/stage-meta.js", "views/Pipeline.vue", "views/entries/pipeline.js"]),
    "plugins.js": ("e8ec39e1", None, "0b7dd36f5059254a", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/PluginMarketView.vue", "views/entries/plugins.js"]),
    "register-view.js": ("d6c1c1ce", None, "3358ffefb36ef8d4", ["views/RegisterView.vue", "views/entries/register-view.js"]),
    "repos-view.js": ("2c1922f9", None, "f4b5fffacc223c5d", ["components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/credential-health.js", "lib/repo-order.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "views/LlmCredManager.vue", "views/ReposView.vue", "views/SettingsView.vue", "views/TemplatesView.vue", "views/entries/repos-view.js"]),
    "runtimes-view.js": ("c6bf4583", '9db53a2f', "d39893be180ac007", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "composables/useAdminApi.js", "composables/useDevboxCredentials.js", "lib/engineMeta.js", "lib/features.js", "styles/bridge.css", "views/RuntimesView.vue", "views/components/DevboxValidationBadge.vue", "views/entries/runtimes-view.js", "views/runtime-plugin-scope.js", "views/runtime-tag-link.js"]),
    "sandbox-view.js": ("bed2db62", '120da117', "c7c947ffe29550eb", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/repo-provider.js", "styles/bridge.css", "views/SandboxView.vue", "views/entries/sandbox-view.js"]),
    "scene-market.js": ("65103842", None, "791ea7cfa1f6d9fd", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGInput.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "lib/plainTextSummary.js", "lib/ringArc.js", "lib/scene-name.js", "views/SceneApplyGuideDialog.vue", "views/SceneCard.vue", "views/SceneMarket.vue", "views/entries/scene-market.js", "views/scene-apply-guide.js"]),
    "skills-view.js": ("1814087c", None, "ffd2928a714c3c0b", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/SkillsView.vue", "views/entries/skills-view.js"]),
}


# 已发布（浏览器可能已缓存）的那一版：chunk -> (页面 ?v=, 注入 CSS 的 ?v=, 源指纹, CSS 指纹)
# 与 FROZEN 在健康树上逐字段相同；留在这里是为了让「只重冻 FROZEN」这条路径变红。
SHIPPED = {
    "account-view.js": ("8ff8066b", None, "f9e2a4b497ad8e2b", None),
    "admin-view.js": ("b3fa45fa", None, "4089409aa8f03983", None),
    "agent-view.js": ("692f1aa2", None, "982e41a099378beb", None),
    "autopilot-view.js": ("b6416c5d", 'b86391f1', "bac92043a87ccec6", 'baa4ea5506eeccf4'),
    "chat-view.js": ("9b3eccf4", None, "c084a7af8761cf82", None),
    "dashboard-view.js": ("007834e8", '4d21cc3e', "6e7167697bbd6c45", 'fe2c6d861258b082'),
    "event-view.js": ("b73b4412", 'b165335d', "52c02906597891cd", '4ccb78e1448aecc3'),
    "feedback-dialog.js": ("1ae3f8fb", None, "06a085e6d368285b", None),
    "forgot-view.js": ("9a7dc5b3", None, "127d7af7aacb43f7", None),
    "im-channel.js": ("a80d8ef4", None, "dac650523c5dc256", None),
    "issues-view.js": ("9aebfad2", None, "6dc3c1cb0d126557", None),
    "knowledge-view.js": ("233cb180", None, "0ccc1aefb1f16b74", None),
    "login-view.js": ("d2bee52d", '1737f541', "a7357f40989710c1", '9e38c73d758a8d02'),
    "my-feedback-detail.js": ("f2bc0e2a", None, "e7efc2dbf769f8ca", None),
    "my-feedback.js": ("ab1be5a4", None, "6b92cc4fc6dd3328", None),
    "observability-view.js": ("937937cc", None, "a6d3d0c6ac286d63", None),
    "onboarding-view.js": ("b6dc49c6", 'f1928125', "283d8fea7d17641b", 'a80189254212b69f'),
    "organizations.js": ("6a9fc6f8", None, "6813862d3d809257", None),
    "permissions-view.js": ("cb3daad6", None, "938433b45143650b", None),
    "pipeline.js": ("ca81f1ad", None, "92647ae205ec57dc", None),
    "plugins.js": ("e8ec39e1", None, "0b7dd36f5059254a", None),
    "register-view.js": ("d6c1c1ce", None, "3358ffefb36ef8d4", None),
    "repos-view.js": ("2c1922f9", None, "f4b5fffacc223c5d", None),
    "runtimes-view.js": ("c6bf4583", '9db53a2f', "d39893be180ac007", '6eab273f7df08b1d'),
    "sandbox-view.js": ("bed2db62", '120da117', "c7c947ffe29550eb", 'aff60e2208880795'),
    "scene-market.js": ("65103842", None, "791ea7cfa1f6d9fd", None),
    "skills-view.js": ("1814087c", None, "ffd2928a714c3c0b", None),
}





def test_every_entry_is_covered():
    """vite 的 entry 清单与守卫覆盖面必须一致：vite 产出的 chunk 全在棘轮内。"""
    declared_entries = entries()
    assert declared_entries, "vite.config.js 未解析出任何 entry"
    on_disk = {p.name for p in ENTRIES.glob("*.js")}
    declared = {e.name for e in declared_entries.values()}
    assert on_disk == declared, (
        f"views/entries/ 与 vite.config.js 不一致："
        f"仅磁盘={sorted(on_disk - declared)} 仅配置={sorted(declared - on_disk)}")
    assert set(SHIPPED) == set(FROZEN), (
        f"SHIPPED 与 FROZEN 的 chunk 集合不一致：仅 FROZEN={sorted(set(FROZEN)-set(SHIPPED))} "
        f"仅 SHIPPED={sorted(set(SHIPPED)-set(FROZEN))}")
    unlinked = sorted(b for b, row in bundles().items() if row[0] == NO_PAGE)
    assert not unlinked, f"这些 chunk 没有任何壳页以 ?v= 引用（无从判缓存）：{unlinked}"
    # 抬档忘更 SHIPPED：页面键/注入键/源指纹必须逐 chunk 相同。一旦分叉，
    # 该 chunk 的 SHIPPED 锚点会因 `ver == s_ver` 恒不成立而永久短路，
    # 静默复发难以察觉，当场拦。
    for b in sorted(FROZEN):
        assert SHIPPED[b][:3] == FROZEN[b][:3], (
            f"{b}: 抬档必须 FROZEN 与 SHIPPED 一起更新："
            f"SHIPPED={SHIPPED[b][:3]} FROZEN={FROZEN[b][:3]}（分叉会让 SHIPPED 锚点永久失效）")


def test_bundle_source_fingerprints_are_frozen():
    actual = bundles()
    problems = []
    for bundle, frozen in FROZEN.items():
        if bundle not in actual:
            problems.append(f"{bundle}: vite.config.js 已不再产出该 chunk（删了要同步冻结表）")
            continue
        ver, css_ver, sha, srcs, css_sha = actual[bundle]
        f_ver, f_css_ver, f_sha, f_srcs = frozen
        if ver != f_ver:
            problems.append(f"{bundle}: 页面引用键={ver} 冻结={f_ver}")
        if css_ver != f_css_ver:
            problems.append(f"{bundle}: 入口注入的 CSS 键={css_ver} 冻结={f_css_ver}")
        if srcs != f_srcs:
            problems.append(f"{bundle}: 源清单变化 实际={srcs} 冻结={f_srcs}")
        if sha != f_sha:
            problems.append(
                f"{bundle}: 源内容指纹变化（{f_sha} → {sha}）——改了源文件就必须抬页面 "
                f"`?v=` 并同步 FROZEN 与 SHIPPED")
        shipped = SHIPPED.get(bundle)
        if not shipped:
            continue
        s_ver, s_css_ver, s_sha, s_css_sha = shipped
        if sha != s_sha and ver == s_ver:
            problems.append(
                f"{bundle}: 源已变但仍沿用已发布（浏览器可能缓存）的页面 ?v={ver}——"
                f"必须抬档，并把 FROZEN 与 SHIPPED 一起更新")
        if css_sha and s_css_sha and css_sha != s_css_sha and css_ver == s_css_ver:
            problems.append(
                f"{bundle}: 注入的 CSS 内容已变但仍用 ?v={css_ver}——entry 运行时注入的 "
                f"bridge.css / ag-ui.css / viewcss 会继续吃旧缓存，抬注入键并同步 FROZEN 与 SHIPPED")
    for bundle in sorted(set(actual) - set(FROZEN)):
        problems.append(f"{bundle}: 新 chunk 未登记进 FROZEN")
    assert not problems, "前端 chunk 源指纹与冻结值不一致: " + "; ".join(problems)
