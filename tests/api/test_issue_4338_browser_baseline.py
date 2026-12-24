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
    js = (APP / "scripts" / "build-shell-legacy.mjs").read_text(encoding="utf-8")
    assert "'shell-dist'" in js or '"shell-dist"' in js or "shell-dist" in js


def test_config_gate_passes():
    r = subprocess.run(
        [shutil.which("python3") or "python3", str(GATE_FILE), "--config-only"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr




def test_ci_frontend_job_installs_python_deps():
    wf = (ROOT / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    marker = "frontend-browser-baseline:"
    assert marker in wf, "CI 必须保留 frontend-browser-baseline job（本单验收项的可复算入口）"
    job = wf.split(marker, 1)[1]
    nxt = re.search(r"\n  [A-Za-z0-9_-]+:\s*\n", job)
    if nxt:
        job = job[: nxt.start()]

    assert 'pip install -e ".[all,dev]"' in job, (
        "frontend-browser-baseline 必须与 lint job 同口径安装项目依赖"
        "（fastapi/starlette/httpx + conftest 的 src.* 导入）"
    )
    assert re.search(r"^\s+pip install pytest\s*$", job, re.M) is None, "不得只装 pytest"
    assert "tests/api/test_issue_4338_browser_baseline.py" in job
    assert job.find('pip install -e ".[all,dev]"') < job.find("python -m pytest")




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
    marked_src = (SHELL / "js" / "vendor" / "marked.min.js").read_text(encoding="utf-8", errors="replace")
    assert "?." in marked_src, "用例前提：vendor 源码仍含可选链"
    assert (out / "vendor").is_dir()
    marked_built = (out / "vendor" / "marked.min.js").read_text(encoding="utf-8", errors="replace")
    assert marked_built != marked_src
    assert "?." not in marked_built


@needs_node
def test_built_shell_artifacts_pass_syntax_gate(gate):
    out = FRONTEND / "shell-dist" / "js"
    if not out.is_dir():
        pytest.skip("shell-dist 未构建")
    files = [p for p in out.rglob("*") if p.suffix in (".js", ".mjs", ".cjs")]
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




def test_frontend_static_dirs_prefers_built_js(assets, tmp_path):
    shell_js = tmp_path / "frontend" / "shell" / "js"
    shell_js.mkdir(parents=True)
    (shell_js / "api.js").write_text("SOURCE", encoding="utf-8")
    static_dir, static_js_dir = assets.resolve_frontend_static_dirs(str(tmp_path))
    assert static_dir == str(tmp_path / "frontend" / "shell")
    assert static_js_dir == str(shell_js)

    built = tmp_path / "frontend" / "shell-dist" / "js"
    built.mkdir(parents=True)
    static_dir, static_js_dir = assets.resolve_frontend_static_dirs(str(tmp_path))
    assert static_js_dir == str(shell_js), "空 shell-dist 目录不得被当作已构建"

    (built / "api.js").write_text("BUILT", encoding="utf-8")
    static_dir, static_js_dir = assets.resolve_frontend_static_dirs(str(tmp_path))
    assert static_js_dir == str(built)


def test_static_js_mount_serves_built_then_falls_back(tmp_path, assets):
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from starlette.testclient import TestClient

    shell_js = tmp_path / "frontend" / "shell" / "js"
    shell_js.mkdir(parents=True)
    (shell_js / "api.js").write_text("SOURCE_JS", encoding="utf-8")
    (shell_js / "browser-check.js").write_text("SOURCE_CHECK", encoding="utf-8")
    built = tmp_path / "frontend" / "shell-dist" / "js"
    built.mkdir(parents=True)
    (built / "api.js").write_text("BUILT_JS", encoding="utf-8")

    def _client():
        static_dir, static_js_dir = assets.resolve_frontend_static_dirs(str(tmp_path))
        app = FastAPI()
        app.mount("/static/js", StaticFiles(directory=static_js_dir), name="static_js")
        app.mount("/static", StaticFiles(directory=static_dir), name="static")
        return TestClient(app)

    r = _client().get("/static/js/api.js")
    assert r.status_code == 200
    assert r.text == "BUILT_JS", "有转译产物时必须命中产物，而不是源码"

    shutil.rmtree(tmp_path / "frontend" / "shell-dist")
    r = _client().get("/static/js/api.js")
    assert r.status_code == 200
    assert r.text == "SOURCE_JS", "产物缺失时必须回退源码，而不是 404"


def test_require_artifacts_checks_every_sentinel(gate, tmp_path, monkeypatch):
    shell = tmp_path / "shell-dist" / "js"
    static = tmp_path / "static-dist"
    static.mkdir(parents=True)
    (static / "index.html").write_text("vue", encoding="utf-8")
    monkeypatch.setattr(
        gate,
        "ARTIFACT_SENTINELS",
        (
            (shell / "api.js", "legacy shell js"),
            (shell / "browser-check.js", "entry check"),
            (static / "index.html", "vue build"),
        ),
    )
    missing = [p.name for p, _ in gate.missing_artifacts()]
    assert missing == ["api.js", "browser-check.js"], "半套产物（只有 static-dist）必须判缺件"

    shell.mkdir(parents=True)
    (shell / "api.js").write_text("var a=1;", encoding="utf-8")
    (shell / "browser-check.js").write_text("var b=1;", encoding="utf-8")
    assert gate.missing_artifacts() == []


def test_gate_scans_mjs_and_cjs(gate, tmp_path):
    for suffix in (".js", ".mjs", ".cjs"):
        f = tmp_path / f"chunk{suffix}"
        f.write_text("var v = a?.b;", encoding="utf-8")
    found = sorted(p.name for p in gate._iter_js_files(tmp_path))
    assert found == ["chunk.cjs", "chunk.js", "chunk.mjs"]
    assert [t for t, _, _ in gate.scan_source("var v = a?.b;")] == ["?."]


def test_static_js_mount_registered_before_static_mount():
    for name in ("spa.py", "server_common.py"):
        src = (ROOT / "src" / "api" / name).read_text(encoding="utf-8")
        assert "resolve_frontend_static_dirs" in src
        js_mount = src.find('mount("/static/js"')
        static_mount = src.find('mount("/static"')
        assert js_mount != -1, f"{name} 未挂载 /static/js"
        assert js_mount < static_mount, f"{name} 的挂载顺序反了（/static 先注册会吞掉 /static/js）"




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
    pos_watchdog = html.find("BOOT_WATCHDOG_MS = ")
    pos_guard = html.find("__GRAPE_BROWSER_UNSUPPORTED__")
    assert pos_watchdog != -1 and pos_guard > pos_watchdog


def test_browser_check_is_es5_only(gate):
    src = (SHELL / "js" / "browser-check.js").read_text(encoding="utf-8")
    assert gate.scan_source(src) == []
    code = gate.strip_literals(src)
    for banned in ("=>", "`", "?.", "??", "??=", "||=", "&&="):
        assert banned not in code, f"browser-check.js 必须保持 ES5，命中 {banned}"
    assert not re.search(r"\b(let|const|class)\b", code)
    assert "catch { return true; }" in src, "必须探测 ES2019 代表语法（可选 catch 绑定）"
    probes = re.findall(r"new Function\('([^']*)'\)", src)
    assert probes, "能力检测必须用 new Function 探测"
    joined = " ".join(probes)
    for banned in ("?.", "??", "??=", "||=", "&&="):
        assert banned not in joined, f"探测集不得依赖 {banned}"




def test_gate_detects_operators_and_ignores_literals(gate):
    bad = "var a={};var b=a?.c;var c=a ?? 1;var d=0;d ??= 2;d ||= 3;d &&= 4;"
    tokens = {t for t, _, _ in gate.scan_source(bad)}
    assert tokens == {"?.", "??", "??=", "||=", "&&="}

    ok = 'var s="a?.b";var t=/\\d?.\\d/;var u=1?.5:0;/* x?.y */var w=`p?.q`;'
    assert gate.scan_source(ok) == []

    tpl = 'var x = `${a?.b}`;var y = `text ${ {k: c ?? 1}.k } end`;'
    tokens = {t for t, _, _ in gate.scan_source(tpl)}
    assert tokens == {"?.", "??"}, tokens
