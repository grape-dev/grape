import pathlib
import re

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"

PLATFORM_HELPERS = (
    "host_for_repo_key",
    "display_name_for_repo_key",
    "get_platform_card",
    "list_vcs_platforms",
)


def _files():
    return [p for p in SRC.rglob("*.py") if "__pycache__" not in str(p)]


def _bound(src: str, name: str) -> bool:
    pats = (
        rf"^\s*from\s+\S+\s+import\s+[^\n]*\b{name}\b",
        rf"^\s*import\s+[^\n]*\b{name}\b",
        rf"^\s*def\s+{name}\s*\(",
        rf"^\s*{name}\s*=",
        rf"\b{name}\s*,",
    )
    return any(re.search(p, src, re.M) for p in pats)


def test_platform_helpers_are_bound_where_called():
    missing = []
    for path in _files():
        src = path.read_text(encoding="utf-8", errors="ignore")
        for name in PLATFORM_HELPERS:
            if not re.search(rf"\b{name}\s*\(", src):
                continue
            if re.search(rf"^\s*def\s+{name}\s*\(", src, re.M):
                continue
            if not _bound(src, name):
                missing.append(f"{path.relative_to(SRC.parent)}: 调用 {name}() 但无 import/绑定")
    assert not missing, "平台卡 helper 未绑定即调用（运行时 NameError → 500）：\n" + "\n".join(missing)


def test_issue_url_strips_provider_prefix():
    text = (SRC / "domains/runtime/routes/issues.py").read_text(encoding="utf-8")
    assert "split_owner_repo(repo_key)" in text, "issue_url 仍直接拼 repo_key（会拼出 gitee:owner/repo）"
    assert "/{repo_key}/issues/" not in text, "issue_url 仍在用带前缀 repo_key"
