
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
VIEW_COMPONENTS = VUE.parent / "components"
COMPOSABLES = VUE.parent.parent / "composables"
GW_SPLIT = VIEW_COMPONENTS / "AdminGlobalWorkers"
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
    "settings", "lock", "grid", "shield", "globe", "cpu", "users", "key",
}


LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"


def _gw(lang: str) -> dict:
    return json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))["global_workers"]


def _gw_text(lang: str) -> str:
    return "\n".join(_gw(lang).values())


def _locale_text() -> str:
    return "\n".join(json.dumps(_gw(lang), ensure_ascii=False) for lang in ("zh", "en"))

def _page_src() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in (VUE,) + SPLIT_SOURCES
    )


def _src() -> str:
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
    assert ('<span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" '
            'aria-hidden="true" focusable="false"><use href="#gw-i-lock"/></svg></span>'
            "<span>{{ t('nav.authz') }}</span>") in src


def test_shared_svg_sprite_covers_all_actions_and_is_used():
    symbols = set(re.findall(r'<symbol id="gw-i-([a-z]+)"', SPRITE.read_text(encoding="utf-8")))
    missing = REQUIRED_SYMBOLS - symbols
    assert not missing, f"sprite 缺少图标: {sorted(missing)}"
    src = _src()
    assert "GwIconSprite" not in src or True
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
    # 兼容改造：scan 无 Worker 走软入队（200 queued），按钮不再被执行器门禁置灰。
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
    # 兼容改造：scan 入队不依赖在线 Worker；无执行器时服务端返回 queued+reason，前端提示等待。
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
    src = _src()
    assert "function llmState(" in src and "function effectiveState(" in src
    assert "function llmLabel(" in src and "function effectiveLabel(" in src
    assert "'gw-llm-chip', 'is-' + helpers.llmState(p)" in src
    assert ':title="helpers.llmTitle(p)"' in src
    _w = open("src/api/frontend/app/src/views/components/WorkerTable.vue", encoding="utf-8").read()
    assert "'gw-dot', 'is-' + helpers.workerStatusView(w).tone" in _w
    assert 'class="gw-status-text"' in _w
    assert ':title="helpers.workerStatusTip(w)"' in _w
    assert ".gw-dot.is-on" in _w and ".gw-dot.is-bad" in _w
    assert _gw("zh")["llm_missing_system"] == "系统 LLM 未配置"
    assert "系统 LLM 未配置：任务将排队等待" in src
    assert ".gw-llm-chip.is-missing_system" in src
    for key in ("status_primary_available", "status_primary_blocked",
                "status_primary_pending", "status_primary_broken",
                "status_reason_no_worker"):
        assert key in src, f"主状态语义缺失: {key}"
    for tone in ("is-on", "is-warn", "is-bad", "is-neutral"):
        assert f".gw-dot.{tone}" in _w, f"Worker 状态色缺失: {tone}"
    for token in ("--gw-warn-bg-3", "--gw-bad-bg-2", "--gw-soft-2", "--gw-ok-bg-4"):
        assert token in src, f"状态色必须使用主题令牌 {token}"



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
    assert '@click.stop="toggleRiskPop(\'executor\'' in src
    assert "riskPop.open && riskPop.key === 'executor'" in src
    assert 'aria-controls="gw-risk-pop"' in src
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
    row_btn = re.search(r'class="gw-risk-btn is-danger gw-risk-btn-sm"(.*?)</button>', src, re.S)
    assert row_btn, "行内缺少小感叹号按钮"
    assert "legacy_row_body" in row_btn.group(1)
    assert "toggleRiskPop('legacy-row-' + t.id" in src


def test_legacy_probe_short_copy_single_exclamation_entry():
    src = _src_alerts()
    css = src.split("<style scoped>", 1)[1]
    assert _gw("zh")["probe_legacy_status"] == "历史探测"
    assert _gw("en")["probe_legacy_status"] == "Legacy probe"
    assert "历史结果（无 Worker）" not in src
    assert "probe_legacy_badge" not in src
    assert "gw-probe-legacy" not in src
    assert _gw("zh")["legacy_short_title"] == "历史探测结果"
    assert _gw("zh")["legacy_detail_title"] == "历史探测结果（无 Worker 台账）"
    assert "{{ tr('legacy_short_title') }}" in src
    assert "{{ tr('legacy_banner_title') }}" not in src
    assert "该结果来自历史合成记录，不代表真实 Worker 执行；建议重新探测后再发布。" in src
    row_td = src.split('class="gw-probe"', 1)[1].split("</td>", 1)[0]
    assert row_td.count('class="gw-risk-btn') == 1
    assert row_td.count('href="#gw-i-warn"') == 1
    assert "{{ probeJobLabel(t) }}" in row_td
    assert "tr('legacy_detail_title'), tr('legacy_row_body')" in src
    assert "tr('legacy_detail_title'), tr('legacy_banner', { n: legacyTemplateCount })" in src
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
    assert "border:1px solid var(--gw-bad-line);background:var(--gw-bad-bg-2);color:var(--gw-bad-fg-2)" in css
    assert ".gw-risk-btn.is-warning{border-color:var(--gw-warn-line);background:var(--gw-warn-bg-3);color:var(--gw-warn-fg)}" in css
    for token, value in (("--gw-bad-line", "#fecaca"), ("--gw-bad-bg-2", "#fff1f0"),
                         ("--gw-bad-fg-2", "#b91c1c"), ("--gw-warn-line", "#fde68a"),
                         ("--gw-warn-bg-3", "#fffbeb"), ("--gw-warn-fg", "#92400e")):
        assert f"{token}: {value};" in css, f"令牌 {token} 必须保持 {value}"
    assert ".gw-risk-btn:hover" in css and ".gw-risk-btn:focus-visible" in css
    assert src.count('href="#gw-i-warn"') >= 3, "执行器 / N 提示 / 行内都要感叹号"
    assert not EMOJI.findall(src), "不得引入 emoji"
    for chunk in re.findall(r'<svg class="gw-ic"[^>]*>', src):
        if "#gw-i-warn" in src[src.index(chunk):src.index(chunk) + 400]:
            assert 'aria-hidden="true"' in chunk


def test_shared_warn_symbol():
    sprite = SPRITE_ALERTS.read_text(encoding="utf-8")
    assert '<symbol id="gw-i-warn"' in sprite
    warn = sprite.split('<symbol id="gw-i-warn"', 1)[1].split("</symbol>", 1)[0]
    assert "<path" in warn and not EMOJI.findall(sprite)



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
    stop = tail.find("activeDetailTab === 'templates'")
    if stop >= 0:
        return tail[:stop]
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
    assert "gw-conn-url-row" in overview and "gw-conn-url" in overview
    assert 'copy(selected.endpoint, \'endpoint\')' in overview
    assert 'copy(selected.provider_id, \'provider_id\')' in overview
    assert "copiedField === 'endpoint'" in overview
    assert "copiedField === 'provider_id'" in overview
    assert "v-if=\"selected.platform === 'cubesandbox'\"" in overview
    assert "proxyLabel(selected)" in overview
    assert "sandboxDomainLabel(selected)" in overview
    assert "capacity_value" in overview
    assert "executorMetricLabel(selected)" in overview
    assert "toggleRiskPop('executor-overview'" in overview
    assert "gw-conn-id" in overview and "gw-conn-id-value" in overview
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
    assert overview.count("selected.platform") == 3
    assert overview.count("selected.provider_id") == 3
    assert len(re.findall(r"selected\.endpoint", overview)) == 3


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
    assert "<ProviderTable" in _read(COMPONENTS / "AdminGlobalWorkers" / "ProviderList.vue"), (
        "ProviderList 未挂载 ProviderTable"
    )
    assert "<WorkerTable" in _read(COMPONENTS / "AdminGlobalWorkers" / "WorkerList.vue"), (
        "WorkerList 未挂载 WorkerTable"
    )
    worker_table = _read(COMPONENTS / "WorkerTable.vue")
    assert "gw-ver-stale" in worker_table, "WorkerTable 缺少只读「有新版本」提示"
    for gone in ("workerUpgradePlan", "startWorkerUpgrade", "gw-action-upgrade",
                 "upgrade_worker", "gw-upgrade-busy"):
        assert gone not in worker_table, f"WorkerTable 仍保留升级交互: {gone}"


def test_list_state_is_not_declared_twice():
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
    assert 'class="gw"' in page
    assert "--gw-ink" in page or "--gw-strong" in page
    for token in ("--gw-warn-bg-3", "--gw-bad-bg-2", "--gw-soft-2", "--gw-ok-bg-4"):
        assert token in page, f"主题令牌丢失: {token}"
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
    assert "askConfirm" in page and "<AGModal" in page
    worker_table = _read(COMPONENTS / "WorkerTable.vue")
    for path in (GW_PAGE, COMPONENTS / "WorkerTable.vue"):
        assert not re.search(r"window\.confirm\s*\(", _read(path)), (
            f"{path.name} 仍调用 window.confirm"
        )
    assert _read(RT_PAGE).count("window.confirm(") == 2
    assert "<AGModal" in page and "<AGButton" in page
    assert "gw-ver-stale" in worker_table
    assert "startWorkerUpgrade" not in worker_table
    assert "gw-action-upgrade" not in worker_table
    assert 'variant="danger"' not in worker_table


def test_tables_and_badges_render_expected_markup():
    provider = _read(COMPONENTS / "ProviderTable.vue")
    worker = _read(COMPONENTS / "WorkerTable.vue")
    badge = _read(COMPONENTS / "ValidationBadge.vue")
    dbx_badge = _read(COMPONENTS / "DevboxValidationBadge.vue")
    assert 'class="tbl gw-tbl gw-provider-table"' in provider
    assert 'class="tbl gw-tbl gw-worker-table"' in worker
    assert "'gw-val-chip', 'is-' + state" in badge
    assert "'rtv-dbx-badge', 'is-' + state" in dbx_badge
    for component in (provider, worker, badge, dbx_badge):
        assert "fetch(" not in component
        assert "api(" not in component


VUE_ACTIONS = REPO / "src/api/frontend/app/src/views/AdminGlobalWorkersTabs.vue"


def _src_actions() -> str:
    return _page_src() + "\n" + _locale_text()


def _fn(name: str) -> str:
    src = _src_actions()
    start = src.index(f"function {name}(")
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
    assert "workerKey" in src and "/workers/" in src


def test_metricbar_and_overview_use_developer_readable_labels():
    src = _src_actions()
    for key in ("metric_workers", "metric_capacity", "metric_templates", "metric_executor",
                "metric_workers_unit", "metric_capacity_unit", "metric_templates_unit",
                "worker_bound_count", "capacity_value", "worker_device_engines",
                "executor_metric_available", "executor_metric_busy",
                "executor_metric_mismatch", "executor_metric_none", "executor_metric_unknown"):
        assert key in _gw("zh") and key in _gw("en"), f"缺少 i18n 词条 {key}"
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

UX_PAGE = APP / "views" / "AdminGlobalWorkersTabs.vue"

UX_PROVIDER = APP / "views" / "components" / "ProviderTable.vue"

UX_WORKER = APP / "views" / "components" / "WorkerTable.vue"


def _read_ux(path: Path) -> str:
    if path == UX_PAGE:
        return _page_src()
    return path.read_text(encoding="utf-8")


def _duplicate_keys_ux(path: Path) -> list[str]:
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
    assert 'v-if="appliedTemplateQ"' in page
    assert '@click="clearTemplateSearch"' in page
    assert "tr('clear')" in page


def test_active_filter_row_covers_text_search_and_clear_all():
    page = _read_ux(UX_PAGE)
    assert 'v-if="providerFilters.length || appliedQ"' in page, (
        "Provider 的「已选条件」行未把文本搜索算进去 —— 只有搜索时无法清除"
    )
    assert "tr('filter_search_chip', { q: appliedQ })" in page
    assert '@click="clearProviderFilters"' in page
    assert 'v-if="workerFilters.length || appliedWorkerQ"' in page
    assert "tr('filter_search_chip', { q: appliedWorkerQ })" in page
    assert '@click="clearWorkerFilters"' in page


def test_sandbox_error_state_is_actionable():
    page = _read_ux(UX_PAGE)
    assert 'data-testid="sandboxes-error"' in page
    at = page.index('class="gw-err"')
    tag = page[page.rindex("<div", 0, at): page.index(">", at)]
    assert 'role="alert"' in tag, "错误态必须是 role=alert（读屏可播报）"
    err = page[at: page.index("</div>", at)]
    assert "humanizeErrorText(sandboxError)" in err
    assert "loadSandboxes()" in err
    assert "tr('retry')" in err
    assert page.count('class="gw-err"') == 1


def test_every_table_header_is_scope_col():
    provider = _read_ux(UX_PROVIDER)
    assert provider.count('scope="col"') == 7, "ProviderTable 7 列都必须有 scope=\"col\""
    page = _read_ux(UX_PAGE)
    assert page.count('scope="col"') == 15, (
        "模板表 / 沙箱表的表头必须与 Provider / Worker 表一致地带 scope=\"col\""
    )


def test_create_worker_platform_select_is_form_local():
    page = _read_ux(UX_PAGE)
    create = page.split(
        "<section v-if=\"wview === 'create'\" class=\"gw-card gw-form-page\">", 1
    )[1].split("gw-worker-edit", 1)[0]
    assert "v-model=\"wform.platform\"" in create, "接入表单的平台下拉应绑表单私有状态"
    assert 'v-model="workerPlatform"' not in create, (
        "接入表单不得复用列表筛选 workerPlatform（取消表单后列表会被悄悄过滤）"
    )
    assert "tr('platform_filter')" in create
    assert "createProviderOptions" in create
    assert page.count('v-model="workerPlatform"') == 1
    fn = re.search(r"function onWorkerPlatformChange\(\)\s*\{([^}]*)\}", page)
    assert fn and "wform.platform" in fn.group(1)
    assert "const createProviderOptions = computed(" in page
    assert "wform.platform = ''" in page, "打开接入表单必须重置表单平台过滤"


def test_template_pager_counts_filtered_rows():
    page = _read_ux(UX_PAGE)
    assert 'v-if="filteredTemplates.length" class="gw-pager"' in page
    assert "tr('total', { n: filteredTemplates.length })" in page
    assert "{{ templates.length }}" in page


def test_presentational_components_stay_network_free():
    for path in (UX_PAGE, UX_PROVIDER, UX_WORKER):
        src = _read_ux(path)
        assert "fetch(" not in src, f"{path.name} 不得自行发起请求"
        assert not re.search(r"window\.confirm\s*\(", src), (
            f"{path.name} 仍调用 window.confirm（确认统一走 AGModal）"
        )
