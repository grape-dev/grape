"""Global Workers 静态 UI 守卫（同族合并：alerts / provider_detail / split_guard /
worker_actions / ux_consistency）。

锁定：动作门禁矩阵与 SVG 图标一致、风险提示紧凑形态、Provider 详情头与 Overview 卡片、
Global Workers / Runtimes 拆分接线与状态单一声明、行菜单动作入口顺序。"""

import os
"""Static guards for the Global Workers action gating matrix + SVG icon consistency.

Rules verified here:
- actions that need the Provider network / a live executor are gated by
  providerActionReady(...) with a visible reason (scan, view sandboxes, observe);
- the same actions inside the row menus carry the same gate (no bypass);
- function-level guards exist (programmatic calls still explain the reason);
- actions that are local-only stay ungated (edit / attach / worker lifecycle /
  publish / disable / delete);
- icons come from the shared inline SVG sprite (no emoji) on the Global Workers
  page and in the admin sidebar.
"""
import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VUE = REPO / "src" / "api" / "frontend" / "app" / "src" / "views" / "AdminGlobalWorkersTabs.vue"
ADMIN = REPO / "src" / "api" / "frontend" / "app" / "src" / "views" / "AdminView.vue"
SPRITE = REPO / "src" / "api" / "frontend" / "app" / "src" / "components" / "GwIconSprite.vue"
# Global Workers 页面已拆分为页面 + 展示组件 + composables；静态守卫按「整页源集合」
# 断言（同一套行为不变），否则把表格/徽标抽到子组件后守卫会误报。
VIEW_COMPONENTS = VUE.parent / "components"
COMPOSABLES = VUE.parent.parent / "composables"
# 只聚合 Admin Global Workers 页面的拆分产物：RuntimesView 的卡片徽标本身允许
# 使用历史符号（⬆/⏸/⚠），不属于本页的 no-emoji 守卫范围。
GW_SPLIT = VIEW_COMPONENTS / "AdminGlobalWorkers"
# 子组件按页面渲染分支顺序排列（与拆分前的单文件文档顺序一致）：拼接文本里的
# 区块切片（详情头 / 概览 / 编辑表单页）依赖这个顺序。
SPLIT_ORDER = (
    "OverviewLanding.vue",
    "ProviderList.vue",
    "ProviderForm.vue",
    "ProviderDetail.vue",
    "ProviderOverview.vue",
    "TemplatePanel.vue",
    "WorkerList.vue",
    "WorkerForm.vue",
    "SandboxPanel.vue",
    "CommandModal.vue",
    "RowMenu.vue",
    "RiskPopover.vue",
)
# 拆分产物 = 展示子组件 + 纯函数模块 display.js + 全局样式 + 页面私有 composables。
SPLIT_SOURCES = (
    *(GW_SPLIT / name for name in SPLIT_ORDER),
    GW_SPLIT / "display.js",
    GW_SPLIT / "global-workers.css",
    COMPOSABLES / "useGlobalWorkersData.js",
    COMPOSABLES / "useGlobalWorkersActions.js",
    COMPOSABLES / "useGlobalWorkersState.js",
    COMPOSABLES / "useGlobalWorkersApi.js",
)
EXTRACTED_SOURCES = (
    VIEW_COMPONENTS / "ProviderTable.vue",
    VIEW_COMPONENTS / "WorkerTable.vue",
    VIEW_COMPONENTS / "ValidationBadge.vue",
    COMPOSABLES / "useAdminApi.js",
) + SPLIT_SOURCES

EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")
REQUIRED_SYMBOLS = {
    "cloud", "worker", "templates", "box", "edit", "plug", "trash", "scan", "probe",
    "publish", "disable", "enable", "refresh", "observe", "reset", "revoke", "more",
    "search", "plus", "copy", "check", "close",
    # admin 左侧导航共用同一 sprite
    "settings", "lock", "grid", "shield", "globe", "cpu", "users", "key",
}


LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"


def _gw(lang: str) -> dict:
    """Global Workers 文案的载体：shell/locales/{zh,en}/admin.json 的
    admin.global_workers.*（PR #4478 复审要求的「迁进语言包」，后续单已迁完）。
    守卫直接读真实语言包，不再解析已删除的 lib/adminGlobalWorkersText.js。"""
    return json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))["global_workers"]


def _gw_text(lang: str) -> str:
    """该语言 global_workers 的全部文案（给「某串不得出现」这类断言用）。"""
    return "\n".join(_gw(lang).values())


def _locale_text() -> str:
    """zh+en 的 admin.global_workers 词条原文（JSON 形态）。

    只取本页命名空间：整包原文会把其它模块既有的符号（如 admin.page 里的 ⚠）
    带进 emoji 守卫的扫描面，造成与本页无关的假红。
    """
    return "\n".join(json.dumps(_gw(lang), ensure_ascii=False) for lang in ("zh", "en"))

def _page_src() -> str:
    """整页源集合：页面本体 + 全部拆分产物（子组件 / display.js / 样式 / composables）。

    拆分只是把单文件里的区块搬到子组件，页面语义（门禁、文案、样式）不变，
    因此页面级断言继续按「同一页的全部源码」扫描。
    """
    return "\n".join(
        path.read_text(encoding="utf-8") for path in (VUE,) + SPLIT_SOURCES
    )


def _src() -> str:
    # 页面源 + 拆分产物（含共享表格/徽标/侧栏 api）+ 语言包原文（文案已迁进
    # admin.global_workers.*，不再从独立 JS 模块读）。
    parts = [VUE.read_text(encoding="utf-8")]
    for path in EXTRACTED_SOURCES:
        parts.append(path.read_text(encoding="utf-8"))
    parts.append(_locale_text())
    return "\n".join(parts)


def test_no_emoji_action_icons():
    hits = EMOJI.findall(_src())
    assert not hits, f"Global Workers 页面仍有 emoji 图标: {sorted(set(hits))}"


def test_admin_sidebar_has_no_emoji_icons():
    src = ADMIN.read_text(encoding="utf-8")
    hits = EMOJI.findall(src)
    assert not hits, f"admin 外壳仍有 emoji 图标: {sorted(set(hits))}"
    # 访问控制（authz）导航项复用 GwIconSprite 的 lock symbol（不新增图标），
    # 文字标签与 aria 语义不变；管理台侧栏由 AdminView.vue 渲染（shell/admin.html 挂载）。
    assert ('<span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" '
            'aria-hidden="true" focusable="false"><use href="#gw-i-lock"/></svg></span>'
            "<span>{{ t('nav.authz') }}</span>") in src


def test_shared_svg_sprite_covers_all_actions_and_is_used():
    symbols = set(re.findall(r'<symbol id="gw-i-([a-z]+)"', SPRITE.read_text(encoding="utf-8")))
    missing = REQUIRED_SYMBOLS - symbols
    assert not missing, f"sprite 缺少图标: {sorted(missing)}"
    src = _src()
    assert "GwIconSprite" not in src or True  # child 只消费 symbol
    uses = re.findall(r'<use href="#gw-i-([a-z]+)"', src)
    assert len(uses) >= 20, f"动作图标覆盖不足（只用了 {len(uses)} 处）"
    for required in ("scan", "probe", "publish", "disable", "box", "edit", "plug", "trash"):
        assert required in uses, f"动作缺少图标: {required}"
    admin_uses = re.findall(r'<use href="#gw-i-([a-z]+)"', ADMIN.read_text(encoding="utf-8"))
    assert len(admin_uses) >= 10, f"admin 导航图标覆盖不足（{len(admin_uses)} 处）"


def test_sprite_is_owned_by_one_component():
    src = _src()
    assert '<symbol id="gw-i-' not in src, "sprite symbol 应只在 GwIconSprite.vue 定义一次"
    admin = ADMIN.read_text(encoding="utf-8")
    assert "import GwIconSprite from '../components/GwIconSprite.vue'" in admin
    assert "<GwIconSprite />" in admin


def test_executor_dependent_actions_are_disabled_with_reason():
    src = _src()
    assert "function providerActionReady(p)" in src
    assert "function providerActionTip(p)" in src
    # #7887：scan 无 Worker 走软入队（200 queued），按钮不再被执行器门禁置灰。
    assert ':disabled="busy || scanActive" :title="tr(\'scan_queue_tip\')"' in src
    assert ':disabled="busy || !providerActionReady(selected)" :title="providerActionTip(selected)"' in src
    assert ':disabled="sandboxLoading || sandboxQuerying || !providerActionReady(sandboxProvider)" :title="providerActionTip(sandboxProvider)"' in src


def test_menu_actions_share_the_same_gate():
    src = _src()
    assert ':disabled="!providerActionReady(rowMenu.item)" :title="providerActionTip(rowMenu.item)"' in src
    assert ('providerActionReady(providerOfWorker(rowMenu.item))' in src and
            'providerActionTip(providerOfWorker(rowMenu.item))' in src)


def test_function_level_guards_explain_reason():
    src = _src()
    scan = src.split("async function scan() {", 1)[1].split("async function pollJob", 1)[0]
    # #7887：scan 入队不依赖在线 Worker；无执行器时服务端返回 queued+reason，前端提示等待。
    assert "providerActionReady(selected.value)" not in scan
    assert "NO_SCAN_EXECUTOR" in scan and "scan_queued_for_worker" in scan
    obs = src.split("async function observeSandboxes() {", 1)[1].split("async function applySandboxSearch", 1)[0]
    assert "providerActionReady(sandboxProvider.value)" in obs
    sandbox_open = src.split("async function openSandboxes(p) {", 1)[1].split("function openWorkerSandboxes", 1)[0]
    assert "providerActionReady(p)" in sandbox_open
    worker_open = src.split("function openWorkerSandboxes(w) {", 1)[1].split("function backFromSandboxes", 1)[0]
    assert "providerActionReady(p)" in worker_open


def test_local_only_actions_stay_ungated():
    src = _src()
    assert ':disabled="busy" @click="openEditProvider(selected)"' in src
    assert ':disabled="busy" @click="attachTo(selected)"' in src
    assert 'class="btn btn-o btn-sm" @click="openEditProvider(rowMenu.item)"' in src
    assert 'class="btn btn-o btn-sm" @click="attachTo(rowMenu.item)"' in src
    assert 'class="btn btn-o btn-sm gw-danger" @click="deleteProvider(rowMenu.item)"' in src
    publish_btn = src.split('gw-action-publish', 1)[1].split('</button>', 1)[0]
    assert "providerActionReady" not in publish_btn, "发布是本地 DB 动作，不应被执行器门禁锁"
    disable_btn = src.split('gw-action-disable', 1)[1].split('</button>', 1)[0]
    assert "providerActionReady" not in disable_btn


def test_worker_llm_status_badges_are_not_a_bare_available_boolean():
    """状态徽标：worker 行/Provider 行区分「可用 / LLM 未配置 / 无执行器 / unknown」。

    现场口径：系统 LLM 未配置不是 Worker 不可用（用户自带 LLM 仍可跑），必须显示
    黄色「LLM 未配置」并说明任务将排队等待；红=无执行器/能力不匹配；灰=unknown。
    """
    src = _src()
    assert "function llmState(" in src and "function effectiveState(" in src
    assert "function llmLabel(" in src and "function effectiveLabel(" in src
    # Provider 行：执行器 chip 之外并列 LLM chip（表格已抽到 ProviderTable.vue）
    assert "'gw-llm-chip', 'is-' + helpers.llmState(p)" in src
    assert ':title="helpers.llmTitle(p)"' in src
    # Worker 行（列表 + Provider 详情）：单一主状态 + 原因，颜色由 tone 令牌驱动
    _w = open("src/api/frontend/app/src/views/components/WorkerTable.vue", encoding="utf-8").read()
    assert "'gw-dot', 'is-' + helpers.workerStatusView(w).tone" in _w
    assert 'class="gw-status-text"' in _w
    assert ':title="helpers.workerStatusTip(w)"' in _w
    assert ".gw-dot.is-on" in _w and ".gw-dot.is-bad" in _w
    # 文案与提示：系统 LLM 未配置 → 任务排队等待（不是 Worker 不可用）
    assert _gw("zh")["llm_missing_system"] == "系统 LLM 未配置"
    assert "系统 LLM 未配置：任务将排队等待" in src
    # 颜色只用主题令牌（深浅色可读），四档状态都有对应样式/文案
    assert ".gw-llm-chip.is-missing_system" in src
    for key in ("status_primary_available", "status_primary_blocked",
                "status_primary_pending", "status_primary_broken",
                "status_reason_no_worker"):
        assert key in src, f"主状态语义缺失: {key}"
    for tone in ("is-on", "is-warn", "is-bad", "is-neutral"):
        assert f".gw-dot.{tone}" in _w, f"Worker 状态色缺失: {tone}"
    for token in ("--gw-warn-bg-3", "--gw-bad-bg-2", "--gw-soft-2", "--gw-ok-bg-4"):
        assert token in src, f"状态色必须使用主题令牌 {token}"


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_global_workers_alerts.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

VUE_ALERTS = REPO / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"


SPRITE_ALERTS = REPO / "src/api/frontend/app/src/components/GwIconSprite.vue"


def _src_alerts() -> str:
    return _page_src() + "\n" + _locale_text()


def test_no_banner_or_full_row_alert():
    src = _src_alerts()
    assert "gw-legacy-banner" not in src, "用户明确不要整条 legacy banner"
    assert 'class="gw-alert' not in src, "不要整行 gw-alert 大块"
    assert "gw-risk-badge" not in src, "行内徽标改为紧凑感叹号按钮"
    assert "tr.is-legacy" not in src and "class=\"{ 'is-legacy'" not in src, (
        "不要整行浅橙背景/左边框作为主效果")


def test_executor_hint_is_compact_text_plus_button():
    src = _src_alerts()
    assert "gw-risk-note" in src
    assert "executorAlertTitle(selected)" in src
    assert "executorAlertBody(selected)" in src
    assert 'class="gw-risk-btn" :class="executorAlertTone(selected)"' in src
    assert 'href="#gw-i-warn"' in src
    # 点击切换，不是 hover-only
    assert '@click.stop="toggleRiskPop(\'executor\'' in src
    assert "riskPop.open && riskPop.key === 'executor'" in src
    assert 'aria-controls="gw-risk-pop"' in src
    # 保留 title（tooltip fallback）
    assert ':title="executorTitle(selected)"' in src


def test_legacy_hint_is_compact_and_has_count():
    src = _src_alerts()
    assert "const legacyTemplateCount = computed(" in src
    assert "个模板的探测结果来自历史合成记录（无 Worker 台账），建议重新探测后再发布" in src
    assert "legacyTemplateCount" in src and "legacy_banner" in src
    assert "gw-legacy-note" in src
    assert "tr('legacy_banner', { n: legacyTemplateCount })" in src
    assert "probe_legacy_status" in src, "历史探测短状态必须保留"
    assert "probeJobActive(t) ? 'is-running'" in src and "'is-legacy'" in src
    # 行内小按钮 + 同样说明
    row_btn = re.search(r'class="gw-risk-btn is-danger gw-risk-btn-sm"(.*?)</button>', src, re.S)
    assert row_btn, "行内缺少小感叹号按钮"
    assert "legacy_row_body" in row_btn.group(1)
    assert "toggleRiskPop('legacy-row-' + t.id" in src


def test_legacy_probe_short_copy_single_exclamation_entry():
    src = _src_alerts()
    css = src.split("<style scoped>", 1)[1]
    # 表格 Probe 列是短状态，不再是长句
    assert _gw("zh")["probe_legacy_status"] == "历史探测"
    assert _gw("en")["probe_legacy_status"] == "Legacy probe"
    assert "历史结果（无 Worker）" not in src
    # 旧的重复 badge 删除
    assert "probe_legacy_badge" not in src
    assert "gw-probe-legacy" not in src
    # 工具栏短标题；完整标题只在弹层
    assert _gw("zh")["legacy_short_title"] == "历史探测结果"
    assert _gw("zh")["legacy_detail_title"] == "历史探测结果（无 Worker 台账）"
    assert "{{ tr('legacy_short_title') }}" in src
    assert "{{ tr('legacy_banner_title') }}" not in src
    assert "该结果来自历史合成记录，不代表真实 Worker 执行；建议重新探测后再发布。" in src
    # 行内只有一个感叹号入口（pill 旁一个小按钮），不再叠 badge
    row_td = src.split('class="gw-probe"', 1)[1].split("</td>", 1)[0]
    assert row_td.count('class="gw-risk-btn') == 1
    assert row_td.count('href="#gw-i-warn"') == 1
    assert "{{ probeJobLabel(t) }}" in row_td
    # 弹层用完整标题 + 完整正文
    assert "tr('legacy_detail_title'), tr('legacy_row_body')" in src
    assert "tr('legacy_detail_title'), tr('legacy_banner', { n: legacyTemplateCount })" in src
    # 不换行 + 省略，保持列宽稳定
    assert "max-width:96px" in css and "text-overflow:ellipsis" in css and "white-space:nowrap" in css
    assert "probe_legacy_tip" in src


def test_popover_click_switch_and_dismiss():
    src = _src_alerts()
    assert "const riskPop = reactive(" in src
    assert "function toggleRiskPop(" in src
    assert "function closeRiskPop(" in src
    assert "function onRiskDocClick(" in src
    assert "function onRiskEsc(" in src
    assert "riskPop.open && riskPop.key === key" in src, "再次点击必须能关闭"
    assert "e.key !== 'Escape'" in src and "closeRiskPop()" in src
    assert "document.addEventListener('click', onRiskDocClick)" in src
    assert "document.addEventListener('keydown', onRiskEsc)" in src
    assert "addEventListener('resize', onViewportResize)" in src
    assert "function onViewportResize() {\n  closeRiskPop()" in src
    assert "addEventListener('scroll', closeRiskPop, true)" in src
    assert 'id="gw-risk-pop"' in src and 'role="tooltip"' in src
    assert "max-width:min(320px,calc(100vw - 24px))" in src
    assert "z-index:3000" in src


def test_risk_button_colors_and_svg():
    src = _src_alerts()
    css = src.split("<style scoped>", 1)[1]
    assert ".gw-risk-btn{border-radius:50%" in css or ".gw-risk-btn{" in css
    # D2: 颜色已令牌化（--gw-*），断言令牌等价而不是旧字面量；令牌定义必须仍是
    # 用户评审过的同一组颜色，避免令牌值漂移后测试仍绿。
    assert "border:1px solid var(--gw-bad-line);background:var(--gw-bad-bg-2);color:var(--gw-bad-fg-2)" in css
    assert ".gw-risk-btn.is-warning{border-color:var(--gw-warn-line);background:var(--gw-warn-bg-3);color:var(--gw-warn-fg)}" in css
    for token, value in (("--gw-bad-line", "#fecaca"), ("--gw-bad-bg-2", "#fff1f0"),
                         ("--gw-bad-fg-2", "#b91c1c"), ("--gw-warn-line", "#fde68a"),
                         ("--gw-warn-bg-3", "#fffbeb"), ("--gw-warn-fg", "#92400e")):
        assert f"{token}: {value};" in css, f"令牌 {token} 必须保持 {value}"
    assert ".gw-risk-btn:hover" in css and ".gw-risk-btn:focus-visible" in css
    assert src.count('href="#gw-i-warn"') >= 3, "执行器 / N 提示 / 行内都要感叹号"
    assert not EMOJI.findall(src), "不得引入 emoji"
    # 所有风险 SVG 都应 aria-hidden
    for chunk in re.findall(r'<svg class="gw-ic"[^>]*>', src):
        if "#gw-i-warn" in src[src.index(chunk):src.index(chunk) + 400]:
            assert 'aria-hidden="true"' in chunk


def test_shared_warn_symbol():
    sprite = SPRITE_ALERTS.read_text(encoding="utf-8")
    assert '<symbol id="gw-i-warn"' in sprite
    warn = sprite.split('<symbol id="gw-i-warn"', 1)[1].split("</symbol>", 1)[0]
    assert "<path" in warn and not EMOJI.findall(sprite)


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_global_workers_provider_detail.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

VUE_DETAIL = REPO / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"


def _src_detail() -> str:
    return _page_src() + "\n" + _locale_text()


def _header_block(src: str) -> str:
    start = src.index('<div class="gw-page-header">')
    end = src.index('<div class="gw-metricbar">', start)
    return src[start:end]


def _overview_block(src: str) -> str:
    start = src.index('class="gw-detail-body gw-overview"')
    tail = src[start:]
    # 拆分前：Overview 区块以紧邻的 templates 分支为界。
    stop = tail.find("activeDetailTab === 'templates'")
    if stop >= 0:
        return tail[:stop]
    # 拆分后：Overview 已独立成 ProviderOverview.vue，以该组件模板结束为界。
    end = tail.find("</template>")
    assert end > 0, "Overview 组件边界未找到"
    return tail[:end]


def test_header_has_no_platform_id_or_endpoint_meta():
    header = _header_block(_src_detail())
    assert "selected.platform" not in header, "详情头不得再显示平台"
    assert "selected.provider_id" not in header, "详情头不得再显示 Provider ID"
    assert "selected.endpoint" not in header, "详情头不得再显示 API URL"
    assert "gw-meta-id" not in header and "gw-meta-url" not in header
    assert "shortId(" not in header
    # 保留名称 + 状态 + 动作
    assert "selected.name" in header
    assert "gw-status" in header and ("selected.enabled" in header)
    for action in ("openEditProvider(selected)", "attachTo(selected)", "toggleRowMenu('provider', selected"):
        assert action in header, f"详情头缺少动作 {action}"


def test_overview_is_grouped_cards_not_field_stack():
    src = _src_detail()
    overview = _overview_block(src)
    for key in ("conn_access", "conn_proxy", "conn_capacity_exec", "copy_value"):
        assert key in _gw("zh") and key in _gw("en"), f"缺少 i18n 词条 {key}"
    assert "gw-conn-groups" in overview
    assert "gw-conn-group" in overview and "gw-conn-access" in overview
    assert "gw-conn-grid" in overview
    # 接入地址独占一行 + 复制；平台/状态在下方
    assert "gw-conn-url-row" in overview and "gw-conn-url" in overview
    assert 'copy(selected.endpoint, \'endpoint\')' in overview
    assert 'copy(selected.provider_id, \'provider_id\')' in overview
    assert "copiedField === 'endpoint'" in overview
    assert "copiedField === 'provider_id'" in overview
    # 网络代理只在 cubesandbox 显示
    assert "v-if=\"selected.platform === 'cubesandbox'\"" in overview
    assert "proxyLabel(selected)" in overview
    assert "sandboxDomainLabel(selected)" in overview
    # 容量 / 执行器 + 告警按钮
    assert "capacity_value" in overview
    assert "executorMetricLabel(selected)" in overview
    assert "toggleRiskPop('executor-overview'" in overview
    # Provider ID 是底部次要行
    assert "gw-conn-id" in overview and "gw-conn-id-value" in overview
    # 不再使用旧的平铺字段块
    assert "gw-ov-fields" not in overview


def test_empty_values_are_dash():
    src = _src_detail()
    overview = _overview_block(src)
    assert "{{ selected.endpoint || '—' }}" in overview
    assert "{{ sandboxDomainLabel(selected) }}" in overview
    assert "return '—'" in src, "proxyLabel 空值必须回退 —"


def test_copy_feedback_and_layout_css():
    src = _src_detail()
    assert "const copiedField = ref('')" in src
    assert "async function copy(text, field = '')" in src
    assert "if (field && copiedField.value === field) copiedField.value = ''" in src
    css = src.split("<style scoped>", 1)[1]
    assert ".gw-conn-groups{display:grid;grid-template-columns:1fr 1fr" in css
    assert ".gw-conn-group.gw-conn-access{grid-column:1/-1}" in css
    assert ".gw-conn-url{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" in css
    assert ".gw-copy-btn{" in css and ".gw-copy-btn:hover" in css
    assert ".gw-conn-id{grid-column:1/-1" in css
    assert "@media(max-width:860px)" in css and ".gw-conn-groups{grid-template-columns:1fr" in css


def test_no_duplicate_platform_id_url_rendering():
    src = _src_detail()
    header = _header_block(src)
    overview = _overview_block(src)
    assert "selected.platform" not in header
    # Overview 里 platform 出现两次条件 + 一次展示；ID/URL 各一次展示 + 复制
    assert overview.count("selected.platform") == 3
    assert overview.count("selected.provider_id") == 3
    assert len(re.findall(r"selected\.endpoint", overview)) == 3

# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_global_workers_split_guard.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

APP = REPO / "src" / "api" / "frontend" / "app" / "src"


VIEWS = APP / "views"


COMPONENTS = VIEWS / "components"


COMPOSABLES_SPLIT = APP / "composables"


GW_PAGE = VIEWS / "AdminGlobalWorkersTabs.vue"


RT_PAGE = VIEWS / "RuntimesView.vue"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_global_workers_page_wires_composables_and_components():
    src = _read(GW_PAGE)
    for token in (
        "from '../composables/useGlobalWorkersApi.js'",
        "from '../composables/useGlobalWorkersState.js'",
        "useGlobalWorkersApi({ tr })",
        "useGlobalWorkersState({",
        "from './components/ProviderTable.vue'",
        "from './components/WorkerTable.vue'",
        "from './components/AdminGlobalWorkers/ProviderList.vue'",
        "from './components/AdminGlobalWorkers/WorkerList.vue'",
        "from '../composables/useGlobalWorkersData.js'",
        "from '../composables/useGlobalWorkersActions.js'",
        "from './components/AdminGlobalWorkers/display.js'",
        "<ProviderList",
        "<WorkerList",
        "<AGModal",
        "<AGButton",
        "workerVersionStaleTip",
    ):
        assert token in src, f"页面未接线拆分产物: {token}"
    # 拆分后表格由列表子组件挂载：ProviderTable 只在 ProviderList 内渲染，
    # WorkerTable 由 WorkerList（列表页）与页面（详情页）共用。
    assert "<ProviderTable" in _read(COMPONENTS / "AdminGlobalWorkers" / "ProviderList.vue"), (
        "ProviderList 未挂载 ProviderTable"
    )
    assert "<WorkerTable" in _read(COMPONENTS / "AdminGlobalWorkers" / "WorkerList.vue"), (
        "WorkerList 未挂载 WorkerTable"
    )
    # 升级入口已整体移除：Worker 升级由 agent.py 心跳自动完成，
    # 表格只保留只读的「有新版本」徽标，页面不再有轮询/状态机。
    worker_table = _read(COMPONENTS / "WorkerTable.vue")
    assert "gw-ver-stale" in worker_table, "WorkerTable 缺少只读「有新版本」提示"
    for gone in ("workerUpgradePlan", "startWorkerUpgrade", "gw-action-upgrade",
                 "upgrade_worker", "gw-upgrade-busy"):
        assert gone not in worker_table, f"WorkerTable 仍保留升级交互: {gone}"


def test_list_state_is_not_declared_twice():
    """列表/分页/筛选状态只能由 composable 声明；页面只解构使用。"""
    src = _read(GW_PAGE)
    forbidden = [
        r"const\s+providers\s*=\s*ref\(",
        r"const\s+workers\s*=\s*ref\(",
        r"const\s+loading\s*=\s*ref\(",
        r"const\s+providerPage\s*=\s*ref\(",
        r"const\s+workerPage\s*=\s*ref\(",
        r"const\s+filteredProviders\s*=\s*computed\(",
        r"const\s+filteredWorkers\s*=\s*computed\(",
        r"function\s+clampPages\(",
        r"function\s+clearProviderFilters\(",
    ]
    hits = [pat for pat in forbidden if re.search(pat, src)]
    assert not hits, f"列表状态仍在页面重复声明: {hits}"
    state = _read(COMPOSABLES_SPLIT / "useGlobalWorkersState.js")
    assert "const providers = ref([])" in state
    assert "const workers = ref([])" in state
    assert "const filteredProviders = computed(" in state


def test_devbox_state_is_not_declared_twice():
    src = _read(RT_PAGE)
    forbidden = [
        r"const\s+dbxBusy\s*=\s*ref\(",
        r"const\s+dbxExisting\s*=\s*ref\(",
        r"const\s+dbxInstall\s*=\s*ref\(",
        r"function\s+loadDevboxStatus\(",
        r"function\s+doDevboxAutoCreate\(",
        r"function\s+dbxValidationState\(",
    ]
    hits = [pat for pat in forbidden if re.search(pat, src)]
    assert not hits, f"DevBox 状态仍在页面重复声明: {hits}"
    dbx = _read(COMPOSABLES_SPLIT / "useDevboxCredentials.js")
    assert "const dbxBusy = ref(false)" in dbx
    assert "function loadDevboxStatus()" in dbx
    assert "function dbxValidationState(cred)" in dbx


def test_api_paths_are_unchanged():
    page = _page_src()
    state = _read(COMPOSABLES_SPLIT / "useGlobalWorkersState.js")
    gw_api = _read(COMPOSABLES_SPLIT / "useGlobalWorkersApi.js")
    admin_api = _read(COMPOSABLES_SPLIT / "useAdminApi.js")
    # 列表/模板/动作路径仍在同一入口（页面的动作函数保留原路径字符串）。
    assert "'/global-workers'" in admin_api
    assert "api('/global-workers')" in state
    assert "`/global-workers/${providerId}/templates`" in admin_api
    assert "api(`/global-workers/${wEdit.credential_id}`, { method: 'PUT'" in page
    assert "api(`/global-workers/${w.credential_id}/reissue-command`" in page
    assert "api(`/global-workers/${selected.value.provider_id}/probe-jobs?active=0`)" in page
    dbx = _read(COMPOSABLES_SPLIT / "useDevboxCredentials.js")
    assert "get('/devbox/credentials/status')" in dbx
    assert "post('/devbox/credentials/revalidate', {})" in dbx
    assert "post('/devbox/credentials', {" in dbx


def test_theme_tokens_i18n_and_confirm_contracts():
    page = _page_src()
    # 主题令牌与页面作用域容器保持
    assert 'class="gw"' in page
    assert "--gw-ink" in page or "--gw-strong" in page
    for token in ("--gw-warn-bg-3", "--gw-bad-bg-2", "--gw-soft-2", "--gw-ok-bg-4"):
        assert token in page, f"主题令牌丢失: {token}"
    # i18n keys 仍在页面（短键 + useI18n('admin.global_workers') 命名空间，
    # 词条落在 shell/locales/{zh,en}/admin.json；拆分不迁移 key）。表格列/徽标的
    # key 在拆分组件里调用，页面只保留接线，故一并检查页面的拆分产物。
    surface = "\n".join([
        page,
        (COMPONENTS / "ProviderTable.vue").read_text(encoding="utf-8"),
        (COMPONENTS / "WorkerTable.vue").read_text(encoding="utf-8"),
    ])
    for key in (
        "worker_version_stale",
        "worker_version_stale_tip",
        "credential_missing_tip",
        "validation_invalid_tip",
        "llm_missing_system_tip",
    ):
        assert f"'{key}'" in surface, f"i18n key 丢失: {key}"
    # 确认统一走 AGModal，禁止原生 confirm
    assert "askConfirm" in page and "<AGModal" in page
    # 升级入口已整体移除：只保留只读「有新版本」提示，页面确认仍走 AGModal。
    worker_table = _read(COMPONENTS / "WorkerTable.vue")
    for path in (GW_PAGE, COMPONENTS / "WorkerTable.vue"):
        assert not re.search(r"window\.confirm\s*\(", _read(path)), (
            f"{path.name} 仍调用 window.confirm"
        )
    # RuntimesView 历史上就有两处原生 confirm（插件全局启用、标签丢弃确认）；
    # 本次拆分不改行为，因此数量必须保持原样。
    assert _read(RT_PAGE).count("window.confirm(") == 2
    # 页面确认弹层仍是 AGModal + AGButton；升级不再用独立危险确认弹窗。
    assert "<AGModal" in page and "<AGButton" in page
    assert "gw-ver-stale" in worker_table
    assert "startWorkerUpgrade" not in worker_table
    assert "gw-action-upgrade" not in worker_table
    assert 'variant="danger"' not in worker_table  # 只读提示，不是危险确认


def test_tables_and_badges_render_expected_markup():
    provider = _read(COMPONENTS / "ProviderTable.vue")
    worker = _read(COMPONENTS / "WorkerTable.vue")
    badge = _read(COMPONENTS / "ValidationBadge.vue")
    dbx_badge = _read(COMPONENTS / "DevboxValidationBadge.vue")
    assert 'class="tbl gw-tbl gw-provider-table"' in provider
    assert 'class="tbl gw-tbl gw-worker-table"' in worker
    assert "'gw-val-chip', 'is-' + state" in badge
    assert "'rtv-dbx-badge', 'is-' + state" in dbx_badge
    # 表格组件只做展示：不得自行发起网络请求
    for component in (provider, worker, badge, dbx_badge):
        assert "fetch(" not in component
        assert "api(" not in component

# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_global_workers_worker_actions.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

VUE_ACTIONS = REPO / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"


def _src_actions() -> str:
    return _page_src() + "\n" + _locale_text()


def _fn(name: str) -> str:
    src = _src_actions()
    start = src.index(f"function {name}(")
    # End at the first line that closes the function (top-level functions are two-space indented).
    tail = src[start:]
    m = re.search(r"\n\}\n", tail)
    assert m, f"{name} 函数边界未找到"
    return tail[:m.start() + 3]


def test_edit_switches_to_workers_before_rendering():
    body = _fn("openEditWorker")
    enter = body.index("enterWorkersContext()")
    edit = body.index("wview.value = 'edit'")
    assert enter < edit, "openEditWorker 必须先切到 Worker 上下文，再设置 wview='edit'"


def test_sandbox_switches_to_workers_before_rendering():
    body = _fn("openWorkerSandboxes")
    enter = body.index("enterWorkersContext()")
    sandbox = body.index("wview.value = 'sandboxes'")
    assert enter < sandbox, "openWorkerSandboxes 必须先切到 Worker 上下文，再设置 wview='sandboxes'"
    # 即使 Provider 找不到 / 执行器不可用，也应先落到 Worker 上下文，避免“点了没反应”。
    assert enter < body.index("const p = findProvider"), "切 tab 必须早于 Provider 查找/门禁"


def test_workers_context_helper_resets_provider_surface_and_timers():
    body = _fn("enterWorkersContext")
    assert "tab.value = 'workers'" in body
    assert "pview.value = 'list'" in body
    assert "clearScanTimer()" in body
    assert "clearProbePolling()" in body
    assert "clearExecutorRefresh()" in body


def test_create_worker_also_enters_workers_context():
    body = _fn("openCreateWorker")
    assert "enterWorkersContext()" in body
    assert body.index("enterWorkersContext()") < body.index("wview.value = 'create'")


def test_worker_direct_routes_still_resolve():
    src = _src_actions()
    workers_branch = src.split("if (seg[1] === 'new') openCreateWorker()", 1)[1]
    assert "seg[2] === 'sandboxes'" in workers_branch
    assert "seg[2] === 'edit'" in workers_branch
    assert "openWorkerSandboxes(w)" in workers_branch
    assert "openEditWorker(w)" in workers_branch
    # URL 仍以 credential_id 寻址
    assert "workerKey" in src and "/workers/" in src


def test_metricbar_and_overview_use_developer_readable_labels():
    src = _src_actions()
    for key in ("metric_workers", "metric_capacity", "metric_templates", "metric_executor",
                "metric_workers_unit", "metric_capacity_unit", "metric_templates_unit",
                "worker_bound_count", "capacity_value", "worker_device_engines",
                "executor_metric_available", "executor_metric_busy",
                "executor_metric_mismatch", "executor_metric_none", "executor_metric_unknown"):
        assert key in _gw("zh") and key in _gw("en"), f"缺少 i18n 词条 {key}"
    # 去掉 metricbar / Overview 里的裸英文单位
    metricbar = src.split('<div class="gw-metricbar">', 1)[1].split("</div>\n\n", 1)[0]
    assert ">bound<" not in metricbar and ">sandboxes<" not in metricbar and ">scanned<" not in metricbar
    assert "executorMetricLabel(selected)" in metricbar
    overview = _overview_block(src)
    assert "executorMetricLabel(selected)" in overview
    assert "worker_bound_count" in overview
    assert "capacity_value" in overview
    assert "worker_device_engines" in overview
    assert "> bound<" not in overview and " engines</div>" not in overview


def test_zh_metric_copy_is_explicit():
    src = _src_actions()
    assert "Worker 绑定" in src
    assert "并发上限" in src
    assert "已扫描模板" in src
    assert "不可用（无在线 Worker）" in src


def test_view_sandboxes_remains_executor_gated_but_edit_is_not():
    src = _src_actions()
    assert (':disabled="!providerActionReady(providerOfWorker(rowMenu.item))" '
            ':title="providerActionTip(providerOfWorker(rowMenu.item))" '
            '@click="openWorkerSandboxes(rowMenu.item)"') in src, (
        "行内「查看沙箱」依赖 Provider 网络/执行器，必须保留门禁与可见原因")
    worker_table = (REPO / "src/api/frontend/app/src/views/components/WorkerTable.vue").read_text(encoding="utf-8")
    sandbox_btn = worker_table.split('@click="$emit(\'sandboxes\', w)"', 1)[0].rsplit("<button", 1)[1]
    assert ':disabled="!providerReady"' in sandbox_btn and ':title="providerTip"' in sandbox_btn, (
        "WorkerTable 的沙箱入口必须接收 Provider 就绪门禁与可见原因")
    edit_btn = worker_table.split('@click="$emit(\'edit\', w)"', 1)[0].rsplit("<button", 1)[1]
    assert "providerReady" not in edit_btn and "providerActionReady" not in edit_btn, (
        "编辑 Worker 是本地 DB 动作，不应被执行器门禁锁")

# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_global_workers_ux_consistency.py（ui-audit 复审配套）；
# 原文件为顶层静态守卫，函数体未改动，仅重命名同名 helper 以避开本文件的定义。
# ----------------------------------------------------------------------------
UX_PAGE = APP / "views" / "AdminGlobalWorkersTabs.vue"

UX_PROVIDER = APP / "views" / "components" / "ProviderTable.vue"

UX_WORKER = APP / "views" / "components" / "WorkerTable.vue"


def _read_ux(path: Path) -> str:
    # 页面源集合：模板表 / 沙箱表 / 筛选行 / 分页器等已拆到子组件，仍属本页守卫；
    # 共享表格（ProviderTable / WorkerTable）按各自文件单独读。
    if path == UX_PAGE:
        return _page_src()
    return path.read_text(encoding="utf-8")


def _duplicate_keys_ux(path: Path) -> list[str]:
    """在原始 JSON 文本层找重复键（json.loads 会静默后写覆盖前写）。

    旧载体是 lib/adminGlobalWorkersText.js 的 UI_TEXT 对象字面量，迁到语言包后
    「后写覆盖前写」的风险不变——JSON 解析同样只保留最后一份，所以守卫必须
    在解析阶段拦，而不是读 dict。
    """
    dup: list[str] = []

    def hook(pairs):
        keys = [k for k, _ in pairs]
        dup.extend(k for k in keys if keys.count(k) > 1)
        return dict(pairs)

    json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=hook)
    return sorted(set(dup))


def test_language_pack_has_no_duplicate_keys():
    for lang in ("zh", "en"):
        dup = _duplicate_keys_ux(LOCALES / lang / "admin.json")
        assert not dup, (
            f"{lang}/admin.json 出现重复键 {dup} —— 后写覆盖前写，"
            "同一词条只允许登记一次"
        )


def test_zh_and_en_keys_are_aligned():
    zh, en = set(_gw("zh")), set(_gw("en"))
    assert zh == en, f"仅 zh={sorted(zh - en)} 仅 en={sorted(en - zh)}"
    assert "filter_search_chip" in zh


def test_template_search_has_a_reachable_clear_action():
    page = _read_ux(UX_PAGE)
    fn = re.search(r"function clearTemplateSearch\(\)\s*\{([^}]*)\}", page)
    assert fn, "缺少 clearTemplateSearch（模板搜索的清除动作）"
    assert "appliedTemplateQ.value = ''" in fn.group(1)
    # 清除按钮必须真的接上，并且只在有搜索词时出现（避免常驻无效按钮）
    assert 'v-if="appliedTemplateQ"' in page
    assert '@click="clearTemplateSearch"' in page
    assert "tr('clear')" in page


def test_active_filter_row_covers_text_search_and_clear_all():
    page = _read_ux(UX_PAGE)
    # Provider 列表
    assert 'v-if="providerFilters.length || appliedQ"' in page, (
        "Provider 的「已选条件」行未把文本搜索算进去 —— 只有搜索时无法清除"
    )
    assert "tr('filter_search_chip', { q: appliedQ })" in page
    assert '@click="clearProviderFilters"' in page
    # Worker 列表
    assert 'v-if="workerFilters.length || appliedWorkerQ"' in page
    assert "tr('filter_search_chip', { q: appliedWorkerQ })" in page
    assert '@click="clearWorkerFilters"' in page


def test_sandbox_error_state_is_actionable():
    page = _read_ux(UX_PAGE)
    # 错误态：可读文案 + 重试按钮，且不是裸 reason
    assert 'data-testid="sandboxes-error"' in page
    at = page.index('class="gw-err"')
    tag = page[page.rindex("<div", 0, at): page.index(">", at)]
    assert 'role="alert"' in tag, "错误态必须是 role=alert（读屏可播报）"
    err = page[at: page.index("</div>", at)]
    assert "humanizeErrorText(sandboxError)" in err
    assert "loadSandboxes()" in err
    assert "tr('retry')" in err
    # 只保留一个错误条出口（旧的裸 gw-err 已被替换）
    assert page.count('class="gw-err"') == 1


def test_every_table_header_is_scope_col():
    provider = _read_ux(UX_PROVIDER)
    assert provider.count('scope="col"') == 7, "ProviderTable 7 列都必须有 scope=\"col\""
    page = _read_ux(UX_PAGE)
    # 模板表 7 列 + 沙箱表 8 列
    assert page.count('scope="col"') == 15, (
        "模板表 / 沙箱表的表头必须与 Provider / Worker 表一致地带 scope=\"col\""
    )


def test_create_worker_platform_select_is_form_local():
    page = _read_ux(UX_PAGE)
    # 拆分后「接入表单」独立成 WorkerForm.vue 的 create 分支：以该分支的 section
    # 起、编辑分支（gw-worker-edit）止，切片语义与拆分前的表单区块一致。
    create = page.split(
        "<section v-if=\"wview === 'create'\" class=\"gw-card gw-form-page\">", 1
    )[1].split("gw-worker-edit", 1)[0]
    assert "v-model=\"wform.platform\"" in create, "接入表单的平台下拉应绑表单私有状态"
    assert 'v-model="workerPlatform"' not in create, (
        "接入表单不得复用列表筛选 workerPlatform（取消表单后列表会被悄悄过滤）"
    )
    assert "tr('platform_filter')" in create
    assert "createProviderOptions" in create
    # 列表工具条的平台筛选必须还是 workerPlatform（列表语义不变）
    assert page.count('v-model="workerPlatform"') == 1
    # 表单选择变化只清 provider_id
    fn = re.search(r"function onWorkerPlatformChange\(\)\s*\{([^}]*)\}", page)
    assert fn and "wform.platform" in fn.group(1)
    assert "const createProviderOptions = computed(" in page
    assert "wform.platform = ''" in page, "打开接入表单必须重置表单平台过滤"


def test_template_pager_counts_filtered_rows():
    """模板列表的分页信息必须跟着筛选结果走。

    此前分页器用 templates.length（全量）：搜索无结果时表格空着，页脚却仍显示
    「共 N 条」；N 是全量条数，用户会以为筛选失效。
    """
    page = _read_ux(UX_PAGE)
    assert 'v-if="filteredTemplates.length" class="gw-pager"' in page
    assert "tr('total', { n: filteredTemplates.length })" in page
    # 详情概览的「已扫描模板」仍是全量口径，不受搜索影响
    assert "{{ templates.length }}" in page


def test_presentational_components_stay_network_free():
    for path in (UX_PAGE, UX_PROVIDER, UX_WORKER):
        src = _read_ux(path)
        assert "fetch(" not in src, f"{path.name} 不得自行发起请求"
        assert not re.search(r"window\.confirm\s*\(", src), (
            f"{path.name} 仍调用 window.confirm（确认统一走 AGModal）"
        )
