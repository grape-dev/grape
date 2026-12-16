"""重算前端 chunk 源指纹棘轮（tests/api/test_frontend_bundle_source_ratchet.py）。

Issue #7036：缓存键从人工整数升级为产物内容摘要（sha256 前 8 位十六进制）。
本脚本按当前真实树与真实产物：

1. 用棘轮自身的解析口径算出每个 chunk 的 (页面版本, 注入 CSS 版本, 源指纹, 源清单, CSS 指纹)；
2. 把壳页每处 `/viewjs/<chunk>.js?v=<旧>` 与 entry 里运行时注入的 `?v=<旧>` 替换为
   **产物摘要**（页面键 = viewjs/<chunk>.js 的 sha256 前 8 位；注入键 = 注入 CSS 产物
   按名排序逐文件以 \\0 拼接的 sha256 前 8 位——与 vite closeBundle 的
   bundle-manifest.json 同口径）；
3. 以写入后的真实树重写 `FROZEN` 与 `SHIPPED`（健康树上两表逐字段相同）。

幂等：源与产物未变时重跑，替换为相同值，零 diff。改了源必须先
`npm run build` 再跑本脚本（产物未重建时键不会动，门禁的 build_commit 断言会拦）。

用法：
    cd src/api/frontend/app && npm run build     # 先构建产物
    python scripts/recompute_frontend_bundle_ratchet.py [--dry-run]
"""
import hashlib
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEST_FILE = REPO / "tests" / "api" / "test_frontend_bundle_source_ratchet.py"
SHELL = REPO / "src" / "api" / "frontend" / "shell"
DIST = REPO / "src" / "api" / "frontend" / "static-dist"
VIEWJS = DIST / "viewjs"
ASSETS = DIST / "assets"

# 宽松定位：旧整数键与 8 位十六进制摘要键都能被找到并替换（棘轮的 PAGE_VER 是
# 验收口径——非 8 位十六进制即红；生成器负责把树推到合法状态）。
LOOSE_PAGE_KEY = re.compile(r"(/[\w.-]+\.js\?v=)[0-9a-fA-F]{1,32}(?=[\"'])")
LOOSE_INJECT_KEY = re.compile(
    r"(link\.href\s*=\s*'/static-vue/assets/'\s*\+\s*f\s*\+\s*'\?v=)[0-9a-fA-F]{1,32}(?=[\"'])")
INJECT_LIST = re.compile(r"\[\s*((?:'[\w./-]+\.css'\s*,?\s*)+)\]")
CSS_NAME = re.compile(r"'([\w./-]+\.css)'")


def _load_ratchet():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bundle_ratchet", TEST_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _digest8(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8]


def _inject_digest(names: list) -> str:
    """注入 CSS 产物组摘要：按名排序逐文件内容以 \\0 拼接（与 vite manifest 同口径）。"""
    h = hashlib.sha256()
    for name in sorted(names):
        p = ASSETS / name
        if not p.is_file():
            raise SystemExit(f"注入产物缺失: {p}（构建不完整，先 npm run build）")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:8]


def _write_page_keys(bundles: dict, targets: dict) -> dict:
    """把壳页里每个 chunk 的 ?v= 替换为产物摘要；返回 {chunk: 写入的键}。"""
    pages = sorted(SHELL.glob("*.html"))
    texts = {p: p.read_text(encoding="utf-8") for p in pages}
    written = {}
    for bundle in sorted(targets):
        key = targets[bundle]
        for page, text in texts.items():
            pat = re.compile(
                r"(/" + re.escape(bundle) + r"\?v=)[0-9a-fA-F]{1,32}(?=[\"'])")
            new = pat.sub(lambda m: m.group(1) + key, text)
            texts[page] = new
        written[bundle] = key
    for page, text in texts.items():
        if text != page.read_text(encoding="utf-8"):
            page.write_text(text, encoding="utf-8")
    return written


def _write_inject_keys(bundles: dict, inject_keys: dict) -> dict:
    """把 entry 运行时注入的 CSS ?v= 替换为注入组摘要；返回 {chunk: 写入的键}。"""
    written = {}
    for bundle, entry in bundles.items():
        if bundle not in inject_keys:
            continue
        text = entry.read_text(encoding="utf-8")
        new = LOOSE_INJECT_KEY.sub(lambda m: m.group(1) + inject_keys[bundle], text, count=1)
        if new != text:
            entry.write_text(new, encoding="utf-8")
        written[bundle] = inject_keys[bundle]
    return written


def _fmt_src_list(srcs: list) -> str:
    # 统一 POSIX 分隔符：Windows 反斜杠会让生成的字符串字面量变成 \uXXXX 转义
    return "[" + ", ".join(f'"{str(s).replace(chr(92), "/")}"' for s in srcs) + "]"


def _rewrite_tables(mod, actual: dict) -> None:
    frozen_lines = ["FROZEN = {"]
    shipped_lines = ["SHIPPED = {"]
    for bundle in sorted(actual):
        ver, css_ver, sha, srcs, css_sha = actual[bundle]
        frozen_lines.append(
            f'    "{bundle}": ("{ver}", {repr(css_ver) if css_ver else "None"}, "{sha}", '
            f"{_fmt_src_list(srcs)}),")
        shipped_lines.append(
            f'    "{bundle}": ("{ver}", {repr(css_ver) if css_ver else "None"}, "{sha}", '
            f"{repr(css_sha) if css_sha else 'None'}),")
    frozen_lines.append("}")
    shipped_lines.append("}")

    text = TEST_FILE.read_text(encoding="utf-8")
    # 用 lambda 传替换文本：Windows 路径里的反斜杠不能被当成转义序列（\B/\U…）
    _frozen = "\n".join(frozen_lines) + "\n"
    _shipped = "\n".join(shipped_lines) + "\n"
    text = re.sub(r"FROZEN = \{.*?\}\n", lambda _m: _frozen, text, count=1, flags=re.S)
    text = re.sub(r"SHIPPED = \{.*?\}\n", lambda _m: _shipped, text, count=1, flags=re.S)
    TEST_FILE.write_text(text, encoding="utf-8")


def main(argv=None) -> int:
    dry = "--dry-run" in (argv if argv is not None else sys.argv[1:])
    if not VIEWJS.is_dir() or not any(VIEWJS.glob("*.js")):
        print(f"产物目录缺失或为空: {VIEWJS}")
        print("先构建：cd src/api/frontend/app && npm ci && npm run build")
        return 2
    mod = _load_ratchet()
    bundles = mod._entries()
    before = mod._bundles()

    # 页面键 = chunk 产物摘要；注入键 = 注入 CSS 产物组摘要
    page_targets, inject_keys = {}, {}
    missing = [b for b in bundles if not (VIEWJS / b).is_file()]
    if missing:
        print(f"产物缺 chunk: {sorted(missing)}（构建过期，先 npm run build）")
        return 2
    for bundle, entry in bundles.items():
        page_targets[bundle] = _digest8(VIEWJS / bundle)
        text = entry.read_text(encoding="utf-8")
        block = INJECT_LIST.search(text)
        if block:
            names = CSS_NAME.findall(block.group(1))
            inject_keys[bundle] = _inject_digest(names)

    # 信息性：哪些 chunk 的源指纹相对 FROZEN 已变（变更后应构建+重跑本脚本）
    changed = [b for b, row in before.items()
               if b in mod.FROZEN and (row[2] != mod.FROZEN[b][2] or row[3] != mod.FROZEN[b][3])]
    print(f"源指纹相对 FROZEN 已变化（应为「改源→构建→重跑」后的自然结果）: {len(changed)} 个")
    for b in changed:
        print("  -", b)

    if dry:
        print("(dry-run：未改任何文件)")
        return 0

    written_pages = _write_page_keys(bundles, page_targets)
    written_inject = _write_inject_keys(bundles, inject_keys)
    print(f"页面键已按产物摘要写入 {len(written_pages)} 个 chunk")
    print(f"注入键已按注入 CSS 组摘要写入 {len(written_inject)} 个 chunk")

    mod = _load_ratchet()          # 重读写入后的真实树
    after = mod._bundles()
    _rewrite_tables(mod, after)
    print(f"FROZEN/SHIPPED 已按真实树重写（{len(after)} 个 chunk）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
