"""前端中文字面量 ratchet（PR #1231 架构复审 BLOCKED-1 配套守卫）。

回归背景：account.js 一次新增 28 处硬编码中文用户可见文案（未走 I18N.t），
en 模式回落 zh——英文用户直接看到中文。本守卫把各页面文件的「非注释行中文字面量数」
冻结成只减不增的 ratchet：新增硬编码中文 = 红，须改走 t() 并同步 zh/en 双包。

静态根迁移（2026-11-13）：旧 `src/api/static/js/pages/*.js` 已随 Vue 迁移删除，
扫描面改为 Vue 源 `src/api/frontend/app/src/{views,pages}/*.vue`，冻结值取迁移后
现状（legacy 存量债务，只减不增；新页面如 ImChannel/SettingsView 为 0，不得回潮）。

豁免口径：注释行不计；语言切换按钮等基线存量计入冻结值（不新增即可）。
新页面文件出现中文字面量必须登记进 FROZEN（过 review 时显式化）。

基线重刷（#3355，2026-11-19）：ChatView 68→76 / DashboardView 121→122 /
    PluginMarketView 首登 100 为本单 t()/tp()/td() zh 兜底串新增（键已同步 zh/en
    双包）；AdminPlatforms 1 / EventView 102 / SceneMarket 87 / SkillsView 92 为
    #3169 系列遗留超基线存量——按「现状重刷、此后只减不增」登记，守卫恢复可执行。
    整线合并重刷（2026-11-19）：arch-weekly-11 并入后 SceneMarket 87→89 /
    SkillsView 92→100 / TemplatesView 33→34 为两侧 .vue 并集的 zh 兜底串存量，
    同款「现状重刷、此后只减不增」如实入账。
    #4230 注册（2026-11-24）：SceneCard 4→5 为新增 no_description 的 zh 兜底串
    （键已同步 zh/en 双包，缺失语言包时首帧可用）。
    现状重刷（2026-11-24，weekly-mys 刷新到 arch-weekly-11 之后）：
    EventView 102→113 为 #3433 新增失败卡片 10 个键的 zh 兜底串（键已同步
    locales/{zh,en}/events.json）；IssuesView 163→180（#4234 之后仍比刷新前少 1）、
    Organizations 11→12 / ReposView 18→19 / SkillsView 179→186 / TemplatesView 34→35 /
    AdminPlatforms 1→22 均为 arch-weekly-11 刷新带入的存量，本批 diff 未触及这些
    文件，按「现状重刷、此后只减不增」如实入账，不视为本批新增。
    现状重刷（2026-12-03，weekly-mys→dev 变基并集）：EventView 114→125 为
    #4965/#5378 自循环清除与读数域 UI 的 zh 兜底串（键已同步
    locales/{zh,en}/events.json；weekly-mys 侧原登记 124，并集后实测 125），
    按「现状重刷、此后只减不增」如实入账。
    #5415 注册（2026-12-08，变基到 weekly-mys@0cc16c0d38）：EventView 127→130 为
    事件页阶段徽标/入口新增的 3 个 t() zh 兜底串（pipeline_entry /
    non_pipeline_event / stage_progress_title，键已同步 locales/{zh,en}/events.json），
    只减不增。
    现状重刷（2026-12-08，weekly-mys 刷新到 dev@10dd179b4f 之后）：EventView 130→132
    为 #5429 会话处理中/排队提示的 2 个 t() zh 兜底串（conv_processing / conv_queued，
    键已同步 locales/{zh,en}/events.json），本单变基并集后实测 132，按「现状重刷、
    此后只减不增」如实入账。"""
import re
from pathlib import Path

APP_SRC = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "app" / "src"
ZH = re.compile(r"['\"]([^'\"]*[\u4e00-\u9fff][^'\"]*)['\"]")

# 2026-11-13 迁移后快照（只减不增）
# 现状重刷（2026-12-15，目标基线 weekly-mys@605100679e）：EventView 132→139 /
# IssuesView 180→220 / SceneMarket 82→101 为基线带入的存量（#6832 本批未新增中文
# 字面量，仅补筛选文案的 zh/en 语言包键），按「现状重刷、此后只减不增」如实入账。
FROZEN = {
    # #5261 注册（2026-12-01）：AccountView 102→105 为新增的 3 条 zh 兜底串
    # （autofill_password_hint / autofill_clear / err_password_autofill，键已同步
    # locales/{zh,en}/app.json 的 account 块，兜底串仅缺语言包时首帧可见），
    # 按既有「现状重刷、此后只减不增」口径如实入账。
    "AccountView.vue": 105, "AdminView.vue": 1, "AgentView.vue": 0,
"AutopilotView.vue": 13, "ChatView.vue": 95, "DashboardView.vue": 122,  # 2026-12-22 #7346 停止生成新增 3 条 t() zh 兜底串（stop/stopped/stop_failed，键已同步 zh/en chat.json）
"EventView.vue": 139,  # 2026-12-15 重刷：origin/dev、base、head 三处实测均 139（上游 #6825 系列带入），现状登记
    "FeedbackDialog.vue": 36, "ImChannel.vue": 0,
    "IssuesView.vue": 220, "KnowledgeView.vue": 11, "MyFeedback.vue": 0,
    "MyFeedbackDetail.vue": 0, "ObservabilityView.vue": 4, "Organizations.vue": 17,
    "Pipeline.vue": 5, "ReposView.vue": 19, "RuntimesView.vue": 19,
    "SceneCard.vue": 7, "SceneMarket.vue": 101,
    # 2026-12-12 #6577（QA D1 整改）：场景市场套件/实践/留言文案改走
    # skills.* 语言包（zh/en 双包已补），删除 keyDefaults 内联中文兜底 → 119→82。
    # 82 < base 93，守卫维持「只减不增」。
    # 现状重刷（2026-12-06，weekly-mys→dev@7d8e3f46b0 变基并集）：ChatView 80→84 /
    # SceneCard 5→7 / SceneMarket 91→93 为 dev 基线带入的 zh 兜底串存量（#6092 场景
    # 作用域视图与聊天引擎态文案；三文件本单未触及），按「现状重刷、此后只减不增」入账。
    # 现状重刷（2026-12-06，weekly-mys 刷新到 dev@7d8e3f46b0 之后）：ChatView 80→84
    # 为 #6099 聊天气泡链接化新增的 zh 兜底串；SceneCard 5→7 / SceneMarket 91→93 为
    # #6092 场景卡/场景市场与 332b09e4e5 语言包补齐新增的 zh 兜底串（键已同步
    # locales/{zh,en}/skills.json）。三文件与本批后端 fail-closed 改动逐字节无关，
    # 按「现状重刷、此后只减不增」如实入账。
    # 现状重刷（2026-11-30，#5002 场景详情守卫）：SceneMarket +2 = #5002 新增的
    # tt() zh 兜底串（retry/error_param_missing/error_scene_not_found，键已同步
    # zh/en skills.* 双包，兜底串仅缺包时可见，与 LoginView 同款口径），只减不增。
    "AGSearchSelect.vue": 19,
    # ↑ AGSearchSelect.vue（搜索下拉组件）为既有未登记页面——基线缺口如实补登，
    # 19 处为 zh 兜底串现状，只减不增（守卫恢复可执行）。
    "SettingsView.vue": 2,
    # ↑ SettingsView 现状为 zh 兜底串（既有未登记页面的基线缺口如实补登，只减不增）。
    "SkillsView.vue": 186, "TemplatesView.vue": 35, "BetaApply.vue": 3,
    # 现状重刷（2026-11-30，weekly-13 并入）：AccountView 100→102（#4481 邮箱验证文案）/
    # AutopilotView 12→13 为基线自身演进带入的存量，本单未触及两文件，按「现状重刷、
    # 此后只减不增」如实入账。
    # 现状重刷（2026-11-25，weekly-13 并入）：AutopilotView 11→12 / Organizations 12→17
    # 为 weekly-13 波浪带入的 zh 兜底串存量（两文件与 base 逐字节一致，本 PR 未触及），
    # 按仓库既有「现状重刷、此后只减不增」口径如实入账。
    # D109 平台对象管理面（AuthChannels/Platforms 对象页，全量走 i18n pack → 0）
    "AdminChannels.vue": 0, "AdminPlatforms.vue": 22,
    # 共享 UI 组件（AG* 等）：文案全走 i18n → 0 基线
    "AGButton.vue": 0, "AGCard.vue": 0, "AGInput.vue": 0, "AGSelect.vue": 0, "AGHelp.vue": 0,
    # Vue 登录页（2026-11-14 登录卡片迁入 Vue）：19 处 = t() 的 zh 兜底文案，
    # 与 index.html 迁移前同款（data-i18n 键仍在，兜底串仅首帧/缺包时可见）
    "LoginView.vue": 19,
    # 注册/忘记密码卡片迁 Vue（2026-11-14）：值 = t() 的 zh 兜底串，与迁移前 shell 页同款
    "RegisterView.vue": 40, "ForgotView.vue": 23,
    # 引导页整页 Vue 化（2026-11-14）：卡面/文案全走 i18n pack → 0
    "OnboardingView.vue": 0,
    # 共享弹窗/行组件（aria 组件化，2026-11-14）：文案全走 app.account.* → 0
    "BindDialog.vue": 0, "PatDialog.vue": 0, "CredRepoRow.vue": 0,
    # 插件市场页（#3355 首次登记）：值 = tp()/td() 的 zh 兜底串（KEY_DEFAULTS/D
    # 字典），与 SkillsView/LoginView 同款模式——键走 plugins.* 语言包，兜底串仅缺包时可见
    # 现状重刷（2026-12-04，#5509 复审）：ChatView 80→88 为基线自身演进带入的
    # zh 兜底串（本单未触及 ChatView，base 实测已 88、FROZEN 未刷），按「现状重刷、
    # 此后只减不增」如实入账，避免本单 ratchet 误红。
    # 复审返工（QA 202045541）：删死词条 D.back(-1) + 新增 4 个兜底串(+4)=103
    # #5463（2026-12-03）：详情抽屉「捆绑技能」分区 6 个 tp() 兜底串(+6)=109
    # #5509（2026-12-04）：安装弹窗「装到」+「我的插件」行新增 10 个 tp() 兜底串
    # （install_title/install_target_label/my_plugins/mine_col_plugin/manage_versions/
    # takedown/takedown_confirm/takedown_success/takedown_failed/disabled，键已同步
    # locales/{zh,en}/plugins.json；tp() 缺包首帧兜底与 #3355/#4230 同款口径）→ 119。
    # 按「现状重刷、此后只减不增」如实入账，只减不增。
    "PluginMarketView.vue": 120,
    # LLM 凭据管理页 / 沙箱页（PR#1507 sandbox-uuid 线新增，2026-11-17 登记）：
    # 值 = t() 的 zh 兜底串（与 Login/Register 卡片同款口径），只减不增
    "LlmCredManager.vue": 15, "SandboxView.vue": 0,
    # D1（2026-12-04，#5515 新页首次登记）：场景缺件引导弹窗，文案全走
    # skills.scene_apply_guide.* 语言包（zh/en 双包已有词条，无组件内 zh 兜底）→ 0，只减不增。
    "SceneApplyGuideDialog.vue": 0,
}
# ↑ G-18（2026-11-17）SandboxView 99 → 0：全页 isZh 三元与拼接文案改走
# shell/locales/{zh,en}/sandbox.json 的 sbx.* 词条（双包同步）。
# 基线失真修正（同日）：AdminPlatforms=1 / EventView=102 / IssuesView=163
# ——2026-11-13 快照取自并行迁移线，落后于 arch-weekly-11 基线自身演进
# （takeover 状态面等 +2/+1 存量），经对 origin/arch-weekly-11@dd992f15a
# 全文件中文串 diff 实证本 PR 对这三页零中文增量；按基线实测如实入账。


def _count(path: Path) -> int:
    n = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith(("//", "/*", "*", "<!--")):
            continue
        n += len(ZH.findall(line))
    return n


def _scan() -> dict:
    # 扫描面：views / pages / components（组件里的用户可见文案同样不得硬编码中文）
    files = (sorted((APP_SRC / "views").glob("*.vue"))
             + sorted((APP_SRC / "pages").glob("*.vue"))
             + sorted((APP_SRC / "components").glob("*.vue")))
    assert files, f"扫描面为空：{APP_SRC} 下没有 .vue 页面（目录迁移后守卫会静默失效）"
    return {f.name: _count(f) for f in files}


def test_chinese_literals_never_increase():
    found = _scan()
    increased = {name: (FROZEN.get(name), n) for name, n in found.items()
                 if n > FROZEN.get(name, 0)}
    assert not increased, (
        f"页面新增硬编码中文（冻结值, 实际）: {increased} —— 改走 t() 并同步 zh/en 双包"
    )


def test_every_page_is_registered():
    found = _scan()
    unregistered = sorted(set(found) - set(FROZEN))
    assert not unregistered, f"新页面未登记进 FROZEN: {unregistered}"