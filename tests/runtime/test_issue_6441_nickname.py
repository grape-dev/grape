"""Issue #6441：需求中心人员展示「昵称优先、账号兜底」接口契约。

覆盖：
- 列表/详情接口补充 creator_nickname / assignee_nickname
- 有昵称返回昵称、无昵称返回空串（前端据此回退账号名）
- 用户记录缺失不报错（昵称为空串）
- 列表昵称按账号集合一次批量查，不随行数逐行查询
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from unittest.mock import patch

from fastapi.testclient import TestClient
from src.session_manager import db, db_lock

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

REPO_KEY = "gitcode:org/issue6441"
REPO_OWNER, REPO_NAME = "org", "issue6441"
CREATOR = "nick_creator_6441"
NICK = "小王"
ASSIGNEE = "nick_assignee_6441"

_uid = None
_headers = {}


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))


def _drop_account(username):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username=?", (username,))
        db.commit()


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue_state WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _insert_issue(number, creator, assignee, status="processing", stage="coding"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, created_by) VALUES (?,?,?,?,?,?,?,?,?)",
            (_uid, assignee, REPO_KEY, number, "Test #6441-" + str(number),
             "desc", status, stage, creator))
        db.commit()
        return c.lastrowid


def setup_module():
    global _uid, _headers
    from src.api.db_setup import init_database
    init_database()
    for name in (CREATOR, ASSIGNEE):
        _drop_account(name)
    _uid = grape_account_db.create_grape_account(
        CREATOR, email=None, password="test123", nickname=NICK)["id"]
    grape_account_db.create_grape_account(
        ASSIGNEE, email=None, password="test123", nickname="")
    _headers = {"Authorization": f"Bearer {_jwt_access_token(_uid, CREATOR)}"}
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, REPO_OWNER, REPO_NAME, f"{REPO_OWNER}/{REPO_NAME}"))
        db.commit()


def teardown_module():
    for name in (CREATOR, ASSIGNEE):
        _drop_account(name)
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _list_items():
    r = client.get(f"/api/issues/{REPO_OWNER}/{REPO_NAME}", headers=_headers,
                   params={"per_page": 0})
    assert r.status_code == 200
    return {it["issue_number"]: it for it in r.json().get("issues", [])}


def test_list_and_detail_expose_nicknames_with_account_fallback():
    """有昵称给昵称；无昵称空串（前端回退账号名）；两出口同值。"""
    _clean()
    _insert_issue(701, CREATOR, ASSIGNEE)

    item = _list_items()[701]
    assert item["creator"] == CREATOR
    assert item["creator_nickname"] == NICK
    assert item["assignee"] == ASSIGNEE
    assert item["assignee_nickname"] == "", "空昵称应返回空串，由前端回退账号名"

    r = client.get(f"/api/issues/{REPO_OWNER}/{REPO_NAME}/701", headers=_headers)
    assert r.status_code == 200
    detail = r.json()
    assert detail["creator"] == CREATOR
    assert detail["creator_nickname"] == NICK
    assert detail["assignee_nickname"] == ""


def test_missing_user_records_do_not_error():
    """账号表无对应记录 → 昵称空串，不因 join 缺失报错。"""
    _clean()
    _insert_issue(702, "ghost_creator_6441", "ghost_assignee_6441")

    item = _list_items()[702]
    assert item["creator_nickname"] == ""
    assert item["assignee_nickname"] == ""

    r = client.get(f"/api/issues/{REPO_OWNER}/{REPO_NAME}/702", headers=_headers)
    assert r.status_code == 200
    detail = r.json()
    assert detail["creator_nickname"] == ""
    assert detail["assignee_nickname"] == ""


def test_nickname_lookup_is_one_batch_call_per_query():
    """昵称按账号集合批量查一次，不随返回行数逐行查用户表（防 N+1）。"""
    _clean()
    for n in (703, 704, 705):
        _insert_issue(n, CREATOR, ASSIGNEE)

    from src.domains.runtime import issues_center as ic
    with patch.object(ic, "_nicknames_by_usernames",
                      wraps=ic._nicknames_by_usernames) as spy:
        rows = ic._query_tasks("repo_key=?", [REPO_KEY], "created_at DESC")
    assert len(rows) == 3
    assert spy.call_count == 1, "一次列表查询只应有一批昵称查询"


def test_pr_subscription_pseudo_card_exposes_assignee_nickname():
    """列表 PR 订阅伪卡片触发人昵称：与真卡片同口径，有昵称给昵称、无则空串。"""
    _clean()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, "
            "actor, summary, status, entity_type, payload) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, "#pr_777", "issue_opened", "agent", "PR 777",
             CREATOR, "s", "completed", "pull_request", "{}"))
        db.commit()
    from src.domains.runtime.routes import issues as issues_routes
    cards = {it["issue_number"]: it for it in
             issues_routes._query_pr_subscription_events([REPO_KEY])}
    card = cards[777]
    assert card["assignee"] == CREATOR
    assert card["assignee_nickname"] == NICK, "PR 伪卡触发人应同口径取到昵称"


_VIEWS_DIR = os.path.join(ROOT, "src", "api", "frontend", "app", "src", "views")


def _read_issues_view():
    with open(os.path.join(_VIEWS_DIR, "IssuesView.vue"), encoding="utf-8") as f:
        return f.read()


def test_card_owner_nickname_follows_card_owner_source():
    """前端卡片展示名与昵称同源：cardOwner 选中谁，cardOwnerNickname 就取谁的昵称。

    前端 JS 无法在 pytest 执行，按源码断言守住回退链（同源选择 + 空串兜底），
    防止两函数各自演进后把账号与昵称配到不同的人。
    """
    src = _read_issues_view()
    assert ("if (tk.is_pr_event) return tk.assignee || tk.creator || ''") in src, \
        "cardOwner 的 PR 分支应以 assignee 优先"
    assert ("if (tk.is_pr_event) return tk.assignee ? tk.assignee_nickname || '' "
            ": tk.creator_nickname || ''") in src, \
        "cardOwnerNickname 的 PR 分支应与 cardOwner 同源（assignee 优先，无则回退 creator）"
    assert ("return tk.creator ? tk.creator_nickname || '' : tk.assignee_nickname || ''") in src, \
        "cardOwnerNickname 的需求卡分支应与 cardOwner 同源（creator 优先）"
    assert ("return String(nickname || '').trim() || String(name || '').trim() || '—'") in src, \
        "displayPerson 应「昵称优先、账号兜底、都缺失回退 '—'」"