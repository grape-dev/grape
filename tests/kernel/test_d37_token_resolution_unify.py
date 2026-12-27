import inspect
from unittest.mock import patch

import pytest



def test_s57_user_token_for_repo_provider_derivation():
    from src.api.deps import get_user_token_for_repo
    seen = {}

    def _fake(username, user_id=0, provider="gitcode"):
        seen["provider"] = provider
        return f"tok-{provider}"

    with patch("src.api.deps.get_user_token_for", side_effect=_fake):
        assert get_user_token_for_repo("gitee:acme/web", "bob", 7) == "tok-gitee"
        assert seen["provider"] == "gitee"
        assert get_user_token_for_repo("github:octo/app", "bob", 7) == "tok-github"
        assert get_user_token_for_repo("gitcode:acme/web", "bob", 7) == "tok-gitcode"
        assert get_user_token_for_repo("acme/web", "bob", 7) == "tok-gitcode"


def test_s57_user_token_for_repo_empty_key():
    from src.api.deps import get_user_token_for_repo
    with patch("src.api.deps.get_user_token_for", return_value="") as gf:
        assert get_user_token_for_repo("", "bob", 7) == ""
    assert gf.call_args.kwargs.get("provider") == "gitcode"



def test_s57_redact_and_chat_sites_use_helper():
    from src.domains.runtime.engine import direct_executor as de
    from src.domains.runtime.im import handler_async as ha

    def _stripped(fn):
        src = inspect.getsource(fn)
        return "\n".join(ln.split("#")[0] for ln in src.splitlines())

    de_src = _stripped(de._execute_agent_inner)
    assert "get_user_token_for_repo" in de_src, "脱敏块未接 helper"
    ha_src = _stripped(ha._process_chat_inner_async)
    assert "get_user_token_for_repo" in ha_src, "chat 直连块未接 helper"


def test_s57_fail_task_uses_unified_global_token():
    from src.domains.runtime.engine import service as svc
    src = inspect.getsource(svc.fail_task) + "".join(inspect.getsource(f) for f in (svc.FAIL_TASK_STAGE_FUNCS + svc.FAIL_TASK_STAGE_HELPERS))
    stripped = "\n".join(ln.split("#")[0] for ln in src.splitlines())
    assert "get_global_github_bot_token" not in stripped, "fail_task 仍二分取全局 bot token"
    assert "get_global_bot_token_for" in stripped, "fail_task 未接统一入口"



def test_s57_global_token_wrappers_equivalent():
    from src.domains.mgmt.user.db import (get_global_bot_token_for, get_global_github_bot_token,
                             _get_global_bot_token)
    with patch("src.domains.mgmt.user.db._cached_get_meta", side_effect=lambda key, file_fallback_fn=None: f"m:{key}"):
        assert get_global_bot_token_for("github") == get_global_github_bot_token()
        assert get_global_bot_token_for("gitcode") == _get_global_bot_token()
        assert get_global_bot_token_for("gitee") == "m:global_bot_gitee_token"


def test_s57_user_token_gitcode_parity():
    from src.api import deps
    with patch.object(deps, "get_user_token_for", return_value="tok-gc") as gf:
        assert deps.get_user_token_with_refresh("u", user_id=7) == "tok-gc"
    assert gf.call_args.kwargs.get("provider") == "gitcode"
