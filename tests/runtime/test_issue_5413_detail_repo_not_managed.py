"""Issue #5413：`issues detail` 未托管仓库返回 403 REPO_NOT_MANAGED 而非误导性 404。

覆盖：
- 未托管/未关联仓库 → 403 `error_code=REPO_NOT_MANAGED`，文案明确「未托管/未关联」，
  suggestion 提示先托管/关联或改用 `grape git-repo issues get` 直连；
- 未托管判定发生在读台账聚合与 VCS 兜底之前（快速失败，不误报「GitCode 侧无此 Issue」）；
- 已托管仓库 + 台账/VCS 确无该 Issue → 保持 404 `issue_not_found`（含 Retry-After 头）；
- 已托管仓库 + 台账命中 → 正常 200 详情读取不受影响。
"""
import os
import uuid
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.routes import issues as issues_mod
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

UNMANAGED_OWNER = "i5413_unmanaged"
UNMANAGED_REPO = "repo"
UNMANAGED_KEY = f"gitcode:{UNMANAGED_OWNER}/{UNMANAGED_REPO}"

MANAGED_OWNER = "i5413_managed"
MANAGED_REPO = "repo"
MANAGED_KEY = f"gitcode:{MANAGED_OWNER}/{MANAGED_REPO}"

_uid = None


def _jwt_headers():
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return {"Authorization": "Bearer " + create_access_token(
        _uid["id"], _uid["username"], get_token_version(_uid["id"]))}


def _init_db():
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        for _rk in (UNMANAGED_KEY, MANAGED_KEY):
            c.execute("DELETE FROM managed_repos WHERE repo_key=?", (_rk,))
            c.execute("DELETE FROM events WHERE repo_key=?", (_rk,))
            c.execute("DELETE FROM issue WHERE repo_key=?", (_rk,))
            try:
                c.execute("DELETE FROM issue_state WHERE repo_key=?", (_rk,))
            except Exception:
                pass
        db.commit()


def setup_module():
    global _uid
    from src.domains.mgmt.auth import grape_account_db
    _init_db()
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE username='i5413_user'")
        db.commit()
    _uid = grape_account_db.create_grape_account(
        "i5413_user", email=None, password=uuid.uuid4().hex)
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("i5413_user")
    with db_lock:
        c = db.cursor()
        # 已托管仓登记；未托管仓刻意不登记。
        c.execute("INSERT OR REPLACE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (MANAGED_KEY, MANAGED_OWNER, MANAGED_REPO,
                   f"{MANAGED_OWNER}/{MANAGED_REPO}"))
        db.commit()


def teardown_module():
    _init_db()
    if _uid:
        from src.domains.mgmt.auth import grape_account_db
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        db.cursor().execute("DELETE FROM grape_accounts WHERE username='i5413_user'")
        db.commit()


def _seed_issue(number, repo_key=MANAGED_KEY):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, "
            "task_description, status, stage, owner_agent) "
            "VALUES (0,'',?,?,?,?,?,?,?)",
            (repo_key, number, "已托管仓需求", "d", "active", "qa", "qa"))
        db.commit()


class TestUnmanagedRepo:
    def test_unmanaged_detail_returns_403_repo_not_managed(self):
        # 断言未托管判定先于任何台账/VCS 读取：聚合助手若被调用则用例失败。
        with patch.object(issues_mod, "_issue_stage_map",
                          side_effect=AssertionError("must fail before ledger aggregate")), \
             patch.object(issues_mod, "_vcs_issue_lookup",
                          side_effect=AssertionError("must fail before vcs lookup")), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   side_effect=AssertionError("must fail before vcs fallback")):
            r = client.get(
                f"/api/issues/{UNMANAGED_OWNER}/{UNMANAGED_REPO}/9001",
                headers=_jwt_headers())
        assert r.status_code == 403, r.text
        det = r.json()["detail"]
        assert det["code"] == 403
        assert det["error_code"] == "REPO_NOT_MANAGED"
        assert det["reason"] == "repo_not_managed"
        assert "未托管" in det["message"] or "未关联" in det["message"]
        assert "git-repo issues get" in det["suggestion"]
        assert det["host_required"] is True
        assert det["repo"] == f"{UNMANAGED_OWNER}/{UNMANAGED_REPO}"

    def test_unmanaged_detail_is_not_misleading_404(self):
        r = client.get(
            f"/api/issues/{UNMANAGED_OWNER}/{UNMANAGED_REPO}/9002",
            headers=_jwt_headers())
        assert r.status_code != 404
        assert r.status_code == 403


class TestManagedRepo:
    def test_managed_ledger_missing_still_404_issue_not_found(self):
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   return_value=("missing", {})):
            r = client.get(
                f"/api/issues/{MANAGED_OWNER}/{MANAGED_REPO}/9003",
                headers=_jwt_headers())
        assert r.status_code == 404, r.text
        det = r.json()["detail"]
        assert det["error_code"] == "issue_not_found"
        assert det["reason"] == "issue_not_found"
        assert "Retry-After" in r.headers

    def test_managed_ledger_hit_returns_200_without_vcs(self):
        _seed_issue(9004)
        # 台账命中：存在性解析不再走 VCS 兜底（`_issue_state_labels` 的 state/labels
        # 读回是独立增强链路，给它一个空结果即可）。
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   side_effect=AssertionError("ledger hit must not call vcs fallback")):
            r = client.get(
                f"/api/issues/{MANAGED_OWNER}/{MANAGED_REPO}/9004",
                headers=_jwt_headers())
        assert r.status_code == 200, r.text
        assert r.json()["number"] == 9004


class TestHostedProbeFailure:
    def test_probe_exception_fails_open_instead_of_403(self):
        """托管探针不可判定（非等锁异常）→ 失败开放，不新增 403（#4246 读兼容口径）。"""
        _seed_issue(9005, repo_key=UNMANAGED_KEY)
        with patch("src.domains.mgmt.user.db.managed_repo_exists_any_ci",
                   side_effect=RuntimeError("probe unavailable")), \
             patch.object(issues_mod, "_vcs_issue_lookup", return_value=None):
            r = client.get(
                f"/api/issues/{UNMANAGED_OWNER}/{UNMANAGED_REPO}/9005",
                headers=_jwt_headers())
        assert r.status_code != 403, r.text
        assert r.status_code == 200, r.text

    def test_probe_lock_timeout_maps_to_503_retry_after(self):
        """托管探针等锁超预算 → 原样上抛，交 #4295 处理器返回 503 + Retry-After。"""
        from src.kernel.db_lock_metrics import LockAcquireTimeout
        with patch("src.domains.mgmt.user.db.managed_repo_exists_any_ci",
                   side_effect=LockAcquireTimeout(timeout=0.01, waited=5.0)):
            r = client.get(
                f"/api/issues/{UNMANAGED_OWNER}/{UNMANAGED_REPO}/9006",
                headers=_jwt_headers())
        assert r.status_code == 503, r.text
        assert "Retry-After" in r.headers
        assert r.json()["reason"] == "db_lock_acquire_timeout"
