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
    "account-view.js": ("e2dc575d", None, "9d9c9a60a72cc887", ["components/BindDialog.vue", "components/CredRepoRow.vue", "components/PatDialog.vue", "views/AccountView.vue", "views/LlmCredManager.vue", "views/entries/account-view.js"]),
    "admin-view.js": ("23fd8804", None, "cb493fe195bbd344", ["components/ui/AGHelp.vue", "components/ui/AGPill.vue", "lib/bot-summary.js", "views/AdminChannels.vue", "views/AdminPlatforms.vue", "views/AdminView.vue", "views/entries/admin-view.js"]),
    "agent-view.js": ("909e3a13", None, "3e364a6aa92d670b", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/engineMeta.js", "lib/stage-meta.js", "views/AgentView.vue", "views/entries/agent-view.js"]),
    "autopilot-view.js": ("1b193176", 'dc3826c1', "71250c79b32f24e3", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/pollGuard.js", "lib/repo-key.js", "lib/repo-provider.js", "styles/bridge.css", "views/AutopilotView.vue", "views/entries/autopilot-view.js"]),
    "chat-view.js": ("d0d858fe", None, "34f0757490b97f94", ["lib/constants.js", "lib/engineMeta.js", "lib/features.js", "lib/onboard.js", "views/ChatView.vue", "views/entries/chat-view.js"]),
    "dashboard-view.js": ("aff13d95", 'cc2bdb3e', "44950bc7ea1b548e", ["components/AGSearchSelect.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/branchFilter.js", "lib/credential-health.js", "lib/features.js", "lib/linked-repo.js", "lib/repo-key.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "styles/bridge.css", "views/DashboardView.vue", "views/entries/dashboard-view.js"]),
    "event-view.js": ("ce217950", '1e2fdf6d', "9dd46393775da29f", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/constants.js", "lib/event-issue-nav.js", "lib/pollGuard.js", "lib/repo-key.js", "lib/stage-meta.js", "styles/bridge.css", "views/EventView.vue", "views/entries/event-view.js"]),
    "feedback-dialog.js": ("deff5ad7", None, "aff8a2c6769b5333", ["views/FeedbackDialog.vue", "views/entries/feedback-dialog.js"]),
    "forgot-view.js": ("49e8da43", None, "4896da3b85750531", ["views/ForgotView.vue", "views/entries/forgot-view.js"]),
    "im-channel.js": ("58293341", None, "efb61f5f2071388a", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "lib/onboard.js", "views/ImChannel.vue", "views/entries/im-channel.js"]),
    "issues-view.js": ("b3766463", None, "2b04d008ffe074a0", ["lib/agentStatusCard.js", "lib/boardRound.js", "lib/event-issue-nav.js", "lib/personalOrg.js", "lib/pollGuard.js", "lib/qaVerdict.js", "lib/repo-key.js", "lib/repo-scope.js", "views/IssuesView.vue", "views/entries/issues-view.js"]),
    "knowledge-view.js": ("cf836ead", None, "e13b23aeea135c9a", ["views/KnowledgeView.vue", "views/entries/knowledge-view.js"]),
    "login-view.js": ("65af7165", '1737f541', "bc2bd5844fee8e42", ["views/LoginView.vue", "views/entries/login-view.js"]),
    "my-feedback-detail.js": ("35d5cc92", None, "0ac5031efdc7712e", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedbackDetail.vue", "views/entries/my-feedback-detail.js"]),
    "my-feedback.js": ("fbdecee1", None, "00ccb0fddedda098", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "views/MyFeedback.vue", "views/entries/my-feedback.js"]),
    "observability-view.js": ("a7a89d4c", None, "e5725e6e2975427a", ["views/ObservabilityView.vue", "views/entries/observability-view.js"]),
    "onboarding-view.js": ("98c29ee8", '8a5f25a0', "447524eb2cc7bb88", ["components/BindDialog.vue", "styles/bridge.css", "views/OnboardingView.vue", "views/entries/onboarding-view.js"]),
    "organizations.js": ("6c74a62b", None, "4745c5cbdfdae828", ["components/BindDialog.vue", "components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "views/Organizations.vue", "views/entries/organizations.js"]),
    "pipeline.js": ("fd8b64f8", None, "bb166d05f3b5d2c0", ["lib/repo-key.js", "lib/stage-meta.js", "views/Pipeline.vue", "views/entries/pipeline.js"]),
    "plugins.js": ("cab37c8f", None, "1235748237768b6c", ["components/ui/AGButton.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/features.js", "views/PluginMarketView.vue", "views/entries/plugins.js"]),
    "register-view.js": ("970a3481", None, "631001300e06ddb2", ["views/RegisterView.vue", "views/entries/register-view.js"]),
    "repos-view.js": ("71025695", None, "8a862b533601b3e5", ["lib/credential-health.js", "lib/repo-order.js", "lib/repo-provider.js", "lib/repos-bind-handoff.js", "lib/repos-managed.js", "views/LlmCredManager.vue", "views/ReposView.vue", "views/SettingsView.vue", "views/TemplatesView.vue", "views/entries/repos-view.js"]),
    "runtimes-view.js": ("8c15e7cf", 'f6b503d6', "a91f5482e50a61b9", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/engineMeta.js", "lib/features.js", "styles/bridge.css", "views/RuntimesView.vue", "views/entries/runtimes-view.js", "views/runtime-plugin-scope.js", "views/runtime-tag-link.js"]),
    "sandbox-view.js": ("98b4d1f8", '69cb41b1', "4a638854469891da", ["components/ui/AGButton.vue", "components/ui/AGCard.vue", "components/ui/AGDrawer.vue", "components/ui/AGHelp.vue", "components/ui/AGInput.vue", "components/ui/AGLazySelect.vue", "components/ui/AGModal.vue", "components/ui/AGNav.vue", "components/ui/AGPill.vue", "components/ui/AGSelect.vue", "components/ui/AGTable.vue", "components/ui/AGToast.vue", "lib/repo-provider.js", "styles/bridge.css", "views/SandboxView.vue", "views/entries/sandbox-view.js"]),
    "scene-market.js": ("01a73b58", None, "95ec5fef30b07704", ["components/ui/AGButton.vue", "components/ui/AGInput.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/features.js", "lib/plainTextSummary.js", "lib/scene-name.js", "views/SceneApplyGuideDialog.vue", "views/SceneCard.vue", "views/SceneMarket.vue", "views/entries/scene-market.js", "views/scene-apply-guide.js"]),
    "skills-view.js": ("54f930d0", None, "e323f3d691d86db7", ["components/ui/AGButton.vue", "components/ui/AGDrawer.vue", "components/ui/AGModal.vue", "components/ui/AGSelect.vue", "lib/features.js", "views/SkillsView.vue", "views/entries/skills-view.js"]),
}


# 已发布（浏览器可能已缓存）的那一版：chunk -> (页面 ?v=, 注入 CSS 的 ?v=, 源指纹, CSS 指纹)
# 与 FROZEN 在健康树上逐字段相同；留在这里是为了让「只重冻 FROZEN」这条路径变红。
SHIPPED = {
    "account-view.js": ("e2dc575d", None, "9d9c9a60a72cc887", None),
    "admin-view.js": ("23fd8804", None, "cb493fe195bbd344", None),
    "agent-view.js": ("909e3a13", None, "3e364a6aa92d670b", None),
    "autopilot-view.js": ("1b193176", 'dc3826c1', "71250c79b32f24e3", 'ac5b4bc42a15ed5e'),
    "chat-view.js": ("d0d858fe", None, "34f0757490b97f94", None),
    "dashboard-view.js": ("aff13d95", 'cc2bdb3e', "44950bc7ea1b548e", '63e3bbac0788b5a9'),
    "event-view.js": ("ce217950", '1e2fdf6d', "9dd46393775da29f", '315b69c18ac29c9a'),
    "feedback-dialog.js": ("deff5ad7", None, "aff8a2c6769b5333", None),
    "forgot-view.js": ("49e8da43", None, "4896da3b85750531", None),
    "im-channel.js": ("58293341", None, "efb61f5f2071388a", None),
    "issues-view.js": ("b3766463", None, "2b04d008ffe074a0", None),
    "knowledge-view.js": ("cf836ead", None, "e13b23aeea135c9a", None),
    "login-view.js": ("65af7165", '1737f541', "bc2bd5844fee8e42", '5b267cc614e8662a'),
    "my-feedback-detail.js": ("35d5cc92", None, "0ac5031efdc7712e", None),
    "my-feedback.js": ("fbdecee1", None, "00ccb0fddedda098", None),
    "observability-view.js": ("a7a89d4c", None, "e5725e6e2975427a", None),
    "onboarding-view.js": ("98c29ee8", '8a5f25a0', "447524eb2cc7bb88", '31103bc246bca4c0'),
    "organizations.js": ("6c74a62b", None, "4745c5cbdfdae828", None),
    "pipeline.js": ("fd8b64f8", None, "bb166d05f3b5d2c0", None),
    "plugins.js": ("cab37c8f", None, "1235748237768b6c", None),
    "register-view.js": ("970a3481", None, "631001300e06ddb2", None),
    "repos-view.js": ("71025695", None, "8a862b533601b3e5", None),
    "runtimes-view.js": ("8c15e7cf", 'f6b503d6', "a91f5482e50a61b9", 'a72c0dfec45414bb'),
    "sandbox-view.js": ("98b4d1f8", '69cb41b1', "4a638854469891da", 'ffdedf85fc08a1e9'),
    "scene-market.js": ("01a73b58", None, "95ec5fef30b07704", None),
    "skills-view.js": ("54f930d0", None, "e323f3d691d86db7", None),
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
