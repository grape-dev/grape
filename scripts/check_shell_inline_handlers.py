#!/usr/bin/env python3
"""壳页内联 handler 符号存在性门禁（Issue #5404）。

事故形态（2026-12-03 线上 P0）：发布产物错配——shell/index.html 的
`onclick="app.toggleRepoPicker(event)"` 引用的函数在实际下发的
/static/js/app.js（shell-dist/js 构建产物）里不存在，四台主控一致，
用户点击报 `TypeError: app.toggleRepoPicker is not a function`
（8 用户 / 9 session / 18 次，覆盖全部 app 路径）。源码两文件均含符号
（#5269 成对引入），错的是「只发 html、未重建 app.js」的产物。

本守卫把「html 引用的 app.X」与「实际下发的 app.js 导出表」绑在一起：

1. js 目录选择与运行期挂载 resolver（src/api/frontend_assets.py）同口径：
   产物哨兵 `shell-dist/js/api.js` 存在 → 以 shell-dist/js 为准（这正是
   事故面：源码成对、产物错配，读源码会漏报）；哨兵缺失（干净 checkout
   未构建）→ 回退源码 shell/js。
2. 导出表解析与 tests/js/test_beta_apply_inline_handlers.js（#4481）同口径：
   `window.app = app` 之前最后一个 `return {...}` 即 onclick 调用的对外契约。
3. 缺失任一符号即 FAIL（exit 1）；干净 checkout（产物哨兵缺失、`--require-artifacts`
   未开）回退源码 shell/js 照常对照，结果同为 [PASS]/[FAIL]（无 SKIP 态）；
   `--require-artifacts` 下产物哨兵缺失才 FAIL。无论产物还是源码回退，对照目标
   app.js 缺件一律 fail-closed（不再静默跳过符号对照）。
4. 构建产物在场时校验壳页 index.html 的 `app.js?v=` 与 `__I18N_CACHE_VER__`
   必须与构建时写入 `shell-dist/js/build-stamp.json` 的同批次值一致；不一致即
   FAIL，单独覆盖 html（未同批重建 app.js）的发布被拒绝。

用法：
    python3 scripts/check_shell_inline_handlers.py
    python3 scripts/check_shell_inline_handlers.py --require-artifacts
    （--require-artifacts 时产物哨兵缺失 = FAIL，供 CI/部署线在构建后使用）

release_pack.pack_backend 复用 collect_missing() 做出包断言（同一解析函数，
单一事实源），缺失即 [FATAL] + exit 1，阻断出包。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND = REPO_ROOT / "src" / "api" / "frontend"

ARTIFACT_SENTINEL = FRONTEND / "shell-dist" / "js" / "api.js"
BUILD_STAMP_NAME = "build-stamp.json"

INLINE_ATTR = re.compile(r"""\son[a-z]+\s*=\s*(?:"([^"]*)"|'([^']*)')""")
APP_REF = re.compile(r"""\bapp\.([A-Za-z_$][\w$]*)""")
APP_JS_VERSION = re.compile(r"""/static/js/app\.js\?v=(\d+)""")
I18N_CACHE_VER = re.compile(r"""__I18N_CACHE_VER__\s*=\s*['"]([^'"]+)['"]""")
EXPORT_ITEM = re.compile(r"""(?:^|,)\s*([A-Za-z_$][\w$]*)\s*(?::\s*([A-Za-z_$][\w$]*))?""")


def _inline_refs(html: str) -> set[str]:
    refs: set[str] = set()
    for m in INLINE_ATTR.finditer(html):
        value = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        refs.update(APP_REF.findall(value))
    return refs


def _exported_names(app_src: str) -> set[str] | None:
    """解析 app.js 导出表（window.app = app 之前最后一个 return {...}）。

    返回 None = 解析失败（导出锚点缺失/导出表为空）——守卫本身失效，必须
    显式报错而不是静默当作「无缺失」。
    """
    at = app_src.find("window.app = app")
    if at <= 0:
        return None
    head = app_src[:at]
    start = head.rfind("return {")
    if start < 0:
        return None
    end = head.find("};", start)
    if end <= start:
        return None
    body = head[start + len("return {"):end]
    names: set[str] = set()
    for m in EXPORT_ITEM.finditer(body):
        names.add(m.group(1))
        if m.group(2):
            names.add(m.group(2))
    return names or None


def _js_root(root: Path) -> tuple[Path, bool]:
    """返回 (用于对照的 js 目录, 是否构建产物)。

    产物哨兵在场 → shell-dist/js（与 /static/js 运行期挂载一致）；
    否则回退源码 shell/js（守卫在干净 checkout 上对源码对照仍然有效）。
    """
    sentinel = root / ARTIFACT_SENTINEL.relative_to(REPO_ROOT)
    if sentinel.is_file():
        return sentinel.parent, True
    return root / "src" / "api" / "frontend" / "shell" / "js", False


def _artifact_binding_missing(shell_dir: Path, js_dir: Path) -> list[str]:
    """校验壳页 html 与构建产物同批次（cacheVer 与 app.js?v= 绑定）。"""
    stamp_path = js_dir / BUILD_STAMP_NAME
    if not stamp_path.is_file():
        return [f"<{stamp_path.name} 缺件：壳页 cacheVer 与 app.js?v= 同批次校验无法执行>"]
    try:
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"<{stamp_path.name} 解析失败：壳页 cacheVer 与 app.js?v= 同批次校验无法执行>"]
    stamp_ver = stamp.get("app_js_version")
    stamp_cv = stamp.get("i18n_cache_ver")
    if not stamp_ver or not stamp_cv:
        return [f"<{stamp_path.name} 缺少 app_js_version/i18n_cache_ver>"]
    index = shell_dir / "index.html"
    if not index.is_file():
        return ["<壳页 index.html 缺件：cacheVer 与 app.js?v= 同批次校验无法执行>"]
    html = index.read_text(encoding="utf-8", errors="replace")
    ver_m = APP_JS_VERSION.search(html)
    cv_m = I18N_CACHE_VER.search(html)
    missing: list[str] = []
    if not ver_m:
        missing.append("index.html:<缺少 /static/js/app.js?v= 引用，无法校验同批次>")
    elif ver_m.group(1) != str(stamp_ver):
        missing.append(
            f"index.html:app.js?v={ver_m.group(1)} 与构建产物同批次值 v={stamp_ver} 不一致"
            "（单独覆盖 html 的发布被拒绝）"
        )
    if not cv_m:
        missing.append("index.html:<缺少 __I18N_CACHE_VER__ 标记，无法校验同批次>")
    elif cv_m.group(1) != str(stamp_cv):
        missing.append(
            f"index.html:cacheVer={cv_m.group(1)} 与构建产物同批次值 {stamp_cv} 不一致"
            "（单独覆盖 html 的发布被拒绝）"
        )
    return missing


def collect_missing(root: Path | str = REPO_ROOT) -> list[str]:
    """全量对照：返回缺失符号与同批次不一致列表（空 = 健康）。

    条目形如 'index.html:foo'（页面:符号）。html 取 shell 目录全部页面，
    app.js 取 _js_root() 解析出的实际下发版本（产物优先、源码回退）。
    """
    root = Path(root)
    shell_dir = root / "src" / "api" / "frontend" / "shell"
    pages = sorted(shell_dir.glob("*.html")) if shell_dir.is_dir() else []
    if not pages:
        return ["<壳页 html 缺件：壳页内联 handler 符号对照无法执行>"]
    js_dir, is_artifact = _js_root(root)
    app_js = js_dir / "app.js"
    if not app_js.is_file():
        origin = "shell-dist/js（构建产物）" if is_artifact else "shell/js（源码回退）"
        return [f"<{origin} app.js 缺件：壳页内联 handler 符号对照无法执行>"]
    exports = _exported_names(app_js.read_text(encoding="utf-8", errors="replace"))
    if exports is None:
        return ["<app.js 导出表解析失败：window.app 锚点/return 列表缺失>"]
    missing: list[str] = []
    for page in pages:
        html = page.read_text(encoding="utf-8", errors="replace")
        for sym in sorted(_inline_refs(html)):
            if sym not in exports:
                missing.append(f"{page.name}:{sym}")
    if is_artifact:
        missing.extend(_artifact_binding_missing(shell_dir, js_dir))
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="壳页内联 handler 符号存在性门禁（Issue #5404）")
    parser.add_argument("--require-artifacts", action="store_true",
                        help="产物哨兵缺失时判 FAIL（CI/部署线构建后使用）")
    args = parser.parse_args(argv)

    js_dir, is_artifact = _js_root(REPO_ROOT)
    src_js = REPO_ROOT / "src" / "api" / "frontend" / "shell" / "js" / "app.js"
    if not is_artifact and args.require_artifacts:
        print("[FAIL] 前端产物未构建（shell-dist/js/api.js 哨兵缺失）：")
        print("  请先 cd src/api/frontend/app && npm ci && npm run build 后重试")
        return 1

    origin = "shell-dist/js（构建产物，与 /static/js 运行期挂载同口径）" if is_artifact \
        else "shell/js（源码回退：产物未构建）"
    missing = collect_missing(REPO_ROOT)
    if missing:
        print(f"[FAIL] 壳页内联 handler 引用的 app.* 不在 app.js 导出表（对照 {origin}）：")
        for item in missing:
            print(f"  - {item}")
        print("  发布产物错配形态（Issue #5404）：html 与 app.js 非同批构建/发布，")
        print("  请同源重建重发（cacheVer 与 app.js?v= 同批生成），不要单发 html。")
        return 1
    print(f"[PASS] 壳页内联 handler 符号对照通过（对照 {origin}；app.js 在场="
          f"{(js_dir / 'app.js').is_file()}, 源码在场={src_js.is_file()}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())