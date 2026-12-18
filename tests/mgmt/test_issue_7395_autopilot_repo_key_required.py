"""Issue #7395：Autopilot 授权面收口（repo_key 必填 + 存量空值拒绝）。

覆盖：
- 建单空/纯空白 repo_key → 400 REPO_KEY_REQUIRED；缺省/null → 422 且带同一错误码。
- 其他字段的 422 不被追加错误码（仅 repo_key 缺省生效）。
- 绑仓即可建：仓库可见的非管理员用户建单成功；同名仓多平台仍返回 409 消歧。
- 存量空 repo_key 任务的访问路径（task/execution）→ 409 TASK_REPO_KEY_MISSING。
- update_task 禁止清空 repo_key → 400 REPO_KEY_REQUIRED。
- 盘点脚本只读且输出正确清单。
"""
import importlib.util
import json
import sqlite3
import threading

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import src.domains.mgmt.routes.autopilot as ap
from src.kernel.session_manager import db, db_lock

_UID = 7395
_REPO = "gitcode:issue7395/demo"
_AMBIG_G = "gitcode:issue7395/same"
_AMBIG_H = "github:issue7395/same"


def _seed_repo(repo_key, full_name, user_id=_UID, is_admin=0):
    owner, name = full_name.split("/", 1)
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (repo_key, owner, name, full_name))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, owner, name, is_admin) "
            "VALUES (?,?,?,?,?)",
            (user_id, repo_key, owner, name, is_admin))
        db.commit()


def _cleanup():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM autopilot_tasks WHERE name LIKE 'i7395_%'")
        c.execute("DELETE FROM managed_repos WHERE repo_key IN (?,?,?)",
                  (_REPO, _AMBIG_G, _AMBIG_H))
        c.execute("DELETE FROM user_repos WHERE repo_key IN (?,?,?)",
                  (_REPO, _AMBIG_G, _AMBIG_H))
        db.commit()


@pytest.fixture
def api_client():
    _cleanup()
    from src.api.deps import get_current_user
    from src.api.main import app
    app.dependency_overrides[get_current_user] = lambda: {
        "id": _UID, "username": "issue7395_user", "auth_type": "jwt"}
    try:
        with TestClient(app) as cli:
            yield cli
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        _cleanup()


def _body(repo_key="__omit__"):
    body = {"name": "i7395_task", "instruction": "检查 stale issue", "cron": "0 9 * * *"}
    if repo_key != "__omit__":
        body["repo_key"] = repo_key
    return body


# ---------- 建单校验 ----------

def test_create_missing_repo_key_422_with_stable_code(api_client):
    r = api_client.post("/api/autopilot/tasks", json=_body())
    assert r.status_code == 422, r.text
    assert r.json().get("error_code") == "REPO_KEY_REQUIRED"
    assert "repo_key" in json.dumps(r.json()["detail"])


def test_create_null_repo_key_422_with_stable_code(api_client):
    r = api_client.post("/api/autopilot/tasks", json=_body(None))
    assert r.status_code == 422, r.text
    assert r.json().get("error_code") == "REPO_KEY_REQUIRED"


@pytest.mark.parametrize("blank", ["", "   "])
def test_create_blank_repo_key_400(api_client, blank):
    r = api_client.post("/api/autopilot/tasks", json=_body(blank))
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error_code"] == "REPO_KEY_REQUIRED"


def test_other_validation_error_has_no_repo_key_code(api_client):
    body = _body(_REPO)
    body["name"] = "   "
    r = api_client.post("/api/autopilot/tasks", json=body)
    assert r.status_code == 422, r.text
    assert "error_code" not in r.json()


# ---------- 绑仓即可建 / 平台消歧 ----------

def test_visible_non_admin_user_can_create(api_client):
    _seed_repo(_REPO, "issue7395/demo", is_admin=0)
    r = api_client.post("/api/autopilot/tasks", json=_body(_REPO))
    assert r.status_code == 200, r.text
    with db_lock:
        row = db.cursor().execute(
            "SELECT repo_key FROM autopilot_tasks WHERE id=?", (r.json()["id"],)).fetchone()
    assert row[0] == _REPO


def test_same_name_multi_platform_still_ambiguous(api_client):
    _seed_repo(_AMBIG_G, "issue7395/same")
    _seed_repo(_AMBIG_H, "issue7395/same")
    r = api_client.post("/api/autopilot/tasks", json=_body("issue7395/same"))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["error_code"] == "REPO_PLATFORM_AMBIGUOUS"
    assert set(r.json()["detail"]["candidates"]) == {_AMBIG_G, _AMBIG_H}


# ---------- 存量空 repo_key 访问收紧 ----------

@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    conn = sqlite3.connect(str(tmp_path / "i7395.db"))
    conn.execute(
        "CREATE TABLE autopilot_tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "name TEXT NOT NULL, repo_key TEXT NOT NULL DEFAULT '', instruction TEXT DEFAULT '', "
        "cron TEXT DEFAULT '0 9 * * *', max_retry INTEGER DEFAULT 3, enabled INTEGER DEFAULT 1, "
        "created_by INTEGER DEFAULT 0, updated_at TEXT DEFAULT '', "
        "engine_runtime_ids TEXT DEFAULT '', engine_runtime_uids TEXT DEFAULT '', "
        "custom_fields TEXT DEFAULT '', work_branch TEXT DEFAULT '', "
        "dispatch_state TEXT NOT NULL DEFAULT '', dispatch_state_reason TEXT NOT NULL DEFAULT '', "
        "dispatch_state_at TEXT NOT NULL DEFAULT '')")
    conn.commit()
    lock = threading.RLock()
    monkeypatch.setattr(ap, "db", conn, raising=True)
    monkeypatch.setattr(ap, "db_lock", lock, raising=True)
    monkeypatch.setattr(ap, "check_repo_access", lambda *a, **k: None, raising=True)
    return conn


def test_check_task_access_rejects_empty_repo_key(temp_db):
    temp_db.execute("INSERT INTO autopilot_tasks (name, repo_key) VALUES ('i7395_legacy','')")
    temp_db.commit()
    user = {"id": _UID, "username": "issue7395_user"}
    with pytest.raises(HTTPException) as ei:
        ap._check_task_access(user, 1)
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "TASK_REPO_KEY_MISSING"


def test_check_exec_access_rejects_empty_repo_key(temp_db, monkeypatch):
    temp_db.execute("INSERT INTO autopilot_tasks (name, repo_key) VALUES ('i7395_legacy','')")
    temp_db.commit()
    monkeypatch.setattr(ap._rt_ap, "read_one_any",
                        lambda *a, **k: (11, 1), raising=True)
    user = {"id": _UID, "username": "issue7395_user"}
    with pytest.raises(HTTPException) as ei:
        ap._check_exec_access(user, 11)
    assert ei.value.status_code == 409
    assert ei.value.detail["error_code"] == "TASK_REPO_KEY_MISSING"


def test_check_exec_access_deleted_task_is_404(temp_db, monkeypatch):
    monkeypatch.setattr(ap._rt_ap, "read_one_any",
                        lambda *a, **k: (11, 999), raising=True)
    user = {"id": _UID, "username": "issue7395_user"}
    with pytest.raises(HTTPException) as ei:
        ap._check_exec_access(user, 11)
    assert ei.value.status_code == 404


def test_check_task_access_allows_valid_repo_key(temp_db):
    temp_db.execute("INSERT INTO autopilot_tasks (name, repo_key) VALUES ('i7395_ok', ?)",
                    (_REPO,))
    temp_db.commit()
    got = ap._check_task_access({"id": _UID, "username": "u"}, 1)
    assert got["repo_key"] == _REPO


# ---------- update 禁止清空 ----------

def test_update_blank_repo_key_rejected_and_not_persisted(temp_db):
    temp_db.execute("INSERT INTO autopilot_tasks (name, repo_key, instruction) VALUES ('i7395_ok', ?, 'x')",
                    (_REPO,))
    temp_db.commit()
    user = {"id": _UID, "username": "issue7395_user"}
    with pytest.raises(HTTPException) as ei:
        ap.update_task(1, ap.UpdateTaskBody(repo_key="  "), user)
    assert ei.value.status_code == 400
    assert ei.value.detail["error_code"] == "REPO_KEY_REQUIRED"
    assert temp_db.execute("SELECT repo_key FROM autopilot_tasks WHERE id=1").fetchone()[0] == _REPO


# ---------- 盘点脚本 ----------

def _load_audit_module():
    spec = importlib.util.spec_from_file_location(
        "audit_autopilot_repo_key",
        "scripts/audit_autopilot_repo_key.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_audit_script_lists_empty_repo_key_only(tmp_path, monkeypatch, capsys):
    conn = sqlite3.connect(str(tmp_path / "audit.db"))
    conn.execute(
        "CREATE TABLE autopilot_tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, "
        "repo_key TEXT DEFAULT '', enabled INTEGER DEFAULT 1, cron TEXT, created_by INTEGER, created_at TEXT)")
    conn.executemany(
        "INSERT INTO autopilot_tasks (name, repo_key, enabled, cron, created_by, created_at) "
        "VALUES (?,?,?,?,?,?)",
        [("empty", "", 1, "0 9 * * *", 7, "2026-12-01"),
         ("blank", "   ", 0, "0 8 * * *", 8, "2026-12-02"),
         ("ok", "gitcode:o/r", 1, "0 7 * * *", 9, "2026-12-03")])
    conn.commit()

    mod = _load_audit_module()
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", conn, raising=True)
    monkeypatch.setattr(sm, "db_lock", threading.RLock(), raising=True)
    monkeypatch.setattr("sys.argv", ["audit_autopilot_repo_key.py", "--json"])

    assert mod.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] == 2
    assert {t["name"] for t in out["tasks"]} == {"empty", "blank"}
    assert all(t["repo_key"].strip() == "" for t in out["tasks"])
    # 只读：行数未变
    assert conn.execute("SELECT COUNT(*) FROM autopilot_tasks").fetchone()[0] == 3