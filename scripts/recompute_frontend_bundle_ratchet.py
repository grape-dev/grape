import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import frontend_bundle_source as shared

REPO = Path(__file__).resolve().parents[1]
TEST_FILE = REPO / "tests" / "api" / "test_frontend_bundle_source_ratchet.py"
SHELL = REPO / "src" / "api" / "frontend" / "shell"
DIST = REPO / "src" / "api" / "frontend" / "static-dist"
VIEWJS = DIST / "viewjs"
ASSETS = DIST / "assets"
MANIFEST = DIST / "bundle-manifest.json"

SOURCE_ROOTS = (
    "src/api/frontend/app/src",
    "src/api/frontend/shell",
)

LOOSE_INJECT_KEY = re.compile(
    r"(link\.href\s*=\s*'/static-vue/assets/'\s*\+\s*f\s*\+\s*'\?v=)[0-9a-fA-F]{1,32}(?=['\"])")
INJECT_LIST = re.compile(r"\[\s*((?:'[\w./-]+\.css'\s*,?\s*)+)\]")
CSS_NAME = re.compile(r"'([\w./-]+\.css)'")


def _load_ratchet():
    spec = importlib.util.spec_from_file_location("bundle_ratchet", TEST_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_lf(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _write_page_keys(targets: dict) -> dict:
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
            _write_lf(page, text)
    return written


def _write_inject_keys(entries: dict, inject_keys: dict) -> dict:
    written = {}
    for bundle, entry in entries.items():
        if bundle not in inject_keys:
            continue
        text = entry.read_text(encoding="utf-8")
        new = LOOSE_INJECT_KEY.sub(lambda m: m.group(1) + inject_keys[bundle], text, count=1)
        if new != text:
            _write_lf(entry, new)
        written[bundle] = inject_keys[bundle]
    return written


def _fmt_src_list(srcs: list) -> str:
    return "[" + ", ".join(f'"{str(s).replace(chr(92), "/")}"' for s in srcs) + "]"


def _quoted(value) -> str:
    """冻结表里的可空字符串一律写成双引号字面量，缺失写 None。

    这里原本用 ``repr()``，而 ``repr("962cca21")`` 给的是单引号 ``'962cca21'``。
    于是任何一次重算都会把表里所有「有注入键」的行改一遍——只为换引号：32 行 diff
    里 30 行是噪音，真正的键变化被埋掉，「这次重算到底改了业务值没有」也没法靠 diff
    判断。契约表是评审对象，生成器必须稳定收敛到同一种写法。
    """
    return f'"{value}"' if value else "None"


def _rewrite_tables(actual: dict) -> None:
    frozen_lines = ["FROZEN = {"]
    shipped_lines = ["SHIPPED = {"]
    for bundle in sorted(actual):
        ver, css_ver, sha, srcs, css_sha = actual[bundle]
        frozen_lines.append(
            f'    "{bundle}": ("{ver}", {_quoted(css_ver)}, "{sha}", '
            f"{_fmt_src_list(srcs)}),")
        shipped_lines.append(
            f'    "{bundle}": ("{ver}", {_quoted(css_ver)}, "{sha}", '
            f"{_quoted(css_sha)}),")
    frozen_lines.append("}")
    shipped_lines.append("}")

    text = TEST_FILE.read_text(encoding="utf-8")
    _frozen = "\n".join(frozen_lines) + "\n"
    _shipped = "\n".join(shipped_lines) + "\n"
    text = re.sub(r"FROZEN = \{.*?\}\n", lambda _m: _frozen, text, count=1, flags=re.S)
    text = re.sub(r"SHIPPED = \{.*?\}\n", lambda _m: _shipped, text, count=1, flags=re.S)
    _write_lf(TEST_FILE, text)


def _head_commit():
    try:
        r = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"],
            capture_output=True, text=True)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _built_commit():
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8")).get("build_commit")
    except (OSError, ValueError):
        return None


def _uncommitted_sources() -> bool:
    try:
        r = subprocess.run(
            ["git", "-C", str(REPO), "status", "--porcelain", "--", *SOURCE_ROOTS],
            capture_output=True, text=True)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return True
    return bool(r.stdout.strip())


def main(argv=None) -> int:
    dry = "--dry-run" in (argv if argv is not None else sys.argv[1:])
    if not dry and _uncommitted_sources():
        print("前端源有未提交改动：先提交，再构建并重算冻结值")
        print("冻结表必须由提交树算出，否则换台机器复算必红")
        return 1
    if not VIEWJS.is_dir() or not any(VIEWJS.glob("*.js")):
        print(f"产物目录缺失或为空: {VIEWJS}")
        print("先构建：cd src/api/frontend/app && npm ci && npm run build")
        return 2
    head = _head_commit()
    if not head:
        print("git 不可用或当前目录不是 git 检出（无法确认产物与源码同源）")
        return 2
    built = _built_commit()
    if built != head:
        print(f"产物 build_commit={built} != HEAD={head[:12]}：产物不是当前源码构建的")
        print("先 npm run build 再跑生成器（键必须由当前源码的产物算出）")
        return 1

    entries = shared.entries()
    actual = shared.bundles()
    frozen = _load_ratchet().FROZEN

    page_targets, inject_keys = {}, {}
    missing = [b for b in entries if not (VIEWJS / b).is_file()]
    if missing:
        print(f"产物缺 chunk: {sorted(missing)}（构建过期，先 npm run build）")
        return 2
    for bundle, entry in entries.items():
        page_targets[bundle] = shared.digest8(VIEWJS / bundle)
        block = INJECT_LIST.search(entry.read_text(encoding="utf-8"))
        if block:
            names = CSS_NAME.findall(block.group(1))
            missing_css = [n for n in names if not (ASSETS / n).is_file()]
            if missing_css:
                print(f"注入产物缺失: {missing_css}（构建不完整，先 npm run build）")
                return 2
            inject_keys[bundle] = shared.inject_digest(DIST, names)

    changed = [b for b, row in actual.items()
               if b in frozen and (row.src_sha != frozen[b][2] or row.srcs != frozen[b][3])]
    if changed:
        print(f"源指纹相对 FROZEN 已变: {len(changed)} 个")
        for b in changed:
            print("  -", b)

    stale = [b for b in changed if page_targets.get(b) == frozen[b][0]]
    blocked = bool(stale) and _uncommitted_sources()
    if blocked:
        print(f"源已变但产物未重建（页面键未动，源改动未提交）: {', '.join(sorted(stale))}")
        print("先确认产物是否已包含这些改动：未重建则 npm run build 后重跑")

    if dry:
        print("(dry-run：未改任何文件)")
        return 0
    if blocked:
        return 1

    written_pages = _write_page_keys(page_targets)
    written_inject = _write_inject_keys(entries, inject_keys)
    print(f"页面键已按产物摘要写入 {len(written_pages)} 个 chunk")
    print(f"注入键已按注入 CSS 组摘要写入 {len(written_inject)} 个 chunk")

    actual = shared.bundles()
    _rewrite_tables(actual)
    print(f"FROZEN/SHIPPED 已按真实树重写（{len(actual)} 个 chunk）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
