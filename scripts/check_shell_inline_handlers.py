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

用法：
    python3 scripts/check_shell_inline_handlers.py                # 源级对照 + 产物对照（在场时）
    python3 scripts/check_shell_inline_handlers.py --require-artifacts
    （--require-artifacts 时产物哨兵缺失 = FAIL，供 CI/部署线在构建后使用）

release_pack.pack_backend 复用 collect_missing() 做出包断言（同一解析函数，
单一事实源），缺失即 [FATAL] + exit 1，阻断出包。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRONTEND = REPO_ROOT / "src" / "api" / "frontend"

# 与 frontend_assets.resolve_frontend_static_dirs 同口径的产物哨兵
ARTIFACT_SENTINEL = FRONTEND / "shell-dist" / "js" / "api.js"

INLINE_REF = re.compile(r"""\son[a-z]+\s*=\s*"\s*app\.([A-Za-z_$][\w$]*)\s*\(""")
EXPORT_ITEM = re.compile(r"""(?:^|,)\s*([A-Za-z_$][\w$]*)\s*(?::\s*([A-Za-z_$][\w$]*))?""")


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


def collect_missing(root: Path | str = REPO_ROOT) -> list[str]:
    """全量对照：返回缺失符号列表（空 = 健康）。

    条目形如 'index.html:foo'（页面:符号）。html 取 shell 目录全部页面，
    app.js 取 _js_root() 解析出的实际下发版本（产物优先、源码回退）。
    """
    root = Path(root)
    shell_dir = root / "src" / "api" / "frontend" / "shell"
    pages = sorted(shell_dir.glob("*.html"))
    if not pages:
        return []
    js_dir, is_artifact = _js_root(root)
    app_js = js_dir / "app.js"
    if not app_js.is_file():
        # 对照目标 app.js 缺件 = 守卫无法判定，必须 fail-closed（与
        # check_frontend_syntax_target / release_pack 的缺件 fail-loud 同口径）。
        # 事故面正是「哨兵 api.js 在场、app.js 未同批下发」的半套产物，若在此
        # 静默跳过符号对照，半套产物会通过 CI/出包（Issue #5404 QA 复审 Required）。
        origin = "shell-dist/js（构建产物）" if is_artifact else "shell/js（源码回退）"
        return [f"<{origin} app.js 缺件：壳页内联 handler 符号对照无法执行>"]
    exports = _exported_names(app_js.read_text(encoding="utf-8", errors="replace"))
    if exports is None:
        return ["<app.js 导出表解析失败：window.app 锚点/return 列表缺失>"]
    missing: list[str] = []
    for page in pages:
        html = page.read_text(encoding="utf-8", errors="replace")
        for sym in sorted(set(INLINE_REF.findall(html))):
            if sym not in exports:
                missing.append(f"{page.name}:{sym}")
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
