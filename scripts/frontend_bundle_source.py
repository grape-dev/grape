"""前端 chunk 的构建输入解析与缓存键摘要口径（Issue #7036）。

守卫、生成器与门禁共用这一份实现，改口径即三处同时改：

- 源指纹棘轮 `tests/api/test_frontend_bundle_source_ratchet.py`：消费 `entries()` / `bundles()`；
- 抬档生成器 `scripts/recompute_frontend_bundle_ratchet.py`：用 `digest8()` / `inject_digest()`
  算键，并用 `bundles()` 判断源相对冻结表是否已变；
- 发布门禁 `scripts/verify_frontend_release.py`：用 `digest8()` / `inject_digest()` 复算产物。

构建输入的定义：`vite.config.js` 的 rollup entry（`src/views/entries/<name>.js`）及其递归
import 的 `.js`/`.vue`/`.ts`/`.json`（相对路径与 `@/` 别名），加上 entry 运行时注入的 CSS
产物对应的源（`bridge.css`、AG 组件样式聚合 `ag-ui.css`、各 view 的 `.vue`）。
"""

import hashlib
import re
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parents[1]
FRONTEND = REPO / "src" / "api" / "frontend"
APP = FRONTEND / "app" / "src"
VITE_CONFIG = FRONTEND / "app" / "vite.config.js"
SHELL = FRONTEND / "shell"
ENTRIES = APP / "views" / "entries"
UI = APP / "components" / "ui"

# rollup entry: `'name': fileURLToPath(new URL('./src/views/entries/x.js', import.meta.url))`
ENTRY_DECL = re.compile(
    r"""(?:'([\w-]+)'|([A-Za-z_$][\w$]*))\s*:\s*fileURLToPath\(\s*"""
    r"""new URL\(\s*['"]\./src/views/entries/([\w-]+)\.js['"]"""
)
# import 说明符：相对路径 `./a.vue` 与 vite `@/` 别名（`@` -> app/src）
IMPORT_REL = re.compile(r"""(?:from\s*|import\s*\(\s*|import\s+)['"]((?:\.|@/)[^'"]+)['"]""")
ALIAS = "@"
# 页面引用：`/xxx-view.js?v=3f2a9c1d`——键是产物内容摘要（sha256 前 8 位十六进制）。
# 非该形态的引用（旧整数键等）不被收集，`bundles()` 因此视为无页面引用而判红。
PAGE_VER = re.compile(r"/([A-Za-z0-9_.\-]+\.js)\?v=([0-9a-f]{8})")
# entry 运行时注入：`link.href = '/static-vue/assets/' + f + '?v=1a2b3c4d'`
INJECT_VER = re.compile(r"link\.href\s*=\s*'/static-vue/assets/'\s*\+\s*f\s*\+\s*'\?v=([0-9a-f]{8})'")
INJECT_FILES = re.compile(r"\[\s*((?:'[\w./-]+\.css'\s*,?\s*)+)\]")
CSS_NAME = re.compile(r"'([\w./-]+\.css)'")

# 注入产物的源：稳定名产物 -> app/src 下的真实来源；ag-ui.css 是 AG 组件样式聚合
CSS_SOURCE = {"bridge.css": (APP / "styles" / "bridge.css",)}
AG_AGGREGATE = "ag-ui.css"

NO_PAGE = "<未被任何页面引用>"


def digest8(path: Path) -> str:
    """产物文件内容的 sha256 前 8 位（页面键口径）。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def inject_digest(dist: Path, names) -> str:
    """注入 CSS 产物组摘要：按名排序逐文件内容以 \\0 拼接的 sha256 前 8 位（注入键口径）。

    `dist` 是产物根（其下 `assets/` 存注入产物）；调用方负责确认文件存在。
    """
    h = hashlib.sha256()
    for name in sorted(names):
        h.update((dist / "assets" / name).read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:8]


def entries() -> dict:
    """vite.config.js 的 rollup entry：chunk 名 -> entry 文件（真实构建输入起点）。"""
    out = {}
    for quoted, bare, fname in ENTRY_DECL.findall(VITE_CONFIG.read_text(encoding="utf-8")):
        out[(quoted or bare) + ".js"] = ENTRIES / (fname + ".js")
    return out


def page_versions() -> dict:
    """页面里各 chunk 的 ?v=（跨 index/admin/register/forgot 等所有壳页）。"""
    found = {}
    for page in sorted(SHELL.glob("*.html")):
        for name, ver in PAGE_VER.findall(page.read_text(encoding="utf-8")):
            found.setdefault(name, {}).setdefault(ver, []).append(page.name)
    return found


def _resolve(base: Path, ref: str):
    if ref.startswith(ALIAS + "/"):
        target = (APP / ref[len(ALIAS) + 1:]).resolve()
    else:
        target = (base.parent / ref).resolve()
    if target.is_file():
        return target
    for suffix in (".js", ".vue", ".ts", ".json"):
        alt = target.with_name(target.name + suffix)
        if alt.is_file():
            return alt
    return None


def _kebab(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).lower()


_VIEW_BY_CSS = None


def _view_by_css_name() -> dict:
    """`viewcss/bind-dialog.css` -> BindDialog.vue 这类映射（Vue 侧 kebab 命名约定）。"""
    global _VIEW_BY_CSS
    if _VIEW_BY_CSS is None:
        _VIEW_BY_CSS = {}
        for vue in APP.rglob("*.vue"):
            _VIEW_BY_CSS.setdefault(_kebab(vue.stem) + ".css", vue)
    return _VIEW_BY_CSS


def injected(entry: Path):
    """entry 运行时注入的 (CSS 版本常量, 注入文件清单)；不注入时返回 (None, [])。"""
    text = entry.read_text(encoding="utf-8")
    m = INJECT_VER.search(text)
    if not m:
        return None, []
    block = INJECT_FILES.search(text)
    names = CSS_NAME.findall(block.group(1)) if block else []
    return m.group(1), names


def _css_sources(names: list) -> set:
    """注入清单里每个产物的真实源（bridge.css / AG 组件样式聚合 / 各 view 的 .vue）。"""
    seen = set()
    for name in names:
        if name in CSS_SOURCE:
            seen.add(CSS_SOURCE[name][0])
        elif name == AG_AGGREGATE:
            seen.update(UI.glob("AG*.vue"))
        else:
            vue = _view_by_css_name().get(name.rsplit("/", 1)[-1])
            assert vue is not None, (
                f"注入的 {name} 找不到对应的 .vue 源——构建契约变了，解析口径要同步")
            seen.add(vue)
    return seen


def _sha(paths) -> str:
    h = hashlib.sha1()
    # 排序键也用 POSIX 相对路径：WindowsPath 的排序忽略大小写且带反斜杠，
    # 与 Linux 的排序可能不同序，同一份源会算出两个指纹。
    for s in sorted(paths, key=lambda p: p.relative_to(APP).as_posix()):
        # 指纹必须跨平台一致：同一个检出在 Windows/Linux 上要给同一个值，
        # 否则冻结表换台机器重算就整表判红。
        h.update(s.relative_to(APP).as_posix().encode())
        h.update(b"\0")
        h.update(s.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:16]


def _sources_of(entry: Path, seen=None) -> set:
    """entry 文件 + 它递归 import 的 `.js`/`.vue`/`.ts`/`.json` + 运行时注入的 CSS 源。"""
    seen = set() if seen is None else seen
    if entry in seen:
        return seen
    seen.add(entry)
    for ref in IMPORT_REL.findall(entry.read_text(encoding="utf-8")):
        target = _resolve(entry, ref)
        if target is not None:
            _sources_of(target, seen)
    _, names = injected(entry)
    if names:
        seen.update(_css_sources(names))
    return seen


class Bundle(NamedTuple):
    """单个 chunk 的五元组，具名以免调用方按位置取值（复审 CS1-05）。

    ``page_key`` 壳页里以 ``?v=`` 引用的键；``inject_key`` 入口运行时注入的 CSS 组
    摘要（无注入为 None）；``src_sha`` / ``srcs`` 源指纹与源清单；``css_sha`` 注入
    CSS 内容摘要（无注入为 None）。
    """

    page_key: str
    inject_key: "str | None"
    src_sha: str
    srcs: list
    css_sha: "str | None"


def bundles() -> dict[str, Bundle]:
    """每个 entry 的页面键 / 注入键 / 源指纹 / 源清单 / 注入 CSS 指纹。"""
    versions = page_versions()
    out = {}
    for bundle, entry in sorted(entries().items()):
        per_page = versions.get(bundle)
        if not per_page:
            out[bundle] = Bundle(NO_PAGE, None, "-", [], None)
            continue
        ver = next(iter(per_page)) if len(per_page) == 1 else "MULTI:" + ",".join(sorted(per_page))
        css_ver, names = injected(entry)
        srcs = _sources_of(entry)
        css_sha = _sha(_css_sources(names)) if names else None
        out[bundle] = Bundle(ver, css_ver, _sha(srcs),
                             sorted(s.relative_to(APP).as_posix() for s in srcs), css_sha)
    return out
