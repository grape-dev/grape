"""Issue #5404 产物级守卫与 release_pack 出包断言的红/绿用例。

事故形态：线上壳页 index.html 的 onclick="app.toggleRepoPicker(event)" 与
/static/js/app.js 产物错配（app.js 无该函数，四台主控一致）。源码两文件均含
符号（#5269 成对引入），错在「只发 html、未重建 app.js」的产物——所以守卫
必须对着实际下发的 js（shell-dist/js 构建产物优先，缺哨兵回退源码 shell/js，
与 src/api/frontend_assets.resolve_frontend_static_dirs 同口径）做符号对照，
并在产物在场时校验壳页 cacheVer 与 app.js?v= 同批次（build-stamp.json）。

用例组：
  T1 负例（红向）：tmp 树 html 引用 app.foo、app.js 导出表无 foo → collect_missing 报 foo；
  T2 正例：成对树 → 空缺失集合；
  T3 产物优先：shell-dist/js 存在哨兵时以产物为准（产物缺符号即使源码有也要红）；
  T4 出包断言接线：release_pack.collect_inline_handler_missing 复用同一解析源，
     且 pack_backend 在缺失符号树上 [FATAL] + SystemExit(1)；
  T5 当前树全量对照：collect_missing(REPO) 为空（存量无缺失才允许合入守卫）；
  T6 app.js 缺件 fail-closed：哨兵在场但 app.js 缺失（半套产物）、源码回退
     亦缺 app.js，均判非空（不再静默跳过符号对照）；
  T7 单独覆盖 html 被拒绝：产物在场时 html 的 app.js?v= / cacheVer 与
     build-stamp.json 不同批次 → 判非空；
  T8 build-stamp.json 缺件 fail-closed：产物在场却无同批次标记 → 判非空；
  T9 壳页 html 缺件 fail-closed：无法执行对照时不得返回空；
  T10 出包断言 app.js 缺件分支：[FATAL] + SystemExit(1)；
  T11 单引号 / 无括号的 app.X 引用同样纳入对照。
"""
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

APP_JS_TMPL = """function nav() {{}}
  function foo() {{}}
  return {{nav{exports}}};
}}
window.app = app;
"""

INDEX_HTML_TMPL = (
    "<html><head>"
    "<script>window.__I18N_CACHE_VER__='{cache}';</script>"
    '<script src="/static/js/app.js?v={ver}" defer></script>'
    "</head><body>"
    '<button id="repoPickerBtn" onclick="app.{sym}(event)"></button>'
    "</body></html>"
)


def _make_tree(root: Path, *, dist_exports: str | None = None, src_exports: str | None = None,
               inline_sym: str = "foo", ver: str = "353", cache: str = "165"):
    """构造最小 frontend 树。

    - src/api/frontend/shell/index.html 引用 app.<inline_sym>、app.js?v=<ver>、cacheVer=<cache>；
    - src/api/frontend/shell/js/app.js 导出表 = src_exports（如 ', foo'）；
    - dist_exports 非空时另建 shell-dist/js/{api.js,app.js,build-stamp.json}
      （哨兵 api.js 在场，运行期 resolver 会优先挂它）。
    """
    shell = root / "src" / "api" / "frontend" / "shell"
    (shell / "js").mkdir(parents=True)
    (shell / "index.html").write_text(
        INDEX_HTML_TMPL.format(sym=inline_sym, ver=ver, cache=cache), encoding="utf-8")
    (shell / "js" / "app.js").write_text(
        APP_JS_TMPL.format(exports=src_exports if src_exports is not None else ", foo"),
        encoding="utf-8")
    if dist_exports is not None:
        dist = root / "src" / "api" / "frontend" / "shell-dist" / "js"
        dist.mkdir(parents=True)
        (dist / "api.js").write_text("sentinel", encoding="utf-8")
        (dist / "app.js").write_text(APP_JS_TMPL.format(exports=dist_exports), encoding="utf-8")
        (dist / "build-stamp.json").write_text(
            '{"app_js_version": "353", "i18n_cache_ver": "165"}', encoding="utf-8")
    return root


def _load_guard():
    from scripts import check_shell_inline_handlers as guard
    return guard


def test_t1_missing_symbol_reported(tmp_path):
    guard = _load_guard()
    root = _make_tree(tmp_path, src_exports="", inline_sym="foo")
    missing = guard.collect_missing(root)
    assert missing == ["index.html:foo"], f"应报出缺失符号 foo，实际: {missing}"


def test_t2_paired_tree_clean(tmp_path):
    guard = _load_guard()
    root = _make_tree(tmp_path)
    assert guard.collect_missing(root) == []


def test_t3_artifact_takes_priority_over_source(tmp_path):
    """产物哨兵在场时以 shell-dist/js 为准（这正是 #5404 的事故面：源码成对、产物错配）。"""
    guard = _load_guard()
    root = _make_tree(tmp_path, dist_exports="", src_exports=", foo")
    assert guard.collect_missing(root) == ["index.html:foo"]
    root2 = _make_tree(tmp_path / "t3b", dist_exports=", foo", src_exports="")
    assert guard.collect_missing(root2) == []


def _add_pack_prereqs(root: Path):
    """补齐 pack_backend 在符号断言之前要求的产物/目录（packaging、static-dist）。"""
    pkg = root / "packaging" / "legacy-entry-src" / "runtime"
    pkg.mkdir(parents=True)
    for name in ("__init__.py", "agent.py", "cloud_worker.py"):
        (pkg / name).write_text("", encoding="utf-8")
    dist = root / "src" / "api" / "frontend" / "static-dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")


def test_t4_release_pack_blocks_on_missing_symbol(tmp_path, monkeypatch, capsys):
    """出包断言接线：单一解析源上报缺失，且 pack_backend 走 [FATAL] + SystemExit(1)。"""
    from scripts import release_pack
    root = _make_tree(tmp_path, dist_exports="", src_exports="", inline_sym="foo")
    assert hasattr(release_pack, "collect_inline_handler_missing"), (
        "release_pack 必须复用守卫的单一解析源（collect_inline_handler_missing）")
    assert release_pack.collect_inline_handler_missing(str(root)) == ["index.html:foo"]

    _add_pack_prereqs(root)
    monkeypatch.setattr(release_pack, "ROOT", str(root))
    monkeypatch.setattr(release_pack, "OUT_DIR", str(tmp_path / "out"))
    with pytest.raises(SystemExit) as exc:
        release_pack.pack_backend("test-ts")
    assert exc.value.code == 1, "缺失符号树必须阻断出包（[FATAL] + exit 1）"
    assert "[FATAL]" in capsys.readouterr().out


def test_t5_current_tree_clean():
    """存量全量对照：当前树必须零缺失，否则守卫合入即常红。"""
    guard = _load_guard()
    missing = guard.collect_missing(REPO)
    assert missing == [], "当前树存在 onclick app.* 未在 app.js 导出表的符号: " + ", ".join(missing)


def test_t6_artifact_app_js_missing_fails_closed(tmp_path):
    """哨兵 api.js 在场但 app.js 缺件（半套产物）→ fail-closed，不得返回 []。"""
    guard = _load_guard()
    root = _make_tree(tmp_path, dist_exports="")
    (root / "src" / "api" / "frontend" / "shell-dist" / "js" / "app.js").unlink()
    missing = guard.collect_missing(root)
    assert missing, "哨兵在场而 app.js 缺件必须 fail-closed（原实现返回 [] 属 fail-open）"
    assert "app.js 缺件" in missing[0]


def test_t6b_source_app_js_missing_fails_closed(tmp_path):
    """源码回退口径下 app.js 缺件同样 fail-closed。"""
    guard = _load_guard()
    root = _make_tree(tmp_path)
    (root / "src" / "api" / "frontend" / "shell" / "js" / "app.js").unlink()
    missing = guard.collect_missing(root)
    assert missing and "app.js 缺件" in missing[0]


def test_t7_html_only_overwrite_rejected(tmp_path):
    """单独覆盖 html（cacheVer / app.js?v= 与构建产物不同批次）→ 判非空拒绝发布。"""
    guard = _load_guard()
    root = _make_tree(tmp_path, dist_exports=", foo")
    (root / "src" / "api" / "frontend" / "shell" / "index.html").write_text(
        INDEX_HTML_TMPL.format(sym="foo", ver="354", cache="166"), encoding="utf-8")
    missing = guard.collect_missing(root)
    assert len(missing) == 2, f"应同时报 app.js?v= 与 cacheVer 不同批次，实际: {missing}"
    assert any("app.js?v=354" in item for item in missing)
    assert any("cacheVer=166" in item for item in missing)


def test_t8_build_stamp_missing_fails_closed(tmp_path):
    """产物在场却缺 build-stamp.json → 同批次校验无法执行，不得静默通过。"""
    guard = _load_guard()
    root = _make_tree(tmp_path, dist_exports=", foo")
    (root / "src" / "api" / "frontend" / "shell-dist" / "js" / "build-stamp.json").unlink()
    missing = guard.collect_missing(root)
    assert missing and "build-stamp.json" in missing[0]


def test_t9_shell_html_missing_fails_closed(tmp_path):
    """壳页 html 缺件 → 无法执行对照，不得返回空缺失集合。"""
    guard = _load_guard()
    (tmp_path / "src" / "api" / "frontend" / "shell").mkdir(parents=True)
    missing = guard.collect_missing(tmp_path)
    assert missing and "html 缺件" in missing[0]


def test_t10_release_pack_app_js_missing_fatal(tmp_path, monkeypatch, capsys):
    """出包断言 app.js 缺件分支：走 [FATAL] 文案 + SystemExit(1)。"""
    from scripts import release_pack
    root = _make_tree(tmp_path, dist_exports=", foo")
    _add_pack_prereqs(root)
    (root / "src" / "api" / "frontend" / "shell-dist" / "js" / "app.js").unlink()
    monkeypatch.setattr(release_pack, "ROOT", str(root))
    monkeypatch.setattr(release_pack, "OUT_DIR", str(tmp_path / "out"))
    with pytest.raises(SystemExit) as exc:
        release_pack.pack_backend("test-ts")
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "[FATAL] 缺少 legacy shell js 转译产物" in out and "app.js" in out


def test_t11_single_quote_and_parenless_refs_detected(tmp_path):
    """单引号 attribute 与无括号的 app.X 引用同样纳入符号对照。"""
    guard = _load_guard()
    root = _make_tree(tmp_path, src_exports="")
    (root / "src" / "api" / "frontend" / "shell" / "index.html").write_text(
        "<button onclick='app.foo()'></button><div onchange=\"app.bar\"></div>",
        encoding="utf-8")
    missing = guard.collect_missing(root)
    assert "index.html:foo" in missing and "index.html:bar" in missing