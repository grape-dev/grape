import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from frontend_bundle_source import ENTRIES, NO_PAGE, bundles, entries

FROZEN = {
    "account-view.js": ("0442ad53", None, "f9cb25916d15d928", ["components/BindDialog.vue", "components/CredRepoRow.vue", "components/PatDialog.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/TinyLoadingTip.vue", "lib/onboard.js", "views/AccountView.vue", "views/ImChannel.vue", "views/LlmCredManager.vue", "views/entries/account-view.js"]),
    "admin-view.js": ("d4d77515", None, "c8e34cecc37f1735", ["components/GwIconSprite.vue", "components/ui/AGButton.vue", "components/ui/AGHelp.vue", "components/ui/AGModal.vue", "components/ui/AGPill.vue", "composables/useAdminApi.js", "composables/useGlobalWorkersActions.js", "composables/useGlobalWorkersApi.js", "composables/useGlobalWorkersData.js", "composables/useGlobalWorkersState.js", "composables/useI18n.js", "lib/bot-summary.js", "views/AdminAuthz.vue", "views/AdminChannels.vue", "views/AdminGlobalWorkersTabs.vue", "views/AdminPlatforms.vue", "views/AdminSystemLlm.vue", "views/AdminView.vue", "views/components/AdminGlobalWorkers/CommandModal.vue", "views/components/AdminGlobalWorkers/OverviewLanding.vue", "views/components/AdminGlobalWorkers/ProviderDetail.vue", "views/components/AdminGlobalWorkers/ProviderForm.vue", "views/components/AdminGlobalWorkers/ProviderList.vue", "views/components/AdminGlobalWorkers/ProviderOverview.vue", "views/components/AdminGlobalWorkers/RiskPopover.vue", "views/components/AdminGlobalWorkers/RowMenu.vue", "views/components/AdminGlobalWorkers/SandboxPanel.vue", "views/components/AdminGlobalWorkers/TemplatePanel.vue", "views/components/AdminGlobalWorkers/WorkerForm.vue", "views/components/AdminGlobalWorkers/WorkerList.vue", "views/components/AdminGlobalWorkers/display.js", "views/components/AdminGlobalWorkers/global-workers.css", "views/components/ProviderTable.vue", "views/components/ValidationBadge.vue", "views/components/WorkerTable.vue", "views/entries/admin-view.js"]),
    "agent-view.js": ("03466fc3", None, "07de3e2349efb9a2", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/engineMeta.js", "lib/event-receipt-status.js", "lib/roles.js", "lib/stage-meta.js", "views/AgentView.vue", "views/entries/agent-view.js"]),
    "autopilot-view.js": ("12806182", '6f0fd5e0', "30d3c7ae79079378", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "lib/pollGuard.js", "lib/repo-key.js", "lib/repo-provider.js", "styles/bridge.css", "views/AutopilotView.vue", "views/entries/autopilot-view.js"]),
    "chat-view.js": ("a7c2b1f5", None, "12d9e369cd96fd98", ["components/ui/TinyLoadingTip.vue", "lib/constants.js", "lib/features.js", "lib/onboard.js", "views/ChatView.vue", "views/entries/chat-view.js"]),
    "dashboard-view.js": ("5b734c63", '6cc21ad6', "0670f46a6ee95941", ["components/AGSearchSelect.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/branchFilter.js", "lib/credential-health.js", "lib/features.js", "lib/linked-repo.js", "lib/naming-presets.js", "lib/repo-key.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "lib/ringArc.js", "lib/roles.js", "lib/skillPicker.js", "styles/bridge.css", "views/DashboardView.vue", "views/entries/dashboard-view.js"]),
    "event-view.js": ("1ff57d84", '8c322f1a', "31dacc33194cebfc", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/constants.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/pollGuard.js", "lib/roles.js", "lib/stage-meta.js", "styles/bridge.css", "views/EventView.vue", "views/entries/event-view.js"]),
    "feedback-dialog.js": ("889fca0c", None, "d2d480bd74279349", ["views/FeedbackDialog.vue", "views/entries/feedback-dialog.js"]),
    "forgot-view.js": ("9a7dc5b3", None, "127d7af7aacb43f7", ["views/ForgotView.vue", "views/entries/forgot-view.js"]),
    "im-channel.js": ("a80d8ef4", None, "dac650523c5dc256", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/onboard.js", "views/ImChannel.vue", "views/entries/im-channel.js"]),
    "issues-view.js": ("62c89214", None, "8b90ffe16dc995b5", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/agentStatusCard.js", "lib/boardRound.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/personalOrg.js", "lib/pollGuard.js", "lib/qaVerdict.js", "lib/repo-key.js", "lib/repo-scope.js", "lib/roles.js", "views/IssuesView.vue", "views/entries/issues-view.js"]),
    "knowledge-view.js": ("12af3fe0", None, "ef5e7a87eb02e33a", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/roles.js", "views/KnowledgeView.vue", "views/entries/knowledge-view.js"]),
    "login-view.js": ("d2bee52d", '1737f541', "a7357f40989710c1", ["views/LoginView.vue", "views/entries/login-view.js"]),
    "my-feedback-detail.js": ("f2bc0e2a", None, "e7efc2dbf769f8ca", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedbackDetail.vue", "views/entries/my-feedback-detail.js"]),
    "my-feedback.js": ("ab1be5a4", None, "6b92cc4fc6dd3328", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedback.vue", "views/entries/my-feedback.js"]),
    "observability-view.js": ("dba43d11", None, "4d546ada9a02d7b4", ["components/UserDashboards.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "views/ObservabilityView.vue", "views/entries/observability-view.js"]),
    "onboarding-view.js": ("fee2b301", '1074d2a6', "bb020e5ca969d836", ["components/BindDialog.vue", "styles/bridge.css", "views/OnboardingView.vue", "views/entries/onboarding-view.js"]),
    "organizations.js": ("295a3f1b", None, "be6c00e158846281", ["components/BindDialog.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/authzProjection.js", "views/Organizations.vue", "views/entries/organizations.js"]),
    "permissions-view.js": ("780f18de", None, "a7ceef5102dd45a2", ["lib/authzProjection.js", "views/PermissionsView.vue", "views/entries/permissions-view.js", "views/permissions/helpers.js", "views/permissions/useKeyAdmin.js", "views/permissions/useRoleAdmin.js"]),
    "pipeline.js": ("59d3f12a", None, "3706c6bdd9cec2d3", ["lib/repo-key.js", "lib/roles.js", "lib/stage-meta.js", "views/Pipeline.vue", "views/entries/pipeline.js"]),
    "plugins.js": ("921c72a4", None, "27c063df06c4842d", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/PluginMarketView.vue", "views/entries/plugins.js"]),
    "register-view.js": ("d6c1c1ce", None, "3358ffefb36ef8d4", ["views/RegisterView.vue", "views/entries/register-view.js"]),
    "repos-view.js": ("5c4312f2", None, "45aa9af11167256b", ["components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/credential-health.js", "lib/features.js", "lib/repo-order.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "views/LlmCredManager.vue", "views/ReposView.vue", "views/SettingsView.vue", "views/TemplatesView.vue", "views/entries/repos-view.js"]),
    "runtimes-view.js": ("750083fe", '85b8c8d7', "56cdc53ec9019d81", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "composables/useAdminApi.js", "composables/useDevboxCredentials.js", "lib/engineMeta.js", "lib/features.js", "styles/bridge.css", "views/RuntimesView.vue", "views/components/DevboxValidationBadge.vue", "views/entries/runtimes-view.js", "views/runtime-plugin-scope.js", "views/runtime-tag-link.js"]),
    "sandbox-view.js": ("009944b4", 'd9f8b2a1', "2e9055344294dca1", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/repo-provider.js", "styles/bridge.css", "views/SandboxView.vue", "views/entries/sandbox-view.js"]),
    "scene-market.js": ("a641e9cd", None, "50b25ed69076b259", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGInput.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "lib/plainTextSummary.js", "lib/ringArc.js", "lib/roles.js", "lib/scene-name.js", "views/SceneApplyGuideDialog.vue", "views/SceneCard.vue", "views/SceneMarket.vue", "views/entries/scene-market.js", "views/scene-apply-guide.js"]),
    "skills-view.js": ("9a5e4c22", None, "fe0d1734abab9723", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/SkillsView.vue", "views/entries/skills-view.js"]),
}


SHIPPED = {
    "account-view.js": ("0442ad53", None, "f9cb25916d15d928", None),
    "admin-view.js": ("d4d77515", None, "c8e34cecc37f1735", None),
    "agent-view.js": ("03466fc3", None, "07de3e2349efb9a2", None),
    "autopilot-view.js": ("12806182", '6f0fd5e0', "30d3c7ae79079378", 'fd648839314c82d6'),
    "chat-view.js": ("a7c2b1f5", None, "12d9e369cd96fd98", None),
    "dashboard-view.js": ("5b734c63", '6cc21ad6', "0670f46a6ee95941", 'ac502e84d958253d'),
    "event-view.js": ("1ff57d84", '8c322f1a', "31dacc33194cebfc", '473347ecbb36687f'),
    "feedback-dialog.js": ("889fca0c", None, "d2d480bd74279349", None),
    "forgot-view.js": ("9a7dc5b3", None, "127d7af7aacb43f7", None),
    "im-channel.js": ("a80d8ef4", None, "dac650523c5dc256", None),
    "issues-view.js": ("62c89214", None, "8b90ffe16dc995b5", None),
    "knowledge-view.js": ("12af3fe0", None, "ef5e7a87eb02e33a", None),
    "login-view.js": ("d2bee52d", '1737f541', "a7357f40989710c1", '9e38c73d758a8d02'),
    "my-feedback-detail.js": ("f2bc0e2a", None, "e7efc2dbf769f8ca", None),
    "my-feedback.js": ("ab1be5a4", None, "6b92cc4fc6dd3328", None),
    "observability-view.js": ("dba43d11", None, "4d546ada9a02d7b4", None),
    "onboarding-view.js": ("fee2b301", '1074d2a6', "bb020e5ca969d836", 'a0045c615bb772d5'),
    "organizations.js": ("295a3f1b", None, "be6c00e158846281", None),
    "permissions-view.js": ("780f18de", None, "a7ceef5102dd45a2", None),
    "pipeline.js": ("59d3f12a", None, "3706c6bdd9cec2d3", None),
    "plugins.js": ("921c72a4", None, "27c063df06c4842d", None),
    "register-view.js": ("d6c1c1ce", None, "3358ffefb36ef8d4", None),
    "repos-view.js": ("5c4312f2", None, "45aa9af11167256b", None),
    "runtimes-view.js": ("750083fe", '85b8c8d7', "56cdc53ec9019d81", '869dd3204eb4d4f4'),
    "sandbox-view.js": ("009944b4", 'd9f8b2a1', "2e9055344294dca1", 'c0509a90d521a730'),
    "scene-market.js": ("a641e9cd", None, "50b25ed69076b259", None),
    "skills-view.js": ("9a5e4c22", None, "fe0d1734abab9723", None),
}





def test_every_entry_is_covered():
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
