"""Issue #6416 回归：登录回流同步展示昵称 + 手动覆盖语义。

覆盖（Spec Acceptance 的 DB 判据）：
- ① external_name 与当前昵称不同 → 更新 nickname 并留 audit(nickname_sync)；
- ② 同值 → 不写库（返回 False、不产生昵称同步审计行）；
- ③ external_name 为空 → 跳过，既有昵称不被清空；
- ④ nickname_override=1 → 跳过自动同步（手动编辑优先）；
- ⑤ update_profile 显式提交昵称置 override=1、空串复位 0，仅头像更新不触碰标记；
- ⑥ nickname_override 迁移可重复执行且列在位。

链路走真实测试库；账号与迁移装配沿用
tests/mgmt/test_issue_4342_profile_idempotent_save.py 的模式。
"""
import uuid

from src.domains.mgmt.auth import grape_account_db
from src.domains.mgmt.migrations.nickname_override_column import (
    add_nickname_override_column,
    verify_nickname_override_column,
)
from src.kernel.session_manager import db, db_lock


def _mk_user(nickname=""):
    username = f"i6416usr{uuid.uuid4().hex[:8]}"
    acc = grape_account_db.create_grape_account(
        username, email=None, password="pw", nickname=nickname)
    if not acc:
        acc = grape_account_db.get_grape_account_by_username(username)
    return acc["id"], username


def _cleanup_user(uid):
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
        db.commit()


def _nickname_of(uid):
    acc = grape_account_db.get_grape_account_by_id(uid)
    return acc["nickname"] if acc else None


def _override_of(uid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT nickname_override FROM grape_accounts WHERE id=?", (uid,)).fetchone()
    return row[0] if row else None


def _set_override(uid, value):
    with db_lock:
        db.cursor().execute(
            "UPDATE grape_accounts SET nickname_override=? WHERE id=?", (value, uid))
        db.commit()


def _nickname_sync_audits(uid):
    with db_lock:
        rows = db.cursor().execute(
            "SELECT COUNT(*) FROM audit_logs WHERE event_type='nickname_sync' AND user_id=?",
            (uid,)).fetchall()
    return rows[0][0] if rows else 0


class TestSyncNicknameOnLogin:
    def teardown_method(self):
        for uid in getattr(self, "_created", []):
            _cleanup_user(uid)
        self._created = []

    def _mk(self, **kw):
        uid, username = _mk_user(**kw)
        self._created = getattr(self, "_created", [])
        self._created.append(uid)
        return uid, username

    def test_changed_external_name_updates_nickname(self):
        uid, _ = self._mk(nickname="旧昵称")
        assert grape_account_db.sync_nickname_on_login(uid, "gitcode", "新昵称") is True
        assert _nickname_of(uid) == "新昵称"
        assert _override_of(uid) == 0
        assert _nickname_sync_audits(uid) == 1

    def test_same_name_skips_write(self):
        uid, _ = self._mk(nickname="同名")
        assert grape_account_db.sync_nickname_on_login(uid, "gitcode", "同名") is False
        assert _nickname_of(uid) == "同名"
        assert _nickname_sync_audits(uid) == 0

    def test_empty_external_name_keeps_nickname(self):
        uid, _ = self._mk(nickname="保留")
        assert grape_account_db.sync_nickname_on_login(uid, "gitcode", "") is False
        assert _nickname_of(uid) == "保留"
        assert _nickname_sync_audits(uid) == 0

    def test_manual_override_blocks_auto_sync(self):
        uid, _ = self._mk(nickname="手动昵称")
        _set_override(uid, 1)
        assert grape_account_db.sync_nickname_on_login(uid, "gitcode", "平台昵称") is False
        assert _nickname_of(uid) == "手动昵称"
        assert _override_of(uid) == 1
        assert _nickname_sync_audits(uid) == 0


class TestUpdateProfileOverride:
    def teardown_method(self):
        for uid in getattr(self, "_created", []):
            _cleanup_user(uid)
        self._created = []

    def _mk(self, **kw):
        uid, username = _mk_user(**kw)
        self._created = getattr(self, "_created", [])
        self._created.append(uid)
        return uid, username

    def test_manual_nickname_sets_override(self):
        uid, _ = self._mk(nickname="")
        assert grape_account_db.update_profile(uid, nickname="自定义") is True
        assert _nickname_of(uid) == "自定义"
        assert _override_of(uid) == 1

    def test_empty_nickname_resets_override(self):
        uid, _ = self._mk(nickname="自定义")
        _set_override(uid, 1)
        assert grape_account_db.update_profile(uid, nickname="") is True
        assert _nickname_of(uid) == ""
        assert _override_of(uid) == 0

    def test_avatar_only_keeps_override(self):
        uid, _ = self._mk(nickname="手动")
        _set_override(uid, 1)
        assert grape_account_db.update_profile(
            uid, avatar_url="https://cdn.example.com/a.png") is True
        assert _override_of(uid) == 1
        assert _nickname_of(uid) == "手动"

    def test_cleared_nickname_follows_login_again(self):
        uid, _ = self._mk(nickname="旧昵称")
        _set_override(uid, 1)
        assert grape_account_db.update_profile(uid, nickname="") is True
        assert grape_account_db.sync_nickname_on_login(uid, "gitcode", "平台新昵称") is True
        assert _nickname_of(uid) == "平台新昵称"


class TestNicknameOverrideMigration:
    def test_column_present_and_migration_idempotent(self):
        add_nickname_override_column()
        add_nickname_override_column()
        verify_nickname_override_column()
        with db_lock:
            cols = [r[1] for r in db.cursor().execute(
                "PRAGMA table_info(grape_accounts)").fetchall()]
        assert "nickname_override" in cols