import inspect
import json
import os
import re
import sys
import uuid

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

ISSUE = 4423
WT_DIR = os.path.join(os.sep, "tmp", "grape-ws", "issues", str(ISSUE), "qa")
PRODUCER_WT = os.path.join(os.sep, "tmp", "grape-ws", "issues", str(ISSUE), "coding")
DELIVERY_SHA = "0123456789abcdef0123456789abcdef01234567"
REPO_KEY = "gitcode:acme/qa-delivery-env"


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _error_lines(src: str, needle: str) -> list:
    return [ln for ln in src.splitlines() if needle in ln and "log.error" in ln]




def test_build_qa_delivery_env_is_importable():
    from src.domains.runtime.engine.repogit import _build_qa_delivery_env

    assert callable(_build_qa_delivery_env)


def test_build_qa_delivery_env_emits_four_keys():
    from src.domains.runtime.engine.repogit import QA_DELIVERY_ENV_KEYS, _build_qa_delivery_env

    out = _build_qa_delivery_env(
        {}, REPO_KEY, ISSUE, WT_DIR,
        token="", delivery_info={"sha": DELIVERY_SHA, "aligned": True, "reason": "aligned"})

    assert set(out) == set(QA_DELIVERY_ENV_KEYS), f"四键口径不符：{sorted(out)}"
    assert out["GRAPE_CASE_DIR"] == WT_DIR
    assert out["GRAPE_DELIVERY_REF"] == f"feat/issue-{ISSUE}"
    assert out["GRAPE_DELIVERY_SHA"] == DELIVERY_SHA
    assert out["GRAPE_DELIVERY_WORKSPACE"] == PRODUCER_WT


def test_build_qa_delivery_env_is_idempotent_and_respects_explicit_env():
    from src.domains.runtime.engine.repogit import _build_qa_delivery_env

    info = {"sha": DELIVERY_SHA, "aligned": True, "reason": "aligned"}
    first = _build_qa_delivery_env({}, REPO_KEY, ISSUE, WT_DIR, delivery_info=info)
    second = _build_qa_delivery_env(dict(first), REPO_KEY, ISSUE, WT_DIR, delivery_info=info)
    assert second == first

    override = _build_qa_delivery_env(
        {"GRAPE_DELIVERY_REF": "refs/heads/release"},
        REPO_KEY, ISSUE, WT_DIR, delivery_info=info)
    assert override["GRAPE_DELIVERY_REF"] == "refs/heads/release"

    with_ref = _build_qa_delivery_env(
        {"GRAPE_DELIVERY_REF": "refs/heads/release"},
        REPO_KEY, ISSUE, WT_DIR, delivery_info=dict(info, ref=f"feat/issue-{ISSUE}-hotfix"))
    assert with_ref["GRAPE_DELIVERY_REF"] == f"feat/issue-{ISSUE}-hotfix"


def test_delivery_sha_is_empty_when_alignment_failed(monkeypatch):
    from src.domains.runtime.engine import repogit

    calls = []
    monkeypatch.setattr(repogit, "_persist_delivery_degraded_diag",
                        lambda tid, entry: calls.append((tid, entry)), raising=True)

    for reason in ("dirty_skip", "status_failed", "checkout_failed"):
        out = repogit._build_qa_delivery_env(
            {}, REPO_KEY, ISSUE, WT_DIR,
            delivery_info={"sha": DELIVERY_SHA, "aligned": False, "reason": reason},
            task_id="t_qa_unaligned")
        assert out["GRAPE_DELIVERY_SHA"] == "", f"{reason} 仍把未检出的 sha 写进 env"
        assert out["GRAPE_CASE_DIR"] == WT_DIR
        assert out["GRAPE_DELIVERY_REF"] == f"feat/issue-{ISSUE}"

    assert len(calls) == 3
    for tid, entry in calls:
        assert tid == "t_qa_unaligned"
        assert entry["error_code"] == repogit.DELIVERY_DEGRADED_UNALIGNED
        assert entry["delivery_reason"] in ("dirty_skip", "status_failed", "checkout_failed")
        assert entry.get("diagnostic") is True


def test_unverified_explicit_env_sha_is_not_forwarded(monkeypatch):
    from src.domains.runtime.engine import repogit

    monkeypatch.setattr(repogit, "_persist_delivery_degraded_diag",
                        lambda tid, entry: None, raising=True)

    out = repogit._build_qa_delivery_env(
        {"GRAPE_DELIVERY_SHA": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"},
        REPO_KEY, ISSUE, WT_DIR,
        delivery_info={"sha": DELIVERY_SHA, "aligned": False, "reason": "dirty_skip"})
    assert out["GRAPE_DELIVERY_SHA"] == ""


def test_direct_and_worker_import_the_same_implementation():
    from src.domains.runtime.engine import agent, direct_executor, repogit

    shared = repogit._build_qa_delivery_env
    assert direct_executor._build_qa_delivery_env is shared, \
        "direct 路径未顶层导入 repogit._build_qa_delivery_env（#3414 门禁覆盖不到属性访问）"
    assert agent._build_qa_delivery_env is shared, \
        "worker 路径未顶层导入 repogit._build_qa_delivery_env"

    direct_src = inspect.getsource(direct_executor._execute_agent_inner)
    worker_src = inspect.getsource(agent._execute_task_impl)
    for label, body in (("direct", direct_src), ("worker", worker_src)):
        assert "_build_qa_delivery_env(" in body, f"{label} 路径未调用单点装配实现"
        assert not re.search(
            r"from\s+src\.domains\.runtime\.engine\.agent\s+import\s+_build_qa_delivery_env",
            body), f"{label} 路径仍在函数体内 import agent._build_qa_delivery_env"
        assert _error_lines(body, "build QA delivery env failed"), \
            f"{label} 路径装配失败未定级为 ERROR（不得只留 WARNING）"


def test_worker_worktree_receives_delivery_context():
    from src.domains.runtime.engine import agent

    worker_src = inspect.getsource(agent._execute_task_impl)
    assert "delivery_branch=" in worker_src, "worker 建树未传 delivery_branch"
    assert "delivery_info=" in worker_src, "worker 建树未传 delivery_info"




def test_delivery_sha_has_write_point_and_read_point():
    repogit_src = _read(os.path.join("src", "domains", "runtime", "engine", "repogit.py"))
    direct_src = _read(os.path.join("src", "domains", "runtime", "engine", "direct_executor.py"))

    assert re.search(r"\"GRAPE_DELIVERY_SHA\"\s*:", repogit_src), \
        "repogit 交付段没有 GRAPE_DELIVERY_SHA 写入点"
    assert re.search(r"\.get\(\"GRAPE_DELIVERY_SHA\"", direct_src), \
        "direct_executor 的交付基线门禁没有 GRAPE_DELIVERY_SHA 读取点"




def test_no_delivery_sha_is_recorded_at_task_level(monkeypatch):
    from src.domains.runtime.engine import repogit

    calls = []
    monkeypatch.setattr(repogit, "_persist_delivery_degraded_diag",
                        lambda tid, entry: calls.append((tid, entry)), raising=True)

    out = repogit._build_qa_delivery_env(
        {}, REPO_KEY, ISSUE, WT_DIR, token="",
        delivery_info={"reason": "no_delivery_sha"}, task_id="t_qa_4423")

    assert out["GRAPE_DELIVERY_SHA"] == ""
    assert out["GRAPE_CASE_DIR"] == WT_DIR
    assert calls, "no_delivery_sha 必须在任务级留痕，不得只写日志"
    tid, entry = calls[0]
    assert tid == "t_qa_4423"
    assert entry["error_code"] == "no_delivery_sha"
    assert entry.get("diagnostic") is True
    assert entry.get("delivery_reason") == "no_delivery_sha"


def test_aligned_delivery_does_not_write_degraded_record(monkeypatch):
    from src.domains.runtime.engine import repogit

    calls = []
    monkeypatch.setattr(repogit, "_persist_delivery_degraded_diag",
                        lambda tid, entry: calls.append((tid, entry)), raising=True)

    repogit._build_qa_delivery_env(
        {}, REPO_KEY, ISSUE, WT_DIR,
        delivery_info={"sha": DELIVERY_SHA, "aligned": True, "reason": "aligned"},
        task_id="t_qa_ok")

    assert calls == []


def test_degraded_diag_uses_domain_aware_write_channel_not_service():
    repogit_src = _read(os.path.join("src", "domains", "runtime", "engine", "repogit.py"))

    assert "from src.domains.runtime.engine.service import _persist_task_diagnostic" \
        not in repogit_src, "交付降级诊断仍走 service._persist_task_diagnostic（恒取进程 db_lock）"
    assert "def _nested_under_db_lock(" not in repogit_src, \
        "repogit 仍有与 env_extra_security 重复的嵌套判定实现"
    assert "runtime_agent_tasks_write" in repogit_src, \
        "交付降级诊断未走域感知写通道 runtime_agent_tasks_write"


def _insert_task(errors: str = "") -> str:
    from src.kernel import session_manager as sm

    tid = f"t_4423{uuid.uuid4().hex[:8]}"
    with sm.db_lock:
        c = sm.db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "skill, prompt, env_extra, status, errors) VALUES (?,?,?,?,?,?,?,?,'completed',?)",
            (tid, f"ses-{tid}", 0, REPO_KEY, "qa", "qa-cli", "p", "", errors))
        sm.db.commit()
    return tid


def _clean_tasks() -> None:
    from src.kernel import session_manager as sm

    with sm.db_lock:
        c = sm.db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        sm.db.commit()


def _errors_slot(task_id: str):
    from src.kernel import session_manager as sm

    row = sm.db.cursor().execute(
        "SELECT errors FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    if not row or not row[0]:
        return []
    parsed = json.loads(row[0])
    return parsed if isinstance(parsed, list) else [row[0]]


class _RecordingLock:

    def __init__(self, real, events, label="db_lock"):
        self._real = real
        self._events = events
        self._label = label

    def __enter__(self):
        self._events.append(self._label)
        self._real.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._real.__exit__(exc_type, exc, tb)

    def _is_owned(self):
        return bool(self._real._is_owned())


class _DoorbellLock:

    def __init__(self, label):
        self._label = label

    def __enter__(self):
        raise AssertionError(f"不该进 {self._label} 临界区")

    def __exit__(self, exc_type, exc, tb):
        return False

    def _is_owned(self):
        return False


class _FakeCursor:
    def __init__(self, errors_json):
        self._errors_json = errors_json
        self._row = None
        self.updated = None

    def execute(self, sql, params=()):
        if sql.strip().upper().startswith("SELECT"):
            self._row = (self._errors_json,)
        else:
            self.updated = params
        return self

    def fetchone(self):
        return self._row


class _FakeDB:
    def __init__(self, errors_json=""):
        self.cur = _FakeCursor(errors_json)
        self.committed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True


def test_degraded_diag_writes_errors_slot_under_single_db_lock(monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.kernel import db_registry, owner_db, session_manager as sm

    _clean_tasks()
    tid = _insert_task()
    events = []
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: False)
    monkeypatch.setattr(sm, "db_lock", _RecordingLock(sm.db_lock, events))
    monkeypatch.setattr(owner_db, "db_pair", lambda d: (sm.db, _DoorbellLock("owner_lock")))

    try:
        entry = repogit.record_qa_delivery_degraded(tid, repo_key=REPO_KEY, issue_num=ISSUE,
                                                    wt_dir=WT_DIR)

        assert "db_lock" in events, "单库拓扑必须持 session_manager.db_lock 串行化读改写"
        slot = _errors_slot(tid)
        assert [e.get("error_code") for e in slot if isinstance(e, dict)] == ["no_delivery_sha"]
        assert slot[0]["case_dir"] == WT_DIR
        assert slot[0].get("diagnostic") is True
        assert slot[0].get("ts")
        assert entry["error_code"] == "no_delivery_sha"

        repogit.record_qa_delivery_degraded(tid, repo_key=REPO_KEY, issue_num=ISSUE, wt_dir=WT_DIR)
        assert len([e for e in _errors_slot(tid)
                    if isinstance(e, dict) and e.get("error_code") == "no_delivery_sha"]) == 1
    finally:
        monkeypatch.undo()
        _clean_tasks()


class _Noop:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def _is_owned(self):
        return True


def test_degraded_diag_uses_owner_lock_under_three_db_topology(monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.kernel import db_registry, owner_db, session_manager as sm

    events = []
    fake_db = _FakeDB(json.dumps([]))
    monkeypatch.setattr(db_registry, "uses_own_dsn", lambda d: True)
    monkeypatch.setattr(owner_db, "db_pair",
                        lambda d: (fake_db, _RecordingLock(_Noop(), events, "owner_lock:runtime")))
    monkeypatch.setattr(sm, "db_lock", _DoorbellLock("session_manager.db_lock"))

    repogit.record_qa_delivery_degraded("t_qa_3db", repo_key=REPO_KEY, issue_num=ISSUE,
                                       wt_dir=WT_DIR)

    assert events == ["owner_lock:runtime"], "三库拓扑必须走 owner_lock（独立的域连接锁）"
    assert fake_db.committed is True, "诊断槽写必须提交"
    assert fake_db.cur.updated is not None, "未执行 UPDATE"
    written = json.loads(fake_db.cur.updated[0])
    assert written[-1]["error_code"] == "no_delivery_sha"


def test_nested_process_db_lock_skips_diag_write(monkeypatch):
    from src.domains.runtime.engine import repogit
    from src.kernel import session_manager as sm

    _clean_tasks()
    tid = _insert_task()
    try:
        with sm.db_lock:
            c = sm.db.cursor()
            c.execute("UPDATE agent_tasks SET prompt='uncommitted-4423' WHERE id=?", (tid,))
            repogit.record_qa_delivery_degraded(tid, repo_key=REPO_KEY, issue_num=ISSUE,
                                                wt_dir=WT_DIR)
            sm.db.rollback()

        assert _errors_slot(tid) == [], "嵌套持锁不得写诊断槽（外层事务未被提前提交）"
        row = sm.db.cursor().execute(
            "SELECT prompt FROM agent_tasks WHERE id=?", (tid,)).fetchone()
        assert row[0] == "p", "诊断槽写不得提交外层未完成事务（rollback 必须能回退）"
    finally:
        _clean_tasks()




def test_build_failure_metric_exists_and_counts():
    from src.domains.insight import observability as obs
    from src.domains.runtime.engine import repogit

    assert obs.QA_DELIVERY_ENV_BUILD_FAILED_METRIC == "grape_qa_delivery_env_build_failed_total"
    assert repogit.QA_DELIVERY_ENV_BUILD_FAILED_METRIC == obs.QA_DELIVERY_ENV_BUILD_FAILED_METRIC
    assert callable(repogit.record_qa_delivery_env_build_failed)

    counter = obs.QA_DELIVERY_ENV_BUILD_FAILED.labels(agent_type="qa")
    before = counter._value.get()
    repogit.record_qa_delivery_env_build_failed("qa")
    assert counter._value.get() == before + 1


def test_callers_emit_metric_on_build_failure():
    from src.domains.runtime.engine import agent, direct_executor

    for label, body in (
        ("direct", inspect.getsource(direct_executor._execute_agent_inner)),
        ("worker", inspect.getsource(agent._execute_task_impl)),
    ):
        assert "record_qa_delivery_env_build_failed(" in body, \
            f"{label} 路径装配失败未打 qa_delivery_env_build_failed 指标"
