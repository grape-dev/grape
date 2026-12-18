"""重算前端 chunk 源指纹棘轮（tests/api/test_frontend_bundle_source_ratchet.py）。

缓存键 = 产物内容摘要（sha256 前 8 位十六进制）。按真实树与真实产物：

1. 用守卫的解析口径算出每个 chunk 的 (页面键, 注入键, 源指纹, 源清单, CSS 指纹)；
2. 把壳页每处 `/viewjs/<chunk>.js?v=<旧>` 与 entry 里运行时注入的 `?v=<旧>` 替换为
   **产物摘要**（页面键 = viewjs/<chunk>.js 的 sha256 前 8 位；注入键 = 注入 CSS 产物
   按名排序逐文件以 \\0 拼接的 sha256 前 8 位）；
3. 以写入后的真实树重写 `FROZEN` 与 `SHIPPED`（健康树上两表逐字段相同）。

落键前提，不满足即不写文件并非 0 退出：
- 前端源（app/src 与 shell）必须已提交：`git status --porcelain` 干净。冻结表
  要由提交树算出——工作区里未提交的源状态冻进去，换台机器复算就必红；
- 产物 manifest 的 `build_commit` 等于当前 HEAD——键必须由当前源码的产物算出；
- 源指纹相对 FROZEN 已变、页面键却没动，且这些源改动尚未提交——产物没吸收改动，
  此时落键等于把棘轮由红改绿，破坏「源变则键必变」。源改动提交后再重建时键仍不变，
  说明产物内容确实没变（改了注释等），重冻指纹是合法的。

幂等：源与产物未变时重跑，替换为相同值，零 diff。

解析口径与摘要算法在 scripts/frontend_bundle_source.py（守卫与发布门禁共用同一份）。

用法：
    cd src/api/frontend/app && npm run build     # 先构建产物
    python scripts/recompute_frontend_bundle_ratchet.py [--dry-run]
"""
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import frontend_bundle_source as shared  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
TEST_FILE = REPO / "tests" / "api" / "test_frontend_bundle_source_ratchet.py"
SHELL = REPO / "src" / "api" / "frontend" / "shell"
DIST = REPO / "src" / "api" / "frontend" / "static-dist"
VIEWJS = DIST / "viewjs"
ASSETS = DIST / "assets"
MANIFEST = DIST / "bundle-manifest.json"

# 参与缓存键的前端源：entry/组件（app/src）与壳页（shell）
SOURCE_ROOTS = (
    "src/api/frontend/app/src",
    "src/api/frontend/shell",
)

# 宽松定位：旧整数键与 8 位十六进制摘要键都能被找到并替换（守卫的 PAGE_VER 是
# 验收口径——非 8 位十六进制即红；生成器负责把树推到合法状态）。
LOOSE_INJECT_KEY = re.compile(
    r"(link\.href\s*=\s*'/static-vue/assets/'\s*\+\s*f\s*\+\s*'\?v=)[0-9a-fA-F]{1,32}(?=['\"])")
INJECT_LIST = re.compile(r"\[\s*((?:'[\w./-]+\.css'\s*,?\s*)+)\]")
CSS_NAME = re.compile(r"'([\w./-]+\.css)'")


def _load_ratchet():
    """守卫文件里的 FROZEN/SHIPPED 冻结表——重算后要就地重写它们。"""
    spec = importlib.util.spec_from_file_location("bundle_ratchet", TEST_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_lf(path: Path, text: str) -> None:
    """按 LF 落盘：Windows 下 write_text 会写成 CRLF，整文件换行噪声会污染 diff。"""
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _write_page_keys(targets: dict) -> dict:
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
            _write_lf(page, text)
    return written


def _write_inject_keys(entries: dict, inject_keys: dict) -> dict:
    """把 entry 运行时注入的 CSS ?v= 替换为注入组摘要；返回 {chunk: 写入的键}。"""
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
    # 统一 POSIX 分隔符：Windows 反斜杠会让生成的字符串字面量变成 \uXXXX 转义
    return "[" + ", ".join(f'"{str(s).replace(chr(92), "/")}"' for s in srcs) + "]"


def _rewrite_tables(actual: dict) -> None:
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
    _write_lf(TEST_FILE, text)


def _head_commit():
    """当前 HEAD；git 不可用或当前目录不是 git 检出时返回 None。"""
    try:
        r = subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"],
            # 不设本地超时（同上：无测量依据；CI job 级超时兜底）。
            capture_output=True, text=True)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _built_commit():
    """产物 manifest 的 build_commit；manifest 缺失或损坏时返回 None。"""
    try:
        return json.loads(MANIFEST.read_text(encoding="utf-8")).get("build_commit")
    except (OSError, ValueError):
        return None


def _uncommitted_sources() -> bool:
    """前端源是否有未提交改动；git 不可用时按「有」处理（宁可不落键）。"""
    try:
        r = subprocess.run(
            ["git", "-C", str(REPO), "status", "--porcelain", "--", *SOURCE_ROOTS],
            # 不设本地超时（同上）。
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

    # 页面键 = chunk 产物摘要；注入键 = 注入 CSS 产物组摘要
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

    # 信息性：哪些 chunk 的源指纹相对 FROZEN 已变（改源后应「构建 + 重跑生成器」）
    changed = [b for b, row in actual.items()
               if b in frozen and (row.src_sha != frozen[b][2] or row.srcs != frozen[b][3])]
    if changed:
        print(f"源指纹相对 FROZEN 已变: {len(changed)} 个")
        for b in changed:
            print("  -", b)

    # 源变了但产物没重建：键不会动，此时落键会把棘轮由红改绿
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

    actual = shared.bundles()          # 重读写入后的真实树
    _rewrite_tables(actual)
    print(f"FROZEN/SHIPPED 已按真实树重写（{len(actual)} 个 chunk）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
