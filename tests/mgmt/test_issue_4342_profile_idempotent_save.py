"""Issue #4342 回归：PUT /api/auth/profile 幂等保存与 avatar_url 缺省语义。

覆盖（Issue 三例验收 + DB 层判据）：
- ① 昵称不变（同值）PUT /api/auth/profile → 200，不再 500（rowcount=0 幂等成功）
- ② 只传 nickname → 库中 avatar_url 保持不变（缺省 None 不下发）
- ③ 显式传 avatar_url:"" → 头像被清空且返回 200
- ④ 空 body {} → 200（no-op 幂等成功）
- DB 层：update_profile 0 行更新返回 True；真实 SQL 异常返回 False（可区分）

链路走 TestClient → 真实 JWT（create_access_token）→ require_no_session_token，
不 monkeypatch 鉴权判定（同 tests/mgmt/test_issue3855_official_display_name_auth.py 模式）。
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

_client = TestClient(app)


def _mk_user(nickname="", avatar_url=""):
    username = f"i4342usr{uuid.uuid4().hex[:8]}"
    acc = grape_account_db.create_grape_account(
        username, email=None, password="pw", nickname=nickname, avatar_url=avatar_url)
    if not acc:
        acc = grape_account_db.get_grape_account_by_username(username)
    uid = acc["id"]
    tok = create_access_token(uid, username, grape_account_db.get_token_version(uid))
    return uid, username, tok


def _cleanup_user(uid):
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


def _avatar_of(uid):
    acc = grape_account_db.get_grape_account_by_id(uid)
    return acc["avatar_url"] if acc else None


def _nickname_of(uid):
    acc = grape_account_db.get_grape_account_by_id(uid)
    return acc["nickname"] if acc else None


class TestUpdateProfileDbLayer:
    """DB 层：无异常即成功，rowcount==0（无变化/无匹配）幂等成功。"""

    def test_zero_row_update_is_success(self):
        # 非存在 id：UPDATE 影响 0 行（MySQL 同值 UPDATE 的等价形态）→ 仍成功
        assert grape_account_db.update_profile(
            "nonexistent-id-4342", nickname="n") is True

    def test_real_sql_failure_returns_false(self):
        # 真实 SQL 异常 → False，与「无变化」可区分（异常路径不吞错）
        with patch.object(grape_account_db, "_mg_db") as fake_db:
            fake_db.cursor.side_effect = Exception("boom")
            fake_db.commit.side_effect = lambda: None
            assert grape_account_db.update_profile(
                "some-id", nickname="n") is False

    def test_no_fields_is_noop_success(self):
        assert grape_account_db.update_profile("some-id") is True


class TestUpdateProfileRoute:
    """路由层：真实 JWT + TestClient 走完整鉴权链。"""

    def teardown_method(self):
        for uid in getattr(self, "_created", []):
            _cleanup_user(uid)
        self._created = []

    def _mk(self, **kw):
        self._created = getattr(self, "_created", [])
        uid, username, tok = _mk_user(**kw)
        self._created.append(uid)
        return uid, username, tok

    def test_idempotent_same_nickname_returns_200(self):
        """① 昵称不变 PUT → 200，不再 500。"""
        uid, _, tok = self._mk(nickname="same_nick")
        r = _client.put("/api/auth/profile",
                       headers={"Authorization": f"Bearer {tok}"},
                       json={"nickname": "same_nick"})
        assert r.status_code == 200, r.text
        assert r.json()["message"] == "更新成功"
        assert _nickname_of(uid) == "same_nick"

    def test_nickname_only_keeps_avatar(self):
        """② 只传 nickname → avatar_url 不变。"""
        uid, _, tok = self._mk(nickname="old_nick",
                               avatar_url="https://cdn.example.com/a.png")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"nickname": "new_nick"})
        assert r.status_code == 200, r.text
        assert _nickname_of(uid) == "new_nick"
        assert _avatar_of(uid) == "https://cdn.example.com/a.png"

    def test_explicit_empty_avatar_clears(self):
        """③ 显式 avatar_url:"" → 清空且 200。"""
        uid, _, tok = self._mk(nickname="n", avatar_url="https://cdn.example.com/a.png")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"nickname": "n", "avatar_url": ""})
        assert r.status_code == 200, r.text
        assert _avatar_of(uid) == ""

    def test_avatar_only_keeps_nickname(self):
        """只传 avatar_url → nickname 不变（exclude_unset 对两字段一视同仁）。"""
        uid, _, tok = self._mk(nickname="keep_nick")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={"avatar_url": "https://cdn.example.com/b.png"})
        assert r.status_code == 200, r.text
        assert _nickname_of(uid) == "keep_nick"
        assert _avatar_of(uid) == "https://cdn.example.com/b.png"

    def test_empty_body_is_noop_200(self):
        """④ 空 body → 200 no-op（不产生 SET 子句）。"""
        uid, _, tok = self._mk(nickname="old_nick",
                               avatar_url="https://cdn.example.com/a.png")
        r = _client.put("/api/auth/profile",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={})
        assert r.status_code == 200, r.text
        assert _nickname_of(uid) == "old_nick"
        assert _avatar_of(uid) == "https://cdn.example.com/a.png"
