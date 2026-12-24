from __future__ import annotations

import inspect

from src.domains.mgmt import public as mgmt_public
from src.domains.mgmt.user import db as user_db
from src.domains.runtime.engine import service as svc


def _fail_task_code() -> str:
    src = inspect.getsource(svc.fail_task) + "".join(
        inspect.getsource(f) for f in (svc.FAIL_TASK_STAGE_FUNCS + svc.FAIL_TASK_STAGE_HELPERS))
    return "\n".join(ln.split("#")[0] for ln in src.splitlines())


def test_s1_single_unified_entry_no_prefix_branch():
    code = _fail_task_code()
    assert code.count("get_global_bot_token_for(") == 1, code.count("get_global_bot_token_for(")
    assert "get_global_github_bot_token" not in code
    assert "_get_global_bot_token" not in code
    assert 'startswith("github:")' not in code


def test_s2_task_token_stays_last_resort():
    assert "_get_task_token(state.task)" in _fail_task_code()


def test_s3_provider_can_be_anything_meta_derived(monkeypatch):
    seen = {}

    def _meta(key, file_fallback_fn=None):
        seen["key"] = key
        return f"m:{key}"

    monkeypatch.setattr(user_db, "_cached_get_meta", _meta)
    monkeypatch.setattr(user_db, "_platform_bot_token", lambda provider: "")
    assert user_db.get_global_bot_token_for("gitee") == "m:global_bot_gitee_token"
    assert mgmt_public.get_global_bot_token_for("gitlab") == "m:global_bot_gitlab_token"
    assert seen["key"] == "global_bot_gitlab_token"
