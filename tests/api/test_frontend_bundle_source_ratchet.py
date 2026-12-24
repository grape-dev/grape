import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from frontend_bundle_source import ENTRIES, NO_PAGE, bundles, entries

FROZEN = {
    "account-view.js": ("373fb504", None, "12ca1fecfca7d132", ["components/BindDialog.vue", "components/CredRepoRow.vue", "components/PatDialog.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/TinyLoadingTip.vue", "lib/onboard.js", "views/AccountView.vue", "views/ImChannel.vue", "views/LlmCredManager.vue", "views/entries/account-view.js"]),
    "admin-view.js": ("d50cf0c4", None, "49edaec7d7d67467", ["components/GwIconSprite.vue", "components/ui/AGButton.vue", "components/ui/AGHelp.vue", "components/ui/AGModal.vue", "components/ui/AGPill.vue", "composables/useAdminApi.js", "composables/useGlobalWorkersActions.js", "composables/useGlobalWorkersApi.js", "composables/useGlobalWorkersData.js", "composables/useGlobalWorkersState.js", "composables/useI18n.js", "lib/bot-summary.js", "views/AdminAuthz.vue", "views/AdminChannels.vue", "views/AdminGlobalWorkersTabs.vue", "views/AdminPlatforms.vue", "views/AdminSystemLlm.vue", "views/AdminView.vue", "views/components/AdminGlobalWorkers/CommandModal.vue", "views/components/AdminGlobalWorkers/OverviewLanding.vue", "views/components/AdminGlobalWorkers/ProviderDetail.vue", "views/components/AdminGlobalWorkers/ProviderForm.vue", "views/components/AdminGlobalWorkers/ProviderList.vue", "views/components/AdminGlobalWorkers/ProviderOverview.vue", "views/components/AdminGlobalWorkers/RiskPopover.vue", "views/components/AdminGlobalWorkers/RowMenu.vue", "views/components/AdminGlobalWorkers/SandboxPanel.vue", "views/components/AdminGlobalWorkers/TemplatePanel.vue", "views/components/AdminGlobalWorkers/WorkerForm.vue", "views/components/AdminGlobalWorkers/WorkerList.vue", "views/components/AdminGlobalWorkers/display.js", "views/components/AdminGlobalWorkers/global-workers.css", "views/components/ProviderTable.vue", "views/components/ValidationBadge.vue", "views/components/WorkerTable.vue", "views/entries/admin-view.js"]),
    "agent-view.js": ("e7e7ecfa", None, "a23bcc0e1d5f312e", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/engineMeta.js", "lib/event-receipt-status.js", "lib/stage-meta.js", "views/AgentView.vue", "views/entries/agent-view.js"]),
    "autopilot-view.js": ("c0926519", '744fab99', "cdc3fbeaca90b10b", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "lib/pollGuard.js", "lib/repo-key.js", "lib/repo-provider.js", "styles/bridge.css", "views/AutopilotView.vue", "views/entries/autopilot-view.js"]),
    "chat-view.js": ("27c6f110", None, "acf85239effc2029", ["components/ui/TinyLoadingTip.vue", "lib/constants.js", "lib/features.js", "lib/onboard.js", "views/ChatView.vue", "views/entries/chat-view.js"]),
    "dashboard-view.js": ("8f43cc6c", 'ba221121', "6250d6eb5691265b", ["components/AGSearchSelect.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/branchFilter.js", "lib/credential-health.js", "lib/features.js", "lib/linked-repo.js", "lib/repo-key.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "lib/ringArc.js", "styles/bridge.css", "views/DashboardView.vue", "views/entries/dashboard-view.js"]),
    "event-view.js": ("8274178b", '82a3dab4', "9aa6d29b1cae3fc5", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/constants.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/pollGuard.js", "lib/stage-meta.js", "styles/bridge.css", "views/EventView.vue", "views/entries/event-view.js"]),
    "feedback-dialog.js": ("902ec6e7", None, "aed82cdc3738b859", ["views/FeedbackDialog.vue", "views/entries/feedback-dialog.js"]),
    "forgot-view.js": ("2fd8e932", None, "97f334bd6d8ec39c", ["views/ForgotView.vue", "views/entries/forgot-view.js"]),
    "im-channel.js": ("edd0558f", None, "812f62e01a6ff391", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/onboard.js", "views/ImChannel.vue", "views/entries/im-channel.js"]),
    "issues-view.js": ("3f24dbec", None, "21886006e4b4a4e9", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/agentStatusCard.js", "lib/boardRound.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/personalOrg.js", "lib/pollGuard.js", "lib/qaVerdict.js", "lib/repo-key.js", "lib/repo-scope.js", "views/IssuesView.vue", "views/entries/issues-view.js"]),
    "knowledge-view.js": ("bffa6f54", None, "3d77c77414d84a67", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "views/KnowledgeView.vue", "views/entries/knowledge-view.js"]),
    "login-view.js": ("ec78d6ac", '522285ee', "4658effbcea516cc", ["views/LoginView.vue", "views/entries/login-view.js"]),
    "my-feedback-detail.js": ("82daae1d", None, "0d7f3dbba1e14bdf", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedbackDetail.vue", "views/entries/my-feedback-detail.js"]),
    "my-feedback.js": ("e13e50e1", None, "a665715f1abbc530", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedback.vue", "views/entries/my-feedback.js"]),
    "observability-view.js": ("72d387f6", None, "df4859ab0cdf8b14", ["components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "views/ObservabilityView.vue", "views/entries/observability-view.js"]),
    "onboarding-view.js": ("72d6999d", '04d77603', "cd97daae209756b4", ["components/BindDialog.vue", "styles/bridge.css", "views/OnboardingView.vue", "views/entries/onboarding-view.js"]),
    "organizations.js": ("1cb2f798", None, "e3a49d7a7ad0f2ba", ["components/BindDialog.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/authzProjection.js", "views/Organizations.vue", "views/entries/organizations.js"]),
    "permissions-view.js": ("736160e7", None, "19f8457e16a9435e", ["lib/authzProjection.js", "views/PermissionsView.vue", "views/entries/permissions-view.js", "views/permissions/helpers.js", "views/permissions/useKeyAdmin.js", "views/permissions/useRoleAdmin.js"]),
    "pipeline.js": ("8edbd03b", None, "11aec48dbc83ac98", ["lib/repo-key.js", "lib/stage-meta.js", "views/Pipeline.vue", "views/entries/pipeline.js"]),
    "plugins.js": ("f96f99be", None, "a5715da9620a2b4d", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/PluginMarketView.vue", "views/entries/plugins.js"]),
    "register-view.js": ("bd38c6b8", None, "c786292465059723", ["views/RegisterView.vue", "views/entries/register-view.js"]),
    "repos-view.js": ("56bd32e7", None, "c451c45596a92e6a", ["components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/credential-health.js", "lib/repo-order.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "views/LlmCredManager.vue", "views/ReposView.vue", "views/SettingsView.vue", "views/TemplatesView.vue", "views/entries/repos-view.js"]),
    "runtimes-view.js": ("1ba344f8", '3f15adfc', "caa79d1f44d42eb3", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "composables/useAdminApi.js", "composables/useDevboxCredentials.js", "lib/engineMeta.js", "lib/features.js", "styles/bridge.css", "views/RuntimesView.vue", "views/components/DevboxValidationBadge.vue", "views/entries/runtimes-view.js", "views/runtime-plugin-scope.js", "views/runtime-tag-link.js"]),
    "sandbox-view.js": ("564cbff3", '2c163808', "0540ce15dd91b419", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/repo-provider.js", "styles/bridge.css", "views/SandboxView.vue", "views/entries/sandbox-view.js"]),
    "scene-market.js": ("887a6c77", None, "8154c8be44409908", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGInput.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "lib/plainTextSummary.js", "lib/ringArc.js", "lib/scene-name.js", "views/SceneApplyGuideDialog.vue", "views/SceneCard.vue", "views/SceneMarket.vue", "views/entries/scene-market.js", "views/scene-apply-guide.js"]),
    "skills-view.js": ("6f534ccc", None, "f33ec97b012a9e60", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/SkillsView.vue", "views/entries/skills-view.js"]),
}


SHIPPED = {
    "account-view.js": ("373fb504", None, "12ca1fecfca7d132", None),
    "admin-view.js": ("d50cf0c4", None, "49edaec7d7d67467", None),
    "agent-view.js": ("e7e7ecfa", None, "a23bcc0e1d5f312e", None),
    "autopilot-view.js": ("c0926519", '744fab99', "cdc3fbeaca90b10b", '594ebe7edd5944ff'),
    "chat-view.js": ("27c6f110", None, "acf85239effc2029", None),
    "dashboard-view.js": ("8f43cc6c", 'ba221121', "6250d6eb5691265b", '29669da1bd9a86a0'),
    "event-view.js": ("8274178b", '82a3dab4', "9aa6d29b1cae3fc5", '7a361c0b7778701e'),
    "feedback-dialog.js": ("902ec6e7", None, "aed82cdc3738b859", None),
    "forgot-view.js": ("2fd8e932", None, "97f334bd6d8ec39c", None),
    "im-channel.js": ("edd0558f", None, "812f62e01a6ff391", None),
    "issues-view.js": ("3f24dbec", None, "21886006e4b4a4e9", None),
    "knowledge-view.js": ("bffa6f54", None, "3d77c77414d84a67", None),
    "login-view.js": ("ec78d6ac", '522285ee', "4658effbcea516cc", '9dcb8a345c77b188'),
    "my-feedback-detail.js": ("82daae1d", None, "0d7f3dbba1e14bdf", None),
    "my-feedback.js": ("e13e50e1", None, "a665715f1abbc530", None),
    "observability-view.js": ("72d387f6", None, "df4859ab0cdf8b14", None),
    "onboarding-view.js": ("72d6999d", '04d77603', "cd97daae209756b4", '6897823f8ae8165d'),
    "organizations.js": ("1cb2f798", None, "e3a49d7a7ad0f2ba", None),
    "permissions-view.js": ("736160e7", None, "19f8457e16a9435e", None),
    "pipeline.js": ("8edbd03b", None, "11aec48dbc83ac98", None),
    "plugins.js": ("f96f99be", None, "a5715da9620a2b4d", None),
    "register-view.js": ("bd38c6b8", None, "c786292465059723", None),
    "repos-view.js": ("56bd32e7", None, "c451c45596a92e6a", None),
    "runtimes-view.js": ("1ba344f8", '3f15adfc', "caa79d1f44d42eb3", '45e01abb5569224f'),
    "sandbox-view.js": ("564cbff3", '2c163808', "0540ce15dd91b419", '1ac15ea23dcb61b0'),
    "scene-market.js": ("887a6c77", None, "8154c8be44409908", None),
    "skills-view.js": ("6f534ccc", None, "f33ec97b012a9e60", None),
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
