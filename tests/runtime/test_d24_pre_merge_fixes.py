import json
import inspect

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


def test_d24_probe_skips_unsupported_provider(gitee_card):
    src = inspect.getsource(__import__("src.domains.mgmt.routes.repos", fromlist=["repos"]))
    assert 'elif provider == "gitcode":' in src
    assert "卡驱动探活随 S12 验收批次接入" in src
    assert 'elif provider == "gitcode":' in src
    assert "卡驱动探活随 S12 验收批次接入" in src
    _i = src.index("卡驱动探活随 S12 验收批次接入")
    _tail = src[_i:_i + 260]
    assert "return None" in _tail


def test_d24_tasks_shadow_removed():
    from src.domains.runtime.routes import tasks
    from src.domains.runtime.issues_center import ensure_issue_task as canonical
    src = inspect.getsource(tasks)
    assert "def ensure_issue_task" not in src
    assert tasks.ensure_issue_task is canonical
    canon_src = inspect.getsource(canonical)
    assert "org drift rejected" in canon_src
    assert "ORDER BY id LIMIT 1" in canon_src


def test_d24_token_resolver_no_duplicate_classes():
    import src.kernel.token_resolver as tr
    src = inspect.getsource(tr)
    assert src.count("class GitCodeProvider(") == 1
    assert src.count("class GitHubProvider(") == 1
    assert src.count("class GenericVcsProvider(") == 1
