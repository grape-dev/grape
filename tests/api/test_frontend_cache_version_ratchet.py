"""前端模块缓存版本 ratchet（PR #1231 第 3 轮 Critical-2 / #1363 复审 R-1）。

回归背景：内容有实质变更的模块 ?v= 未 bump，浏览器会拿旧缓存跑新后端。人工纪律不可靠，
本守卫把**四个页面**里全部模块的 ?v= 冻结成精确映射——任何版本号变化（含新增模块）
都必须同步改这里，改守卫即强制过 review。精确等值天然满足「只升不降」。

边界说明：
- 日期型版本的语言包要 `i18n.js`（`?v=20261113-1`）不在本守卫内，由
  `tests/api/test_i18n_locale_cache_ratchet.py` 用「历史下界 + 内容指纹」守护；
- 第三方 vendor 库版本随打包固定，走白名单。
"""
import hashlib
import re
from pathlib import Path

SHELL = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "shell"
APP = Path(__file__).resolve().parent.parent.parent / "src" / "api" / "frontend" / "app" / "src"

# 页面 → {模块: 冻结版本}（2026-11-13 缓存版本回填/统一后快照）
FROZEN = {
    'index.html': {
        '.min.css': '1',
        '.min.js': '1',
        'all-views.css': '607',
        'api.js': '47',
        'app.css': '33',
        'app.js': '420',
        'auth.css': '4',
        'auto-recovery.js': '2',
        'browser-check.js': '1',
        'deeplink.js': '2',
        'echarts.min.js': '1',
        'faro-web-sdk.iife.js': '1',
        'faro-web-tracing.iife.js': '1',
        'faro.js': '10',
        'host-status.js': '1',
        'marked.min.js': '1',
        'oauth-buttons.js': '2',
        'platform-icons.js': '3',
        'pwd-blocklist.js': '3',
        'qrcode.min.js': '1',
        'repo-search.js': '1',
        'tokens.css': '15',
        'vue.global.prod.min.js': '1',
        'workbench-navigation.js': '19',
        'workbench-views.css': '188',
        'workbench.css': '52',
        'worker-name.js': '2',
    },
    'admin.html': {
        'admin-view.css': '16',
        'ag-ui.css': '1',
        'pwd-blocklist.js': '3',
        'tokens.css': '15',
    },
    'register.html': {
        'api.js': '47',
        'app.css': '33',
        'auth.css': '4',
        'auth.js': '8',
        'pwd-blocklist.js': '3',
    },
    'forgot.html': {
        'api.js': '47',
        'app.css': '33',
        'auth.css': '4',
        'auth.js': '8',
        'pwd-blocklist.js': '3',
    },
}
# 日期型版本模块：交给 i18n_locale_cache_ratchet 的「下界 + 指纹」守护
DATE_VERSIONED = {
    "i18n.js",
}

# 第三方库：版本号随 vendor 打包固定，不参与冻结校验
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
# viewjs 的 `?v=` 是产物内容摘要（8 位十六进制，可含字母），不进 REF 的数字冻结：
# 键与产物绑定由 scripts/verify_frontend_release.py 校验，源变则键变由
# tests/api/test_frontend_bundle_source_ratchet.py 冻结。纯数字摘要会被 REF 误收，故跳过。
VIEWJS_PREFIX = "/static-vue/viewjs/"


def _scan(page: str) -> dict:
    html = (SHELL / page).read_text(encoding="utf-8")
    found = {}
    for mod, ver in REF.findall(html):
        if mod.startswith(VIEWJS_PREFIX):
            continue
        name = mod.rsplit("/", 1)[-1]
        found.setdefault(name, set()).add(ver)
    # 同一页面重复引用同一模块却给了两个版本 → 至少一个是错的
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


# 2026-11-14 两张卡片各自迁成 Vue view：两个页面各有自己的 chunk，
# 同构性只对「共享模块」成立（vue chunk 按页面唯一，不进分叉比对）。
PAGE_OWN_CHUNKS = {"register.html": {"register-view.js"}, "forgot.html": {"forgot-view.js"}}


def test_register_and_forgot_agree():
    """两封邮件页是同构复制品，共享模块版本必须一致（复审 N-1 的跨页分叉）。"""
    reg, fgt = _scan("register.html"), _scan("forgot.html")
    own = PAGE_OWN_CHUNKS["register.html"] | PAGE_OWN_CHUNKS["forgot.html"]
    diff = {m: (reg.get(m), fgt.get(m)) for m in set(reg) | set(fgt)
            if reg.get(m) != fgt.get(m) and m not in VENDOR and m not in own}
    assert not diff, f"register/forgot 版本分叉: {diff}"
    # 各自的专属 chunk 必须真实注册（走 Vue 后页面不再是同构复制品）
    # viewjs 键是产物摘要、不进 _scan，按页面文本直接断言引用在场/互斥。
    for page, chunks in PAGE_OWN_CHUNKS.items():
        other = "forgot.html" if page == "register.html" else "register.html"
        mine = (SHELL / page).read_text(encoding="utf-8")
        theirs = (SHELL / other).read_text(encoding="utf-8")
        for chunk in chunks:
            assert f"/static-vue/viewjs/{chunk}?v=" in mine, f"{page} 缺少专属 view chunk {chunk}"
            assert f"/static-vue/viewjs/{chunk}?v=" not in theirs, (
                f"{chunk} 不应出现在 {other} 上")


# —— all-views.css「内容指纹 + 版本」绑定——
# `all-views.css` 是 vite 构建产物（不入库）：= bridge.css + ag-ui.css（AG 组件样式聚合）
# + 各 view 的 scoped CSS 合并，`admin-view.css` 除外（AdminView.vue 的样式非 scoped、
# 只进 admin.html，见 vite.config.js 的 viewCssMap 与合并逻辑）。此前它只有版本号冻结、
# 无内容绑定——改了 scoped 样式却不动 `all-views.css?v=40` 时版本棘轮全绿，持缓存的
# 客户端继续吃旧样式。本守卫直接指纹其**源**（仿 i18n 棘轮）：
#   · 源集 = styles/bridge.css + 全部带 <style> 的 .vue（pages/ 未参与构建、admin 三件
#     的 CSS 单独走 admin-view.css，均排除）；任一源文件内容变化 → 红。
# 纪律：改上述任一源 → bump index.html 的 `all-views.css?v=`，并同步更新本处
# （版本, 指纹）对与上方 FROZEN（同一次提交）。

# all-views.css 与其源的（页面版本, 内容指纹）配对登记
# 2026-12-24（rebase 到 dev 880a3605 并集）：dev 侧与 PR 侧各自改了 view 样式（双侧同号 453）→ 并集再抬一档 453→454，重算指纹。
# 2026-12-28（同步 dev 77d25e0f51 并集）：dev 侧 view 样式改动与 492 档并集，再抬一档 492→493，重算指纹。
# 2026-12-28（同步 dev 49ac40e637 并集）：dev 侧 TinyPager/分页器共享 CSS 与 PR 侧 ObservabilityView 样式并集，525→526，重算指纹。
# 2026-12-29（第 6 轮复审整改）：删除 AccountView/AccountApiKeys 未引用模板与旧个人权限块，源指纹变化，抬一档 563→564，重算指纹。
# 2026-12-30（同步 gitcode/dev 并集）：dev 侧 view 样式改动与 PR 侧 AGSearchSelect/ChatView/RuntimesView 样式并集，再抬一档 584→585，重算指纹。
# 2026-12-30（QA 复审整改 F3/F5/F7/F8）：AutopilotView/ChatView/RuntimesView 改动，源指纹变化，抬一档 585→586，重算指纹。
# 2026-12-30（同步 dev 2823f352cd 并集）：dev 侧 view 样式改动与 PR 侧 ProviderDynamicFields/SandboxView 等样式并集，586→587，重算指纹。
# 2026-12-31（issue #7941 并集到 dev）：RuntimesView 增加 runtime-tab-url 导入与 tab URL 同步，源指纹变化，587→588，重算指纹。
# 2026-12-31（QA r1 CS8-03 整改）：RuntimesView 改用 runtime-tab-url 的纯函数行为接缝，源指纹变化，588→589，重算指纹。
# 2026-12-31（同步 gitcode/dev ef90184e93 并集）：dev 周合并与 PR 侧 view 样式并集并重算指纹，594→595。
# 2026-12-31（需求列表/详情/事件 URL 路由化）：IssuesView/EventView 改动使源指纹变化，595→596，重算指纹。
# 2026-12-31（事件页 URL 携带需求上下文 ?issue=N；事件返回需求恢复视图）：IssuesView/EventView/event-issue-nav 改动，597→598，重算指纹。
# 2026-12-31（单独打开的旧事件链接按事件所属需求兜底面包屑）：EventView 再改动，598→599，重算指纹。
# 2026-12-31（单独打开/刷新需求详情深链默认回落需求看板）：IssuesView 改动，599→600，重算指纹。
# 2026-12-31（单独打开事件详情页点面包屑需求默认回看板）：EventView 改动，600→601，重算指纹。
# 2027-01-01（issue #86 孤儿 CSS 变量）：tokens.css 补 --bg2，DashboardView/SceneMarket/ObservabilityView/AccountView/ProviderDynamicFields 改用既有令牌，606→607，重算指纹。
ALL_VIEWS = ('607', '2d1bd4d217f38291')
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


# app.js 是壳页最后一块「整数计数」键：内容一改就必须抬号，否则同号 URL 会命中旧
# 缓存（工作台收不到切仓事件、提示不刷新）——与 #7036 要治的「同号下发两份」同一类。
# 这里按（版本, 内容指纹）配对钉住，改内容不抬号即红。
APP_JS = ('420', '260958a3d65d9ba8')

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
    """all-views.css 的源内容变了就必须抬版本并同步本文件的配对登记。"""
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
