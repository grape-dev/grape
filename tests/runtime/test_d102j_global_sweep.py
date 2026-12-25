import re
import pytest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OBS = _REPO_ROOT / "src" / "api" / "frontend" / "app" / "src" / "views" / "ObservabilityView.vue"


@pytest.mark.skip(reason="被测对象随 Vue 迁移下线（本 PR 删除 src/api/static/js/pages/* 与 admin.js）：断言改写到 Vue 源为后续专项，不得以跳过冒充已覆盖")
def test_d102j_observability_urls_derived():
    src = _OBS.read_text(encoding="utf-8")
    hits = [l.strip()[:90] for l in src.split("\n")
            if "gitcode.com/" in l and "_repoWebHost" not in l
            and "http" in l and "//" in l]
    assert not hits, f"observability.js 仍有硬编码站点拼接: {hits}"


def test_d102j_grape_auth_pname_lookup():
    src = (_REPO_ROOT / "src" / "domains" / "mgmt" / "routes" / "grape_auth.py").read_text(encoding="utf-8")
    assert "'gitee': 'Gitee'" in src, "grape_auth p_name 缺 gitee 查表（D102-J 未实施）"


def test_d102j_cache_version_ge_219():
    html = (_REPO_ROOT / "src" / "api" / "frontend" / "shell" / "index.html").read_text(encoding="utf-8")
    m = re.search(r"app\.js\?v=(\d+)", html)
    assert m and int(m.group(1)) >= 219, "app.js 版本未随 observability 改动 bump"
