import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock

SID = "is5935"
TAG = "i5935tag"
REPO = "gitcode:x/5935"


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i5935%'")
            c.execute("DELETE FROM agent_runtimes WHERE id >= 59350 AND id < 59400")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id >= 59350 AND runtime_id < 59400")
            c.execute("DELETE FROM runtime_credentials WHERE id >= 59350 AND id < 59400")
            c.execute("DELETE FROM events WHERE seq >= 593500 AND seq < 593600")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine(rid: int, *, tag: str = TAG, broadcast: int = 1, status: str = "online",
               healthy: int = 1, installed: int = 1, max_concurrent: int = 4,
               seen=None):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, name, status, healthy, installed, credential_id, last_seen_at, "
            "probe_status, max_concurrent, broadcast_enabled) "
            "VALUES (?,?,?,?,?,0,?,?,?,?)",
            (rid, f"eng-{rid}", status, healthy, installed, seen or _iso(0),
             "ok", max_concurrent, broadcast))
        c.execute(
            "INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, max_concurrent, enabled) "
            "VALUES (?,?,?,1)", (rid, tag, max_concurrent))
        db.commit()


def _mk_task(tid: str, *, pool=None, tag: str = TAG, source: str = "scene",
             runtime_id: int = 0, ago: float = 0, isid: str = SID,
             explicit: int = 0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
            "pool_engine_ids, pool_engine_source, pool_explicit, agent_session_id, issue_session_id, "
            "created_at, agent_type, pool_agent_type, repo_key, event_seq, prompt, skill_files) "
            "VALUES (?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, 'coding', ?, ?, 0, 'p', '{}')",
            (tid, runtime_id, tag, json.dumps(pool) if pool else "", source, explicit,
             f"{tid}-sess", isid, _iso(ago), tag, REPO))
        db.commit()


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors, pool_engine_ids, pool_engine_source "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()



def test_engine_facts_broadcast_only_gates_pool_usable():
    from src.domains.runtime.engine import service as svc
    _mk_engine(59350, broadcast=0)
    with db_lock:
        c = db.cursor()
        pool = svc._engine_facts(c, 59350, TAG, repo_key=REPO, require_broadcast=True)
        directed = svc._engine_facts(c, 59350, TAG, repo_key=REPO, require_broadcast=False)
    assert pool["broadcast_ok"] is False
    assert pool["usable"] is False, "池/非定向语境：广播关闭引擎不可认领"
    assert directed["broadcast_ok"] is False
    assert directed["usable"] is True, "定向语境：广播关闭不影响可认领性（护栏）"


def test_classify_broadcast_disabled_vs_unclaimed():
    from src.domains.runtime.engine import service as svc
    _mk_engine(59351, broadcast=0)
    with db_lock:
        c = db.cursor()
        bucket = svc._classify_unclaimed_reason(c, [59351], TAG, repo_key=REPO)
        directed = svc._classify_unclaimed_reason(
            c, [59351], TAG, repo_key=REPO, require_broadcast=False)
    assert bucket == "broadcast_disabled"
    assert directed == "unclaimed", "定向语境不得产生 broadcast_disabled"


def test_classify_broadcast_on_still_unclaimed():
    from src.domains.runtime.engine import service as svc
    _mk_engine(59352, broadcast=1)
    with db_lock:
        bucket = svc._classify_unclaimed_reason(
            db.cursor(), [59352], TAG, repo_key=REPO)
    assert bucket == "unclaimed"


def test_unclaimed_reason_text_has_broadcast_disabled():
    from src.domains.runtime.engine import service as svc
    assert "broadcast_disabled" in svc._UNCLAIMED_REASON_TEXT
    _text = svc._UNCLAIMED_REASON_TEXT["broadcast_disabled"].lower()
    assert "unclaimed" not in _text, "broadcast_disabled 文案不得再指向 unclaimed"



def _patch_healthy(monkeypatch):
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)


def test_stale_legacy_source_broadcast_off_fails_with_broadcast_reason(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _patch_healthy(monkeypatch)
    _mk_engine(59353, broadcast=0)
    _mk_task("t_i5935_legacy", pool=[59353], source="",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, isid=SID + "-legacy")

    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i5935_legacy")
    msg = (result_text or "") + (errors or "")
    assert status == "failed", f"纯广播（source=''）广播关闭应快速失败，实际 {status}"
    assert "broadcast_disabled" in msg, f"文案必须命中 broadcast_disabled，实际: {msg}"
    assert "unclaimed" not in msg, f"不得再误报 unclaimed，实际: {msg}"
    assert "全部不可达" not in msg, f"不得误报物理不可达，实际: {msg}"


def test_stale_scene_broadcast_off_reports_broadcast_disabled(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _patch_healthy(monkeypatch)
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    _mk_engine(59362, broadcast=0)
    _mk_task("t_i5935_scene2", pool=[59362], source="scene",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, isid=SID + "-scene2")

    svc._check_stale_queued_tasks()
    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i5935_scene2")
    msg = (result_text or "") + (errors or "")
    assert status == "failed", f"scene 显式集合广播关闭应判死，实际 {status}"
    assert "broadcast_disabled" in msg, f"scene 显式集合应报 broadcast_disabled，实际: {msg}"
    assert "unclaimed" not in msg, f"不得再误报 unclaimed，实际: {msg}"
    assert "broadcast_enabled=1" in msg, f"文案须给出打开广播的指引，实际: {msg}"


def test_stale_scene_explicit_busy_engine_survives_and_gets_claimed(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _patch_healthy(monkeypatch)
    _mk_engine(59363, broadcast=0, max_concurrent=1)
    _mk_task("t_i5935_busy", pool=None, source="", runtime_id=59363,
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 120, isid=SID + "-busy")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='running' WHERE id='t_i5935_busy'")
        db.commit()
    _mk_task("t_i5935_claim", pool=[59363], source="scene", explicit=1,
             ago=svc._STALE_QUEUED_THRESHOLD + 60, isid=SID + "-claim")

    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i5935_claim")
    msg = (result_text or "") + (errors or "")
    assert status == "queued", f"满载等待中的显式集合任务不得被判死，实际 {status}: {msg}"
    assert "broadcast_disabled" not in msg, f"不得误判广播关闭判死，实际: {msg}"

    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET status='completed' WHERE id='t_i5935_busy'")
        db.commit()
    got = svc.claim_by_tag(TAG, 59363)
    assert got and got["id"] == "t_i5935_claim", f"槽位释放后应被集合内引擎认领，实际: {got}"
    assert _row("t_i5935_claim")[0] == "running"


def test_stale_auto_broadcast_off_fails_with_binding_kept(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _patch_healthy(monkeypatch)
    _mk_engine(59354, broadcast=0)
    _mk_task("t_i5935_auto", pool=[59354], source="auto",
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, isid=SID + "-auto")

    svc._check_stale_queued_tasks()

    status, result_text, errors, peids, source = _row("t_i5935_auto")
    msg = (result_text or "") + (errors or "")
    assert status == "failed", f"auto 来源广播关闭应诚实失败，实际 {status}"
    assert json.loads(peids or "[]") == [59354], f"绑定不得被撕掉，实际 pool={peids!r}"
    assert source == "auto", f"来源不得被改写成 degraded，实际 {source!r}"
    assert "broadcast_disabled" in msg, f"失败原因须记录 broadcast_disabled，实际: {msg}"
    assert "eng-59354" in msg, f"失败原因须含逐引擎归因，实际: {msg}"


def test_stale_directed_broadcast_off_not_misjudged(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _patch_healthy(monkeypatch)
    monkeypatch.setattr(svc, "_UNCLAIMED_GRACE_SECONDS", 0)
    _mk_engine(59355, broadcast=0)
    _mk_task("t_i5935_directed", pool=[59355], source="directed", runtime_id=59355,
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, isid=SID + "-directed")

    svc._check_stale_queued_tasks()
    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i5935_directed")
    msg = (result_text or "") + (errors or "")
    assert status == "failed"
    assert "broadcast_disabled" not in msg, f"定向任务不得误判广播关闭，实际: {msg}"
    assert "unclaimed" in msg, f"定向任务应落 unclaimed 口径，实际: {msg}"


def test_stale_negative_runtime_id_not_treated_as_directed(monkeypatch):
    from src.domains.runtime.engine import service as svc
    _patch_healthy(monkeypatch)
    _mk_engine(59361, broadcast=0)
    _mk_task("t_i5935_neg", pool=[59361], source="", runtime_id=-1,
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60, isid=SID + "-neg")

    svc._check_stale_queued_tasks()

    status, result_text, errors, *_ = _row("t_i5935_neg")
    msg = (result_text or "") + (errors or "")
    assert status == "failed"
    assert "broadcast_disabled" in msg, f"负 runtime_id 应按非定向归因，实际: {msg}"



def test_probe_excludes_broadcast_off_from_candidate_count():
    from src.domains.runtime.engine import queue_starve as qs
    _mk_engine(59356, broadcast=1)
    _mk_engine(59357, broadcast=0)
    with db_lock:
        probe = qs.probe_claim_candidates(db.cursor(), pool_tag=TAG, repo_key=REPO)
    assert probe.tag_engines == 2
    assert probe.scope_engines == 1, "candidate_count 不得计入广播关闭引擎"
    assert probe.broadcast_off_engines == 1
    assert probe.reason_code == ""
    assert probe.structural is False
    d = probe.as_dict()
    assert d["broadcast_off_engines"] == 1
    assert "broadcast_off_engines=1" in qs._detail_kv(probe, 0)


def test_probe_all_broadcast_off_is_non_structural_diagnostic():
    from src.domains.runtime.engine import queue_starve as qs
    _mk_engine(59358, broadcast=0)
    with db_lock:
        probe = qs.probe_claim_candidates(db.cursor(), pool_tag=TAG, repo_key=REPO)
    assert probe.scope_engines == 0
    assert probe.broadcast_off_engines == 1
    assert probe.reason_code == qs.REASON_BROADCAST_DISABLED
    assert probe.structural is False, "广播关闭属可运维恢复项，不得结构性判死"
    assert qs.REASON_BROADCAST_DISABLED not in qs._STRUCTURAL_REASONS
    txt = qs.reason_text(probe, waited_seconds=120)
    assert "关闭广播" in txt and "broadcast_off_engines=1" in txt


def test_timeout_text_broadcast_off_not_self_contradictory():
    from src.domains.runtime.engine import queue_starve as qs
    _mk_engine(59359, broadcast=0)
    with db_lock:
        probe = qs.probe_claim_candidates(db.cursor(), pool_tag=TAG, repo_key=REPO)
    assert probe.reason_code == qs.REASON_BROADCAST_DISABLED
    txt = qs.timeout_text(probe, waited_seconds=3600, cancel_seconds=3600)
    assert "关闭广播" in txt, f"广播关闭超时文案应指向开关，实际: {txt}"
    assert "scope 覆盖的引擎（0 台）" not in txt, f"不得再打印 0 台自相矛盾文案，实际: {txt}"
    assert "broadcast_off_engines=1" in txt


def test_empty_broadcast_value_fail_open_matches_probe():
    from src.domains.runtime.engine import service as svc
    from src.domains.runtime.engine import queue_starve as qs
    _mk_engine(59360, broadcast="")
    with db_lock:
        c = db.cursor()
        assert svc._broadcast_enabled_value("") is True
        assert svc._runtime_broadcast_enabled(c, 59360) is True
        facts = svc._engine_facts(c, 59360, TAG, repo_key=REPO, require_broadcast=True)
        assert facts["broadcast_ok"] is True and facts["usable"] is True
        probe = qs.probe_claim_candidates(c, pool_tag=TAG, repo_key=REPO)
    assert probe.scope_engines == 1, "空串必须与 Python 侧同口径按参与广播"
    assert probe.broadcast_off_engines == 0



def _legacy_db():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT, status TEXT, "
        "healthy INTEGER, probe_status TEXT, last_seen_at TEXT, credential_id INTEGER, installed INTEGER)")
    conn.execute(
        "CREATE TABLE engine_capabilities (runtime_id INTEGER, tag TEXT, max_concurrent INTEGER, enabled INTEGER)")
    conn.execute(
        "CREATE TABLE runtime_credentials (id INTEGER PRIMARY KEY, scope TEXT, "
        "owner_id TEXT, owner_name TEXT)")
    conn.execute(
        "INSERT INTO agent_runtimes VALUES (1, 'legacy', 'online', 1, 'ok', ?, 0, 1)",
        (_iso(0),))
    conn.execute("INSERT INTO engine_capabilities VALUES (1, ?, 4, 1)", (TAG,))
    conn.commit()
    return conn


def test_engine_facts_missing_broadcast_column_fail_open():
    from src.domains.runtime.engine import service as svc
    conn = _legacy_db()
    try:
        with db_lock:
            facts = svc._engine_facts(conn.cursor(), 1, TAG, repo_key=REPO,
                                      require_broadcast=True)
        assert facts is not None
        assert facts["broadcast_ok"] is True, "缺列必须 fail-open 视为参与广播"
        assert facts["usable"] is True, "缺列不得把引擎判为不可用"
    finally:
        conn.close()


def test_probe_missing_broadcast_column_fail_open():
    from src.domains.runtime.engine import queue_starve as qs
    conn = _legacy_db()
    try:
        probe = qs.probe_claim_candidates(conn.cursor(), pool_tag=TAG, repo_key=REPO)
        assert probe.scope_engines == 1, "缺列回退后候选不得清空"
        assert probe.broadcast_off_engines == 0
        assert probe.reason_code == ""
    finally:
        conn.close()
