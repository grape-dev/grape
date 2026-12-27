import logging
import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient
from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.auth_sdk import auth_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)


def _user():
    return grape_account_db.create_grape_account(
        f"fbctx_{uuid.uuid4().hex[:6]}", email=None, password="pw")


def _jwt(user):
    return create_access_token(user["id"], user["username"],
                               grape_account_db.get_token_version(user["id"]))


def _admin_jwt():
    from src.domains.mgmt.admin.db import get_admin_token_version
    name = f"adm_ctx_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, get_admin_token_version(aid), "", "admin"), aid


def _session_token(repo_key="fb:o/r", agent_type="coding"):
    return auth_token.issue_session_token(
        session_key=f"task-{uuid.uuid4().hex[:6]}",
        repo_key=repo_key, agent_type=agent_type, user_id=0)


def _cleanup(*fids):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.commit()


def _row(fid):
    with db_lock:
        return db.execute(
            "SELECT source, client_channel, plugin_version, client_os "
            "FROM user_feedback WHERE id=?", (fid,)).fetchone()


def _submit(hdr, **kw):
    body = {"category": kw.pop("category", "bug"),
            "title": kw.pop("title", f"ctx-{uuid.uuid4().hex[:6]}"),
            "description": kw.pop("description", "客户端上下文")}
    body.update(kw)
    return client.post("/api/feedback", json=body, headers=hdr)


class TestSubmitClientContext:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)

    def test_legal_values_persisted_and_returned(self):
        r = _submit(self.hdr, client_channel="dsh", plugin_version="1.2.3", client_os="windows")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid) == ("user", "dsh", "1.2.3", "windows")

        mine = client.get("/api/feedback/mine", headers=self.hdr).json()
        item = next(it for it in mine["items"] if it["id"] == fid)
        assert item["client_channel"] == "dsh"
        assert item["plugin_version"] == "1.2.3"
        assert item["client_os"] == "windows"

    def test_old_client_without_fields_still_200_and_empty(self):
        r = _submit(self.hdr)
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid) == ("user", "", "", "")

        mine = client.get("/api/feedback/mine", headers=self.hdr).json()
        item = next(it for it in mine["items"] if it["id"] == fid)
        assert (item["client_channel"], item["plugin_version"], item["client_os"]) == ("", "", "")

    def test_invalid_enum_blanked_with_warning_not_400(self, caplog):
        with caplog.at_level(logging.WARNING, logger="devops-bot"):
            r = _submit(self.hdr, client_channel="web", client_os="android")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid) == ("user", "", "", "")
        text = " ".join(rec.getMessage() for rec in caplog.records)
        assert "client_channel" in text and "client_os" in text, \
            f"非法枚举值必须记 warn，实际日志: {text[:300]}"

    def test_os_alias_win32_darwin(self):
        for raw, want in (("win32", "windows"), ("darwin", "macos")):
            r = _submit(self.hdr, client_os=raw)
            assert r.status_code == 200, r.text
            fid = r.json()["id"]
            self.fids.append(fid)
            assert _row(fid)[3] == want, f"{raw} 应归一为 {want}"

    def test_plugin_version_falls_back_to_client_version(self):
        r = _submit(self.hdr, client_version="0.9.1")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid)[2] == "0.9.1", "client_version 别名未生效"

        r2 = _submit(self.hdr, plugin_version="2.0.0", client_version="0.9.1")
        assert r2.status_code == 200, r2.text
        fid2 = r2.json()["id"]
        self.fids.append(fid2)
        assert _row(fid2)[2] == "2.0.0", "plugin_version 应优先于 client_version"

    def test_plugin_version_truncated_to_64(self):
        long_v = "9" * 80
        r = _submit(self.hdr, plugin_version=long_v)
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid)[2] == "9" * 64

    def test_plugin_version_literal_other_blanked(self):
        r = _submit(self.hdr, plugin_version="other")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid)[2] == "", "字面量 other 应归一为空串（避让聚合桶）"

    def test_plugin_version_control_chars_sanitized(self):
        r = _submit(self.hdr, plugin_version="1.0.0\nFAKE LOG LINE\rTAIL")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        v = _row(fid)[2]
        assert "\n" not in v and "\r" not in v, f"控制字符应被清洗，实际 {v!r}"
        assert v == "1.0.0 FAKE LOG LINE TAIL"

    def test_agent_feedback_never_writes_client_context(self):
        tk = _session_token()
        r = _submit({"Authorization": f"Bearer {tk}"}, client_channel="dsh",
                    plugin_version="1.0.0", client_os="windows")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert _row(fid) == ("agent", "", "", "")


class TestAdminListAndStatsClientContext:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.admin_token, self.admin_id = _admin_jwt()
        self.hdr_admin = {"Authorization": f"Bearer {self.admin_token}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)
        with db_lock:
            db.execute("DELETE FROM admin_accounts WHERE id=?", (self.admin_id,))
            db.commit()

    def _mk(self, **kw):
        r = _submit(self.hdr, **kw)
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        return fid

    def test_list_returns_fields_and_filters(self):
        fid_dsh = self._mk(client_channel="dsh", plugin_version="1.0.0", client_os="windows",
                           title=f"t-{uuid.uuid4().hex[:6]}")
        fid_ai = self._mk(client_channel="aishell", plugin_version="2.0.0", client_os="macos",
                          title=f"t-{uuid.uuid4().hex[:6]}")
        fid_none = self._mk(title=f"t-{uuid.uuid4().hex[:6]}")

        r = client.get("/api/feedback/list", headers=self.hdr_admin)
        assert r.status_code == 200, r.text
        by_id = {it["id"]: it for it in r.json()["items"]}
        assert by_id[fid_dsh]["client_channel"] == "dsh"
        assert by_id[fid_dsh]["plugin_version"] == "1.0.0"
        assert by_id[fid_dsh]["client_os"] == "windows"
        assert by_id[fid_none]["client_channel"] == ""

        def ids(qs):
            resp = client.get(f"/api/feedback/list?{qs}", headers=self.hdr_admin)
            assert resp.status_code == 200, resp.text
            return {it["id"] for it in resp.json()["items"]}

        assert ids("channel=dsh") & {fid_dsh} and fid_ai not in ids("channel=dsh")
        assert ids("os=macos") & {fid_ai} and fid_dsh not in ids("os=macos")
        assert ids("plugin_version=2.0.0") & {fid_ai}
        assert ids("channel=unknown") & {fid_none}
        assert fid_none not in ids("channel=unknown&status=closed")
        combo = ids("channel=dsh&status=open&source=user")
        assert fid_dsh in combo and fid_ai not in combo

    def test_os_filter_accepts_alias(self):
        fid = self._mk(client_os="windows", title=f"t-{uuid.uuid4().hex[:6]}")
        r = client.get("/api/feedback/list?os=win32", headers=self.hdr_admin)
        assert r.status_code == 200, r.text
        assert fid in {it["id"] for it in r.json()["items"]}

    def test_stats_groups_and_original_groups_unchanged(self):
        before = client.get("/api/feedback/stats", headers=self.hdr_admin).json()
        for key in ("byStatus", "byCategory", "bySource",
                    "byChannel", "byOs", "byPluginVersion"):
            assert key in before, f"stats 缺分组 {key}: {sorted(before)}"

        fid = self._mk(client_channel="aishell", plugin_version="9.9.9-probe",
                       client_os="linux", category="bug",
                       title=f"t-{uuid.uuid4().hex[:6]}")
        assert fid
        after = client.get("/api/feedback/stats", headers=self.hdr_admin).json()

        assert after["byChannel"].get("aishell", 0) == before["byChannel"].get("aishell", 0) + 1
        assert after["byOs"].get("linux", 0) == before["byOs"].get("linux", 0) + 1
        assert (after["byPluginVersion"].get("9.9.9-probe", 0)
                == before["byPluginVersion"].get("9.9.9-probe", 0) + 1)
        assert after["byStatus"]["open"] == before["byStatus"]["open"] + 1
        assert after["byCategory"]["bug"] == before["byCategory"]["bug"] + 1
        assert after["bySource"]["user"] == before["bySource"]["user"] + 1

    def test_stats_unknown_bucket_merges_empty(self):
        before = client.get("/api/feedback/stats", headers=self.hdr_admin).json()
        self._mk(title=f"t-{uuid.uuid4().hex[:6]}")
        after = client.get("/api/feedback/stats", headers=self.hdr_admin).json()
        assert (after["byChannel"].get("unknown", 0)
                == before["byChannel"].get("unknown", 0) + 1)
        assert (after["byPluginVersion"].get("unknown", 0)
                == before["byPluginVersion"].get("unknown", 0) + 1)

    def test_plugin_version_literal_unknown_blanked(self):
        before = client.get("/api/feedback/stats", headers=self.hdr_admin).json()
        fid = self._mk(plugin_version="unknown", title=f"t-{uuid.uuid4().hex[:6]}")
        assert _row(fid)[2] == "", "字面量 unknown 应归一为空串（避让哨兵桶）"
        after = client.get("/api/feedback/stats", headers=self.hdr_admin).json()
        assert (after["byPluginVersion"].get("unknown", 0)
                == before["byPluginVersion"].get("unknown", 0) + 1), \
            "字面量 unknown 应并入未知桶，而不是新开同名桶"
        ids = {it["id"] for it in client.get(
            "/api/feedback/list?plugin_version=unknown",
            headers=self.hdr_admin).json()["items"]}
        assert fid in ids, "plugin_version=unknown 哨兵筛选应覆盖该条（空串桶）"

    def test_stats_by_plugin_version_top_n_bounded(self):
        from src.domains.mgmt.routes.feedback import (
            STATS_OTHER_BUCKET, STATS_VERSION_TOP_N)

        hot = f"zz-hot-{uuid.uuid4().hex[:6]}"
        for _ in range(3):
            self._mk(plugin_version=hot, title=f"t-{uuid.uuid4().hex[:6]}")
        for i in range(STATS_VERSION_TOP_N + 5):
            self._mk(plugin_version=f"trunc-{uuid.uuid4().hex[:6]}-{i}",
                     title=f"t-{uuid.uuid4().hex[:6]}")

        buckets = client.get("/api/feedback/stats",
                             headers=self.hdr_admin).json()["byPluginVersion"]
        assert hot in buckets and buckets[hot] >= 3, \
            f"Top-N 应保留计数最高的版本桶，实际 {hot}={buckets.get(hot)}"
        assert len(buckets) <= STATS_VERSION_TOP_N + 1, \
            f"byPluginVersion 桶数应被截断（实际 {len(buckets)}）"
        assert STATS_OTHER_BUCKET in buckets, "被截断的余量应归入 other 桶"
        with db_lock:
            total = db.execute(
                "SELECT COUNT(*) FROM user_feedback WHERE is_deleted=0").fetchone()[0]
        assert sum(buckets.values()) == total, \
            f"各桶计数之和({sum(buckets.values())})应等于未删除反馈总数({total})"


def test_missing_columns_degrades_instead_of_500(monkeypatch):
    from src.domains.mgmt.routes import feedback as fb

    monkeypatch.setattr(fb, "_client_ctx_columns_ready", lambda: False)
    u = _user()
    hdr = {"Authorization": f"Bearer {_jwt(u)}"}
    admin_tok, _aid = _admin_jwt()
    hdr_admin = {"Authorization": f"Bearer {admin_tok}"}
    fid = None
    try:
        r = client.post("/api/feedback", json={
            "category": "bug", "title": f"t-degrade-{uuid.uuid4().hex[:6]}",
            "description": "d", "client_channel": "dsh",
            "plugin_version": "0.5.17", "client_os": "linux"}, headers=hdr)
        assert r.status_code == 200 and "id" in r.json(), r.text
        fid = r.json()["id"]

        mine = client.get("/api/feedback/mine", headers=hdr)
        assert mine.status_code == 200
        item = [x for x in mine.json()["items"] if x["id"] == fid][0]
        assert (item["client_channel"], item["plugin_version"], item["client_os"]) \
            == ("", "", ""), "降级路径三字段必须为空串，不能 1054 或残留旧值"

        lst = client.get("/api/feedback/list?channel=dsh", headers=hdr_admin)
        assert lst.status_code == 200, lst.text
        assert client.get("/api/feedback/stats", headers=hdr_admin).status_code == 200
    finally:
        if fid:
            _cleanup(fid)


def test_stats_top_n_is_decoupled_from_page_size():
    import inspect
    import pathlib

    from src.domains.mgmt.routes import feedback as fb

    src = inspect.getsource(fb)
    assign = [ln for ln in src.splitlines() if ln.startswith("STATS_VERSION_TOP_N")]
    assert len(assign) == 1, f"应只有一处赋值，实际 {len(assign)}"
    assert "FEEDBACK_PAGE_SIZE_DEFAULT" not in assign[0], \
        "Top-N 不得复用分页默认值：改分页默认值会隐式改变统计口径"

    head_src = src[:src.index("STATS_VERSION_TOP_N")]
    assert "#4588" in head_src[-600:], \
        "Top-N 取值必须锚定 Issue #4588 的需求补充（决策口径），不能只靠本 PR 自建文档"

    doc = pathlib.Path(fb.__file__).resolve().parents[4] / "help/api/17-feedback.md"
    text = doc.read_text(encoding="utf-8")
    assert f"最多 {fb.STATS_VERSION_TOP_N} 个桶" in text, \
        "help/api/17-feedback.md 必须登记同一数字（改常量同步改文档）"
