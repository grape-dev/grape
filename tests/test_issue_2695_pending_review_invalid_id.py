import os
import re
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.user import db as user_db
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_uid = None


def _session_headers(repo_key="gitcode:org/test", agent_type="qa"):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"inv-{uuid.uuid4().hex}", repo_key=repo_key, agent_type=agent_type,
        user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='invalid_id_user'")
        db.commit()
    _uid = grape_account_db.create_grape_account("invalid_id_user", email=None, password="pw123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("invalid_id_user")
    user_db.mark_user_repo_join(_uid["id"], "gitcode:org/test", True, True)


def teardown_module():
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='invalid_id_user'")
        db.commit()


def _assert_invalid_issue_id(r):
    assert r.status_code == 400, f"{r.request.url} -> {r.status_code} {r.text[:300]}"
    body = r.json()
    detail = body.get("detail", body)
    assert isinstance(detail, dict), detail
    assert detail.get("code") == 400
    assert detail.get("message") == "invalid issue_id"


def test_empty_issue_id_returns_400():
    r = client.post("/api/issues//pending-review",
                    headers=_session_headers(agent_type="qa"),
                    json={"review_points": "x"})
    _assert_invalid_issue_id(r)


def test_non_numeric_issue_id_returns_400():
    r = client.post("/api/issues/abc/pending-review",
                    headers=_session_headers(agent_type="qa"),
                    json={"review_points": "x"})
    _assert_invalid_issue_id(r)


def test_numeric_like_but_invalid_forms_return_400():
    for bad in ("12.5", "0x1F", "+12", "1e3"):
        r = client.post(f"/api/issues/{bad}/pending-review",
                        headers=_session_headers(agent_type="qa"),
                        json={"review_points": "x"})
        _assert_invalid_issue_id(r)


def test_malformed_pr_pseudo_issue_id_returns_400():
    for bad in ("%23pr_", "%23pr_abc_x", "%23pr_0_scene", "%23pr_12_", "%23pr_12_%20"):
        r = client.post(f"/api/issues/{bad}/pending-review",
                        headers=_session_headers(agent_type="qa"),
                        json={"review_points": "x"})
        _assert_invalid_issue_id(r)


_DETAIL_ENVELOPE_RE = re.compile(
    r'\{\s*"detail"\s*:\s*\{\s*"code"\s*:\s*400\s*,\s*"message"\s*:\s*"invalid issue_id"\s*\}\s*\}')
_TOPLEVEL_ENVELOPE_RE = re.compile(
    r'(?<!:)\{\s*"code"\s*:\s*400\s*,\s*"message"\s*:\s*"invalid issue_id"\s*\}')


def test_api_doc_pins_invalid_issue_id_contract():
    import pathlib
    doc = (pathlib.Path(__file__).parent.parent / "help" / "api" / "11-issues.md").read_text(encoding="utf-8")
    block = doc[doc.index("POST /api/issues/{issue_id}/pending-review"):]
    block = block[:block.find("\n### ")] if "\n### " in block else block

    assert "invalid issue_id" in block, "11-issues.md 的 pending-review 端点块未写 400 invalid issue_id"
    assert "不是 GitCode issue number" in block, "端点块须点明 issue_id 来源口径（内部 id，不是 GitCode 编号）"

    assert _DETAIL_ENVELOPE_RE.search(block), \
        '端点块返回体须写成 {"detail":{"code":400,"message":"invalid issue_id"}}'
    assert _TOPLEVEL_ENVELOPE_RE.search(block) is None, \
        "端点块不得把返回体写成顶层 {code,message}（与平台信封不符）"

    assert "仅 POST" in block, "文档须限定「仅 POST」收敛为 400，避免被读成所有方法都变"
    assert "GET/PUT/DELETE" in block, "文档须声明 GET/PUT/DELETE 空段行为不变"
