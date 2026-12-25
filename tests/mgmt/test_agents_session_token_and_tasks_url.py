import json
import uuid

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.vcs.platform_card import invalidate_platform_card_cache


GITEE_CARD = {
    "name": "Gitee", "dialect": "github", "host": "gitee.com",
    "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
    "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
    "webhook_verify": "token_compare", "clone_auth": "basic_password",
}


@pytest.fixture()
def gitee_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitee": GITEE_CARD}),))
        db.commit()
    invalidate_platform_card_cache()
    yield GITEE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


def test_s34_agent_repo_key_candidates(gitee_card):
    import inspect
    from src.domains.mgmt.routes import agents
    src = inspect.getsource(agents)
    assert 'repo_key_candidates(' in src
    assert 'if repo_key.startswith("gitcode:")' not in src
    assert 'elif repo_key.startswith("github:")' not in src


def test_s35_session_token_column_from_card(gitee_card):
    from src.domains.mgmt.vcs import create_provider
    assert create_provider("github").session_token_field() == "repo_github_token"
    assert create_provider("gitcode").session_token_field() == "repo_gitcode_token"
    assert create_provider("gitee").session_token_field() == "repo_gitee_token"
    import inspect
    import re
    from src.domains.mgmt.routes import agents
    src = inspect.getsource(agents)
    provider_alias = re.search(
        r"from src\.domains\.mgmt\.vcs import create_provider as (\w+)", src)
    assert provider_alias, "agents 未从平台卡工厂派生会话 token 列"
    assert re.search(
        rf"\b{re.escape(provider_alias.group(1))}\([^)]*\)\.session_token_field\(\)", src
    ), "agents token 列未经过 create_provider(...).session_token_field() 派生"


def test_s34_tasks_issue_url_card_driven(gitee_card):
    import inspect
    from src.domains.runtime.routes import tasks
    src = inspect.getsource(tasks)
    assert '"github.com" if _repo.startswith' not in src
    assert 'issue_web_url(_repo' in src
    from src.kernel.repo_key import issue_web_url
    assert issue_web_url("gitee:o/r", 5) == "https://gitee.com/o/r/issues/5"
    assert issue_web_url("github:o/r", 5) == "https://github.com/o/r/issues/5"
    assert issue_web_url("gitcode:o/r", 5) == "https://gitcode.com/o/r/issues/5"


def test_d23_guard_grape_auth_readback_is_deliberate():
    import inspect
    from src.domains.mgmt.routes import grape_auth
    src = inspect.getsource(grape_auth)
    assert 'READBACK FAILED' in src
