import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import inspect



def test_d101s_1_strategy_chain_three_levels():
    from src.kernel.token_resolver import ExplicitRepoBotToken, GlobalBotToken, RepoBotToken, TokenResolver, UserToken
    from src.domains.mgmt.vcs import create_provider
    resolver = TokenResolver(create_provider("gitcode"))
    levels = [type(s).__name__ for s in resolver.strategies]
    assert levels == ["ExplicitRepoBotToken", "RepoBotToken", "GlobalBotToken", "UserToken"], \
        f"策略链不是目标态（显式 rc 行 + 三级）: {levels}"
    src = inspect.getsource(type(resolver))
    assert "1 session 专属" not in src, "链序注释仍声明四级（T1 未完成）"



def test_d101s_2_class_removed():
    import src.kernel.token_resolver as tr
    assert not hasattr(tr, "DevopsAgentSessionToken"), \
        "DevopsAgentSessionToken 复活（T2 未删）"
    src = inspect.getsource(tr)
    assert "class DevopsAgentSessionToken" not in src



def test_d101s_3_detect_mark_expired_retired():
    import src.kernel.token_service as ts
    assert not hasattr(ts, "detect_and_mark_expired"), \
        "detect_and_mark_expired 未退役（T8 b 案未实施）"
    from src.domains.runtime.engine import service
    ssrc = inspect.getsource(service)
    assert "SESSION_TOKEN_EXPIRED" not in ssrc, "service.py:24 文案映射未删"
    import re as _re
    from src.domains.runtime.im import vod_handler_async as vod
    from src.domains.runtime.im import handler_async as ha
    for _name, _mod in (("vod_handler", vod), ("handler_async", ha)):
        _msrc = inspect.getsource(_mod)
        _imports = _re.findall(r"from src\.token_service import ([^\n]+)", _msrc)
        for _imp in _imports:
            assert "detect_and_mark_expired" not in _imp.replace(
                "detect_and_mark_repo_token_expired", ""), \
                f"{_name} 仍 import 已退役函数（消费方未迁移）: {_imp}"



def test_d101s_4_session_upsert_param_removed():
    import inspect
    from src.api import session_store
    sig = inspect.signature(session_store.upsert_agent_session)
    assert "repo_gitcode_token" not in sig.parameters, \
        "upsert_agent_session 仍有 repo_gitcode_token 形参（T6 未删）"


def test_d101s_4b_unbind_cleanup_removed():
    import inspect
    from src.domains.mgmt.user import db
    src = inspect.getsource(db)
    assert "UPDATE devops_agent_session SET repo_gitcode_token=''" not in src, \
        "解绑清理段仍在（T5 未删）"


def test_d101s_4c_admin_panel_column_derivation_removed():
    import inspect
    from src.domains.mgmt.routes import agents
    src = inspect.getsource(agents)
    assert "session_token_field()" not in src, \
        "agents.py 仍按 session_token_field 派生查询列（T4 未删）"
