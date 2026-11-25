"""Issue #4338 回归：浏览器基线落地、产物语法门禁、入口能力检测。

覆盖四条验收面：
1. 基线单一来源（browser-baseline.json）与 package.json browserslist / vite build.target 一致；
2. legacy shell js 构建期转译（shell-dist/js 产物无 ES2020+ 语法，源码仍保留现代写法）；
3. `/static/js` 挂载转译产物且先于 `/static`（否则永远不命中）；
4. 入口能力检测在业务脚本之前执行，低于基线时给出升级提示页并中止后续解析。
"""
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "src" / "api" / "frontend"
APP = FRONTEND / "app"
SHELL = FRONTEND / "shell"
GATE_FILE = ROOT / "scripts" / "check_frontend_syntax_target.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, f"无法加载模块: {path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def gate():
    return _load(GATE_FILE, "gate_frontend_syntax_4338")


@pytest.fixture(scope="module")
def assets():
    return _load(ROOT / "src" / "api" / "frontend_assets.py", "frontend_assets_4338")


# ---------------------------------------------------------------- 基线声明


def test_baseline_single_source_matches_package_json():
    baseline = json.loads((APP / "browser-baseline.json").read_text(encoding="utf-8"))
    pkg = json.loads((APP / "package.json").read_text(encoding="utf-8"))
    assert baseline["browserslist"] == pkg["browserslist"]
    assert baseline["browserslist"], "browserslist 不能为空"
    assert baseline["syntaxTarget"], "syntaxTarget 不能为空"


def test_vite_build_target_and_translation_wired():
    vite = (APP / "vite.config.js").read_text(encoding="utf-8")
    assert "BROWSER_BASELINE.syntaxTarget" in vite
    build_script = json.loads((APP / "package.json").read_text(encoding="utf-8"))["scripts"]["build"]
    assert "build-shell-legacy" in build_script, "npm run build 必须包含 shell 转译"
    assert (APP / "scripts" / "build-shell-legacy.mjs").is_file()
    # 部署/打包说明里的目录名必须与转译脚本一致（避免产物写到一个永不被挂载的目录）
    js = (APP / "scripts" / "build-shell-legacy.mjs").read_text(encoding="utf-8")
    assert "'shell-dist'" in js or '"shell-dist"' in js or "shell-dist" in js


def test_config_gate_passes():
    r = subprocess.run(
        [shutil.which("python3") or "python3", str(GATE_FILE), "--config-only"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------- 转译产物


needs_node = pytest.mark.skipif(
    shutil.which("node") is None or not (APP / "node_modules" / "esbuild").is_dir(),
    reason="需要 node + esbuild（cd src/api/frontend/app && npm ci）",
)


@needs_node
def test_shell_translation_produces_compatible_artifacts():
    src_api = (SHELL / "js" / "api.js").read_text(encoding="utf-8")
    assert "?." in src_api, "用例前提：api.js 源码仍使用可选链（转译而不改源码）"

    r = subprocess.run(
        ["node", "scripts/build-shell-legacy.mjs"],
        cwd=str(APP), capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    out = FRONTEND / "shell-dist" / "js"
    built_api = (out / "api.js").read_text(encoding="utf-8")
    assert built_api != src_api
    assert "?." not in built_api
    # vendor 字节级原样复制（不参与转译），保证 /static/js/vendor/** 仍可解析
    assert (out / "vendor").is_dir()
    assert (out / "vendor" / "jquery.min.js").is_file() or any((out / "vendor").iterdir())


@needs_node
def test_built_shell_artifacts_pass_syntax_gate(gate):
    out = FRONTEND / "shell-dist" / "js"
    if not out.is_dir():
        pytest.skip("shell-dist 未构建")
    files = [p for p in out.rglob("*.js") if "vendor" not in p.parts]
    assert files
    hits = {str(p): gate.scan_source(p.read_text(encoding="utf-8", errors="replace")) for p in files}
    hits = {k: v for k, v in hits.items() if v}
    assert hits == {}, f"转译产物仍含 ES2020+ 语法: {list(hits)[:5]}"


def test_static_dist_viewjs_pass_syntax_gate(gate):
    viewjs = FRONTEND / "static-dist" / "viewjs"
    if not viewjs.is_dir():
        pytest.skip("static-dist 未构建（CI 构建后本用例生效）")
    hits = {}
    for p in viewjs.rglob("*.js"):
        found = gate.scan_source(p.read_text(encoding="utf-8", errors="replace"))
        if found:
            hits[p.name] = found
    assert hits == {}, f"viewjs 仍含 ES2020+ 语法: {list(hits)[:5]}"


# ---------------------------------------------------------------- 挂载


def test_frontend_static_dirs_prefers_built_js(assets, tmp_path):
    shell_js = tmp_path / "frontend" / "shell" / "js"
    shell_js.mkdir(parents=True)
    (shell_js / "api.js").write_text("SOURCE", encoding="utf-8")
    static_dir, static_js_dir = assets.resolve_frontend_static_dirs(str(tmp_path))
    assert static_dir == str(tmp_path / "frontend" / "shell")
    assert static_js_dir == str(shell_js)  # 未构建 → 回退源码

    built = tmp_path / "frontend" / "shell-dist" / "js"
    built.mkdir(parents=True)
    (built / "api.js").write_text("BUILT", encoding="utf-8")
    static_dir, static_js_dir = assets.resolve_frontend_static_dirs(str(tmp_path))
    assert static_js_dir == str(built)  # 构建后 → 走转译产物


def test_static_js_mount_registered_before_static_mount():
    for name in ("spa.py", "server_common.py"):
        src = (ROOT / "src" / "api" / name).read_text(encoding="utf-8")
        assert "resolve_frontend_static_dirs" in src
        js_mount = src.find('mount("/static/js"')
        static_mount = src.find('mount("/static"')
        assert js_mount != -1, f"{name} 未挂载 /static/js"
        # Starlette 按注册顺序匹配：/static/js 必须排在 /static 之前
        assert js_mount < static_mount, f"{name} 的挂载顺序反了（/static 先注册会吞掉 /static/js）"


# ---------------------------------------------------------------- 入口能力检测


def test_index_html_boot_order_and_upgrade_page():
    html = (SHELL / "index.html").read_text(encoding="utf-8")
    pos_upgrade = html.find('<div id="browserUpgrade"')
    pos_check = html.find('<script src="/static/js/browser-check.js')
    pos_api = html.find('<script src="/static/js/api.js')
    pos_view = html.find('<script type="module" src="/static-vue/viewjs/')
    assert -1 not in (pos_upgrade, pos_check, pos_api, pos_view)
    assert pos_upgrade < pos_check < pos_api, "能力检测必须紧跟提示页、先于业务脚本"
    assert pos_check < pos_view
    assert "浏览器版本过低" in html
    assert "window.stop" in (SHELL / "js" / "browser-check.js").read_text(encoding="utf-8")
    # 看门狗不能盖掉升级提示页：BROWSER_UNSUPPORTED 早退必须写在 watchdog 定时器内
    pos_watchdog = html.find("BOOT_WATCHDOG_MS = ")
    pos_guard = html.find("__GRAPE_BROWSER_UNSUPPORTED__")
    assert pos_watchdog != -1 and pos_guard > pos_watchdog


def test_browser_check_is_es5_only(gate):
    src = (SHELL / "js" / "browser-check.js").read_text(encoding="utf-8")
    # 剥离字符串后不得含新语法算符（探测语句本身就在字符串里，属预期）
    assert gate.scan_source(src) == []
    code = gate.strip_literals(src)
    for banned in ("=>", "`", "?.", "??", "??=", "||=", "&&="):
        assert banned not in code, f"browser-check.js 必须保持 ES5，命中 {banned}"
    assert not re.search(r"\b(let|const|class)\b", code)


# ---------------------------------------------------------------- 门禁扫描器


def test_gate_detects_operators_and_ignores_literals(gate):
    bad = "var a={};var b=a?.c;var c=a ?? 1;var d=0;d ??= 2;d ||= 3;d &&= 4;"
    tokens = {t for t, _, _ in gate.scan_source(bad)}
    assert tokens == {"?.", "??", "??=", "||=", "&&="}

    ok = 'var s="a?.b";var t=/\\d?.\\d/;var u=1?.5:0;/* x?.y */var w=`p?.q`;'
    assert gate.scan_source(ok) == []

    # 模板插值里是真代码：必须能扫到（否则 `${a?.b}` 成绕过口）
    tpl = 'var x = `${a?.b}`;var y = `text ${ {k: c ?? 1}.k } end`;'
    tokens = {t for t, _, _ in gate.scan_source(tpl)}
    assert tokens == {"?.", "??"}, tokens