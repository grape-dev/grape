#!/usr/bin/env python3
"""前端浏览器基线与产物语法门禁（Issue #4338）。

问题：产物（`/static/js/**` 与 `/static-vue/viewjs/**`）含 ES2020+ 语法时，
Chrome<80 等 UA 整页 SyntaxError + 30s boot-watchdog 重试死循环（生产 Faro：
单会话 24 条、22 个资源）。本门禁把「基线声明」与「构建产物语法」绑在一起：

1. 配置一致性（始终检查，不需要产物）：
   - `frontend/app/browser-baseline.json` 是基线单一来源；
   - `package.json` 的 `browserslist` 必须与之一致；
   - `vite.config.js` 的 `build.target` 必须取自 `syntaxTarget`；
   - `package.json` 的 build 链路必须包含 shell 转译脚本（否则 shell js 永远原样下发）；
   - `spa.py` / `server_common.py` 必须挂载转译产物（`/static/js` 先于 `/static`）。
2. 产物语法扫描（产物存在时失败即 FAIL）：
   - 扫描 `static-dist/viewjs/**`、`static-dist/assets/**`、`shell-dist/js/**`（含
     `vendor/`：vendor 也是线上实际下发资源，同样参与转译并被扫描）；
   - 扫描 `.js` / `.mjs` / `.cjs`（构建链可能产出 ESM/CJS 后缀）；
   - 字符串 / 注释 / 模板字面量（含 `${}` 插值内的表达式）/ 正则字面量先剥离
     （避免文案里的 `?.` 误报，但插值是真代码必须继续扫）；
   - `?.` / `??` / `??=` / `||=` / `&&=` 命中即 FAIL（这些语法 Chrome<80 解析不了）。

产物缺失（干净 checkout 未构建）默认 SKIP（开发机 / lint 不需要先 npm build）；
`--require-artifacts` 时改为 FAIL，并按每个产物根的哨兵文件分别断言（不能因为
`static-dist` 存在就放过缺失的 `shell-dist`），供 CI 与部署线在构建之后使用。
检查范围仅本次产物，不做全历史扫描。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND = REPO_ROOT / "src" / "api" / "frontend"
APP = FRONTEND / "app"
BASELINE_FILE = APP / "browser-baseline.json"

ARTIFACT_DIRS = (
    FRONTEND / "static-dist" / "viewjs",
    FRONTEND / "static-dist" / "assets",
    FRONTEND / "shell-dist" / "js",
)
# 每个产物根的「已构建」哨兵：--require-artifacts / 运行期 resolver 都以文件存在为准，
# 空目录不算已构建（否则 shell-dist 缺失而 static-dist 存在会被误判为 PASS）。
ARTIFACT_SENTINELS = (
    (FRONTEND / "shell-dist" / "js" / "api.js", "legacy shell js 转译产物"),
    (FRONTEND / "shell-dist" / "js" / "browser-check.js", "入口能力检测转译产物"),
    (FRONTEND / "static-dist" / "index.html", "Vue 前端构建产物"),
)
SCAN_SUFFIXES = (".js", ".mjs", ".cjs")

# 最长优先：??= 先于 ??，避免 ??= 被拆成 ?? 命中
BANNED_PATTERNS = (
    ("??=", re.compile(r"\?\?=")),
    ("||=", re.compile(r"\|\|=")),
    ("&&=", re.compile(r"&&=")),
    ("??", re.compile(r"\?\?(?![=?.])")),
    ("?.", re.compile(r"\?\.(?![0-9])")),
)

_REGEX_PREV = set("=(,:[!&|?{};+-*%<>~^")
_REGEX_KEYWORDS = ("return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "case", "do", "else")


def _blank(buf, start, end):
    for k in range(start, end):
        if buf[k] != "\n":
            buf[k] = " "


def _regex_starts_here(src, i):
    """`/` 在 i 位置是否开启正则字面量（而非除号）。启发式足够：只看前一个有效字符。"""
    j = i - 1
    while j >= 0 and src[j] in " \t\r\n":
        j -= 1
    if j < 0:
        return True
    prev = src[j]
    if prev in _REGEX_PREV:
        return True
    if prev.isalnum() or prev in "_$":
        k = j
        while k >= 0 and (src[k].isalnum() or src[k] in "_$"):
            k -= 1
        return src[k + 1:j + 1] in _REGEX_KEYWORDS
    return False


def _find_matching_brace(src: str, open_idx: int) -> int:
    """从 `${` 的 `{` 位置起找匹配的 `}`（跳过字符串/模板/注释/嵌套花括号）。"""
    depth = 0
    i = open_idx
    n = len(src)
    while i < n:
        c = src[i]
        if c in "\"'`":
            q = c
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == q:
                    j += 1
                    break
                if src[j] == "\n" and q != "`":
                    break
                j += 1
            i = j
            continue
        if c == "/" and i + 1 < n and src[i + 1] in "/*":
            if src[i + 1] == "/":
                j = src.find("\n", i)
                i = n if j == -1 else j
            else:
                j = src.find("*/", i + 2)
                i = n if j == -1 else j + 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def strip_literals(src: str) -> str:
    """把字符串 / 注释 / 模板字面量 / 正则字面量替换为空格（保留换行，行号可对）。"""
    buf = list(src)
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            j = n if j == -1 else j
            _blank(buf, i, j)
            i = j
        elif c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            _blank(buf, i, j)
            i = j
        elif c in "\"'":
            q = c
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == q:
                    j += 1
                    break
                if src[j] == "\n":
                    break
                j += 1
            _blank(buf, i, j)
            i = j
        elif c == "`":
            j = i + 1
            _blank(buf, i, j)  # 开引号
            while j < n:
                if src[j] == "\\":
                    _blank(buf, j, min(j + 2, n))
                    j += 2
                    continue
                if src[j] == "`":
                    _blank(buf, j, j + 1)
                    j += 1
                    break
                if src[j] == "$" and j + 1 < n and src[j + 1] == "{":
                    # 插值里是代码：递归剥离后原样保留（长度不变），否则 ${a?.b} 会被漏检
                    k = _find_matching_brace(src, j + 1)
                    if k == -1:
                        _blank(buf, j, n)
                        j = n
                        break
                    inner = strip_literals(src[j + 2:k])
                    buf[j + 2:k] = list(inner)
                    j = k + 1
                    continue
                _blank(buf, j, j + 1)
                j += 1
            i = j
        elif c == "/" and _regex_starts_here(src, i):
            j = i + 1
            in_class = False
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "[":
                    in_class = True
                elif src[j] == "]":
                    in_class = False
                elif src[j] == "/" and not in_class:
                    j += 1
                    break
                elif src[j] == "\n":
                    break
                j += 1
            _blank(buf, i, j)
            i = j
        else:
            i += 1
    return "".join(buf)


def scan_source(text: str):
    """返回 [(token, line, col)]，行/列 1-based。"""
    stripped = strip_literals(text)
    hits = []
    for token, pat in BANNED_PATTERNS:
        for m in pat.finditer(stripped):
            line = stripped.count("\n", 0, m.start()) + 1
            col = m.start() - stripped.rfind("\n", 0, m.start())
            hits.append((token, line, col))
    hits.sort(key=lambda h: (h[1], h[2]))
    return hits


def _iter_js_files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in sorted(filenames):
            if name.endswith(SCAN_SUFFIXES):
                yield Path(dirpath) / name


def artifact_files():
    files = []
    for root in ARTIFACT_DIRS:
        if root.is_dir():
            files.extend(sorted(_iter_js_files(root)))
    return files


def missing_artifacts():
    """返回缺失的产物哨兵 [(path, label)]。空目录不算已构建。"""
    return [(path, label) for path, label in ARTIFACT_SENTINELS if not path.is_file()]


def check_config() -> list[str]:
    errors = []
    if not BASELINE_FILE.is_file():
        return [f"缺少浏览器基线单一来源文件: {BASELINE_FILE.relative_to(REPO_ROOT)}"]
    baseline = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    browserslist = baseline.get("browserslist")
    syntax_target = baseline.get("syntaxTarget")
    if not isinstance(browserslist, list) or not browserslist:
        errors.append("browser-baseline.json 缺少 browserslist 声明")
    if not syntax_target:
        errors.append("browser-baseline.json 缺少 syntaxTarget 声明")

    pkg_file = APP / "package.json"
    if not pkg_file.is_file():
        errors.append("缺少 frontend/app/package.json")
        pkg = {}
    else:
        pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
        declared = pkg.get("browserslist")
        if declared != browserslist:
            errors.append(
                f"package.json browserslist={declared!r} 与 browser-baseline.json {browserslist!r} 不一致"
            )
        build_chain = str(pkg.get("scripts", {}).get("build", ""))
        if "build-shell-legacy" not in build_chain:
            errors.append("package.json build 链路未包含 shell 转译脚本 build-shell-legacy.mjs")

    vite = APP / "vite.config.js"
    if not vite.is_file():
        errors.append("缺少 frontend/app/vite.config.js")
    else:
        vite_src = vite.read_text(encoding="utf-8")
        if "BROWSER_BASELINE.syntaxTarget" not in vite_src:
            errors.append("vite.config.js build.target 未取自 browser-baseline.json 的 syntaxTarget")

    shell_script = APP / "scripts" / "build-shell-legacy.mjs"
    if not shell_script.is_file():
        errors.append("缺少 frontend/app/scripts/build-shell-legacy.mjs（shell js 转译脚本）")
    else:
        js = shell_script.read_text(encoding="utf-8")
        for needle in ("shell-dist", "transformSync", "syntaxTarget"):
            if needle not in js:
                errors.append(f"build-shell-legacy.mjs 缺少关键实现: {needle}")

    for name in ("spa.py", "server_common.py"):
        path = REPO_ROOT / "src" / "api" / name
        if not path.is_file():
            errors.append(f"缺少 src/api/{name}")
            continue
        src = path.read_text(encoding="utf-8")
        if "resolve_frontend_static_dirs" not in src:
            errors.append(f"src/api/{name} 未使用 resolve_frontend_static_dirs（转译产物不会生效）")
        js_mount = src.find('mount("/static/js"')
        static_mount = src.find('mount("/static"')
        if js_mount == -1:
            errors.append(f"src/api/{name} 未挂载 /static/js 转译产物")
        elif static_mount != -1 and js_mount > static_mount:
            errors.append(f"src/api/{name} 的 /static/js 挂载必须在 /static 之前（否则永远不命中）")
    return errors


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="浏览器基线一致性 + 前端产物 ES2020+ 语法门禁")
    ap.add_argument("--require-artifacts", action="store_true", help="产物缺失时 FAIL（CI/部署构建后使用）")
    ap.add_argument("--config-only", action="store_true", help="只跑配置一致性检查")
    ap.add_argument("--path", action="append", default=[], help="额外扫描的目录（测试/临时排查用）")
    args = ap.parse_args(argv)

    errors = check_config()
    if errors:
        print("[FAIL] 浏览器基线配置不一致：")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("[PASS] 浏览器基线配置一致（browserslist / build.target / shell 转译链路 / 挂载顺序）")

    if args.config_only:
        return 0

    roots = [Path(p) for p in args.path]
    files = []
    for root in roots:
        if root.is_file():
            files.append(root)
        elif root.is_dir():
            files.extend(sorted(_iter_js_files(root)))
    if not roots:
        if args.require_artifacts:
            missing = [
                f"{path.relative_to(REPO_ROOT)}（{label}）" for path, label in missing_artifacts()
            ]
            if missing:
                print("[FAIL] 前端产物缺件（空目录 / 半套产物不算已构建）：")
                for item in missing:
                    print(f"  - 缺少 {item}")
                print("  请先 cd src/api/frontend/app && npm ci && npm run build 后重试")
                return 1
        files = artifact_files()
        if not files:
            msg = "前端产物未构建（static-dist / shell-dist 均不存在）"
            if args.require_artifacts:
                print(f"[FAIL] {msg}：请先 cd src/api/frontend/app && npm ci && npm run build")
                return 1
            print(f"[SKIP] {msg}，跳过产物语法扫描")
            return 0

    failed = {}
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            failed[str(f)] = [(f"<读取失败: {e}>", 0, 0)]
            continue
        hits = scan_source(text)
        if hits:
            failed[str(f)] = hits

    if failed:
        print(f"[FAIL] {len(failed)} 个产物含 ES2020+ 语法（Chrome<80 解析失败）：")
        for path, hits in sorted(failed.items()):
            try:
                shown = path if not roots else path
                rel = os.path.relpath(shown, REPO_ROOT)
            except ValueError:
                rel = path
            print(f"  {rel}: {len(hits)} 处")
            for token, line, col in hits[:5]:
                print(f"    - {token} @ {line}:{col}")
            if len(hits) > 5:
                print(f"    ... 其余 {len(hits) - 5} 处省略")
        print("  修复：确认 build.target / build-shell-legacy.mjs 的 target 为基线（es2019）后重新构建。")
        return 1

    print(f"[PASS] {len(files)} 个前端产物文件未出现 ?. / ?? / ??= / ||= / &&=")
    return 0


if __name__ == "__main__":
    sys.exit(main())