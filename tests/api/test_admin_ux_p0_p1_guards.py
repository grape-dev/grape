"""Static guards for the admin-console P0/P1 UX fixes (UX-AUDIT-REPORT).

Covered:
- P0-1 AGModal is actually styled in the standalone admin document, and the
  shared AG component CSS bundle is linked by admin.html.
- P0-2 <=900px sidebar drawer: hamburger, off-canvas transform, overlay,
  Esc/overlay close, and body scroll lock.
- P1-6 light-mode health green and dark-mode blue text / active nav meet AA.
- P1-7 list/template load errors are rendered as an independent retryable
  error state instead of falling through to the empty state.
- P1-8 /admin/system-llm and /admin/global-workers are routed explicitly;
  /admin/global-workers keeps its URL and renders an overview.
- Narrow-screen containers can shrink (`min-width: 0`) so the page itself
  does not scroll horizontally.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FRONTEND = REPO / "src" / "api" / "frontend"
APP = FRONTEND / "app" / "src"
ADMIN_HTML = FRONTEND / "shell" / "admin.html"
ADMIN_VIEW = APP / "views" / "AdminView.vue"
GW_PAGE = APP / "views" / "AdminGlobalWorkersTabs.vue"
# 2026-12-24 组件拆分：列表/面板/展示函数/共享样式在 components/AdminGlobalWorkers。
GW_DIR = APP / "views" / "components" / "AdminGlobalWorkers"
GW_CSS = GW_DIR / "global-workers.css"
GW_STATE = APP / "composables" / "useGlobalWorkersState.js"
GW_DATA = APP / "composables" / "useGlobalWorkersData.js"
VITE_CONFIG = FRONTEND / "app" / "vite.config.js"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _gw_bundle(*extra: str) -> str:
    """页面 + 拆分后的组件/展示函数/共享样式 + 额外源码，按整体校验。"""
    parts = [_read(GW_PAGE)]
    for p in sorted(GW_DIR.rglob("*")):
        if p.is_file() and p.suffix in (".vue", ".js", ".css"):
            parts.append(_read(p))
    for name in extra:
        path = {"data": GW_DATA}.get(name)
        if path is not None:
            parts.append(_read(path))
    return "\n".join(parts)


def _relative_luminance(rgb):
    def channel(v):
        v = v / 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(fg, bg):
    l1, l2 = sorted((_relative_luminance(fg), _relative_luminance(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def test_p0_1_admin_shell_loads_ag_component_css_and_has_modal_fallback():
    html = _read(ADMIN_HTML)
    # Root cause: AGModal scoped CSS is split into shared AG chunks, which the
    # admin document never linked. ag-ui.css is the stable aggregate produced by
    # the Vite build; linking it restores AGModal/AGButton for every usage.
    assert "/static-vue/assets/ag-ui.css" in html
    vite = _read(VITE_CONFIG)
    assert "ag-ui.css" in vite
    # Build-time guard: a bundle without these rules must fail instead of
    # shipping an invisible confirmation modal.
    assert "AG component CSS bundle missing" in vite
    assert "admin-view.css missing .a-modal__mask fallback" in vite
    assert re.search(r"viewcss/admin-view\.css\?v=\d+", html)
    assert re.search(r"/static-vue/assets/ag-ui\.css\?v=\d+", html)

    view = _read(ADMIN_VIEW)
    mask = re.search(r"\.a-modal__mask\s*\{([^}]*)\}", view, re.S)
    panel = re.search(r"\.a-modal\s*\{([^}]*)\}", view, re.S)
    assert mask and panel, "admin-view.css 必须包含 AGModal 兜底样式"
    mask_css, panel_css = mask.group(1), panel.group(1)
    assert "position: fixed" in mask_css
    assert "inset: 0" in mask_css
    assert "background: rgba(0, 0, 0" in mask_css
    assert "align-items: center" in mask_css and "justify-content: center" in mask_css
    assert re.search(r"z-index:\s*2000", mask_css)
    assert "background: var(--c" in panel_css
    assert "border-radius: var(--r2" in panel_css
    assert "box-shadow:" in panel_css
    assert "max-width: min(92vw, 520px)" in panel_css
    # Teleported dialog must not overflow a 390px viewport.
    assert "min-width: 0" in panel_css
    # AGModal scoped CSS is more specific than a single class; repeat the class
    # so the admin mask z-index actually wins over .gw-pop (z-index 1400).
    assert ".a-modal__mask.a-modal__mask" in view
    assert re.search(r"\.a-modal__mask\.a-modal__mask\s*\{[^}]*z-index:\s*2000", view, re.S)


def test_p0_2_admin_sidebar_is_a_narrow_screen_drawer():
    view = _read(ADMIN_VIEW)
    assert 'class="sb-toggle"' in view
    assert 'class="sb-ov"' in view
    assert "aria-controls=\"adminSidebar\"" in view
    assert ":aria-expanded=\"sidebarOpen" in view
    assert re.search(r"@media\s*\(max-width:\s*900px\)", view)
    media = view.split("@media (max-width: 900px)", 1)[1]
    assert "transform: translateX(-232px)" in media
    assert ".sb.is-open" in media and "transform: translateX(0)" in media
    assert ".sb-ov.is-open" in media
    assert "body.admv-sb-lock" in view and "overflow: hidden" in view
    # Esc, overlay and nav clicks all close; the listener is installed and removed.
    assert "e.key === 'Escape'" in view
    assert "closeSidebar" in view
    assert "addEventListener('keydown', onAdminKeydown)" in view
    assert "removeEventListener('keydown', onAdminKeydown)" in view
    assert "addEventListener('resize', syncSidebarViewport)" in view


def test_p1_6_contrast_tokens_meet_aa():
    # 亮色 token 在 Tabs.vue 的 :root 块，暗色覆盖在拆分后的 global-workers.css。
    page = _gw_bundle()
    # Light health green (可用 / 能力完整 / 执行器).
    assert "--gw-green: #15803d;" in page
    # Dark health green and blue text (on dark card colour 303033).
    assert re.search(r"\[data-theme-mode='dark'\]\)?\s*\{.*?--gw-green: #5ee08a;", page, re.S)
    assert re.search(r"\[data-theme-mode='dark'\]\)?\s*\{.*?--gw-blue-2: #4da3ff;", page, re.S)

    view = _read(ADMIN_VIEW)
    assert "--admv-link-text: #4da3ff" in view
    assert "--admv-nav-active: #005bbf" in view

    green = (0x15, 0x80, 0x3D)
    for bg in ((255, 255, 255), (244, 251, 246), (234, 247, 238), (220, 252, 231)):
        assert _contrast(green, bg) >= 4.5, bg
    assert _contrast((0x4D, 0xA3, 0xFF), (0x30, 0x30, 0x33)) >= 4.5
    assert _contrast((255, 255, 255), (0x00, 0x5B, 0xBF)) >= 4.5


def test_p1_7_errors_are_independent_from_empty_state_and_retryable():
    state = _read(GW_STATE)
    assert "const loadError = ref('')" in state
    assert "loadError.value = e.message" in state

    page = _gw_bundle("data")
    assert 'class="gw-error-state"' in page
    assert 'role="alert"' in page
    assert 'data-testid="providers-error"' in page
    assert 'data-testid="workers-error"' in page
    assert 'data-testid="templates-error"' in page
    assert "function retryList()" in page
    assert "function retryTemplates()" in page
    # Empty states are explicitly suppressed while an error is displayed.
    assert 'v-if="!loadError && !loading && !filteredProviders.length"' in page
    assert 'v-if="!loadError && !loading && !filteredWorkers.length"' in page
    assert 'v-if="!templatesError && !filteredTemplates.length && !templatesLoading"' in page
    assert "const templatesError = ref('')" in page


def test_p1_8_deep_links_are_explicit_and_global_workers_gets_overview():
    view = _read(ADMIN_VIEW)
    assert "const SYSLLM_PATH = '/admin/system-llm'" in view
    assert "path === SYSLLM_PATH" in view
    assert "view.value = 'sysllm'" in view
    assert "goView('sysllm')" in view
    # The old behavior reset every unknown /admin path to /admin. sysllm is now
    # recognized before that fallback.
    assert "view.value = 'cfg'\n    G.history.replaceState({}, '', '/admin')" in view

    page = _gw_bundle()
    assert 'data-testid="gw-landing"' in page
    assert "if (pview.value === 'overview') return path" in page
    assert "pview.value = 'overview'" in page
    assert "if (!seg.length)" in page


def test_narrow_screen_containers_can_shrink():
    page = _gw_bundle()
    css = _read(GW_CSS)
    assert re.search(r"\.gw\{[^}]*min-width:0", page, re.S)
    assert re.search(r"\.mn\s*\{[^}]*min-width:\s*0", _read(ADMIN_VIEW))
    narrow = css.split("@media(max-width:900px)", 1)[1]
    assert ".gw-toolbar .gw-search" in narrow
    assert "min-width:0" in narrow