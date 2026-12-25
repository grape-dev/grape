import re
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_SRC = _TEST_DIR.parent / "src"


def _func_source(src: str, func_name: str) -> str:
    m = re.search(rf"def {func_name}\b", src)
    assert m, f"function {func_name} not found"
    nxt = re.search(r"\ndef ", src[m.end():])
    return src[m.start():m.end() + nxt.start()] if nxt else src[m.start()]


def test_uc25_pat_writes_identity_domain():
    s_src = (_SRC / "api" / "routes" / "settings.py").read_text(encoding="utf-8")
    m = re.search(r'if "github_token" in explicit:.*?(?=\n    if "|\n    for _provider)', s_src, re.S)
    assert m, "github_token 专用字段段 not found"
    body = m.group(0)
    assert "update_external_identity_tokens(" in body and "create_external_identity(" in body, (
        "github PAT 写入链丢失 external_identities 载体（更新/新建两分支）"
    )
    assert "github_pat" in body and '"token": _gh_tok' in body, (
        "github PAT 值未写入凭据域 github_pat（D105k：PAT 权威存储=凭据域）"
    )
    assert 'access_token=""' in body, (
        "ei.access_token 必须置空（OAuth 独占，清 PAT 残留）"
    )
    d_src = (_SRC / "api" / "deps.py").read_text(encoding="utf-8")
    read_body = _func_source(d_src, "_get_oauth_token_from_identity")
    assert "external_identities" in read_body and "status IN (1, 4)" in read_body, (
        "_get_oauth_token_from_identity 读取链漂移"
    )


def test_uc25_pat_refresh_exempt():
    d_src = (_SRC / "api" / "deps.py").read_text(encoding="utf-8")
    body = _func_source(d_src, "get_user_token_for")
    idx_exempt = body.find("_has_refresh_token")
    idx_refresh = body.find("_try_refresh_user_token")
    assert 0 <= idx_exempt < idx_refresh, (
        "刷新豁免分支必须先于刷新调用（PAT 无 refresh_token 不刷新，R2 语义）"
    )
    g_src = (_SRC / "domains" / "mgmt" / "auth" / "grape_account_db.py").read_text(encoding="utf-8")
    h_body = _func_source(g_src, "_has_refresh_token")
    assert "refresh_token FROM external_identities" in h_body, (
        "_has_refresh_token 数据源漂移（应基于 external_identities.refresh_token）"
    )


def test_uc25_github_issue_creation_uses_repo_bot():
    ic_src = (_SRC / "api" / "issues_center.py").read_text(encoding="utf-8")
    body = _func_source(ic_src, "create_task_via_issue")
    m = re.search(r"elif _is_github:.*?(?=\n    else:)", body, re.S)
    assert m, "github 分支 not found"
    gh_body = m.group(0)
    assert "get_github_token" in gh_body, "github 分支丢失仓库 bot 链"
    assert "get_user_token_for_repo" in gh_body, (
        "github 建单分支缺用户 token 回落——D107-D（bot 缺席时建单 400/502，"
        "实弹验证要求对齐 gitcode/gitee 回落链）"
    )
    assert gh_body.index("api_token = get_github_token") < gh_body.index(
        "api_token = get_user_token_for_repo"), (
        "回落顺序倒置：必须仓库 bot 优先、用户 token 仅在 bot 缺席时兜底"
    )


def test_uc25_github_401_msg_asymmetry_registered():
    te_src = (_SRC / "domains" / "runtime" / "vcs" / "token_error.py").read_text(encoding="utf-8")
    assert "BOT_TOKEN_INVALID_MSG" in te_src and "GITCODE_USER_TOKEN_INVALID_MSG" in te_src, (
        "token_error.py 两套文案常量丢失"
    )
    ic_src = (_SRC / "api" / "issues_center.py").read_text(encoding="utf-8")
    assert "GITCODE_USER_TOKEN_INVALID_MSG" in ic_src, (
        "gitcode 用户 401 文案引用丢失"
    )
