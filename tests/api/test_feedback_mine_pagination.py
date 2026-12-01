"""Issue #5012 — `GET /api/feedback/mine` 分页基数 1-based 回归。

缺陷：page 原为 0-based 且无基数标注，调用方按 1..total_pages 遍历会整页
漏掉最新 feedback（page 0）。本用例锁定：

- size=100 / total=220：page=1 最新 100 条（items[0] 为全库最新）、
  page=2 次新 100 条、page=3 剩余 20 条、page=4 空且不越界读取；
- total_pages=3 与合法范围 1..3 一致，page 回显请求值；
- page=0 / page<0 → 422；
- OpenAPI `page` 参数 minimum=1、default=1、description 标注 1-based；
- 同文件 `feedback/list`（admin）保持 0-based，并在描述中显式标注基数。
"""
import os
import uuid
from datetime import datetime, timedelta

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

TOTAL = 220
SIZE = 100


def _user():
    name = f"fb_page_{uuid.uuid4().hex[:6]}"
    u = grape_account_db.create_grape_account(name, email="", password="pw")
    assert u, "创建测试账号失败"
    return u["id"], u["username"]


def _jwt(uid, username):
    return create_access_token(uid, username, grape_account_db.get_token_version(uid))


def _admin_jwt():
    name = f"adm_page_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, 0, "", "admin"), aid


def _seed(uid, username, n=TOTAL):
    """按 created_at 递增写入 n 条反馈，返回 id 列表（升序 = 由旧到新）。"""
    base = datetime(2026, 11, 1, 0, 0, 0)
    fids = []
    with db_lock:
        c = db.cursor()
        for i in range(n):
            ts = (base + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S")
            c.execute(
                "INSERT INTO user_feedback "
                "(user_id, username, category, title, description, status, source, created_at) "
                "VALUES (?,?,?,?,?, 'open', 'user', ?)",
                (uid, username, "bug", f"page-{i}", "desc", ts))
            fids.append(c.lastrowid)
        db.commit()
    return fids


def _cleanup(fids):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.commit()


class TestFeedbackMinePagination:
    def setup_method(self):
        self.uid, self.username = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.uid, self.username)}"}
        self.fids = _seed(self.uid, self.username)

    def teardown_method(self):
        _cleanup(self.fids)

    def _get(self, **params):
        r = client.get("/api/feedback/mine", headers=self.hdr, params=params)
        assert r.status_code == 200, r.text
        return r.json()

    def test_page_bases_are_1_based(self):
        """page=1 是最新页，page 回显 1，total_pages 与 total 正确。"""
        body = self._get(page=1, size=SIZE)
        newest_first = list(reversed(self.fids))
        assert body["page"] == 1
        assert body["total"] == TOTAL
        assert body["total_pages"] == 3
        assert len(body["items"]) == SIZE
        assert body["items"][0]["id"] == newest_first[0]
        assert [it["id"] for it in body["items"]] == newest_first[:SIZE]

    def test_pages_cover_all_rows_without_gap(self):
        """1..total_pages 遍历恰好覆盖全部记录，无遗漏无重复。"""
        total_pages = self._get(page=1, size=SIZE)["total_pages"]
        seen = []
        for p in range(1, total_pages + 1):
            body = self._get(page=p, size=SIZE)
            assert body["page"] == p
            seen.extend(it["id"] for it in body["items"])
        assert seen == list(reversed(self.fids))

    def test_page_2_is_second_newest_batch(self):
        newest_first = list(reversed(self.fids))
        body = self._get(page=2, size=SIZE)
        assert len(body["items"]) == SIZE
        assert [it["id"] for it in body["items"]] == newest_first[SIZE:2 * SIZE]

    def test_last_page_holds_remaining_rows(self):
        newest_first = list(reversed(self.fids))
        body = self._get(page=3, size=SIZE)
        assert len(body["items"]) == TOTAL - 2 * SIZE
        assert [it["id"] for it in body["items"]] == newest_first[2 * SIZE:]

    def test_page_beyond_total_pages_is_empty(self):
        body = self._get(page=4, size=SIZE)
        assert body["items"] == []
        assert body["page"] == 4
        assert body["total"] == TOTAL
        assert body["total_pages"] == 3

    def test_page_zero_and_negative_rejected(self):
        for bad in (0, -1):
            r = client.get("/api/feedback/mine", headers=self.hdr,
                           params={"page": bad, "size": SIZE})
            assert r.status_code == 422, f"page={bad} 应被拒: {r.text}"

    def test_degraded_branch_keeps_page_and_total_pages(self, monkeypatch):
        """降级分支（DB 异常）也必须回 `page`/`total_pages`——遍历式调用方拿得到边界。"""
        from src.domains.mgmt.routes import feedback as feedback_routes

        class _BoomLock:
            def __enter__(self):
                raise RuntimeError("simulated db failure")

            def __exit__(self, *exc):
                return False

        monkeypatch.setattr(feedback_routes, "db_lock", _BoomLock())
        body = self._get(page=2, size=SIZE)
        assert body["items"] == [] and body["total"] == 0
        assert body["page"] == 2
        assert body["total_pages"] == 1
        assert "simulated db failure" in body["error"]


class TestFeedbackMineOpenAPIContract:
    def test_page_param_declares_1_based(self):
        schema = client.get("/openapi.json").json()
        op = schema["paths"]["/api/feedback/mine"]["get"]
        page = next(p for p in op["parameters"] if p["name"] == "page")
        assert page["schema"]["minimum"] == 1
        assert page["schema"]["default"] == 1
        hint = page.get("description") or ""
        assert "1-based" in hint or "从 1 开始" in hint
        assert "1..total_pages" in (op.get("description") or "")

    def test_feedback_list_stays_0_based_and_documented(self):
        """管理端点不进公开契约，但必须显式标注 0-based 与合法范围。"""
        from src.domains.mgmt.routes import feedback as feedback_routes
        assert "/api/feedback/list" not in client.get("/openapi.json").json()["paths"]
        route = next(r for r in feedback_routes.router.routes
                     if getattr(r, "path", "") == "/api/feedback/list")
        description = route.description or ""
        assert "0-based" in description
        # total=0 时 `0..ceil(total/size)-1` 会退化为 `0..-1`；合法范围必须对空集仍可达最后一页
        assert "max(1,ceil(total/size))-1" in description
        page_param = next(p for p in route.dependant.query_params if p.name == "page")
        assert "max(1,ceil(total/size))-1" in (page_param.field_info.description or "")
        admin_token, admin_id = _admin_jwt()
        try:
            r = client.get("/api/feedback/list", headers={"Authorization": f"Bearer {admin_token}"},
                           params={"page": 0, "size": 1})
            assert r.status_code == 200
            assert r.json()["page"] == 0
        finally:
            with db_lock:
                db.execute("DELETE FROM admin_accounts WHERE id=?", (admin_id,))
                db.commit()