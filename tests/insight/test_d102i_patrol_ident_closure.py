import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PATROL = _REPO_ROOT / "src" / "api" / "patrol.py"


def test_d102i_patrol_import_present():
    src = _PATROL.read_text(encoding="utf-8")
    if "_native_issue_number" not in src:
        return
    tree = ast.parse(src)
    imported = any(
        isinstance(n, ast.ImportFrom) and n.module == "src.domains.runtime.vcs.api_client"
        and any(a.name == "_native_issue_number" for a in n.names)
        for n in ast.walk(tree))
    assert imported, "patrol.py 使用 _native_issue_number 但未 import（S75 漏网回潮）"


def test_d102i_patrol_module_imports():
    import src.api.patrol


def test_d102i_cache_version_bumped():
    html = (_REPO_ROOT / "src" / "api" / "frontend" / "shell" / "index.html").read_text(encoding="utf-8")
    import re
    m = re.search(r"app\.js\?v=(\d+)", html)
    assert m, "index.html 缺 app.js 版本参数"
    assert int(m.group(1)) >= 218, f"app.js 版本号 {m.group(1)} < 218（D102-F 链接修复未对用户生效的缓存形态）"
