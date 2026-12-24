
import ast
import pathlib

import pytest

REPOS_PY = pathlib.Path(__file__).resolve().parents[2] / "src" / "domains" / "mgmt" / "routes" / "repos.py"


def _platform_names() -> set:
    names = {"github", "gitcode", "gitee", "gitlab", "gitea", "github_web", "gitee_v5"}
    try:
        from src.domains.runtime.vcs.platform_card import list_vcs_platforms, get_platform_card

        for key in (list_vcs_platforms() or []):
            names.add(str(key))
            card = get_platform_card(str(key))
            for attr in ("name", "webhook_dialect", "host"):
                val = getattr(card, attr, "") or ""
                if isinstance(val, str) and val:
                    names.add(val)
    except Exception:
        pass
    return names


def _provider_like(node) -> bool:
    if isinstance(node, ast.Name):
        return "provider" in node.id.lower()
    if isinstance(node, ast.Attribute):
        if "provider" in node.attr.lower():
            return True
        base = node.value
        return isinstance(base, ast.Name) and "provider" in base.id.lower()
    return False


def _str_const(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _offending_comparisons(tree, platforms: set) -> list:
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left] + list(node.comparators)
            for left, right in zip(operands, operands[1:]):
                lit = _str_const(right) if _provider_like(left) else (_str_const(left) if _provider_like(right) else None)
                if lit in platforms:
                    bad.append((node.lineno, lit))
        elif isinstance(node, (ast.If, ast.IfExp)):
            test = node.test
            if isinstance(test, ast.Compare) and any(_provider_like(o) for o in [test.left, *(test.comparators or [])]):
                for comp in test.comparators:
                    if isinstance(comp, (ast.Tuple, ast.List, ast.Set)):
                        for elt in comp.elts:
                            lit = _str_const(elt)
                            if lit in platforms:
                                bad.append((test.lineno, lit))
    return bad


def test_repos_has_no_platform_name_branch():
    assert REPOS_PY.is_file(), f"repos.py 不存在: {REPOS_PY}"
    tree = ast.parse(REPOS_PY.read_text())
    bad = _offending_comparisons(tree, _platform_names())
    assert not bad, (
        "repos.py 仍存在按平台名分派的分支（应改为平台卡字段 / webhook_dialect 分派）：\n"
        + "\n".join(f"  第 {ln} 行: provider == {lit!r}" for ln, lit in bad)
    )


def test_repos_keeps_dialect_dispatch():
    tree = ast.parse(REPOS_PY.read_text())
    dialect_cmps = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for left, right in zip([node.left] + list(node.comparators), list(node.comparators)):
                if _str_const(right) in ("github_web", "gitee_v5"):
                    dialect_cmps.append((node.lineno, _str_const(right)))
    assert dialect_cmps, "repos.py 丢失 webhook_dialect 分派（托管主流程应至少按方言分一次）"


@pytest.mark.parametrize("path", [
    "src/domains/mgmt/user/repo_manager.py",
])
def test_repo_manager_platform_literals_are_registry_only(path):
    root = pathlib.Path(__file__).resolve().parents[2]
    tree = ast.parse((root / path).read_text())
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.IfExp)):
            test = node.test
            if isinstance(test, ast.Compare):
                for left, right in zip([test.left] + list(test.comparators), list(test.comparators)):
                    if _provider_like(left) and _str_const(right) in _platform_names():
                        bad.append((test.lineno, _str_const(right)))
    assert not bad, (
        f"{path} 用平台名做了 if 分支（应改登记表/方言表）：\n"
        + "\n".join(f"  第 {ln} 行: {lit!r}" for ln, lit in bad)
    )


_PROVIDER_ARG_FUNCS = frozenset({
    "with_oauth_token", "to_repo_key", "create_provider",
    "get_hosting_provider_config", "resolve_bot_username",
    "get_global_bot_token_for", "get_user_token_for",
})


def test_no_platform_literal_as_provider_argument():
    tree = ast.parse(REPOS_PY.read_text())
    platforms = _platform_names()
    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
        if name not in _PROVIDER_ARG_FUNCS:
            continue
        for arg in node.args[1:2]:
            if _str_const(arg) in platforms:
                bad.append((node.lineno, f"{name}(...)", _str_const(arg)))
        for kw in (node.keywords or []):
            if kw.arg == "provider" and _str_const(kw.value) in platforms:
                bad.append((node.lineno, f"{name}(provider=)", _str_const(kw.value)))
    assert not bad, (
        "repos.py 在平台选择点写死了平台名（应传 provider 变量 / 走方言派生）：\n"
        + "\n".join(f"  第 {ln} 行: {fn} {lit!r}" for ln, fn, lit in bad)
    )
