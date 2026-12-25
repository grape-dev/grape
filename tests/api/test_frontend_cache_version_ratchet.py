import hashlib
import re
from pathlib import Path

SHELL = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell"
APP = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "app" / "src"

FROZEN = {
    'index.html': {
        '.min.css': '1',
        '.min.js': '1',
        'all-views.css': '478',
        'api.js': '46',
        'app.css': '18',
        'app.js': '394',
        'auth.css': '1',
        'auto-recovery.js': '2',
        'browser-check.js': '1',
        'deeplink.js': '1',
        'echarts.min.js': '1',
        'faro-web-sdk.iife.js': '1',
        'faro-web-tracing.iife.js': '1',
        'faro.js': '9',
        'host-status.js': '1',
        'marked.min.js': '1',
        'oauth-buttons.js': '2',
        'platform-icons.js': '3',
        'pwd-blocklist.js': '3',
        'qrcode.min.js': '1',
        'repo-search.js': '1',
        'tokens.css': '3',
        'vue.global.prod.min.js': '1',
        'workbench-navigation.js': '19',
        'workbench-views.css': '175',
        'workbench.css': '49',
        'worker-name.js': '2',
    },
    'admin.html': {
        'admin-view.css': '10',
        'ag-ui.css': '1',
        'pwd-blocklist.js': '3',
        'tokens.css': '3',
    },
    'register.html': {
        'api.js': '46',
        'app.css': '18',
        'auth.css': '1',
        'auth.js': '8',
        'pwd-blocklist.js': '3',
    },
    'forgot.html': {
        'api.js': '46',
        'app.css': '18',
        'auth.css': '1',
        'auth.js': '8',
        'pwd-blocklist.js': '3',
    },
}
DATE_VERSIONED = {
    "i18n.js",
}

VENDOR = {
    "echarts.min.js",
    "faro-web-sdk.iife.js",
    "faro-web-tracing.iife.js",
    "jquery.min.js",
    "marked.min.js",
    "qrcode.min.js",
    "select2.min.js",
    "vue.global.prod.min.js",
}

REF = re.compile(r"([A-Za-z_.\-/]+\.(?:js|css))\?v=(\d+)(?=[\"'])")
VIEWJS_PREFIX = "/static-vue/viewjs/"


def _scan(page: str) -> dict:
    html = (SHELL / page).read_text(encoding="utf-8")
    found = {}
    for mod, ver in REF.findall(html):
        if mod.startswith(VIEWJS_PREFIX):
            continue
        name = mod.rsplit("/", 1)[-1]
        found.setdefault(name, set()).add(ver)
    assert all(len(v) == 1 for v in found.values()), (
        f"{page} 内同一模块出现多个版本: "
        + str({k: sorted(v) for k, v in found.items() if len(v) > 1})
    )
    return {k: next(iter(v)) for k, v in found.items()}


def test_page_module_cache_versions_match_frozen_map():
    problems = []
    for page, frozen in FROZEN.items():
        found = _scan(page)
        problems += [f"{page}:{m} 冻结={v} 实际={found.get(m)}"
                     for m, v in frozen.items() if found.get(m) != v]
        unregistered = sorted(
            m for m in found
            if m not in frozen and m not in VENDOR and m not in DATE_VERSIONED
            and not m.startswith(".")
        )
        if unregistered:
            problems.append(f"{page} 新模块未登记进 FROZEN: {unregistered}")
    assert not problems, (
        "shell 页面模块 ?v= 与冻结映射不一致: " + "; ".join(problems)
        + "（版本只升不降；改 JS/CSS 必须 bump 并同步更新 FROZEN）"
    )


PAGE_OWN_CHUNKS = {"register.html": {"register-view.js"}, "forgot.html": {"forgot-view.js"}}


def test_register_and_forgot_agree():
    reg, fgt = _scan("register.html"), _scan("forgot.html")
    own = PAGE_OWN_CHUNKS["register.html"] | PAGE_OWN_CHUNKS["forgot.html"]
    diff = {m: (reg.get(m), fgt.get(m)) for m in set(reg) | set(fgt)
            if reg.get(m) != fgt.get(m) and m not in VENDOR and m not in own}
    assert not diff, f"register/forgot 版本分叉: {diff}"
    for page, chunks in PAGE_OWN_CHUNKS.items():
        other = "forgot.html" if page == "register.html" else "register.html"
        mine = (SHELL / page).read_text(encoding="utf-8")
        theirs = (SHELL / other).read_text(encoding="utf-8")
        for chunk in chunks:
            assert f"/static-vue/viewjs/{chunk}?v=" in mine, f"{page} 缺少专属 view chunk {chunk}"
            assert f"/static-vue/viewjs/{chunk}?v=" not in theirs, (
                f"{chunk} 不应出现在 {other} 上")



# all-views.css 与其源的（页面版本, 内容指纹）配对登记
# 2026-12-25：RuntimesView 设备卡片新增离线引擎折叠样式，all-views 源指纹变化 → 抬到 478。
# 2026-12-24（rebase 到 dev 880a3605 并集）：dev 侧与 PR 侧各自改了 view 样式（双侧同号 453）→ 并集再抬一档 453→454，重算指纹。
ALL_VIEWS = ('478', '6235c6ab8780d0c1')
# 引用的 AdminChannels/AdminPlatforms（其 CSS 并入 admin-view.css，不进 all-views）
ALL_VIEWS_EXCLUDED = {"AdminView.vue", "AdminChannels.vue", "AdminPlatforms.vue"}


def _all_views_sources() -> list:
    srcs = [APP / "styles" / "bridge.css"]
    srcs += sorted(
        (
            p for p in APP.rglob("*.vue")
            if "<style" in p.read_text(encoding="utf-8")
            and p.relative_to(APP).parts[0] != "pages"
            and p.name not in ALL_VIEWS_EXCLUDED
        ),
        key=lambda p: p.relative_to(APP).as_posix(),
    )
    return srcs


def _all_views_fingerprint() -> str:
    h = hashlib.sha1()
    for s in _all_views_sources():
        h.update(s.relative_to(APP).as_posix().encode())
        h.update(b"\0")
        h.update(s.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:16]


APP_JS = ('394', '83a081ec3a85a4cd')

def _app_js_fingerprint() -> str:
    import hashlib
    return hashlib.sha256((SHELL / "js" / "app.js").read_bytes()).hexdigest()[:16]


def test_app_js_content_bound_to_version():
    href = re.search(r"app\.js\?v=(\d+)", (SHELL / "index.html").read_text(encoding="utf-8"))
    assert href, "index.html 未以 ?v= 引用 app.js"
    actual = (href.group(1), _app_js_fingerprint())
    assert actual == APP_JS, (
        f"app.js 内容/版本与登记不符：页面 ?v={actual[0]} 指纹={actual[1]}，"
        f"登记 ?v={APP_JS[0]} 指纹={APP_JS[1]}——改了 shell/js/app.js 就必须 bump "
        f"index.html 的 app.js?v=，并同步更新本文件 APP_JS 与 FROZEN（同一次提交）"
    )


def test_all_views_css_content_bound_to_version():
    href = re.search(r"all-views\.css\?v=(\d+)", (SHELL / "index.html").read_text(encoding="utf-8"))
    assert href, "index.html 未以 ?v= 引用 all-views.css"
    actual_ver, actual_fp = href.group(1), _all_views_fingerprint()
    reg_ver, reg_fp = ALL_VIEWS
    assert (actual_ver, actual_fp) == (reg_ver, reg_fp), (
        f"all-views.css 源内容/版本与登记不符：页面 ?v={actual_ver} 指纹={actual_fp}，"
        f"登记 ?v={reg_ver} 指纹={reg_fp}——改了 bridge.css / AG 组件 / 任一 view 的 "
        f"scoped 样式就必须 bump index.html 的 all-views.css?v=，"
        f"并同步更新本文件 ALL_VIEWS 与 FROZEN（同一次提交）"
    )
