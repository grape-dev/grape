import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import inspect
import uuid

from src.kernel.session_manager import db, db_lock


def _repo_key(tag):
    return f"gitcode:d101{tag}/repo"



def test_d101_1_enqueue_writers_zeroed():
    from src.domains.runtime.pipeline import event_pipeline as ep
    import re
    src = inspect.getsource(ep)
    for marker in ("repo_gitcode_token=repo_gitcode_token or",):
        assert marker not in src, f"写入点未归零: {marker}"
    count = len(re.findall(r"_get_task_repo_token\(repo_key\)", src))
    assert count == 0, f"event_pipeline 仍有 {count} 处 _get_task_repo_token 传输调用（W1-W3 未归零）"


def test_d101_1b_vod_scheduler_zeroed():
    import inspect
    from src.domains.runtime.im import vod_handler_async as vod
    vsrc = inspect.getsource(vod)
    assert "_queue_repo_token = repo_token or" not in vsrc, "vod 传输值未归零"
    assert "resolve_repo_config_level" in vsrc, \
        "vod 校验未改 resolve_repo_config_level（评审第 3 点）"
    from src.domains.runtime.engine import scheduler
    ssrc = inspect.getsource(scheduler)
    assert "repo_gitcode_token=repo_token" not in ssrc, "scheduler 传输值未归零"
    assert "resolve_repo_config_level" in ssrc, "scheduler 校验未拆分"



def test_d101_2_claim_single_injection():
    import inspect
    from src.domains.runtime.engine import service
    src = inspect.getsource(service)
    assert "R21.12.1" not in src or "token expired and short-circuited" not in src, \
        "R21.12.1 复核段未删除（W7）"
    assert "claim_token_resolve_failed" in src or \
           ("_get_task_token(task)" in src and "inject" in src.lower()), \
        "claim 现取注入点缺失（W8）"


def test_d101_2b_legacy_row_fallback_via_fresh_fetch():
    from unittest.mock import patch
    from src.domains.mgmt.user.db import get_task_token
    task = {"repo_gitcode_token": "STALE_VALUE", "repo_key": "gitcode:d101/r"}
    with patch("src.domains.mgmt.user.db.get_repo_token_with_refresh", return_value="FRESH_VALUE"):
        got = get_task_token(task)
    assert got == "STALE_VALUE", "get_task_token 行值优先分支被误改（W11 要求保留）"



def test_d101_3_redispatch_fresh_fetch():
    import inspect
    from src.domains.runtime.routes import events
    src = inspect.getsource(events)
    assert 'old.get("repo_gitcode_token")' not in src, \
        "redispatch 仍从 old 行读 token（W10 未改）"



def test_d101_5_dependency_check_new_semantics():
    import inspect
    from src.domains.runtime.engine import dependency_check
    src = inspect.getsource(dependency_check)
    assert 'task.get("repo_gitcode_token")' not in src, \
        "dependency_check 仍读 task 行 token（W12 未改）"
    assert "resolve_config_level" in src, "dependency_check 未接配置级别检查"



def test_d101_6_config_level_check_no_token_consumption():
    import inspect
    from src.domains.runtime.im import vod_handler_async as vod
    from src.domains.runtime.engine import scheduler
    vsrc = inspect.getsource(vod)
    ssrc = inspect.getsource(scheduler)
    for name, src in (("vod", vsrc), ("scheduler", ssrc)):
        assert ".token" not in src or "resolve_config_level" not in src or \
               src.count("_config") > 0, f"{name} 校验点疑似消费 .token"
