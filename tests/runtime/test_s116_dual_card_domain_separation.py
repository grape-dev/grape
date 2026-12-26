import ast
import re
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_SRC = _TEST_DIR.parent / "src"
_DOCS = _TEST_DIR.parent / "docs"

_REPO_DOMAIN_TOKENS = ("src.domains.runtime.vcs", "platform_card", "TokenResolver", "repo_credential")


def _function_body(source: str, func_name: str) -> str:
    m = re.search(rf"^def {func_name}\b", source, re.M)
    assert m, f"function {func_name} not found"
    nxt = re.search(r"^def |^class ", source[m.end():], re.M)
    end = m.end() + nxt.start() if nxt else len(source)
    return source[m.start():end]


def test_uc21_login_chain_zero_repo_domain_refs():
    ga = (_SRC / "api" / "routes" / "grape_auth.py").read_text(encoding="utf-8")
    offenders = {}
    for fn in ("oauth_callback", "_validate_channel_callback",
               "_handle_oauth_login", "_handle_oauth_bind", "_handle_oauth_delete"):
        body = _function_body(ga, fn)
        hits = [tok for tok in _REPO_DOMAIN_TOKENS if tok in body]
        if hits:
            offenders[fn] = hits
    assert not offenders, (
        "登录链路函数体出现仓库域引用（领域分离被破坏）: "
        f"{offenders}——登录凭据与仓库凭据语义禁止合并（挂账#5 gate）"
    )


def test_uc21_providers_repo_ref_single_funnel():
    pr = (_SRC / "domains" / "mgmt" / "auth" / "providers.py").read_text(encoding="utf-8")
    tree = ast.parse(pr)
    fns_with_refs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            has_ref = False
            for sub in ast.walk(node):
                if isinstance(sub, ast.ImportFrom) and (sub.module or "").startswith("src.domains.runtime.vcs"):
                    has_ref = True
                elif isinstance(sub, ast.Import) and any(
                        a.name.startswith("src.domains.runtime.vcs") for a in sub.names):
                    has_ref = True
                elif isinstance(sub, (ast.Name, ast.Attribute)):
                    tok = getattr(sub, "id", None) or getattr(sub, "attr", None) or ""
                    if "platform_card" in tok:
                        has_ref = True
            if has_ref:
                fns_with_refs.add(node.name)
    assert fns_with_refs == {"_channel_emails_endpoint"}, (
        f"providers.py 仓库域引用超出唯一收敛点: {sorted(fns_with_refs)} "
        "（登录域→仓库域新依赖需独立方案文档评审，禁止单点顺手合并）"
    )


def test_uc21_external_identities_no_vcs_columns():
    ds = (_SRC / "api" / "db_setup.py").read_text(encoding="utf-8")
    m = re.search(r"CREATE TABLE IF NOT EXISTS external_identities.*?\)", ds, re.S)
    assert m, "external_identities DDL not found"
    ddl = m.group(0)
    vcs_cols = [c for c in ("gitcode_user", "github_user", "repo_key",
                            "webhook_secret", "bot_token") if re.search(rf"\b{c}\b", ddl)]
    assert not vcs_cols, f"external_identities 混入 VCS 列: {vcs_cols}"


def test_uc21_no_unify_card_wording():
    offenders = []
    pat = re.compile(r"两套卡体系统一|卡体系统一")
    quotable = ("方向偏差", "旧口径", "原措辞", "非\"统一\"", "非“统一”")
    for md in sorted(_DOCS.rglob("*.md")):
        for i, line in enumerate(md.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if pat.search(line) and not any(q in line for q in quotable):
                offenders.append(f"{md.relative_to(_DOCS)}:{i}")
    assert not offenders, (
        f"文档残留'卡体系统一'目标表述（引用性提及需带修正语境词）: {offenders}"
    )
