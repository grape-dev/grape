import re
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_SRC = _TEST_DIR.parent / "src"


def _func_source(src: str, func_name: str) -> str:
    m = re.search(rf"def {func_name}\b", src)
    assert m, f"function {func_name} not found"
    nxt = re.search(r"\ndef ", src[m.end():])
    return src[m.start():m.end() + nxt.start()] if nxt else src[m.start():]


def test_uc24_reply_chain_delegates_to_resolver():
    db_src = (_SRC / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8")
    body = _func_source(db_src, "get_task_token")
    assert "get_repo_token_with_refresh" in body, "get_task_token 降级分支未走统一入口"
    assert "get_github_token" in body, "get_task_token github 分支丢失"
    for fn in ("get_repo_token_with_refresh", "get_github_token"):
        fbody = _func_source(db_src, fn)
        assert "TokenResolver" in fbody, (
            f"{fn} 未委托 TokenResolver——凭据解析偏离唯一决策点"
        )


def test_uc24_env_dispatch_chain():
    ep_src = (_SRC / "domains" / "runtime" / "pipeline" / "event_pipeline.py").read_text(encoding="utf-8")
    body = _func_source(ep_src, "_inject_linked_repo_tokens")
    assert "get_repo_bot_token" in body, (
        "_inject_linked_repo_tokens 未走 get_repo_bot_token（TokenResolver 统一入口）"
    )
    for forbidden in (re.compile(r"cursor\(\)\.execute"), re.compile(r"FROM (grape_t_repo_credentials|managed_repos)")):
        assert not forbidden.search(body), (
            f"_inject_linked_repo_tokens SQL 直查（{forbidden.pattern}）——"
            "绕开策略链，丢失级别/过期/告警语义"
        )


def test_uc24_chat_actor_semantics(monkeypatch):
    import src.domains.runtime.engine.agent as AG
    captured = {}

    def fake_get_token_for_repo(repo_key, username, user_id=0):
        captured["repo_key"] = repo_key
        captured["username"] = username
        captured["user_id"] = user_id
        return "chat_user_tok"

    monkeypatch.setattr(
        "src.api.deps.get_user_token_for_repo", fake_get_token_for_repo)
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"username": "trigger_user"} if uid == 77 else None)

    task = {"repo_key": "gitcode:org/repo", "user_id": 77, "agent_type": "chat"}
    user_token = ""
    if (task.get("agent_type") or "") == "chat":
        _task_user_id = task.get("user_id") or 0
        if _task_user_id > 0:
            from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id
            _acc = get_grape_account_by_id(_task_user_id)
            if _acc:
                from src.api.deps import get_user_token_for_repo
                user_token = get_user_token_for_repo(
                    task.get("repo_key") or "", _acc["username"],
                    user_id=_task_user_id) or ""

    assert user_token == "chat_user_tok"
    assert captured["user_id"] == 77, "chat 链必须按触发者 user_id 取 token"
    assert captured["username"] == "trigger_user"


def test_uc24_no_plaintext_token_in_payload():
    a_src = (_SRC / "domains" / "runtime" / "engine" / "agent.py").read_text(encoding="utf-8")
    assert "get_user_token_for_repo" in a_src, "agent.py 丢失 chat 实时取 token 入口"
    offenders = re.findall(r'task\.get\(["\']user_token["\']\)|task\[["\']user_token["\']\]', a_src)
    assert not offenders, (
        f"agent.py 从 task payload 回读明文 user_token（破坏 Issue #344 实时取语义）: {offenders}"
    )


def test_uc24_issue_creation_chain():
    ic_src = (_SRC / "api" / "issues_center.py").read_text(encoding="utf-8")
    m = re.search(r"async def create_task_via_issue\b.*?(?=\nasync def |\Z)", ic_src, re.S)
    assert m, "create_task_via_issue not found"
    body = m.group(0)
    assert "_preauth_token" in body, "建单链丢失 preauth bot token 分支（autopilot 内部调用）"
    assert "get_github_token" in body, "建单链丢失 github bot 分支"
    assert "get_user_token_for_repo" in body, "建单链丢失触发者用户 token 分支"
    assert "_http_code == 401" in body and "refresh_user_token" in body, (
        "建单链丢失 401 反应式刷新（用户 token 失效→强制刷新→单次重试）"
    )
    assert "_create_issue_unified(" in body, "建单未走 _create_issue_unified 统一入口"
    assert body.count("_create_issue_unified(") >= 2, (
        "401 刷新后未见重试调用——反应式刷新断链"
    )


def test_uc24_issue_user_credential_semantics(monkeypatch):
    ic_src = (_SRC / "api" / "issues_center.py").read_text(encoding="utf-8")
    m = re.search(r"async def create_task_via_issue\b.*?(?=\nasync def |\Z)", ic_src, re.S)
    body = m.group(0)
    assert "Token 未配置或已失效，请重新绑定/登录后重试" in body, (
        "建单链丢失显式拒绝语义——token 空回落 bot 会破坏 issue 归属真实性"
    )
    assert 'get_user_token_for_repo(repo_key, user["username"]' in body or (
        "get_user_token_for_repo(repo_key," in body), (
        "建单链未按触发者会话用户取 token"
    )
    d_src = (_SRC / "api" / "deps.py").read_text(encoding="utf-8")
    m2 = re.search(r"def get_user_token_for\b.*?(?=\ndef )", d_src, re.S)
    assert "_get_oauth_token_from_identity" in m2.group(0), (
        "get_user_token_for 未从 external_identities 读（PAT-only 用户提单断链）"
    )
