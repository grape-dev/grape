"""Issue #6158：任务提交绑定（commit binding）写入 / 权威读回 + tasks current 字段。

覆盖：
- POST /api/tasks/commit-binding 首写 / expected_old_sha CAS 冲突 409 / head 前进后 CAS 更新；
- GET /api/tasks/commit-binding 独立读回（会话 + API Key/JWT 仓库作用域）；
- tasks current 返回 workspace_id + task_sha + runtime_binding 根因/恢复路径（不静默 null）；
- repos workspace?task_id= 回传隔离工作区；
- 认领侧真实工作区入口（record_commit_binding_from_workspace 读真实 git HEAD sha/ref）；
- 工作区与任务记录同时落后（workspace_path_absent）、其他工作区保护（跨 task CAS 不覆盖）；
- CAS 并发（两写者同 expected_old_sha 只有一个成功、无丢失更新）；
- 读失败区分（DB 故障 → read_error 根因，不被误报缺失；GET 503）；
- GET 路由透传 repo/issue/agent 上下文（派生工作区回退与 tasks current 同口径）；
- 唯一键冲突分类（仅唯一键归一为 CAS 冲突，其它 DB 故障原样上抛）；
- SRE merged_sha 校验（commit_on_ref 目标分支前进/分叉/fail-closed）；
- direct 认领入口真实调用链（建树成功后写绑定）。
"""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.auth_sdk import auth_token
from src.domains.mgmt.auth import grape_account_db
from src.domains.runtime.engine.commit_binding import (
    CommitBindingConflict,
    CommitBindingReadError,
    commit_binding_view,
    commit_on_ref,
    read_commit_binding,
    record_commit_binding_from_workspace,
    write_commit_binding,
)
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

_REPO = "gitcode:o/r"
_TASK_SEQ = 0


def _new_task(repo_key=_REPO, issue_id="#5", agent_type="coding"):
    global _TASK_SEQ
    _TASK_SEQ += 1
    task_id = f"t_cb6158_{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, agent_type, skill, prompt, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (task_id, f"sess-{_TASK_SEQ}", 1, 6000 + _TASK_SEQ, issue_id, repo_key,
             agent_type, "issue-advance", "prompt", "running"))
        db.commit()
    return task_id


def _session_tk(task_id, repo_key=_REPO):
    return auth_token.issue_session_token(
        session_key=task_id, repo_key=repo_key, agent_type="coding", user_id=0)


def _headers(tk):
    return {"Authorization": f"Bearer {tk}"}


def _tmp_workspace():
    d = tempfile.mkdtemp(prefix="cb6158_")
    os.makedirs(os.path.join(d, "sub"), exist_ok=True)
    with open(os.path.join(d, "sub", "f.txt"), "w", encoding="utf-8") as f:
        f.write("x")
    return d


def _git_init_commit(d):
    subprocess.run(["git", "init", "-q", d], check=True)
    subprocess.run(["git", "-C", d, "add", "."], check=True)
    subprocess.run(
        ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.com",
         "commit", "-q", "-m", "init"], check=True)
    sha = subprocess.check_output(
        ["git", "-C", d, "rev-parse", "HEAD"]).decode().strip()
    ref = subprocess.check_output(
        ["git", "-C", d, "rev-parse", "--abbrev-ref", "HEAD"]).decode().strip()
    return sha, ref


def test_commit_binding_write_get_roundtrip():
    task_id = _new_task()
    ws = _tmp_workspace()
    r = client.post("/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)),
                    json={"workspace_id": ws, "task_sha": "a" * 40,
                          "head_ref": "feat/issue-5", "base_ref": "weekly-mys",
                          "expected_old_sha": ""})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["binding"]["task_id"] == task_id
    assert body["binding"]["workspace_id"] == os.path.realpath(ws)
    assert body["binding"]["task_sha"] == "a" * 40
    assert body["runtime_binding"] == "verified"

    g = client.get("/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)))
    assert g.status_code == 200, g.text
    view = g.json()
    assert view["binding"]["task_id"] == task_id
    assert view["binding"]["workspace_id"] == os.path.realpath(ws)
    assert view["binding"]["task_sha"] == "a" * 40
    assert view["binding"]["head_ref"] == "feat/issue-5"
    assert view["binding"]["base_ref"] == "weekly-mys"
    assert view["runtime_binding"] == "verified"


def test_commit_binding_cas_conflict_and_head_advance():
    task_id = _new_task()
    ws = _tmp_workspace()
    tk = _session_tk(task_id)
    first = client.post("/api/tasks/commit-binding", headers=_headers(tk),
                        json={"workspace_id": ws, "task_sha": "1" * 40,
                              "expected_old_sha": ""})
    assert first.status_code == 200

    # 同 expected_old_sha 重放（非首写）→ 409 结构化错误码
    stale = client.post("/api/tasks/commit-binding", headers=_headers(tk),
                        json={"workspace_id": ws, "task_sha": "2" * 40,
                              "expected_old_sha": ""})
    assert stale.status_code == 409
    detail = stale.json()["detail"]
    assert detail["error_code"] == "COMMIT_BINDING_CONFLICT"
    assert detail["current_task_sha"] == "1" * 40

    # head 前进：旧 sha 作为 expected_old_sha 可更新
    adv = client.post("/api/tasks/commit-binding", headers=_headers(tk),
                      json={"workspace_id": ws, "task_sha": "2" * 40,
                            "expected_old_sha": "1" * 40})
    assert adv.status_code == 200
    assert adv.json()["binding"]["task_sha"] == "2" * 40

    # 落后基线再写 → 409 且回报当前 sha（调用方重读后重试）
    behind = client.post("/api/tasks/commit-binding", headers=_headers(tk),
                         json={"workspace_id": ws, "task_sha": "3" * 40,
                               "expected_old_sha": "1" * 40})
    assert behind.status_code == 409
    assert behind.json()["detail"]["current_task_sha"] == "2" * 40


def test_commit_binding_other_workspace_protection():
    a = _new_task()
    b = _new_task()
    ws = _tmp_workspace()
    write_commit_binding(task_id=a, workspace_id=ws, task_sha="a" * 40,
                         expected_old_sha="")
    # 任务 B 无绑定行，携 A 的 sha 作 expected_old_sha 不得覆盖 A，且 fail-closed
    try:
        write_commit_binding(task_id=b, workspace_id=ws, task_sha="b" * 40,
                             expected_old_sha="a" * 40)
    except CommitBindingConflict as e:
        assert e.reason == "binding_not_found"
    else:
        raise AssertionError("cross-task expected_old_sha should conflict")
    # A 的记录未被改写
    g = client.get("/api/tasks/commit-binding", headers=_headers(_session_tk(a)))
    assert g.json()["binding"]["task_sha"] == "a" * 40


def test_commit_binding_workspace_absent_root_cause():
    task_id = _new_task()
    ws = _tmp_workspace()
    write_commit_binding(task_id=task_id, workspace_id=ws, task_sha="c" * 40,
                         expected_old_sha="")
    shutil.rmtree(ws)
    g = client.get("/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)))
    assert g.status_code == 200
    v = g.json()
    assert v["runtime_binding"] == "unverified"
    assert v["runtime_binding_reason"] == "workspace_path_absent"
    assert v["runtime_binding_recovery"]


def test_tasks_current_includes_workspace_and_task_sha():
    task_id = _new_task()
    ws = _tmp_workspace()
    sha, ref = _git_init_commit(ws)
    b = record_commit_binding_from_workspace(
        task_id=task_id, repo_key=_REPO, workspace_dir=ws,
        base_ref="weekly-mys", token="", expected_old_sha=None)
    assert b["task_sha"] == sha
    assert b["head_ref"] == ref

    # 本地未提交变更不得被误记为新的 task_sha（HEAD 仍守恒）
    with open(os.path.join(ws, "sub", "f.txt"), "a", encoding="utf-8") as f:
        f.write("local-uncommitted")
    b2 = record_commit_binding_from_workspace(
        task_id=task_id, repo_key=_REPO, workspace_dir=ws,
        base_ref="weekly-mys", token="", expected_old_sha=None)
    assert b2["task_sha"] == sha

    r = client.get("/api/tasks/current", headers=_headers(_session_tk(task_id)))
    assert r.status_code == 200
    t = r.json()["task"]
    assert t["workspace_id"] == os.path.realpath(ws)
    assert t["task_sha"] == sha
    assert t["head_ref"] == ref
    assert t["runtime_binding"] == "verified"
    assert t["runtime_binding_reason"] == ""


def test_tasks_current_unverified_not_silent_null():
    task_id = _new_task()
    r = client.get("/api/tasks/current", headers=_headers(_session_tk(task_id)))
    assert r.status_code == 200
    t = r.json()["task"]
    assert t["runtime_binding"] == "unverified"
    assert t["runtime_binding_reason"]
    assert t["runtime_binding_recovery"]
    assert t["task_sha"] == ""


def test_commit_binding_get_via_api_key_repo_scope():
    task_id = _new_task()
    ws = _tmp_workspace()
    write_commit_binding(task_id=task_id, workspace_id=ws, task_sha="d" * 40,
                         expected_old_sha="")

    acct = grape_account_db.create_grape_account(
        f"cb_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    uid = acct["id"]
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name) VALUES (?,?,?,?)", (_REPO, "o", "r", "o/r"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) "
            "VALUES (?,?,1,1)", (uid, _REPO))
        db.commit()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (uid,))
        _ver_row = c.fetchone()
    jwt = create_access_token(uid, acct.get("username") or f"u{uid}",
                              _ver_row[0] if _ver_row else 0)
    r = client.get(f"/api/tasks/commit-binding?task_id={task_id}",
                   headers={"Authorization": f"Bearer {jwt}"})
    assert r.status_code == 200, r.text
    assert r.json()["binding"]["task_sha"] == "d" * 40

    # 非托管仓库 → 403（不泄露任务内容）
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM user_repos WHERE user_id=? AND repo_key=?", (uid, _REPO))
        db.commit()
    r2 = client.get(f"/api/tasks/commit-binding?task_id={task_id}",
                    headers={"Authorization": f"Bearer {jwt}"})
    assert r2.status_code == 403


def test_repos_workspace_task_filter():
    task_id = _new_task()
    ws = _tmp_workspace()
    write_commit_binding(task_id=task_id, workspace_id=ws, task_sha="e" * 40,
                         head_ref="feat/issue-5", base_ref="weekly-mys",
                         expected_old_sha="")
    owner_repo = _REPO.split(":", 1)[1]
    r = client.get(
        f"/api/repos/{owner_repo}/workspace?task_id={task_id}",
        headers=_headers(_session_tk(task_id)))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["task_id"] == task_id
    assert body["workspace_id"] == os.path.realpath(ws)
    assert body["task_workspace"] == os.path.realpath(ws)
    assert body["task_sha"] == "e" * 40
    assert body["runtime_binding"] == "verified"

    r2 = client.get(
        f"/api/repos/{owner_repo}/workspace?task_id=t_missing_{uuid.uuid4().hex[:6]}",
        headers=_headers(_session_tk(task_id)))
    assert r2.status_code == 404


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@e",
         *args], check=True, capture_output=True, text=True).stdout.strip()


def test_commit_binding_cas_concurrent_no_lost_update():
    task_id = _new_task()
    ws = _tmp_workspace()
    write_commit_binding(task_id=task_id, workspace_id=ws, task_sha="1" * 40,
                         expected_old_sha="")
    results = {}
    barrier = threading.Barrier(2)

    def _run(name, new_sha):
        barrier.wait()
        try:
            write_commit_binding(task_id=task_id, workspace_id=ws,
                                 task_sha=new_sha,
                                 expected_old_sha="1" * 40)
            results[name] = ("ok", new_sha)
        except CommitBindingConflict as e:
            results[name] = ("conflict", e.current_task_sha)

    t1 = threading.Thread(target=_run, args=("a", "2" * 40))
    t2 = threading.Thread(target=_run, args=("b", "3" * 40))
    for t in (t1, t2):
        t.start()
    for t in (t1, t2):
        t.join()

    oks = [r for r in results.values() if r[0] == "ok"]
    conflicts = [r for r in results.values() if r[0] == "conflict"]
    assert len(oks) == 1 and len(conflicts) == 1
    final = read_commit_binding(task_id)["task_sha"]
    assert final == oks[0][1]
    # 冲突方看到的是胜者写后的最新值，而非事务快照里的旧值
    assert conflicts[0][1] == final


def test_commit_binding_first_write_concurrent_only_one_wins():
    task_id = _new_task()
    ws = _tmp_workspace()
    results = {}
    barrier = threading.Barrier(2)

    def _run(name, new_sha):
        barrier.wait()
        try:
            write_commit_binding(task_id=task_id, workspace_id=ws,
                                 task_sha=new_sha, expected_old_sha="")
            results[name] = ("ok", new_sha, "")
        except CommitBindingConflict as e:
            results[name] = ("conflict", e.current_task_sha, e.reason)

    t1 = threading.Thread(target=_run, args=("a", "4" * 40))
    t2 = threading.Thread(target=_run, args=("b", "5" * 40))
    for t in (t1, t2):
        t.start()
    for t in (t1, t2):
        t.join()

    oks = [r for r in results.values() if r[0] == "ok"]
    conflicts = [r for r in results.values() if r[0] == "conflict"]
    assert len(oks) == 1 and len(conflicts) == 1
    final = read_commit_binding(task_id)["task_sha"]
    assert final == oks[0][1]
    assert conflicts[0][1] == final
    assert conflicts[0][2] in ("concurrent_insert", "binding_already_exists")


def test_commit_binding_first_write_insert_conflict_does_not_overwrite(monkeypatch):
    """SELECT→None 后 INSERT 撞唯一键：expected_old_sha="" 必须冲突，不得退化为 UPDATE。"""
    import contextlib
    import src.domains.runtime.engine.commit_binding as cb

    class _FakeCursor:
        description = []
        rowcount = 0

        def __init__(self):
            self.statements = []

        def execute(self, sql, params=None):
            self.statements.append(sql)
            if sql.lstrip().startswith("INSERT"):
                raise sqlite3.IntegrityError(
                    "UNIQUE constraint failed: grape_t_task_commit_bindings.task_id")
            return self

        def fetchone(self):
            return None

    cur = _FakeCursor()
    monkeypatch.setattr(cb, "_is_unique_violation", lambda e: True)

    @contextlib.contextmanager
    def _fake_tx(domain):
        yield cur

    monkeypatch.setattr(cb.db_registry, "transaction_for", _fake_tx)
    try:
        cb._write_commit_binding_inner(
            task_id="t_first_write_race", workspace_id="/tmp/x",
            task_sha="6" * 40, head_ref="", base_ref="", repo_key=_REPO,
            expected_old_sha="", now="2026-12-07T00:00:00.000000Z")
    except cb._ConflictSignal as sig:
        assert sig.reason == "concurrent_insert"
    else:
        raise AssertionError("并发首写败者必须报 concurrent_insert 冲突")
    assert not any(s.lstrip().startswith("UPDATE") for s in cur.statements)


def test_commit_binding_first_write_rejects_existing_empty_sha():
    task_id = _new_task()
    ws = _tmp_workspace()
    # 认领解析失败：行已存在但 task_sha 为空串
    write_commit_binding(task_id=task_id, workspace_id=ws, task_sha="",
                         expected_old_sha=None)
    try:
        write_commit_binding(task_id=task_id, workspace_id=ws,
                             task_sha="7" * 40, expected_old_sha="")
    except CommitBindingConflict as e:
        assert e.reason == "binding_already_exists"
    else:
        raise AssertionError("行已存在时首写哨兵不得覆盖（含空 task_sha 行）")
    assert read_commit_binding(task_id)["task_sha"] == ""


def test_commit_binding_body_repo_key_must_match_task():
    task_id = _new_task(repo_key=_REPO)
    ws = _tmp_workspace()
    r = client.post(
        "/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)),
        json={"workspace_id": ws, "task_sha": "8" * 40,
              "repo_key": "gitcode:o/other", "expected_old_sha": ""})
    assert r.status_code == 400, r.text
    assert r.json()["detail"]["error_code"] == "COMMIT_BINDING_INVALID"
    assert read_commit_binding(task_id) is None


def test_tasks_current_read_error_reason(monkeypatch):
    task_id = _new_task()
    import src.domains.runtime.engine.commit_binding as cb

    def _boom(*a, **k):
        raise CommitBindingReadError(task_id, "db down")

    monkeypatch.setattr(cb, "commit_binding_view", _boom)
    r = client.get("/api/tasks/current", headers=_headers(_session_tk(task_id)))
    assert r.status_code == 200, r.text
    t = r.json()["task"]
    assert t["runtime_binding"] == "unverified"
    assert t["runtime_binding_reason"] == "commit_binding_read_error"
    assert t["runtime_binding_recovery"]


def test_commit_binding_get_read_error_503(monkeypatch):
    task_id = _new_task()
    import src.domains.runtime.routes.commit_binding as route

    def _boom(*a, **k):
        raise CommitBindingReadError(task_id, "db down")

    monkeypatch.setattr(route, "commit_binding_view", _boom)
    r = client.get("/api/tasks/commit-binding",
                   headers=_headers(_session_tk(task_id)))
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error_code"] == "COMMIT_BINDING_READ_ERROR"


def test_commit_binding_get_passes_task_context(monkeypatch):
    task_id = _new_task(repo_key="gitcode:o/r", issue_id="#77", agent_type="qa")
    seen = {}
    import src.domains.runtime.routes.commit_binding as route

    def _fake(tid, **kw):
        seen["tid"] = tid
        seen.update(kw)
        return {
            "task_id": tid, "found": False, "workspace_id_source": "",
            "workspace_id": "", "task_sha": "", "head_ref": "", "base_ref": "",
            "binding": None, "runtime_binding": "unverified",
            "runtime_binding_reason": "commit_binding_missing",
            "runtime_binding_recovery": "rec",
        }

    monkeypatch.setattr(route, "commit_binding_view", _fake)
    r = client.get("/api/tasks/commit-binding",
                   headers=_headers(_session_tk(task_id)))
    assert r.status_code == 200, r.text
    assert seen["tid"] == task_id
    assert seen["repo_key"] == "gitcode:o/r"
    assert seen["issue_id"] == "#77"
    assert seen["agent_type"] == "qa"


def test_unique_violation_classifier_only_unique():
    from src.domains.runtime.engine.commit_binding import _is_unique_violation

    assert _is_unique_violation(
        sqlite3.IntegrityError(
            "UNIQUE constraint failed: grape_t_task_commit_bindings.task_id"))
    assert not _is_unique_violation(
        sqlite3.IntegrityError("CHECK constraint failed: x"))
    assert not _is_unique_violation(
        sqlite3.OperationalError("no such table: grape_t_task_commit_bindings"))
    assert not _is_unique_violation(RuntimeError("lock wait timeout"))


def test_write_propagates_non_unique_db_error(monkeypatch):
    import contextlib
    import src.domains.runtime.engine.commit_binding as cb

    class _FakeCursor:
        description = []
        rowcount = 0

        def __init__(self):
            self._n = 0

        def execute(self, sql, params=None):
            self._n += 1
            if self._n == 1:
                return self
            raise sqlite3.OperationalError(
                "no such table: grape_t_task_commit_bindings")

        def fetchone(self):
            return None

    @contextlib.contextmanager
    def _fake_tx(domain):
        yield _FakeCursor()

    monkeypatch.setattr(cb.db_registry, "transaction_for", _fake_tx)
    try:
        cb.write_commit_binding(task_id="t_db_fault", workspace_id="/tmp/x",
                                task_sha="a" * 40, expected_old_sha="")
    except sqlite3.OperationalError:
        pass
    except CommitBindingConflict:
        raise AssertionError("非唯一键 DB 故障不得归一为 CAS 冲突")
    else:
        raise AssertionError("应上抛真实 DB 故障")


def test_commit_on_ref_sre_merged_sha_validation():
    d = tempfile.mkdtemp(prefix="cb6158_git_")
    _git(d, "init", "-q")
    with open(os.path.join(d, "a.txt"), "w", encoding="utf-8") as f:
        f.write("a")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "A")
    target = _git(d, "rev-parse", "--abbrev-ref", "HEAD")
    a = _git(d, "rev-parse", "HEAD")

    _git(d, "checkout", "-q", "-b", "feat")
    with open(os.path.join(d, "b.txt"), "w", encoding="utf-8") as f:
        f.write("b")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "B")
    b = _git(d, "rev-parse", "HEAD")

    # 合入目标分支：merged_sha 位于目标分支
    _git(d, "checkout", "-q", target)
    _git(d, "merge", "-q", "--no-ff", "feat", "-m", "merge feat")
    merged = _git(d, "rev-parse", "HEAD")
    assert commit_on_ref(d, b, target) is True
    assert commit_on_ref(d, merged, target) is True
    assert commit_on_ref(d, a, target) is True

    # 分叉提交不在目标分支
    _git(d, "checkout", "-q", "-b", "other", a)
    with open(os.path.join(d, "c.txt"), "w", encoding="utf-8") as f:
        f.write("c")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "C")
    c = _git(d, "rev-parse", "HEAD")
    assert commit_on_ref(d, c, target) is False

    # 目标分支前进后，已合入的 merged_sha 仍应判定在目标分支上
    _git(d, "checkout", "-q", target)
    with open(os.path.join(d, "d.txt"), "w", encoding="utf-8") as f:
        f.write("d")
    _git(d, "add", ".")
    _git(d, "commit", "-q", "-m", "advance")
    assert commit_on_ref(d, merged, target) is True

    # 无法判定一律 fail-closed
    assert commit_on_ref(d, "deadbeef" * 5, target) is False
    assert commit_on_ref(d, b, "refs/heads/not-exist") is False
    assert commit_on_ref("", b, target) is False


def test_record_binding_keeps_full_sha_and_refs():
    task_id = _new_task()
    ws = _tmp_workspace()
    sha, ref = _git_init_commit(ws)
    record_commit_binding_from_workspace(
        task_id=task_id, repo_key=_REPO, workspace_dir=ws,
        base_ref="weekly-mys", token="", expected_old_sha=None)
    b = read_commit_binding(task_id)
    assert b["task_sha"] == sha and len(b["task_sha"]) == 40
    assert b["head_ref"] == ref
    assert b["base_ref"] == "weekly-mys"


def test_direct_claim_entry_writes_binding(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    import src.domains.runtime.engine.cli_env_guard as cli_guard
    import src.domains.runtime.engine.direct_executor as de
    import src.domains.runtime.engine.instances as instances
    import src.domains.runtime.engine.repogit as repogit
    import src.domains.runtime.engine.service as runtime_service
    import src.domains.runtime.engine.target_repo_dispatch as target_dispatch
    import src.domains.runtime.pipeline.event_pipeline as ep
    import src.kernel.prompt_builder as prompt_builder

    task_id = _new_task()
    ws = _tmp_workspace()
    sha, ref = _git_init_commit(ws)

    monkeypatch.setattr(instances, "runtime_instance_name", lambda *a, **k: "backend")
    monkeypatch.setattr(runtime_service, "update_task_status", lambda *a, **k: None)
    monkeypatch.setattr(runtime_service, "fail_task", lambda *a, **k: None)
    monkeypatch.setattr(mgmt_public, "get_repo_token_with_refresh", lambda *a, **k: "")
    monkeypatch.setattr(mgmt_public, "get_host_user_id", lambda *a, **k: "0")
    monkeypatch.setattr(prompt_builder, "build_devops_agent_prompt", lambda *a, **k: "P")
    monkeypatch.setattr(prompt_builder, "resolve_task_server_env", lambda *a, **k: {})
    monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: ws)
    monkeypatch.setattr(ep, "_pr_num_for_evt", lambda *a, **k: 0)
    monkeypatch.setattr(ep, "get_agent_display_name", lambda *a, **k: "coding")
    monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **k: "tester")
    # Issue #6419：GRAPE_WORK_BRANCH 由场景环境组装单点注入，桩函数据此提供基线。
    monkeypatch.setattr(ep, "_inject_scene_env",
                        lambda env, *a, **k: env.__setitem__("GRAPE_WORK_BRANCH", "weekly-mys"))
    monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_issue_pr_env", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_inject_linked_repo_tokens", lambda *a, **k: None)
    monkeypatch.setattr(ep, "_read_scene_linked_repos", lambda *a, **k: [])
    monkeypatch.setattr(ep, "_fail_event", lambda *a, **k: None)
    monkeypatch.setattr(target_dispatch, "augment_and_inject_target",
                        lambda *a, **k: {"linked_repos": []})
    monkeypatch.setattr(repogit, "_read_scene_work_branch", lambda *a, **k: "weekly-mys")
    monkeypatch.setattr(repogit, "workspace_strict_from_payload", lambda *a, **k: None)
    monkeypatch.setattr(repogit, "is_git_agent", lambda *a, **k: True)
    monkeypatch.setattr(repogit, "is_inspector_agent", lambda *a, **k: False)
    monkeypatch.setattr(repogit, "ensure_issue_worktree", lambda *a, **k: ws)
    monkeypatch.setattr(cli_guard, "check_git_identity",
                        lambda *a, **k: {"status": "blocked", "detail": "test-stop",
                                         "reasons": []})

    evt = {"type": "a2a_event", "repository": "o/r", "issue_id": "#5",
           "account": "tester", "payload": {}}
    de._execute_agent_inner("gitcode:o/r", 987654, "coding", "backend", "skill",
                            evt, runtime_id=0, task_id=task_id)

    b = read_commit_binding(task_id)
    assert b is not None
    assert b["workspace_id"] == os.path.realpath(ws)
    assert b["task_sha"] == sha
    assert b["head_ref"] == ref
    assert b["base_ref"] == "weekly-mys"

    # Issue #7091 T4：派发/认领建树即绑定，任务在起跑前（本用例在 git 身份自检处
    # 阻断、未真正运行）就应已 verified，而非运行中途才补写。若绑定被挪到执行后
    # 或派发链路的写入接线被移除，此处会退回 commit_binding_missing → 变红。
    view = commit_binding_view(task_id, repo_key=_REPO, issue_id="#5",
                               agent_type="coding")
    assert view["runtime_binding"] == "verified", view
    assert view["runtime_binding_reason"] == ""


def test_commit_binding_post_emits_audit(monkeypatch):
    """S3 探针：POST 写入成功必须落 ``task_commit_binding_set`` 审计
    （detail 含 task_id/repo_key/task_sha）；CAS 冲突被拒落
    ``task_commit_binding_conflict``；审计失败不阻断写入本体。"""
    import src.domains.mgmt.public as mgmt_public
    from src.domains.mgmt.auth.audit import EVENT_TYPES

    # 事件类型必须在白名单内，否则真实 log_audit 只告警不落库（空审计链）。
    assert "task_commit_binding_set" in EVENT_TYPES
    assert "task_commit_binding_conflict" in EVENT_TYPES

    calls = []

    def _fake_audit(event_type, detail=None, **kw):
        calls.append((event_type, dict(detail or {})))

    monkeypatch.setattr(mgmt_public, "log_audit", _fake_audit)

    task_id = _new_task()
    ws = _tmp_workspace()
    r = client.post(
        "/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)),
        json={"workspace_id": ws, "task_sha": "b" * 40, "head_ref": "feat/issue-5",
              "base_ref": "weekly-mys", "expected_old_sha": ""})
    assert r.status_code == 200, r.text
    hits = [d for ev, d in calls if ev == "task_commit_binding_set"]
    assert len(hits) == 1, calls
    assert hits[0]["task_id"] == task_id
    assert hits[0]["repo_key"] == _REPO
    assert hits[0]["task_sha"] == "b" * 40

    # CAS 冲突被拒也必须留痕（并发覆盖拦截可归因）。
    calls.clear()
    conflict = client.post(
        "/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)),
        json={"workspace_id": ws, "task_sha": "z" * 40, "head_ref": "feat/issue-5",
              "base_ref": "weekly-mys", "expected_old_sha": ""})
    assert conflict.status_code == 409, conflict.text
    chits = [d for ev, d in calls if ev == "task_commit_binding_conflict"]
    assert len(chits) == 1, calls
    assert chits[0]["task_id"] == task_id
    assert chits[0]["current_task_sha"] == "b" * 40

    # 审计失败仅告警，不阻断绑定写（HTTP 仍 200、绑定仍落库）。
    calls.clear()

    def _boom(*a, **k):
        raise RuntimeError("audit down")

    monkeypatch.setattr(mgmt_public, "log_audit", _boom)
    r2 = client.post(
        "/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)),
        json={"workspace_id": ws, "task_sha": "c" * 40, "head_ref": "feat/issue-5",
              "base_ref": "weekly-mys", "expected_old_sha": "b" * 40})
    assert r2.status_code == 200, r2.text
    assert read_commit_binding(task_id)["task_sha"] == "c" * 40


def test_commit_binding_metrics_outcomes(monkeypatch):
    """S4 探针（同 binding_health A13 配方）：写入计数按语义分流——
    API 显式写 → ``bound``；CAS 冲突 → ``conflict``；认领侧自动登记 → ``applied``。"""
    from src.domains.runtime.engine import commit_binding as cb_mod

    outcomes = []
    monkeypatch.setattr(cb_mod, "metrics_commit_binding_inc",
                        lambda outcome: outcomes.append(outcome))

    task_id = _new_task()
    # 1) 认领侧入口（真实 git 工作区，无 CAS 自动写入）→ applied
    ws = _tmp_workspace()
    sha, _ref = _git_init_commit(ws)
    cb_mod.record_commit_binding_from_workspace(
        task_id=task_id, repo_key=_REPO, workspace_dir=ws, base_ref="weekly-mys")
    assert outcomes[-1] == "applied", outcomes
    cur = read_commit_binding(task_id)
    assert cur["task_sha"] == sha
    # 2) API 显式写（走 write_commit_binding 直调，CAS 前进）→ bound
    cb_mod.write_commit_binding(
        task_id=task_id, repo_key=_REPO,
        workspace_id=cur["workspace_id"], task_sha="d" * 40,
        head_ref="feat/issue-5", base_ref="weekly-mys",
        expected_old_sha=cur["task_sha"] or "")
    assert outcomes[-1] == "bound", outcomes
    # 3) 陈旧 CAS → 冲突异常 + conflict 计数
    try:
        cb_mod.write_commit_binding(
            task_id=task_id, repo_key=_REPO,
            workspace_id=cur["workspace_id"], task_sha="e" * 40,
            expected_old_sha="0" * 40)
        raise AssertionError("expected CommitBindingConflict")
    except CommitBindingConflict:
        pass
    assert outcomes[-1] == "conflict", outcomes
    # 4) 读失败 → read_error 计数（读回失败不再只落在日志里）。
    class _DownCursor:
        def __enter__(self):
            raise RuntimeError("db down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cb_mod.db_registry, "cursor_for",
                        lambda *a, **k: _DownCursor())
    try:
        cb_mod.read_commit_binding(task_id)
        raise AssertionError("expected CommitBindingReadError")
    except CommitBindingReadError:
        pass
    assert outcomes[-1] == "read_error", outcomes
    assert set(outcomes) == {"applied", "bound", "conflict", "read_error"}


def test_commit_binding_task_context_db_error_wraps(monkeypatch):
    """上下文查询走 runtime 游标，DB/连接故障须转 CommitBindingReadError，
    不得在路由 try 之外裸抛 500（Spec #6158：DB 故障一律 503）。"""
    import src.domains.runtime.routes.commit_binding as route

    class _DownCursor:
        def __enter__(self):
            raise RuntimeError("db down")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(route.db_registry, "cursor_for",
                        lambda *a, **k: _DownCursor())
    try:
        route._task_context("t_ctx_down")
    except CommitBindingReadError:
        pass
    else:
        raise AssertionError("context DB failure must become CommitBindingReadError")


def test_commit_binding_context_read_error_503(monkeypatch):
    """上下文读取失败时 GET/POST 均映射 503，而非裸 500（Spec #6158 验收）。"""
    task_id = _new_task()
    import src.domains.runtime.routes.commit_binding as route

    def _boom(tid):
        raise CommitBindingReadError(tid, "db down")

    monkeypatch.setattr(route, "_task_context", _boom)
    g = client.get("/api/tasks/commit-binding",
                   headers=_headers(_session_tk(task_id)))
    assert g.status_code == 503, g.text
    assert g.json()["detail"]["error_code"] == "COMMIT_BINDING_READ_ERROR"

    p = client.post(
        "/api/tasks/commit-binding", headers=_headers(_session_tk(task_id)),
        json={"workspace_id": "/tmp/x", "task_sha": "a" * 40, "expected_old_sha": ""})
    assert p.status_code == 503, p.text
    assert p.json()["detail"]["error_code"] == "COMMIT_BINDING_READ_ERROR"
