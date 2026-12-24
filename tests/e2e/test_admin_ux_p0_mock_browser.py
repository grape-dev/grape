"""Mock-backed Playwright acceptance for the admin P0/P1 fixes.

This intentionally does not need a live backend: a tiny static server serves the
built admin document + assets and Playwright intercepts /api/admin/*. That makes
the layout/contrast checks deterministic and keeps the test read-only.

Covered:
- 1440: System LLM delete confirmation is visible, centered, in-viewport, with
  a real mask/panel z-index above the table (P0-1).
- 390: sidebar is an off-canvas drawer; hamburger opens it; overlay/Esc close;
  body scroll locks while open; the document has no horizontal overflow (P0-2).
- Dark: health green, blue button text and active nav background meet AA 4.5:1
  (P1-6).
- /admin/global-workers keeps its URL and renders an overview (P1-8).
- 500: list error state is independent from the empty state and offers retry
  (P1-7).

Run (after `pnpm run build`):
    GRAPE_UX_BUILD_DIR=src/api/frontend/static-dist \
      pytest tests/e2e/test_admin_ux_p0_mock_browser.py -q -m e2e_ui
"""
import json
import os
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

try:
    from playwright.sync_api import sync_playwright
except ImportError as exc:  # pragma: no cover - explicit red, never a fake pass
    pytest.fail(f"playwright 未安装，管理台 UI 验收未执行：{exc}", pytrace=False)

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "src" / "api" / "frontend"
SHELL = FRONTEND / "shell"
SHELL_DIST = FRONTEND / "shell-dist"
DIST = Path(os.environ.get("GRAPE_UX_BUILD_DIR", FRONTEND / "static-dist")).resolve()
ART = Path(__file__).resolve().parent / "artifacts"

pytestmark = [pytest.mark.e2e_ui]

PROVIDERS = [
    {
        "provider_id": "11111111-1111-4111-8111-111111111111",
        "name": "mock-cube",
        "platform": "cubesandbox",
        "endpoint": "http://198.51.100.10:3000",
        "enabled": True,
        "credential_ref_state": "ok",
        "max_sandboxes": 10,
        "worker_count": 1,
        "executor_state": "available",
        "executor_worker_name": "mock-worker",
        "llm_state": "configured",
        "validation_status": "valid",
    },
    {
        "provider_id": "22222222-2222-4222-8222-222222222222",
        "name": "mock-devbox",
        "platform": "devbox",
        "endpoint": "http://198.51.100.11:3000",
        "enabled": False,
        "credential_ref_state": "ok",
        "max_sandboxes": 5,
        "worker_count": 0,
        "executor_state": "none",
        "llm_state": "missing_system",
        "validation_status": "pending",
    },
]
WORKERS = [
    {
        "credential_id": 1001,
        "name": "mock-worker-1",
        "provider_id": PROVIDERS[0]["provider_id"],
        "platform": "cubesandbox",
        "status": "active",
        "device_name": "mock-device",
        "online_engines": 1,
        "active_sandboxes": 0,
        "worker_version": "h-abcdef123456",
        "upgrade_state": "ok",
        "effective_state": "available",
        "llm_state": "configured",
        "supported_job_types": ["check_template"],
    },
]
SYSLLM = [
    {
        "id": 7,
        "engine_type": "common",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "base_url": "https://api.example.test/v1",
        "has_key": True,
        "enabled": True,
        "updated_at": "2026-12-23T00:00:00+00:00",
    }
]


class _StaticHandler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        p = urlparse(path).path
        if p in ("", "/", "/admin") or p.startswith("/admin/"):
            return str(SHELL / "admin.html")
        if p.startswith("/static-vue/"):
            return str(DIST / p[len("/static-vue/") :])
        if p.startswith("/static/js/"):
            rel = p[len("/static/js/") :]
            built = SHELL_DIST / "js" / rel
            return str(built if built.is_file() else SHELL / "js" / rel)
        if p.startswith("/static/locales/"):
            return str(SHELL / "locales" / p[len("/static/locales/") :])
        if p.startswith("/static/img/"):
            return str(SHELL / "img" / p[len("/static/img/") :])
        if p.startswith("/static/"):
            return str(SHELL / p[len("/static/") :])
        return str(SHELL / "admin.html")

    def log_message(self, *_args):  # silence the test server
        pass


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # pragma: no cover - environment without chromium
            pytest.fail(f"chromium 不可用：{exc}", pytrace=False)
        try:
            yield instance
        finally:
            instance.close()


@pytest.fixture(scope="module")
def base_url():
    if not (DIST / "viewjs" / "admin-view.js").is_file():
        pytest.fail(
            f"管理台构建产物不存在：{DIST}/viewjs/admin-view.js；先运行 pnpm run build",
            pytrace=False,
        )
    assert (DIST / "assets" / "ag-ui.css").is_file(), "构建未产出 ag-ui.css"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StaticHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()


def _api_payload(path, gw_error=False):
    if path == "/api/admin/config":
        return {
            "config": {
                "webhook_url": "",
                "runtime_task_timeout": 60,
                "devbox_relay_url": "",
            }
        }
    if path == "/api/admin/status":
        return {"pwd_initial": False}
    if path == "/api/admin/global-workers":
        if gw_error:
            return {"detail": "mock upstream failure"}
        return {"providers": PROVIDERS, "workers": WORKERS}
    if path == "/api/admin/system-llm-credentials":
        return {"credentials": SYSLLM}
    return {}


def _new_page(browser, base, width, height, dark=False, gw_error=False):
    ctx = browser.new_context(viewport={"width": width, "height": height})
    ctx.add_init_script(
        """
        localStorage.setItem('grape_admin_token', 'mock-admin-token');
        localStorage.setItem('grapeTheme', 'apple');
        localStorage.setItem('grapeLang', 'zh');
        localStorage.setItem('grapeThemeMode', %r);
        """
        % ("dark" if dark else "light")
    )

    def handler(route):
        parsed = urlparse(route.request.url)
        if "/api/admin/" in parsed.path:
            payload = _api_payload(parsed.path, gw_error=gw_error)
            status = 500 if gw_error and parsed.path == "/api/admin/global-workers" else 200
            route.fulfill(
                status=status,
                content_type="application/json",
                body=json.dumps(payload),
            )
            return
        # telemetry/engine calls should never reach the network in this test
        route.fulfill(status=200, content_type="application/json", body="{}")

    ctx.route("**/api/**", handler)
    page = ctx.new_page()
    return ctx, page


def _contrast_js():
    return """
    (el, bgEl) => {
      const parse = (s) => {
        const m = String(s || '').match(/rgba?\\(([^)]+)\\)/);
        if (!m) return null;
        const p = m[1].split(',').map(x => parseFloat(x.trim()));
        return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
      };
      const lum = (c) => {
        const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
        return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
      };
      let bg = parse(getComputedStyle(bgEl).backgroundColor);
      let node = bgEl;
      while ((!bg || bg.a === 0) && node && node.parentElement) {
        node = node.parentElement;
        bg = parse(getComputedStyle(node).backgroundColor);
      }
      const fg = parse(getComputedStyle(el).color);
      const l1 = lum(fg), l2 = lum(bg || {r:255,g:255,b:255});
      return { fg: getComputedStyle(el).color, bg: getComputedStyle(bgEl).backgroundColor,
               ratio: (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05) };
    }
    """


def test_p0_1_modal_visible_at_1440(browser, base_url):
    ctx, page = _new_page(browser, base_url, 1440, 900)
    try:
        page.goto(base_url + "/admin/system-llm", wait_until="networkidle")
        page.wait_for_selector(".sysllm-table tbody tr", timeout=15000)
        assert page.url.rstrip("/").endswith("/admin/system-llm"), page.url

        page.locator(".sysllm-danger").first.click()
        mask = page.locator(".a-modal__mask")
        panel = page.locator(".a-modal")
        mask.wait_for(state="visible", timeout=5000)
        panel.wait_for(state="visible", timeout=5000)
        assert mask.is_visible() and panel.is_visible()

        box = panel.bounding_box()
        assert box is not None
        assert box["x"] >= 0 and box["y"] >= 0
        assert box["x"] + box["width"] <= 1440 + 1
        assert box["y"] + box["height"] <= 900 + 1
        assert box["width"] >= 300 and box["height"] >= 80

        styles = page.evaluate(
            """() => {
                const mask = document.querySelector('.a-modal__mask');
                const panel = document.querySelector('.a-modal');
                const ms = getComputedStyle(mask), ps = getComputedStyle(panel);
                return { position: ms.position, inset: ms.inset, bg: ms.backgroundColor,
                         z: parseInt(ms.zIndex, 10), pbg: ps.backgroundColor,
                         radius: ps.borderRadius, shadow: ps.boxShadow,
                         maxW: ps.maxWidth };
            }"""
        )
        assert styles["position"] == "fixed"
        assert styles["inset"] in ("0px", "0px 0px 0px")
        assert styles["z"] >= 1000
        assert "rgba(0, 0, 0" in styles["bg"] or "rgb(0, 0, 0" in styles["bg"]
        assert styles["pbg"] not in ("rgba(0, 0, 0, 0)", "transparent")
        assert styles["radius"] not in ("0px", "")
        assert styles["shadow"] != "none"
        ART.mkdir(exist_ok=True)
        page.screenshot(path=str(ART / "admin-sysllm-modal-1440.png"))
    finally:
        ctx.close()


def test_p0_2_sidebar_drawer_390_without_horizontal_scroll(browser, base_url):
    ctx, page = _new_page(browser, base_url, 390, 900)
    try:
        page.goto(base_url + "/admin/global-workers/providers", wait_until="networkidle")
        page.wait_for_selector(".gw-provider-table tbody tr", timeout=15000)

        dims = page.evaluate(
            """() => ({ sw: document.documentElement.scrollWidth,
                        cw: document.documentElement.clientWidth })"""
        )
        assert dims["sw"] <= dims["cw"] + 1, dims

        burger = page.locator(".sb-toggle")
        assert burger.is_visible()
        sb = page.locator(".sb")
        assert sb.bounding_box()["x"] + sb.bounding_box()["width"] <= 1

        burger.click()
        page.locator(".sb.is-open").wait_for(state="visible", timeout=3000)
        # The drawer slides in with a 280ms transition; assert it actually lands
        # at x=0 instead of sampling the first animation frame.
        page.wait_for_function(
            """() => {
                const el = document.querySelector('.sb');
                if (!el) return false;
                const m = new DOMMatrixReadOnly(getComputedStyle(el).transform);
                return Math.abs(m.m41) < 1;
            }""",
            timeout=3000,
        )
        sb_box = sb.bounding_box()
        assert -1 <= sb_box["x"] <= 1, sb_box
        assert sb_box["width"] >= 200
        overlay = page.locator(".sb-ov.is-open")
        assert overlay.is_visible()
        page.wait_for_timeout(120)
        assert page.evaluate("document.body.classList.contains('admv-sb-lock')")
        assert page.evaluate("getComputedStyle(document.body).overflow") == "hidden"
        page.screenshot(path=str(ART / "admin-sidebar-open-390.png"))

        page.keyboard.press("Escape")
        page.wait_for_timeout(320)
        assert page.locator(".sb.is-open").count() == 0
        assert not page.evaluate("document.body.classList.contains('admv-sb-lock')")

        burger.click()
        page.locator(".sb.is-open").wait_for(state="visible", timeout=3000)
        page.mouse.click(372, 450)
        page.wait_for_timeout(320)
        assert page.locator(".sb.is-open").count() == 0
    finally:
        ctx.close()


def test_p1_6_dark_contrast_meets_aa(browser, base_url):
    ctx, page = _new_page(browser, base_url, 1440, 900, dark=True)
    try:
        page.goto(base_url + "/admin/global-workers/providers", wait_until="networkidle")
        page.wait_for_selector(".gw-provider-table tbody tr", timeout=15000)
        assert page.evaluate("document.documentElement.getAttribute('data-theme-mode')") == "dark"

        green = page.evaluate(
            """([sel, bgSel]) => {
                const el = document.querySelector(sel);
                const bg = document.querySelector(bgSel);
                return [el && getComputedStyle(el).color, bg && getComputedStyle(bg).backgroundColor];
            }""",
            [".gw-exec-chip", ".gw-provider-table"],
        )
        assert green[0], "dark provider row 必须渲染执行器 chip"
        green_ratio = page.evaluate(
            """([sel, bgSel]) => {
                const fn = %s;
                return fn(document.querySelector(sel), document.querySelector(bgSel));
            }"""
            % _contrast_js(),
            [".gw-exec-chip", ".gw-card"],
        )["ratio"]
        assert green_ratio >= 4.5, green_ratio

        btn_ratio = page.evaluate(
            """([sel, bgSel]) => {
                const fn = %s;
                return fn(document.querySelector(sel), document.querySelector(bgSel));
            }"""
            % _contrast_js(),
            [".gw-toolbar .btn-o", ".gw-card"],
        )["ratio"]
        assert btn_ratio >= 4.5, btn_ratio

        nav = page.evaluate(
            """(sel) => {
                const el = document.querySelector(sel);
                const fn = %s;
                const r = fn(el, el);
                return { ratio: r.ratio, bg: getComputedStyle(el).backgroundColor,
                         color: getComputedStyle(el).color };
            }"""
            % _contrast_js(),
            ".sb-nav a.act",
        )
        assert nav["ratio"] >= 4.5, nav
        ART.mkdir(exist_ok=True)
        page.screenshot(path=str(ART / "admin-global-workers-dark-1440.png"))

        # P0-1 dark: the same modal must stay readable on the dark card.
        page.goto(base_url + "/admin/system-llm", wait_until="networkidle")
        page.wait_for_selector(".sysllm-table tbody tr", timeout=15000)
        page.locator(".sysllm-danger").first.click()
        page.locator(".a-modal").wait_for(state="visible", timeout=5000)
        modal = page.evaluate(
            """([textSel, panelSel]) => {
                const fn = %s;
                const panel = document.querySelector(panelSel);
                const r = fn(document.querySelector(textSel), panel);
                return { ratio: r.ratio, bg: getComputedStyle(panel).backgroundColor,
                         color: getComputedStyle(document.querySelector(textSel)).color };
            }"""
            % _contrast_js(),
            [".a-modal__body p", ".a-modal"],
        )
        assert modal["bg"] not in ("rgba(0, 0, 0, 0)", "transparent"), modal
        assert modal["ratio"] >= 4.5, modal
    finally:
        ctx.close()


def test_p1_8_global_workers_overview_keeps_deep_link(browser, base_url):
    ctx, page = _new_page(browser, base_url, 1440, 900)
    try:
        page.goto(base_url + "/admin/global-workers", wait_until="networkidle")
        page.wait_for_selector('[data-testid="gw-landing"]', timeout=15000)
        assert page.url.rstrip("/").endswith("/admin/global-workers"), page.url
        text = page.locator('[data-testid="gw-landing"]').inner_text()
        assert "概览" in text or "overview" in text.lower()
    finally:
        ctx.close()


def test_p1_7_500_error_state_does_not_render_empty_state(browser, base_url):
    ctx, page = _new_page(browser, base_url, 1440, 900, gw_error=True)
    try:
        page.goto(base_url + "/admin/global-workers/providers", wait_until="networkidle")
        err = page.locator('[data-testid="providers-error"]')
        err.wait_for(state="visible", timeout=15000)
        assert err.locator("button").inner_text().strip() in ("重试", "Retry")
        assert page.locator(".gw-empty").count() == 0
        assert page.locator('[data-testid="providers-error"]').get_attribute("role") == "alert"
        page.screenshot(path=str(ART / "admin-providers-500-1440.png"))
    finally:
        ctx.close()