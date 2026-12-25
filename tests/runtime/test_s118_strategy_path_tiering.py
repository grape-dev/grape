import ast
import re
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parents[1]
_SRC = _REPO_ROOT / "src" / "kernel"


def _class_source(module_path: Path, class_name: str) -> str:
    src = module_path.read_text(encoding="utf-8") if hasattr(module_path, "read_text") else str(module_path)
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            lines = src.split("\n")
            return "\n".join(lines[node.lineno - 1:node.end_lineno])
    raise AssertionError(f"class {class_name} not found in {module_path}")


def _method_source(cls_src: str, method_name: str) -> str:
    m = re.search(rf"def {method_name}\b", cls_src)
    assert m, f"method {method_name} not found"
    nxt = re.search(r"\n    def |\n    @", cls_src[m.end():])
    end = m.end() + nxt.start() if nxt else len(cls_src)
    return cls_src[m.start():end]


def test_uc22_strategy_path_tiering():
    tr_src = (_SRC / "token_resolver.py").read_text(encoding="utf-8")
    repo_bot = _method_source(_class_source(tr_src, "RepoBotToken"), "_fetch")
    global_bot = _method_source(_class_source(tr_src, "GlobalBotToken"), "_fetch")
    user_token = _method_source(_class_source(tr_src, "UserToken"), "_fetch")
    assert "_is_path_b" in repo_bot, "RepoBotToken._fetch 丢失路径 B 跳过分支"
    assert "_is_path_b" in global_bot, "GlobalBotToken._fetch 丢失路径 B 跳过分支"
    assert "host_user_id == 0" in user_token or "host_user_id==0" in user_token \
        or 'str(host_user_id or "") in ("", "0")' in user_token, (
        "UserToken._fetch 丢失路径 A 短路（host_user_id 为 0/空返回空；"
        "D105b 起 int 比较已改字符串哨兵 in (\"\", \"0\")——uuid str user_id 下"
        "int 比较恒 False）——路径 A 走用户 token = 机器身份语义被破坏"
    )


def test_uc22_global_bot_missing_warns():
    cls_src = _class_source((_SRC / "token_resolver.py").read_text(encoding="utf-8"),
                           "GlobalBotToken")
    fetch = _method_source(cls_src, "_fetch")
    assert "if not token" in fetch, "GlobalBotToken._fetch 缺空值分支"
    assert "_warn_missing(" in fetch, "GlobalBotToken._fetch 空值未接告警（静默返回空串）"
    warn = _method_source(cls_src, "_warn_missing")
    assert "log.warning" in warn, "_warn_missing 未以 WARNING 级别告警（D91 观测点丢失）"
    assert "global bot token missing" in warn, "告警文案丢失可检索锚点（告警查询/巡检依赖）"


def test_uc22_path_tiering_behavior(tmp_path, monkeypatch, caplog):
    import logging
    from src.kernel import token_resolver as TR

    provider = TR._vcs_provider.create_provider_from_repo_key("gitcode:org/repo")

    monkeypatch.setattr("src.domains.mgmt.user.db.get_host_user_id", lambda rk: 0)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_repo_credential_value", lambda rk, ct: "")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_global_bot_token_for", lambda p: "")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_meta_value", lambda k: "")

    resolver = TR.TokenResolver(provider)

    TR.reset_global_bot_missing_dedupe()

    with caplog.at_level(logging.WARNING):
        result = resolver.resolve("gitcode:org/repo")
    assert result.token == "", "路径 A GlobalBot 缺失应返回空（不降级到用户 token）"
    assert any("global bot token missing" in m for m in caplog.messages), (
        f"GlobalBot 缺失未告警——配置错误不可见（捕获到: {caplog.messages[:3]}）"
    )

    monkeypatch.setattr("src.domains.mgmt.user.db.get_host_user_id", lambda rk: 42)
    monkeypatch.setattr(
        "src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
        lambda uid: {"username": "host_user"} if uid == 42 else None)
    monkeypatch.setattr(
        type(provider), "fetch_user_token",
        lambda self, username, user_id: f"{username}_oauth_token")

    result_b = resolver.resolve("gitcode:org/repo-b")
    assert result_b.token == "host_user_oauth_token", (
        f"路径 B 应归属者 User token 胜出，实际 token={result_b.token!r} level={result_b.level}"
    )
    assert result_b.level == "user", f"路径 B 胜出级别应为 user，实际 {result_b.level}"


def test_uc22_add_managed_repo_single_write():
    db_src = (_REPO_ROOT / "src" / "domains" / "mgmt" / "user" / "db.py").read_text(encoding="utf-8")
    m = re.search(r"def add_managed_repo\b", db_src)
    assert m, "add_managed_repo not found"
    nxt = re.search(r"\ndef ", db_src[m.end():])
    body = db_src[m.start():m.end() + nxt.start()] if nxt else db_src[m.start():]
    offenders = [col for col in ("bot_gitcode_token=", "bot_github_token=",
                                 "gitcode_webhook_token=", "github_webhook_token=")
                 if col in body and "UPDATE managed_repos" in body]
    assert not offenders, (
        f"add_managed_repo 出现 managed_repos 凭据列写回（破坏 S82 单写权威）: {offenders}"
    )
    assert "grape_t_repo_credentials" in body, "add_managed_repo 丢失 grape_t_repo_credentials 单写"
