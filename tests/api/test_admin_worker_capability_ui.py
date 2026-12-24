"""Static guards for the simplified Global Workers UX (list / edit / upgrade / menu).

并入 apple_layout：六列固定栅格 / 窄屏卡片 / 无横向滚动 / 编辑页只改名的布局守卫。"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APP = REPO / "src" / "api" / "frontend" / "app" / "src"
VUE = APP / "views" / "AdminGlobalWorkersTabs.vue"
WORKER = APP / "views" / "components" / "WorkerTable.vue"
PROVIDER = APP / "views" / "components" / "ProviderTable.vue"

JOB_TYPES = ("check_template", "kill_sandbox", "validate_cred")

# Global Workers 页面已拆分为页面 + 展示子组件 + display.js + composables；静态守卫
# 仍按「整页源集合」断言（同一套行为不变），否则表格/菜单/表单抽走后会误报。
GW_SPLIT = APP / "views" / "components" / "AdminGlobalWorkers"
# 子组件按页面渲染分支顺序排列，与拆分前单文件的文档顺序一致。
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
    APP / "composables" / "useGlobalWorkersData.js",
    APP / "composables" / "useGlobalWorkersActions.js",
    APP / "composables" / "useGlobalWorkersState.js",
    APP / "composables" / "useGlobalWorkersApi.js",
)

NEW_KEYS = [
    # 业务语言
    "cap_name_check_template", "cap_name_kill_sandbox", "cap_name_validate_cred",
    "cap_summary_ok", "cap_summary_pending", "cap_summary_missing", "cap_summary_mixed",
    "cap_item", "cap_tip_supported", "cap_tip_unknown", "cap_tip_missing", "cap_tip_ok",
    # 版本
    "worker_version", "worker_version_build", "worker_version_build_tip",
    "worker_version_unreported", "worker_version_stale", "worker_version_stale_tip",
    "worker_version_expected", "worker_version_low", "worker_version_low_tip",
    # 状态
    "status_primary_available", "status_primary_blocked", "status_primary_pending",
    "status_primary_disabled", "status_primary_broken", "status_reason_no_worker",
    "status_reason_worker_unknown", "status_reason_validation_invalid",
    "status_reason_cred_missing", "status_badge_repair",
    "status_dim_enabled", "status_dim_credential", "status_dim_worker", "status_dim_data",
    "status_cred_valid", "status_cred_pending", "status_cred_invalid",
    "status_cred_unreported", "status_cred_missing",
    "status_worker_online", "status_worker_offline", "status_worker_unknown",
    "status_data_ok", "status_data_broken",
    # 列表列名 / Provider 汇总
    "col_provider_platform",
    "cap_source_claims", "cap_source_baseline", "cap_source_declaration",
    "cap_source_legacy", "cap_source_contract", "cap_source_unknown",
]


def _page_surface() -> str:
    """整页源集合：页面本体 + 全部拆分产物（子组件 / display.js / 样式 / composables）。"""
    return "\n".join(
        path.read_text(encoding="utf-8") for path in (VUE,) + SPLIT_SOURCES
    )


def _read(path: Path) -> str:
    # 页面级读取一律走整页源集合；表格/徽标等共享文件仍按各自路径读。
    if path == VUE:
        return _page_surface()
    return path.read_text(encoding="utf-8")


def _render_sources() -> str:
    return "\n".join(_read(p) for p in (VUE, WORKER, PROVIDER))


LOCALES = REPO / "src" / "api" / "frontend" / "shell" / "locales"


def _gw(lang: str) -> dict:
    """Global Workers 文案的载体：shell/locales/{zh,en}/admin.json 的
    admin.global_workers.*（PR #4478 复审要求的「迁进语言包」，后续单已迁完）。
    守卫直接读真实语言包，不再解析已删除的 lib/adminGlobalWorkersText.js。"""
    return json.loads((LOCALES / lang / "admin.json").read_text(encoding="utf-8"))["global_workers"]


def _gw_text(lang: str) -> str:
    """该语言 global_workers 的全部文案（给「某串不得出现」这类断言用）。"""
    return "\n".join(_gw(lang).values())


# ── 1. 业务语言 ──────────────────────────────────────────────────────────────
def test_capability_names_are_business_language():
    zh, en = _gw("zh"), _gw("en")
    assert zh["cap_name_check_template"] == "模板校验"
    assert zh["cap_name_kill_sandbox"] == "沙箱回收"
    assert zh["cap_name_validate_cred"] == "凭据校验"
    assert en["cap_name_check_template"] == "Template check"
    assert "function capabilityName(jobType)" in _read(VUE)
    assert "CAPABILITY_TEXT_KEY" in _read(VUE)


def test_no_raw_job_type_is_rendered():
    for path in (WORKER, PROVIDER):
        src = _read(path)
        for job_type in JOB_TYPES:
            assert f">{job_type}<" not in src, f"{path.name} 直接渲染了 {job_type}"
            assert f"'{job_type}'" not in src, f"{path.name} 出现 job_type 字面量 {job_type}"
    page = _read(VUE)
    assert "v-for=\"jt in capabilityTypes\"" not in page
    assert ">{{ jt }}<" not in page


def test_unknown_is_not_rendered_as_unsupported():
    page = _read(VUE)
    zh, en = _gw("zh"), _gw("en")
    assert zh["worker_cap_unknown"] == "未上报"
    assert en["worker_cap_unknown"] == "not reported"
    assert zh["cap_tip_unknown"] == "Worker 未声明该能力，不代表不支持；升级到当前版本后会补齐声明"
    assert "not mean unsupported" in _gw_text("en")
    assert "return workerMissingTypes(w).includes(jobType) ? 'off' : 'unknown'" in page


# ── 2. 列表精简：明细只进 tooltip ─────────────────────────────────────────────
def test_list_drops_version_and_capability_columns():
    src = _read(WORKER)
    for gone in ("gw-worker-ver", "gw-cap-chip", "gw-cap-summary", "gw-cap-item",
                 "workerVersionLabel(", "workerCapabilitySummary(", "gw-status-badge",
                 "gw-eff-chip", "gw-val-chip"):
        assert gone not in src, f"列表不得再渲染 {gone}"
    # 明细仍可从行内 tooltip 拿到
    page = _read(VUE)
    tip = page.split("function workerStatusTip(w)", 1)[1].split("\n}", 1)[0]
    assert "workerVersionLabel(w)" in tip, "版本必须可从 tooltip 获得"
    assert "workerCapabilitySummary(w)" in tip, "能力摘要必须可从 tooltip 获得"
    assert "cap_item" in tip


def test_status_column_is_one_primary_state_plus_reason():
    worker = _read(WORKER)
    page = _read(VUE)
    assert "helpers.workerStatusView(w).text" in worker
    assert worker.count("helpers.workerStatusView(w).tone") == 1
    assert "helpers.workerStatusTip(w)" in worker
    assert "helpers.workerStatusBadge" not in worker, "列表不再叠加副徽标"
    for fn in ("function workerStatusView(w)", "function workerStatusTip(w)",
               "function workerEnabled(w)", "function workerOnline(w)",
               "function workerValidationCode(w)", "function workerCredentialDimLabel(w)",
               "function workerDimLabel(w)"):
        assert fn in page, f"缺少状态模型函数 {fn}"
    assert "text: reason ? label + ' · ' + reason : label" in page


def test_status_copy_has_no_concatenated_strings():
    zh = _gw_text("zh")
    for text in ("已禁用校验失败待修复", "正常可用", "升级指引"):
        assert text not in zh, f"不得再出现「{text}」"


# ── 3. 升级只读：有新版本提示，控制面不发起升级 ─────────────────────────────
def test_stale_hint_is_read_only_and_never_an_action():
    page = _read(VUE)
    worker = _read(WORKER)
    # 只读徽标 + 落后基线判定；没有任何升级请求/轮询/弹层。
    assert "helpers.workerVersionStale(w)" in worker
    assert "gw-ver-stale" in worker
    assert "tr('worker_version_stale')" in worker
    for gone in ("startWorkerUpgrade", "UPGRADE_POLL_MS", "UPGRADE_MAX_POLLS",
                 "openUpgradeGuide", "UpgradeDialog", "worker_upgrade_guide",
                 "升级指引"):
        assert gone not in page and gone not in worker, f"仍残留升级交互: {gone}"
    assert "/workers/${cid}/upgrade" not in page
    assert "worker_too_old_for_upgrade" not in page


def test_stale_hint_only_when_behind_baseline():
    page = _read(VUE)
    worker = _read(WORKER)
    assert "function workerVersionStale(w)" in page
    assert "function expectedWorkerVersion(w)" in page
    assert "function workerVersionStaleTip(w)" in page
    assert 'v-if="helpers.workerVersionStale(w)"' in worker
    assert _gw("zh")["worker_version_stale_tip"].startswith("已落后于控制面基线")
    assert "agent.py" in _gw_text("zh")
    # 已是最新（worker_version_stale=false）时不渲染任何升级控件。
    assert "upgrade_auto_unsupported" not in page
    assert "gw-action-upgrade" not in worker


def test_no_upgrade_control_survives_in_worker_list():
    worker = _read(WORKER)
    zh = _gw("zh")
    for gone in ("upgrade_now", "upgrade_running", "upgrade_queued", "upgrade_done",
                 "upgrade_auto_unsupported", "upgrade_manual_needed", "upgrade_offline",
                 "provider_workers_upgrade"):
        assert gone not in worker, f"WorkerTable 仍渲染 {gone}"
        assert gone not in zh, f"zh 词表仍保留 {gone}"


# ── 4. 编辑页只改名 ───────────────────────────────────────────────────────────
# ── 5. 行菜单：portal + fixed + 翻转/贴边 ─────────────────────────────────────
def test_row_menu_is_a_portal_with_fixed_position():
    page = _read(VUE)
    worker = _read(WORKER)
    assert "<Teleport to=\"body\">" in page, "行菜单必须 Teleport 到 body"
    # 拆分后菜单是 RowMenu.vue：测量 ref 由子组件回传给页面（:ref="setRowMenuEl"）。
    assert ':ref="setRowMenuEl"' in page, "行菜单必须把测量 ref 回传给页面"
    menu = page.split(".gw-pop{", 1)[1].split("}", 1)[0]
    assert "position:fixed" in menu
    assert "width:190px" in menu, "菜单宽度固定，不随列宽抖动"
    assert "box-sizing:border-box" in menu
    assert "z-index:" in menu and int(re.search(r"z-index:(\d+)", menu).group(1)) >= 1000
    assert "gw-pop" not in worker, "菜单位于页面层，不属于表格组件"


def test_row_menu_flips_and_clamps_to_viewport():
    page = _read(VUE)
    fn = page.split("function positionRowMenu()", 1)[1].split("\n}", 1)[0]
    assert "getBoundingClientRect()" in fn, "坐标按触发按钮 rect 计算"
    assert "r.right - w" in fn, "右侧不足必须右对齐触发按钮"
    assert "r.top - h - gap" in fn, "下方不足必须向上翻转"
    assert "edge = 8" in fn, "视口边缘留 8px"
    assert "el.offsetHeight" in fn, "用真实高度判断是否放得下"
    assert "nextTick(positionRowMenu)" in page, "打开后测量真实尺寸再定位"


def test_row_menu_closes_on_scroll_and_repositions_on_resize():
    page = _read(VUE)
    assert "globalThis.addEventListener('scroll', closeRowMenu, true)" in page
    assert "function onViewportResize()" in page
    assert "globalThis.addEventListener('resize', onViewportResize)" in page
    resize = page.split("function onViewportResize()", 1)[1].split("\n}", 1)[0]
    assert "positionRowMenu" in resize, "resize 后重新定位（不漂移）"
    assert "function closeRowMenu()" in page
    doc = page.split("function onRowDocClick(e)", 1)[1].split("\n}", 1)[0]
    assert "e.target.closest('.gw-pop')" in doc, "点击菜单外关闭"


def test_provider_and_worker_share_one_menu_implementation():
    page = _read(VUE)
    assert page.count('class="gw-pop"') == 1, "Provider/Worker 共用同一套行菜单"
    assert "function toggleRowMenu(kind, item, ev)" in page
    assert "onProviderRowMenu(p, ev)" in page and "onWorkerRowMenu(w, ev)" in page


# ── 6. i18n / 主题令牌 ────────────────────────────────────────────────────────
def test_i18n_zh_en_keys_are_aligned():
    zh, en = set(_gw("zh")), set(_gw("en"))
    assert zh == en, f"仅 zh={sorted(zh - en)} 仅 en={sorted(en - zh)}"
    for key in NEW_KEYS:
        assert key in zh and key in en, f"缺少对齐词条 {key}"


def test_new_copy_uses_gw_theme_tokens_for_dark_mode():
    page = _read(VUE)
    worker = _read(WORKER)
    for src, rules in (
        (worker, (".gw-status-line {", ".gw-actions {", ".gw-cell-usage {",
                  ".gw-ver-stale {")),
        (page, (".gw-pop{", ".gw-we-body{", ".gw-we-ver{")),
    ):
        for rule in rules:
            assert rule in src, f"缺少样式 {rule}"
    for src, tokens in (
        (worker, ("--gw-line-5", "--gw-warn-line", "--gw-warn-bg-3", "--gw-soft-hover",
                  "--gw-blue-bg-2", "--gw-green", "--gw-amber", "--gw-faint-2")),
        (page, ("--gw-line-3", "--gw-soft-2", "--gw-warn-bg-3", "--gw-bad-bg-2",
                "--gw-surface", "--gw-ink-3")),
    ):
        for token in tokens:
            assert token in src, f"缺少主题令牌 {token}"
    assert not re.search(r"#[0-9a-fA-F]{3,8}",
                         worker.split("<style scoped>", 1)[1]), "WorkerTable 写死裸色值"
    # 拆分后深色档样式迁到 global-workers.css（全局样式，不再包 :global()）。
    dark = page.split(":root[data-theme-mode='dark']", 1)[1].split(
        ":root[data-theme-mode='auto']", 1)[0]
    for token in ("--gw-soft-2", "--gw-warn-bg-3", "--gw-bad-bg-2", "--gw-amber"):
        assert token in dark, f"深色档缺少 {token} 覆盖"


# ----------------------------------------------------------------------------
# 合并自 tests/api/test_admin_workers_apple_layout.py（同族用例；函数体未改动）。
# ----------------------------------------------------------------------------

PAGE = APP / "views" / "AdminGlobalWorkersTabs.vue"


NEW_LAYOUT_KEYS = [
    "worker_id_tag", "worker_status_active", "worker_device_label", "worker_last_seen",
    "col_engines_sandboxes", "unit_engines", "unit_sandboxes",
    "cap_name_check_template", "cap_name_kill_sandbox", "cap_name_validate_cred",
    "col_provider_platform", "worker_version_stale", "worker_version_stale_tip",
]


def test_worker_table_is_a_fixed_six_column_grid():
    src = _read(WORKER)
    assert 'class="tbl gw-tbl gw-worker-table"' in src
    assert "<colgroup>" in src
    assert src.count("<col class=") == 6, "Worker 列表固定 6 列（名称/Provider·平台/状态/设备/运行/操作）"
    assert "table-layout: fixed" in src
    assert "height: 56px" in src
    assert "border-bottom: 1px solid var(--gw-line-5)" in src
    assert ".gw-worker-name {" in src and "font-size: 14px" in src and "font-weight: 600" in src
    assert "tr('worker_id_tag', { id: w.credential_id })" in src


def test_list_only_keeps_judging_and_acting_information():
    src = _read(WORKER)
    # 版本哈希 / 能力 / 校验明细不铺在列表
    for gone in ("gw-worker-ver", "gw-cap-chip", "gw-cap-summary", "gw-cap-item",
                 "workerVersionLabel(", "workerCapabilitySummary(",
                 "workerCapabilityItems(", "validationLabel(", "effectiveLabel("):
        assert gone not in src, f"列表不得再渲染 {gone}"
    # 名称 + ID、Provider/平台、状态、设备、引擎/沙箱、操作
    assert "helpers.providerLabel(w.provider_id)" in src
    assert "helpers.workerStatusView(w).text" in src
    assert "w.device_name" in src
    assert "tr('unit_engines')" in src and "tr('unit_sandboxes')" in src
    assert src.count(":data-label=") >= 5


def test_status_is_one_line_with_reason():
    src = _read(WORKER)
    assert ".gw-status-line {" in src
    assert "helpers.workerStatusView(w).text" in src
    assert "helpers.workerStatusTip(w)" in src, "完整维度/版本/能力只在 tooltip"
    assert "gw-eff-chip" not in src and "gw-status-badge" not in src


def test_no_upgrade_action_is_rendered():
    src = _read(WORKER)
    assert "helpers.workerVersionStale(w)" in src
    assert "tr('worker_version_stale')" in src
    assert "gw-ver-stale" in src
    for gone in ("startWorkerUpgrade", "upgrade_now", "upgrade_auto_unsupported",
                 "gw-action-upgrade", "open-upgrade"):
        assert gone not in src, f"WorkerTable 仍残留升级交互: {gone}"
    assert "升级指引" not in src


def test_usage_is_number_plus_unit_and_actions_never_wrap():
    src = _read(WORKER)
    usage = src.split(".gw-cell-usage {", 1)[1].split("}", 1)[0]
    assert "text-align: right" in usage and "white-space: nowrap" in usage
    actions = src.split(".gw-actions {", 1)[1].split("}", 1)[0]
    assert "flex-wrap: nowrap" in actions, "操作列不得换行"
    assert "justify-content: flex-end" in actions


def test_icon_only_collapse_below_1360_keeps_accessible_labels():
    src = _read(WORKER)
    media = src.split("@media (max-width: 1359px) {", 1)[1].split("\n}", 1)[0]
    assert ".gw-btn-txt" in media and "display: none" in media
    assert "width: 28px" in media
    assert ":aria-label=" in src and ":title=" in src


def test_below_960_switches_to_cards_without_horizontal_scroll():
    src = _read(WORKER)
    media = src.split("@media (max-width: 959px) {", 1)[1]
    assert "display: flex" in media
    assert "border-radius: 12px" in media
    assert "min-width: 0" in media
    assert "overflow-x: visible" in media
    assert "attr(data-label)" in media


def test_worker_edit_page_only_renames():
    page = _read(PAGE)
    # 拆分后编辑页是 WorkerForm.vue 的 gw-worker-edit 分支：以该组件模板结束为界。
    edit = page.split('class="gw-card gw-form-page gw-worker-edit"', 1)[1].split(
        "</template>", 1)[0]
    assert edit.count("<input") == 1, "编辑页只允许一个可编辑输入"
    assert 'v-model.trim="wEdit.name"' in edit
    assert "providerLabel(wEdit.provider_id)" in edit
    assert "wEdit.platform" in edit
    assert "worker_device_label" in edit
    assert "workerStatusView(workerEditTarget).text" in edit
    assert "workerStatusTip(workerEditTarget)" in edit
    assert "gw-we-ver" in edit and "workerVersionLabel(workerEditTarget)" in edit
    for banned in ("workerCapabilitySummary(workerEditTarget)",
                   "workerCapabilityItems(workerEditTarget)",
                   "expectedWorkerVersion(workerEditTarget)",
                   "workerUpgradeStateLabel(workerEditTarget)",
                   "startWorkerUpgrade(workerEditTarget)",
                   "openUpgradeGuide(workerEditTarget)",
                   "workerCredentialDimLabel(workerEditTarget)",
                   "workerDimLabel(workerEditTarget)",
                   "workerDataBroken(workerEditTarget)",
                   "workerEditTarget.validation_error",
                   "workerStatusBadge(workerEditTarget)"):
        assert banned not in edit, f"编辑页不得再出现 {banned}"
    for key in ("worker_block_identity", "worker_block_version",
                "worker_block_validation", "worker_capability",
                "worker_upgrade_current", "worker_upgrade_expected"):
        assert f"tr('{key}')" not in edit, f"编辑页不得再渲染 {key}"
    assert '@click="saveWorkerEdit"' in page
    assert 'api(`/global-workers/${wEdit.credential_id}`, { method: \'PUT\'' in page


def test_edit_page_footer_and_responsive_stack():
    page = _read(PAGE)
    assert "class=\"gw-form-footer gw-we-footer\"" in page
    assert 'class="btn" :disabled="busy || !wEdit.name" @click="saveWorkerEdit"' in page
    assert "justify-content:flex-end" in page.split(".gw-we-footer{", 1)[1].split("}", 1)[0]
    assert ".gw-we-body{display:flex;flex-direction:column;gap:16px" in page, "字段间距 16px"
    media = page.split("@media(max-width:959px){", 1)[1].split(".gw-metricbar", 1)[0]
    assert ".gw-we-readonly-row" in media and "grid-template-columns:1fr" in media
    assert ".gw-we-footer" in media


def test_new_helpers_are_wired_into_the_table_helpers():
    page = _read(PAGE)
    for fn in ("function workerStatusView(w)", "function capabilityName(jobType)",
               "function workerVersionStale(w)", "function workerVersionStaleTip(w)"):
        assert fn in page, f"缺少辅助函数 {fn}"
    helpers = page.split("const gwWorkerTableHelpers = {", 1)[1].split("}", 1)[0]
    for fn in ("workerStatusView", "capabilityName", "workerVersionStale",
               "workerVersionStaleTip", "expectedWorkerVersion"):
        assert fn in helpers, f"表格 helpers 未接线 {fn}"


def test_new_copy_exists_in_zh_and_en():
    zh, en = _gw("zh"), _gw("en")
    assert set(zh) == set(en), (
        f"仅 zh={sorted(set(zh) - set(en))} 仅 en={sorted(set(en) - set(zh))}")
    for key in NEW_LAYOUT_KEYS:
        assert key in zh and key in en, f"缺少对齐词条 {key}"
    assert zh["worker_id_tag"] == "ID {id}"
    assert zh["worker_status_active"] == "可用"
    assert zh["col_engines_sandboxes"] == "在线引擎 / 沙箱"
    assert zh["cap_name_check_template"] == "模板校验"
    assert zh["col_provider_platform"] == "Provider / 平台"
    assert zh["worker_version_stale"] == "有新版本"


def test_layout_colors_only_use_gw_tokens():
    worker_css = _read(WORKER).split("<style scoped>", 1)[1]
    assert not re.search(r"#[0-9a-fA-F]{3,8}", worker_css), "WorkerTable 样式不得写死裸色值"
    for token in ("--gw-line-3", "--gw-line-5", "--gw-soft-hover", "--gw-warn-line",
                  "--gw-warn-bg-3", "--gw-amber", "--gw-green",
                  "--gw-red", "--gw-blue-bg-2"):
        assert token in worker_css, f"WorkerTable 样式缺少主题令牌 {token}"
    page = _read(PAGE)
    # 拆分后深色档样式迁到 global-workers.css（全局样式，不再包 :global()）。
    dark = page.split(":root[data-theme-mode='dark']", 1)[1].split(
        ":root[data-theme-mode='auto']", 1)[0]
    for token in ("--gw-line-5", "--gw-soft-2", "--gw-soft-hover", "--gw-bad-bg-2"):
        assert token in dark, f"深色档缺少 {token} 覆盖"


def test_no_emoji_in_layout_markup():
    emoji = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")
    for path in (PAGE, WORKER, PROVIDER):
        hits = emoji.findall(_read(path))
        assert not hits, f"{path.name} 仍有 emoji 图标: {sorted(set(hits))}"


def test_presentational_components_stay_network_free():
    for path in (WORKER, PROVIDER):
        src = _read(path)
        assert "fetch(" not in src and "window.confirm(" not in src
        assert "api(" not in src
