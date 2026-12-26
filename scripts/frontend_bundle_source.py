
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

ENTRY_DECL = re.compile(
    r"""(?:'([\w-]+)'|([A-Za-z_$][\w$]*))\s*:\s*fileURLToPath\(\s*"""
    r"""new URL\(\s*['"]\./src/views/entries/([\w-]+)\.js['"]"""
)
IMPORT_REL = re.compile(r"""(?:from\s*|import\s*\(\s*|import\s+)['"]((?:\.|@/)[^'"]+)['"]""")
ALIAS = "@"
PAGE_VER = re.compile(r"/([A-Za-z0-9_.\-]+\.js)\?v=([0-9a-f]{8})")
INJECT_VER = re.compile(r"link\.href\s*=\s*'/static-vue/assets/'\s*\+\s*f\s*\+\s*'\?v=([0-9a-f]{8})'")
INJECT_FILES = re.compile(r"\[\s*((?:'[\w./-]+\.css'\s*,?\s*)+)\]")
CSS_NAME = re.compile(r"'([\w./-]+\.css)'")

CSS_SOURCE = {"bridge.css": (APP / "styles" / "bridge.css",)}
AG_AGGREGATE = "ag-ui.css"

NO_PAGE = "<未被任何页面引用>"


def digest8(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def inject_digest(dist: Path, names) -> str:
    h = hashlib.sha256()
    for name in sorted(names):
        h.update((dist / "assets" / name).read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:8]


def entries() -> dict:
    out = {}
    for quoted, bare, fname in ENTRY_DECL.findall(VITE_CONFIG.read_text(encoding="utf-8")):
        out[(quoted or bare) + ".js"] = ENTRIES / (fname + ".js")
    return out


def page_versions() -> dict:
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
    global _VIEW_BY_CSS
    if _VIEW_BY_CSS is None:
        _VIEW_BY_CSS = {}
        for vue in APP.rglob("*.vue"):
            _VIEW_BY_CSS.setdefault(_kebab(vue.stem) + ".css", vue)
    return _VIEW_BY_CSS


def injected(entry: Path):
    text = entry.read_text(encoding="utf-8")
    m = INJECT_VER.search(text)
    if not m:
        return None, []
    block = INJECT_FILES.search(text)
    names = CSS_NAME.findall(block.group(1)) if block else []
    return m.group(1), names


def _css_sources(names: list) -> set:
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
    for s in sorted(paths, key=lambda p: p.relative_to(APP).as_posix()):
        h.update(s.relative_to(APP).as_posix().encode())
        h.update(b"\0")
        h.update(s.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:16]


def _sources_of(entry: Path, seen=None) -> set:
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

    page_key: str
    inject_key: "str | None"
    src_sha: str
    srcs: list
    css_sha: "str | None"


def bundles() -> dict[str, Bundle]:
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
