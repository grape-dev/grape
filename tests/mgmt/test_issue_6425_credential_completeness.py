"""Issue #6425：已托管仓库凭据完整性（半截托管 → credential_missing）。

覆盖：
- 完整性口径（webhook + 验签密钥 + 推送凭据）；
- webhook 已建但缺推送凭据 → 列表不再 is_hosted，输出 credential_missing；
- 补绑托管人后状态重算恢复；
- 存量巡检脚本默认 dry-run。
"""
import importlib.util
import os
import sys

import pytest

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.session_manager import db, db_lock  # noqa: E402

RK_MISSING = "gitcode:c6425/missing"
RK_HOST = "gitcode:c6425/host"
RK_BOT = "gitcode:c6425/bot"
_KEYS = (RK_MISSING, RK_HOST, RK_BOT)


@pytest.fixture(scope="session", autouse=True)
def _ensure_tables():
    from src.api import db_setup
    db_setup.init_database()


@pytest.fixture(autouse=True)
def _clean():
    def _wipe():
        with db_lock:
            c = db.cursor()
            for sql in (
                "DELETE FROM managed_repos WHERE repo_key IN (?,?,?)",
                "DELETE FROM grape_t_repo_credentials WHERE repo_key IN (?,?,?)",
            ):
                try:
                    c.execute(sql, _KEYS)
                except Exception:
                    pass
            db.commit()

    _wipe()
    yield
    _wipe()


def _insert(repo_key, webhook_id=0, host_user_id="", webhook_secret=""):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, host_user_id, webhook_secret) VALUES (?,?,?,?,?,?,?)",
            (repo_key, owner, name, f"{owner}/{name}", webhook_id, host_user_id, webhook_secret))
        db.commit()


def _seed_rc(repo_key, *rows):
    from datetime import datetime
    from src.domains.insight import public as ins
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for cred_type, value in rows:
        ins.upsert_repo_credential_value(repo_key, cred_type, value, now)


def _repo(repo_key):
    owner, name = repo_key.split(":", 1)[1].split("/", 1)
    return {"repo_key": repo_key, "full_name": f"{owner}/{name}", "owner": owner,
            "name": name, "description": "", "is_admin": True}


class TestCredentialState:
    def test_webhook_only_is_incomplete(self):
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_MISSING, webhook_id=123)
        st = managed_repo_credential_state(RK_MISSING)
        assert st["has_webhook"] is True
        assert st["has_push"] is False
        assert st["complete"] is False
        assert "push_credential" in st["missing"]

    def test_host_user_with_secret_is_complete(self):
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_HOST, webhook_id=123, host_user_id="user-1", webhook_secret="wh-secret")
        st = managed_repo_credential_state(RK_HOST)
        assert st["complete"] is True
        assert st["missing"] == []

    def test_repo_bot_credential_completes_push_and_secret(self):
        """路径 A：仓库级 bot token 既作推送凭据，也作 webhook 验签口令。"""
        from src.domains.mgmt.user.db import managed_repo_credential_state
        _insert(RK_BOT, webhook_id=123)
        _seed_rc(RK_BOT, ("bot", "enc-bot"))
        st = managed_repo_credential_state(RK_BOT)
        assert st["has_push"] is True
        assert st["has_secret"] is True
        assert st["complete"] is True

    def test_unmanaged_returns_none(self):
        from src.domains.mgmt.user.db import managed_repo_credential_state
        assert managed_repo_credential_state("gitcode:c6425/none") is None


class TestReconcile:
    def test_marks_then_clears_after_bind(self):
        from src.domains.mgmt.user.db import (
            reconcile_credential_host_status, set_managed_repo_host_user,
            get_host_status)
        _insert(RK_MISSING, webhook_id=123, webhook_secret="wh-secret")
        reconcile_credential_host_status(RK_MISSING)
        assert get_host_status(RK_MISSING) == "credential_missing"
        # 补绑托管人（其用户凭据已在上游校验过）→ 完整
        set_managed_repo_host_user(RK_MISSING, "user-1")
        st = reconcile_credential_host_status(RK_MISSING)
        assert st["complete"] is True
        assert get_host_status(RK_MISSING) == ""


class TestFilterRepos:
    def test_half_hosted_not_hosted(self):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_MISSING, webhook_id=123)
        rows = repos_mod._filter_repos(6425, [_repo(RK_MISSING)], org_id="")
        row = rows[0]
        assert row["is_hosted"] is False
        assert row["credential_missing"] is True
        assert "push_credential" in row["credential_missing_fields"]
        assert row["host_status"] == "credential_missing"

    def test_complete_still_hosted(self):
        from src.domains.mgmt.routes import repos as repos_mod
        _insert(RK_HOST, webhook_id=123, host_user_id="user-1", webhook_secret="wh-secret")
        rows = repos_mod._filter_repos(6425, [_repo(RK_HOST)], org_id="")
        row = rows[0]
        assert row["is_hosted"] is True
        assert row["credential_missing"] is False
        assert row["host_status"] != "credential_missing"


class TestRepairScript:
    def _load(self):
        path = os.path.join(os.path.dirname(__file__), "..", "..",
                            "scripts", "repair_credential_missing_repos.py")
        spec = importlib.util.spec_from_file_location("repair_cred_6425", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_defaults_to_dry_run(self):
        mod = self._load()
        args = mod._parser().parse_args([])
        assert args.execute is False
        assert args.limit == 0

    def test_dry_run_reports_without_marking(self):
        from src.domains.mgmt.user.db import get_host_status
        mod = self._load()
        _insert(RK_MISSING, webhook_id=123)
        report = mod.scan_credential_missing(dry_run=True)
        item = [i for i in report["items"] if i["repo_key"] == RK_MISSING]
        assert item and item[0]["missing"]
        assert get_host_status(RK_MISSING) == ""