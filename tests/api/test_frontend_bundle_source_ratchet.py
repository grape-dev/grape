import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

from frontend_bundle_source import ENTRIES, NO_PAGE, bundles, entries

FROZEN = {
    "account-view.js": ("515b683b", None, "03b0fdf4c26d5001", ["components/BindDialog.vue", "components/CredRepoRow.vue", "components/PatDialog.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/TinyLoadingTip.vue", "lib/authzProjection.js", "lib/onboard.js", "views/AccountApiKeys.vue", "views/AccountView.vue", "views/ImChannel.vue", "views/LlmCredManager.vue", "views/entries/account-view.js", "views/permissions/helpers.js", "views/permissions/keyAdminOps.js", "views/permissions/permissionCatalog.js"]),
    "admin-view.js": ("ebbc92d8", None, "7e84bbdce11ecc70", ["components/GwIconSprite.vue", "components/ui/AGButton.vue", "components/ui/AGHelp.vue", "components/ui/AGModal.vue", "components/ui/AGPill.vue", "composables/adminPlatformFields.js", "composables/useAdminApi.js", "composables/useGlobalWorkersActions.js", "composables/useGlobalWorkersApi.js", "composables/useGlobalWorkersData.js", "composables/useGlobalWorkersState.js", "composables/useI18n.js", "lib/bot-summary.js", "lib/signup-mode.js", "views/AdminAuthz.vue", "views/AdminChannels.vue", "views/AdminGlobalWorkersTabs.vue", "views/AdminPlatforms.vue", "views/AdminSystemLlm.vue", "views/AdminView.vue", "views/components/AdminGlobalWorkers/CommandModal.vue", "views/components/AdminGlobalWorkers/OverviewLanding.vue", "views/components/AdminGlobalWorkers/ProviderDetail.vue", "views/components/AdminGlobalWorkers/ProviderDynamicFields.vue", "views/components/AdminGlobalWorkers/ProviderForm.vue", "views/components/AdminGlobalWorkers/ProviderList.vue", "views/components/AdminGlobalWorkers/ProviderOverview.vue", "views/components/AdminGlobalWorkers/RiskPopover.vue", "views/components/AdminGlobalWorkers/RowMenu.vue", "views/components/AdminGlobalWorkers/SandboxPanel.vue", "views/components/AdminGlobalWorkers/TemplatePanel.vue", "views/components/AdminGlobalWorkers/WorkerForm.vue", "views/components/AdminGlobalWorkers/WorkerList.vue", "views/components/AdminGlobalWorkers/display.js", "views/components/AdminGlobalWorkers/global-workers.css", "views/components/ProviderTable.vue", "views/components/ValidationBadge.vue", "views/components/WorkerTable.vue", "views/entries/admin-view.js"]),
    "agent-view.js": ("bb228c96", None, "6c9e366c6d7e5e54", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/engineMeta.js", "lib/event-receipt-status.js", "lib/roles.js", "lib/stage-meta.js", "views/AgentView.vue", "views/entries/agent-view.js"]),
    "autopilot-view.js": ("eb3b8c18", "962cca22", "96386fdfe097a5ff", ["components/AGSearchSelect.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/branchFilter.js", "lib/features.js", "lib/payloadFeedback.js", "lib/pollGuard.js", "lib/repo-key.js", "lib/repo-provider.js", "styles/bridge.css", "views/AutopilotView.vue", "views/entries/autopilot-view.js"]),
    "chat-view.js": ("0ca0f758", None, "f61416a5abf23ae5", ["components/ui/TinyLoadingTip.vue", "lib/constants.js", "lib/features.js", "lib/onboard.js", "views/ChatView.vue", "views/entries/chat-view.js"]),
    "dashboard-view.js": ("fe852e5a", "43aedc69", "69d7fbdefd8ff3db", ["components/AGSearchSelect.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/branchFilter.js", "lib/credential-health.js", "lib/features.js", "lib/linked-repo.js", "lib/naming-presets.js", "lib/repo-key.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "lib/ringArc.js", "lib/roles.js", "lib/skillPicker.js", "styles/bridge.css", "views/DashboardView.vue", "views/entries/dashboard-view.js"]),
    "event-view.js": ("8c10d872", "78f99794", "96c78d4fb3411c38", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/constants.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/pollGuard.js", "lib/roles.js", "lib/stage-meta.js", "styles/bridge.css", "views/EventView.vue", "views/FeedbackDialog.vue", "views/entries/event-view.js", "views/feedback-dialog-host.js"]),
    "feedback-dialog.js": ("3c7f55fb", None, "9c572efeb9359a85", ["views/FeedbackDialog.vue", "views/entries/feedback-dialog.js", "views/feedback-dialog-host.js"]),
    "forgot-view.js": ("b16cc218", None, "55f83b3531e3353f", ["composables/useSignupMode.js", "lib/signup-mode.js", "views/ForgotView.vue", "views/entries/forgot-view.js"]),
    "im-channel.js": ("a80d8ef4", None, "dac650523c5dc256", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/onboard.js", "views/ImChannel.vue", "views/entries/im-channel.js"]),
    "issues-view.js": ("636bfca0", None, "65f056ba7bb5c194", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/agentStatusCard.js", "lib/boardRound.js", "lib/event-issue-nav.js", "lib/event-receipt-status.js", "lib/personalOrg.js", "lib/pollGuard.js", "lib/qaVerdict.js", "lib/repo-key.js", "lib/repo-scope.js", "lib/roles.js", "views/IssuesView.vue", "views/entries/issues-view.js"]),
    "knowledge-view.js": ("8a8e63bd", None, "28d39e67d67a460e", ["components/ui/AGBreadcrumb.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/roles.js", "views/KnowledgeView.vue", "views/entries/knowledge-view.js"]),
    "login-view.js": ("d6c29636", '1737f541', "b9ba4188534c239a", ["composables/useSignupMode.js", "lib/signup-mode.js", "views/LoginView.vue", "views/entries/login-view.js"]),
    "my-feedback-detail.js": ("f2bc0e2a", None, "e7efc2dbf769f8ca", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedbackDetail.vue", "views/entries/my-feedback-detail.js"]),
    "my-feedback.js": ("ab1be5a4", None, "6b92cc4fc6dd3328", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedback.vue", "views/entries/my-feedback.js"]),
    "observability-view.js": ("5127bd15", None, "45cac2fb2c275fbd", ["components/ObsRepoPipeline.vue", "components/UserDashboards.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/ObservabilityView.vue", "views/entries/observability-view.js"]),
    "onboarding-view.js": ("91043f66", 'e62bf644', "b1f576ce9ce10de9", ["components/BindDialog.vue", "styles/bridge.css", "views/OnboardingView.vue", "views/entries/onboarding-view.js"]),
    "organizations.js": ("295a3f1b", None, "be6c00e158846281", ["components/BindDialog.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/authzProjection.js", "views/Organizations.vue", "views/entries/organizations.js"]),
    "permissions-view.js": ("3855ccce", None, "4d1b88a7b74cad01", ["components/ui/AGBreadcrumb.vue", "lib/authzProjection.js", "views/OrganizationPermissions.vue", "views/entries/permissions-view.js", "views/permissions/helpers.js", "views/permissions/permissionCatalog.js", "views/permissions/roleAdminOps.js", "views/permissions/useRoleAdmin.js"]),
    "pipeline.js": ("f741a74b", None, "7e22b3e5132519d4", ["lib/repo-key.js", "lib/roles.js", "lib/stage-meta.js", "views/Pipeline.vue", "views/entries/pipeline.js"]),
    "plugins.js": ("142ef401", None, "66c8e5f5e6a1ddc9", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/PluginMarketView.vue", "views/entries/plugins.js"]),
    "register-view.js": ("096f99a3", None, "6694ec660387a267", ["composables/useSignupMode.js", "lib/signup-mode.js", "views/RegisterView.vue", "views/entries/register-view.js"]),
    "repos-view.js": ("0953bd36", None, "5cd7535d8bf04e27", ["components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "components/ui/TinyPager.vue", "composables/usePagination.js", "lib/credential-health.js", "lib/features.js", "lib/hostFailure.js", "lib/repo-order.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "views/LlmCredManager.vue", "views/ReposView.vue", "views/SettingsView.vue", "views/TemplatesView.vue", "views/entries/repos-view.js"]),
    "runtimes-view.js": ("cea2e6a0", '91db8456', "ebe4cb257559e587", ["components/RepoPicker.vue", "components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "composables/adminPlatformFields.js", "composables/useAdminApi.js", "composables/useDevboxCredentials.js", "lib/engineMeta.js", "lib/features.js", "styles/bridge.css", "views/RuntimesView.vue", "views/components/DevboxValidationBadge.vue", "views/entries/runtimes-view.js", "views/runtime-plugin-scope.js", "views/runtime-tab-url.js", "views/runtime-tag-link.js"]),
    "sandbox-view.js": ("5c4e9aa3", '4c823666', "990536dbdd5fa832", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "composables/adminPlatformFields.js", "lib/repo-provider.js", "styles/bridge.css", "views/SandboxView.vue", "views/entries/sandbox-view.js"]),
    "scene-market.js": ("2d422f97", None, "e7a2d33d37391fae", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGInput.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "components/ui/TinyPager.vue", "composables/usePagination.js", "lib/features.js", "lib/plainTextSummary.js", "lib/ringArc.js", "lib/roles.js", "lib/scene-name.js", "views/SceneApplyGuideDialog.vue", "views/SceneCard.vue", "views/SceneMarket.vue", "views/entries/scene-market.js", "views/scene-apply-guide.js"]),
    "skills-view.js": ("c0eba0a3", None, "313b7043fb602de3", ["components/ui/AGBreadcrumb.vue", "components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "components/ui/EmptyState.vue", "components/ui/TinyLoadingTip.vue", "lib/features.js", "views/SkillsView.vue", "views/entries/skills-view.js"]),
}

SHIPPED = {
    "account-view.js": ("515b683b", None, "03b0fdf4c26d5001", None),
    "admin-view.js": ("ebbc92d8", None, "7e84bbdce11ecc70", None),
    "agent-view.js": ("bb228c96", None, "6c9e366c6d7e5e54", None),
    "autopilot-view.js": ("eb3b8c18", "962cca22", "96386fdfe097a5ff", "69f24fb5d8ce0d4e"),
    "chat-view.js": ("0ca0f758", None, "f61416a5abf23ae5", None),
    "dashboard-view.js": ("fe852e5a", "43aedc69", "69d7fbdefd8ff3db", "1c102a7462c238c4"),
    "event-view.js": ("8c10d872", "78f99794", "96c78d4fb3411c38", "5039878ae66d436d"),
    "feedback-dialog.js": ("3c7f55fb", None, "9c572efeb9359a85", None),
    "forgot-view.js": ("b16cc218", None, "55f83b3531e3353f", None),
    "im-channel.js": ("a80d8ef4", None, "dac650523c5dc256", None),
    "issues-view.js": ("636bfca0", None, "65f056ba7bb5c194", None),
    "knowledge-view.js": ("8a8e63bd", None, "28d39e67d67a460e", None),
    "login-view.js": ("d6c29636", '1737f541', "b9ba4188534c239a", '2605a1ab2373dfa7'),
    "my-feedback-detail.js": ("f2bc0e2a", None, "e7efc2dbf769f8ca", None),
    "my-feedback.js": ("ab1be5a4", None, "6b92cc4fc6dd3328", None),
    "observability-view.js": ("5127bd15", None, "45cac2fb2c275fbd", None),
    "onboarding-view.js": ("91043f66", 'e62bf644', "b1f576ce9ce10de9", 'aec31a2479890309'),
    "organizations.js": ("295a3f1b", None, "be6c00e158846281", None),
    "permissions-view.js": ("3855ccce", None, "4d1b88a7b74cad01", None),
    "pipeline.js": ("f741a74b", None, "7e22b3e5132519d4", None),
    "plugins.js": ("142ef401", None, "66c8e5f5e6a1ddc9", None),
    "register-view.js": ("096f99a3", None, "6694ec660387a267", None),
    "repos-view.js": ("0953bd36", None, "5cd7535d8bf04e27", None),
    "runtimes-view.js": ("cea2e6a0", '91db8456', "ebe4cb257559e587", '394ae2754591ebed'),
    "sandbox-view.js": ("5c4e9aa3", '4c823666', "990536dbdd5fa832", 'ed54ecc0d3e39797'),
    "scene-market.js": ("2d422f97", None, "e7a2d33d37391fae", None),
    "skills-view.js": ("c0eba0a3", None, "313b7043fb602de3", None),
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
