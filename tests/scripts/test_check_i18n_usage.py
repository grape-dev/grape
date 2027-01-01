import importlib.util
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "check-i18n-usage.py"

spec = importlib.util.spec_from_file_location("check_i18n_usage", _SCRIPT)
assert spec is not None and spec.loader is not None
gate = importlib.util.module_from_spec(spec)
sys.modules["check_i18n_usage"] = gate
spec.loader.exec_module(gate)


_TASKS_PREFIXED = '''
<script>
function t(key, params) {
  const full = 'tasks.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : TASK_DEFAULTS[key] || key
}
function td(key, params) {
  const full = 'issues.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : ISSUE_DEFAULTS[key] || key
}
const TASK_DEFAULTS = {
  page_title: '需求中心',
  fallback_only: '仅默认表',
}
const ISSUE_DEFAULTS = {
  save_failed: '保存失败',
}
const a = t('pipeline.status_failed')
const b = t('fallback_only')
const c = td('save_failed')
const d = td('deploy_url_saved')
</script>
'''


def _write_locales(root: Path):
    for lang, values in (
        ("zh", {"pipeline": {"status_failed": "失败"}, "issues": {"deploy_url_saved": "已保存"}}),
        ("en", {"pipeline": {"status_failed": "Failed"}, "issues": {"deploy_url_saved": "Saved"}}),
    ):
        d = root / lang
        d.mkdir(parents=True, exist_ok=True)
        for mod, payload in values.items():
            (d / f"{mod}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_src(root: Path, body: str = _TASKS_PREFIXED):
    (root / "views").mkdir(parents=True, exist_ok=True)
    (root / "views" / "Sample.vue").write_text(body, encoding="utf-8")


def test_namespace_mismatch_flagged_as_leak(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src)
    _write_locales(locales)

    findings = gate.scan_tree(src, locales)
    keys = {(kind, key) for _path, kind, key in findings}
    assert ("leak", "pipeline.status_failed") in keys


def test_defaults_only_missing_flag_as_fallback(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src)
    _write_locales(locales)

    findings = gate.scan_tree(src, locales)
    kinds = {(kind, key) for _path, kind, key in findings}
    assert ("fallback", "fallback_only") in kinds


def test_correct_namespace_and_keys_not_flagged(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    body = '''
<script>
function t(key) {
  return G.I18N.t(key)
}
const a = t('pipeline.status_failed')
const b = t('issues.deploy_url_saved')
</script>
'''
    _write_src(src, body)
    _write_locales(locales)

    assert gate.scan_tree(src, locales) == []


def test_main_exit_code_reflects_findings(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src)
    _write_locales(locales)

    assert gate.main(["--src-dir", str(src), "--locales-dir", str(locales)]) == 1


def test_repository_is_clean():
    findings = gate.scan_tree(gate.DEFAULT_SRC, gate.DEFAULT_LOCALES)
    assert findings == []


_ARROW_BLOCK = '''
<script>
const t = (key, vars) => {
  const full = 'sandbox.llm.' + key
  const v = G.I18N.t(full, vars)
  return v && v !== full ? v : key
}
const a = t('missing_key')
</script>
'''

_ARROW_EXPR = '''
<script>
const t = key => G.I18N.t('sandbox.llm.' + key)
const a = t('missing_key')
</script>
'''


def test_arrow_wrapper_block_body_flagged(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src, _ARROW_BLOCK)
    _write_locales(locales)

    found = {(kind, key) for _path, kind, key in gate.scan_tree(src, locales)}
    assert ("leak", "missing_key") in found


def test_arrow_wrapper_expression_body_flagged(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src, _ARROW_EXPR)
    _write_locales(locales)

    found = {(kind, key) for _path, kind, key in gate.scan_tree(src, locales)}
    assert ("leak", "missing_key") in found


def test_module_list_derived_from_locale_dir(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    for lang in ("zh", "en"):
        d = locales / lang
        d.mkdir(parents=True, exist_ok=True)
        (d / "beta_apply.json").write_text(
            json.dumps({"form": {"title": "x"}}, ensure_ascii=False), encoding="utf-8")
    _write_src(src, "const a = I18N.t('beta_apply.form.title')\n")

    assert gate.scan_tree(src, locales) == []


# --- 扫描面：目录不当文件读、依赖树不进扫描 ---------------------------------


def test_directory_named_like_a_js_file_does_not_crash(tmp_path):
    """npm 包里 `node_modules/shepherd.js` 是**目录**却以 .js 结尾。

    修复前 rglob('*') 把它当文件 read_text()，IsADirectoryError 直接把门禁崩掉
    （check-all.sh:13 是 `|| exit 1`，整条门禁链在此中止）。
    """
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_locales(locales)
    pkg = src / "node_modules" / "shepherd.js"
    pkg.mkdir(parents=True)
    (pkg / "index.js").write_text("const a = t('nope_key')\n", encoding="utf-8")

    assert gate.scan_tree(src, locales) == []


def test_node_modules_content_is_not_scanned(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_locales(locales)
    dep = src / "node_modules" / "dep"
    dep.mkdir(parents=True)
    (dep / "leak.js").write_text(_TASKS_PREFIXED, encoding="utf-8")

    # 依赖树里的 key 不是本项目的调用点，不应产生 leak/fallback 结论。
    assert gate.scan_tree(src, locales) == []


# --- 多命名空间 translator 不误判 -------------------------------------------


_RAW_TRANSLATOR = '''
<script>
function t(key, params) {
  const v = G.I18N.t(key, params)
  if (v && v !== key) return v
  return key
}
const a = t('role_domain_org')
</script>
'''


def _write_permissions_only(locales: Path):
    for lang, value in (("zh", "组织"), ("en", "Organization")):
        d = locales / lang
        d.mkdir(parents=True, exist_ok=True)
        (d / "permissions.json").write_text(
            json.dumps({"role_domain_org": value}, ensure_ascii=False), encoding="utf-8")


def test_multi_namespace_raw_translator_not_flagged(tmp_path):
    """createTranslator 式直通：前缀由数组变量给出，词条只在某个模块里存在。

    修复前这类调用一律被算成「词条缺失」（permissions/helpers.js 上挂了 7 条误报）。
    """
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src, _RAW_TRANSLATOR)
    _write_permissions_only(locales)

    assert gate.scan_tree(src, locales) == []


def test_raw_translator_still_flags_key_missing_everywhere(tmp_path):
    src = tmp_path / "src"
    locales = tmp_path / "locales"
    _write_src(src, _RAW_TRANSLATOR.replace("role_domain_org", "nope_key"))
    _write_permissions_only(locales)

    found = {(kind, key) for _path, kind, key in gate.scan_tree(src, locales)}
    assert ("leak", "nope_key") in found
