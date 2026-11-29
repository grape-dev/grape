"""Issue #4241 补：webhook 权威地址必须按仓库自己的平台重建（否则多平台仓恒判 stale）。

覆盖口径：
- provider 由 repo_key 前缀派生（github:/gitee:/无前缀 → gitcode）
- 注册在 /webhook/github 的 hook：带 provider 判 ok，不带 provider 判 stale（本修复守的就是这条）
- gitcode 仓行为不变
- webhook_state() 自身派生 provider（走 DB 行 + meta 权威地址的真实路径）
"""
import contextlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

BASE = "https://grape.example.com"
GITCODE_AUTHORITY = BASE + "/webhook/gitcode"
_STATE = {"ready": False}


def setup_function(_fn=None):
    from src.api import db_setup
    if not _STATE["ready"]:
        db_setup.init_database()
        _STATE["ready"] = True
    from src.domains.mgmt.user.db import set_meta_value
    set_meta_value("webhook_url", GITCODE_AUTHORITY)


def teardown_function(_fn=None):
    from src.domains.mgmt.user.db import set_meta_value
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        # 表缺失（未初始化库）时忽略清理失败，不影响用例结论
        with contextlib.suppress(Exception):
            for _rk in ("github:prov4241/demo", "gitee:prov4241/demo", "gitcode:prov4241/demo"):
                c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_rk,))
        db.commit()
    set_meta_value("webhook_url", "")


def test_provider_is_derived_from_repo_key():
    from src.domains.mgmt.user.db import webhook_authority_provider
    assert webhook_authority_provider("github:acme/demo") == "github"
    assert webhook_authority_provider("gitee:acme/demo") == "gitee"
    assert webhook_authority_provider("acme/demo") == "gitcode"
    assert webhook_authority_provider("") == "gitcode"


def test_github_hook_ok_with_provider_and_stale_without():
    from src.domains.mgmt.user.db import webhook_state_for_row
    registered = BASE + "/webhook/github"
    assert webhook_state_for_row(424100, registered, GITCODE_AUTHORITY, provider="github") == "ok"
    # 不带 provider：权威地址仍是 /webhook/gitcode，健康的 hook 被判 stale
    assert webhook_state_for_row(424100, registered, GITCODE_AUTHORITY) == "stale"


def test_gitee_hook_ok_with_provider():
    from src.domains.mgmt.user.db import webhook_state_for_row
    registered = BASE + "/webhook/gitee"
    assert webhook_state_for_row(424100, registered, GITCODE_AUTHORITY, provider="gitee") == "ok"
    assert webhook_state_for_row(424100, registered, GITCODE_AUTHORITY) == "stale"


def test_gitcode_behaviour_unchanged():
    from src.domains.mgmt.user.db import webhook_state_for_row
    registered = BASE + "/webhook/gitcode"
    assert webhook_state_for_row(424100, registered, GITCODE_AUTHORITY, provider="gitcode") == "ok"
    assert webhook_state_for_row(424100, registered, GITCODE_AUTHORITY) == "ok"
    # 真漂移仍判 stale，不因新增 provider 分支而放行
    assert webhook_state_for_row(424100, "https://other.example.com/webhook/github",
                                 GITCODE_AUTHORITY, provider="github") == "stale"


def test_webhook_state_derives_provider_from_repo_key():
    from src.domains.mgmt.user.db import add_managed_repo, set_meta_value, webhook_state
    set_meta_value("webhook_url", GITCODE_AUTHORITY)
    add_managed_repo("github:prov4241/demo", "prov4241", "demo",
                     webhook_id=424100, webhook_url=BASE + "/webhook/github")
    assert webhook_state("github:prov4241/demo") == "ok"
    add_managed_repo("gitee:prov4241/demo", "prov4241", "demo",
                     webhook_id=424101, webhook_url=BASE + "/webhook/gitee")
    assert webhook_state("gitee:prov4241/demo") == "ok"
    add_managed_repo("gitcode:prov4241/demo", "prov4241", "demo",
                     webhook_id=424102, webhook_url=BASE + "/webhook/gitcode")
    assert webhook_state("gitcode:prov4241/demo") == "ok"