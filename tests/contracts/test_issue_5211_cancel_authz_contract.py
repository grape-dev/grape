"""Issue #5211 契约：issues cancel 的存在性/鉴权判定口径与 issues status 对齐。

背景（用户反馈后台 id 21234）：同一 Issue（owner 为其他账号）在
`POST /api/issues/{id}/cancel` 返回 404「需求不存在」，而 `PUT /api/issues/{id}/status`
返回 403「无权操作该需求」——cancel 把归属校验并进了存在性 SQL
（`WHERE id=? AND (user_id=? OR user_id=0)`），非本人查得 0 行即 404，把「无权限」
掩盖成「记录不存在」。

Seam（本文件锁定两条腿）：
1. 行为：cancel 先按全局主键判存（不存在 → 404），存在但非本人 → 403 并说明缺失权限；
   本人取消 / 重复取消幂等 / 系统卡（user_id=0）/ 组织下派 `user_id=None` 路径行为不变；
   同一 Issue 在 cancel 与 status 两接口的 404/403 结果一致。
2. 契约文档：库内契约副本（`/static/openapi.json` 下载源）与 `help/api/11-issues.md`
   对 issues_cancel 写明 404=不存在、403=无权限，避免再次口径分叉。
"""
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient  # noqa: E402

from src.kernel.auth_sdk.jwt_utils import create_access_token  # noqa: E402
from src.api.main import app  # noqa: E402
from src.domains.mgmt.auth import grape_account_db  # noqa: E402

client = TestClient(app)

REPO_KEY = "gitcode:cancel5211/repo5211"
OPENAPI_COPY = Path(ROOT) / "src" / "api" / "frontend" / "shell" / "openapi.json"
ISSUES_DOC = Path(ROOT) / "help" / "api" / "11-issues.md"


def _db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _account(prefix: str) -> tuple[str, str]:
    uname = f"{prefix}_{uuid.uuid4().hex[:8]}"
    u = grape_account_db.create_grape_account(uname, email=None, password="pw")
    return u["id"], u["username"]


def _auth(uid, uname) -> dict:
    return {"Authorization": f"Bearer {create_access_token(uid, uname)}"}


def _clear() -> None:
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _seed(uid, status: str = "active", issue_number: int = 521101) -> int:
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?,?,?,?,?,?)",
            (uid, "cancel5211", REPO_KEY, issue_number, "cancel authz case", status))
        db.commit()
        return c.lastrowid


def _status_of(issue_id: int):
    db, _ = _db()
    return db.cursor().execute(
        "SELECT status, completed_reason FROM issue WHERE id=?", (issue_id,)).fetchone()


@pytest.fixture()
def two_users():
    """两个真实账号 + 一个归属 user A 的 Issue；B 为「他人」。"""
    _clear()
    a_id, a_name = _account("cancel5211_owner")
    b_id, b_name = _account("cancel5211_other")
    tid = _seed(a_id)
    try:
        yield {"a": (a_id, a_name), "b": (b_id, b_name), "issue_id": tid}
    finally:
        _clear()


class TestCancelAuthz:
    def test_other_users_issue_returns_403_not_404(self, two_users):
        """他人 Issue：403（非 404）——记录存在，缺的是权限。"""
        b_id, b_name = two_users["b"]
        r = client.post(f"/api/issues/{two_users['issue_id']}/cancel",
                        headers=_auth(b_id, b_name))
        assert r.status_code == 403, r.text
        detail = r.json()["detail"]
        assert detail["code"] == 403
        # 缺失权限说明：与 status 同前缀「无权操作该需求」+ 指明所需身份
        assert "无权操作该需求" in detail["message"]
        assert "仅需求本人可取消" in detail["message"]
        # 未越权改动：行仍为 active
        assert _status_of(two_users["issue_id"])[0] == "active"

    def test_missing_issue_still_404(self):
        _clear()
        owner_id, owner_name = _account("cancel5211_404")
        r = client.post("/api/issues/99999999/cancel", headers=_auth(owner_id, owner_name))
        assert r.status_code == 404
        assert r.json()["detail"] == {"code": 404, "message": "需求不存在"}

    def test_owner_cancel_unchanged(self, two_users):
        a_id, a_name = two_users["a"]
        r = client.post(f"/api/issues/{two_users['issue_id']}/cancel",
                        headers=_auth(a_id, a_name))
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"
        assert _status_of(two_users["issue_id"]) == ("cancelled", "user_cancelled")

    def test_repeat_cancel_still_idempotent(self, two_users):
        a_id, a_name = two_users["a"]
        headers = _auth(a_id, a_name)
        client.post(f"/api/issues/{two_users['issue_id']}/cancel", headers=headers)
        r = client.post(f"/api/issues/{two_users['issue_id']}/cancel", headers=headers)
        assert r.status_code == 200
        assert r.json()["already_cancelled"] is True

    def test_system_card_user_id_zero_cancellable_by_anyone(self):
        """`user_id=0`（系统卡）保留「任何用户可取消」的原语义，不因拆分而收紧。"""
        _clear()
        b_id, b_name = _account("cancel5211_sys")
        tid = _seed(0, issue_number=521102)
        r = client.post(f"/api/issues/{tid}/cancel", headers=_auth(b_id, b_name))
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "cancelled"

    def test_dispatch_path_user_none_skips_ownership(self, two_users):
        """组织下派取消（调用方已鉴权）传 user_id=None：跨用户放行，不新增归属校验。"""
        from src.domains.runtime.issue_cancel import cancel_issue_core

        res = cancel_issue_core(two_users["issue_id"], user_id=None)
        assert res["ok"] is True
        assert res["status"] == "cancelled"
        assert _status_of(two_users["issue_id"])[0] == "cancelled"


class TestCancelStatusParity:
    def test_same_other_issue_403_on_both_endpoints(self, two_users):
        b_id, b_name = two_users["b"]
        headers = _auth(b_id, b_name)
        tid = two_users["issue_id"]
        rc = client.post(f"/api/issues/{tid}/cancel", headers=headers)
        rs = client.put(f"/api/issues/{tid}/status", headers=headers,
                        json={"status": "processing"})
        assert (rc.status_code, rs.status_code) == (403, 403), (rc.text, rs.text)
        for r in (rc, rs):
            assert r.json()["detail"]["code"] == 403
            assert r.json()["detail"]["message"].startswith("无权操作该需求")

    def test_same_missing_issue_404_on_both_endpoints(self):
        _clear()
        uid, uname = _account("cancel5211_parity")
        headers = _auth(uid, uname)
        rc = client.post("/api/issues/99999998/cancel", headers=headers)
        rs = client.put("/api/issues/99999998/status", headers=headers,
                        json={"status": "processing"})
        assert (rc.status_code, rs.status_code) == (404, 404), (rc.text, rs.text)
        for r in (rc, rs):
            assert r.json()["detail"] == {"code": 404, "message": "需求不存在"}


def _cancel_desc() -> str:
    d = json.loads(OPENAPI_COPY.read_text(encoding="utf-8"))
    return d["paths"]["/api/issues/{issue_id}/cancel"]["post"].get("description") or ""


def _cancel_doc_block() -> str:
    text = ISSUES_DOC.read_text(encoding="utf-8")
    return text.split("### POST /api/issues/{issue_id}/cancel")[1].split("### ")[0]


class TestContractDocs:
    def test_openapi_copy_documents_403_and_404(self):
        desc = _cancel_desc()
        assert "403" in desc and "404" in desc
        assert "owner" in desc.lower()

    def test_help_doc_cancel_block_distinguishes_403_and_404(self):
        block = _cancel_doc_block()
        assert "403" in block and "404" in block
        assert "仅需求本人可取消" in block