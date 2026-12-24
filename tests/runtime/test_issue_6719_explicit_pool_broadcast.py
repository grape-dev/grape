"""Issue #6719：显式池广播关闭的认领、归因、回收、派发统一口径。

覆盖：
- 认领侧：`pool_engine_ids` 非空即可被集合内引擎认领（不再依赖 `pool_explicit`）；
  空集合/集合外引擎仍不认领；打开广播后同样可认领。
- 归因侧：显式池全关广播 → `broadcast_disabled`；广播关闭但引擎满载 → `all_busy`。
- 回收侧：`probe_claim_candidates(engine_ids=...)` 只探测集合成员；queued sweeper 与
  900s 安全网使用同一 reason_code。
- 派发侧：`get_scene_pool_engine_ids` 排除广播关闭引擎；仅剩关闭广播引擎时单元素定向。
"""
import datetime
import json

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import queue_starve as qs
from src.domains.runtime.engine import service as svc

TAG = "i6719tag"
REPO = "gitcode:bk6719/repo"
SID = "i6719"


def _now(seconds_ago: float = 0) -> str:
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        try:
            c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_i6719%'")
            c.execute("DELETE FROM agent_runtimes WHERE id BETWEEN 67190 AND 67199")
            c.execute("DELETE FROM engine_capabilities WHERE runtime_id BETWEEN 67190 AND 67199")
            c.execute("DELETE FROM runtime_credentials WHERE id BETWEEN 67190 AND 67199")
            c.execute("DELETE FROM events WHERE seq BETWEEN 671900 AND 671999")
            c.execute("DELETE FROM devops_pipeline_scene WHERE scene_id LIKE 't6719%'")
            c.execute("DELETE FROM user_repos WHERE repo_key IN "
                      "('bk6719/repo', 'gitcode:bk6719/repo')")
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


def _mk_engine(rid: int, *, broadcast: int = 1, tag: str = TAG,
               max_concurrent: int = 4, credential_id: int = 0):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, name, status, healthy, installed, credential_id, last_seen_at, "
            "probe_status, max_concurrent, broadcast_enabled) "
            "VALUES (?,?, 'online', 1, 1, ?, ?, 'ok', ?, ?)",
            (rid, f"eng-{rid}", credential_id, _now(), max_concurrent, broadcast))
        c.execute(
            "INSERT OR REPLACE INTO engine_capabilities "
            "(runtime_id, tag, max_concurrent, enabled) VALUES (?,?,?,1)",
            (rid, tag, max_concurrent))
        db.commit()


def _mk_task(tid: str, *, pool=None, tag: str = TAG, source: str = "scene",
             explicit: int = 1, runtime_id: int = 0, ago: float = 0,
             status: str = "queued", errors: str = "", pool_raw=None):
    with db_lock:
        c = db.cursor()
        _pool_val = pool_raw if pool_raw is not None else (json.dumps(pool) if pool else "")
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, status, runtime_id, pool_tag, "
            "pool_agent_type, pool_engine_ids, pool_engine_source, pool_explicit, "
            "agent_session_id, issue_session_id, created_at, agent_type, repo_key, "
            "event_seq, prompt, skill_files, errors) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'coding', ?, 0, 'p', '{}', ?)",
            (tid, status, runtime_id, tag, tag, _pool_val,
             source, explicit, f"{tid}-sess", f"{SID}-{tid}", _now(ago), REPO,
             errors))
        db.commit()
    return tid


def _row(tid: str):
    with db_lock:
        return db.cursor().execute(
            "SELECT status, result_text, errors FROM agent_tasks WHERE id=?",
            (tid,)).fetchone()


# ── 认领侧 ──────────────────────────────────────────────────────────────────

def test_claim_by_tag_claims_nonempty_pool_without_explicit_marker():
    """集合非空即可认领：广播关闭 + pool_explicit=0 仍在集合内放行。"""
    _mk_engine(67190, broadcast=0)
    tid = _mk_task("t_i6719_claim", pool=[67190], explicit=0)

    got = svc.claim_by_tag(TAG, 67190)

    assert got and got["id"] == tid
    assert _row(tid)[0] == "running"


def test_claim_by_tag_skips_empty_pool_when_broadcast_off():
    """空集合 = 无约束广播：关闭广播的引擎仍不认领。"""
    _mk_engine(67191, broadcast=0)
    tid = _mk_task("t_i6719_empty", pool=None, explicit=0)

    assert svc.claim_by_tag(TAG, 67191) is None
    assert _row(tid)[0] == "queued"


def test_claim_by_tag_skips_empty_json_pool_when_broadcast_off():
    """历史/旁路写入的 '[]' 与空串同属无集合：关闭广播的引擎不得认领。"""
    _mk_engine(67191, broadcast=0)
    tid = _mk_task("t_i6719_empty_json", pool_raw="[]", explicit=0)

    assert svc.claim_by_tag(TAG, 67191) is None
    assert _row(tid)[0] == "queued"


def test_claim_by_tag_skips_engine_outside_pool():
    """集合成员校验仍在：集合外引擎不得认领。"""
    _mk_engine(67192, broadcast=0)
    _mk_engine(67193, broadcast=0)
    tid = _mk_task("t_i6719_outside", pool=[67193])

    assert svc.claim_by_tag(TAG, 67192) is None
    assert _row(tid)[0] == "queued"


def test_claim_by_tag_claims_after_broadcast_enabled():
    """打开广播后同一用例可被认领执行。"""
    _mk_engine(67194, broadcast=1)
    tid = _mk_task("t_i6719_on", pool=[67194])

    got = svc.claim_by_tag(TAG, 67194)

    assert got and got["id"] == tid
    assert _row(tid)[0] == "running"


# ── 归因侧 ──────────────────────────────────────────────────────────────────

def test_classify_explicit_pool_broadcast_off_is_broadcast_disabled():
    _mk_engine(67195, broadcast=0)
    with db_lock:
        bucket = svc._classify_unclaimed_reason(
            db.cursor(), [67195], TAG, repo_key=REPO, require_broadcast=True)
    assert bucket == "broadcast_disabled"


def test_classify_broadcast_off_busy_stays_all_busy():
    """广播关闭但引擎满载 → 满载优先，不误报广播关闭。"""
    _mk_engine(67196, broadcast=0, max_concurrent=1)
    _mk_task("t_i6719_busy", pool=[67196], runtime_id=67196, status="running")
    with db_lock:
        bucket = svc._classify_unclaimed_reason(
            db.cursor(), [67196], TAG, repo_key=REPO, require_broadcast=True)
    assert bucket == "all_busy"


def test_classify_unclaimed_engine_reason_per_engine_mixed_pool():
    """混合池逐引擎归因：满载与广播关闭各有各的桶，聚合仍取整池首个命中桶。"""
    _mk_engine(67195, broadcast=0, max_concurrent=1)
    _mk_engine(67196, broadcast=0)
    _mk_task("t_i6719_mixed_holder", pool=[67195], runtime_id=67195, status="running")
    with db_lock:
        c = db.cursor()
        busy = svc._classify_unclaimed_engine_reason(
            c, 67195, TAG, repo_key=REPO, require_broadcast=True)
        free = svc._classify_unclaimed_engine_reason(
            c, 67196, TAG, repo_key=REPO, require_broadcast=True)
        agg = svc._classify_unclaimed_reason(
            c, [67195, 67196], TAG, repo_key=REPO, require_broadcast=True)
    assert busy == "all_busy"
    assert free == "broadcast_disabled"
    assert agg == "broadcast_disabled"


def test_probe_broadcast_off_busy_reports_all_busy():
    """回收探针同样先判容量：广播关闭候选全部满载归 all_busy，与 900s 分类器一致。"""
    _mk_engine(67196, broadcast=0, max_concurrent=1)
    _mk_task("t_i6719_probe_busy", pool=[67196], runtime_id=67196, status="running")
    with db_lock:
        probe = qs.probe_claim_candidates(
            db.cursor(), pool_tag=TAG, repo_key=REPO, engine_ids=[67196])
    assert probe.reason_code == qs.REASON_ALL_BUSY
    assert probe.structural is False


def test_stale_broadcast_off_full_waits_before_hard_window(monkeypatch):
    """广播关闭但满载：硬窗口前只排队等容量，不在 120s 门槛提前判 all_busy 失败。"""
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    _mk_engine(67196, broadcast=0, max_concurrent=1)
    _mk_task("t_i6719_waitholder", pool=[67196], runtime_id=67196, status="running")
    tid = _mk_task("t_i6719_wait", pool=[67196], source="", explicit=0, ago=200)

    svc._check_stale_queued_tasks()

    assert _row(tid)[0] == "queued", "硬窗口前不得判死"


def test_stale_auto_broadcast_off_full_fails_with_binding_kept(monkeypatch):
    """Issue #6990：广播关闭且满载的 auto 任务不再降级放行全局池——按 all_busy 归因
    诚实失败，绑定保持、source 保持 auto。"""
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    _mk_engine(67196, broadcast=0, max_concurrent=1)
    _mk_task("t_i6719_busy_auto_holder", pool=[67196], runtime_id=67196,
             status="running")
    tid = _mk_task("t_i6719_auto", pool=[67196], source="auto", explicit=0,
                   ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60)

    svc._check_stale_queued_tasks()

    with db_lock:
        row = db.cursor().execute(
            "SELECT status, pool_engine_ids, pool_engine_source, result_text, errors "
            "FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    msg = (row[3] or "") + (row[4] or "")
    assert row[0] == "failed", f"满载 auto 任务应诚实失败，实际 {row[0]}"
    assert json.loads(row[1] or "[]") == [67196], f"绑定不得被撕掉，实际 {row[1]!r}"
    assert row[2] == "auto", f"来源不得被改写成 degraded，实际 {row[2]!r}"
    assert "degraded" not in msg, f"不得写降级文案，实际: {msg}"
    assert "all_busy" in msg, f"失败原因须含逐引擎归因 all_busy，实际: {msg}"


def test_stale_nonempty_pool_without_marker_stays_claimable(monkeypatch):
    """非空集合 + source='' + pool_explicit=0：认领侧可被集合内关闭广播引擎认领，
    120s 陈旧窗口不得按纯广播提前判 broadcast_disabled（与认领准入同判据）。"""
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    _mk_engine(67197, broadcast=0)
    tid = _mk_task("t_i6719_implicit_set", pool=[67197], source="", explicit=0,
                   ago=svc._STALE_QUEUED_THRESHOLD + 60)

    svc._check_stale_queued_tasks()

    assert _row(tid)[0] == "queued", "可被集合内引擎认领的任务不得在 120s 窗口提前判死"


def test_stale_explicit_pool_reports_broadcast_disabled(monkeypatch):
    """900s 安全网：显式池全关广播不再报 unclaimed，文案指明引擎与开关。"""
    import src.domains.runtime.engine.health_scorer as hs
    monkeypatch.setattr(hs, "is_healthy", lambda eid, **kw: True, raising=False)
    _mk_engine(67197, broadcast=0)
    _mk_task("t_i6719_stale", pool=[67197], source="scene", explicit=1,
             ago=svc._STALE_QUEUED_HARD_THRESHOLD + 60)

    svc._check_stale_queued_tasks()

    status, result_text, errors = _row("t_i6719_stale")
    msg = (result_text or "") + (errors or "")
    assert status == "failed"
    assert "broadcast_disabled" in msg
    assert "unclaimed" not in msg
    assert "eng-67197" in msg, "文案须指明集合内引擎"
    assert "broadcast_enabled=1" in msg, "文案须给出打开广播的指引"


# ── 回收侧 ──────────────────────────────────────────────────────────────────

def test_probe_scopes_to_explicit_pool_members():
    """集合外存在广播开启引擎，不得掩盖集合内全关广播。"""
    _mk_engine(67198, broadcast=0)
    _mk_engine(67199, broadcast=1)
    with db_lock:
        c = db.cursor()
        pool = qs.probe_claim_candidates(
            c, pool_tag=TAG, repo_key=REPO, engine_ids=[67198])
        global_probe = qs.probe_claim_candidates(c, pool_tag=TAG, repo_key=REPO)
    assert pool.reason_code == qs.REASON_BROADCAST_DISABLED
    assert pool.structural is False
    assert global_probe.reason_code == ""
    assert global_probe.scope_engines == 1


def test_queued_sweeper_uses_broadcast_disabled_reason_code():
    """queued sweeper 与 900s 安全网/入队闸门输出同一 reason_code。"""
    _mk_engine(67190, broadcast=0)
    _mk_task("t_i6719_sweep", pool=[67190], source="scene", explicit=1, ago=4200,
             errors=f"x\n{qs._WARN_MARKER}{_now()}")
    n = qs.sweep_queue_starved_once(
        task_ids=["t_i6719_sweep"], warn_seconds=1800, cancel_seconds=3600,
        min_age_seconds=120)
    assert n == 1
    status, result_text, errors = _row("t_i6719_sweep")
    assert status == "cancelled"
    assert qs.REASON_BROADCAST_DISABLED == "broadcast_disabled"
    assert "broadcast_disabled" in (result_text or "")
    assert "broadcast_disabled" in (errors or "")


def test_queued_sweeper_reports_all_busy_when_broadcast_on_full():
    """广播开启但候选全部满载：sweeper 与 900s 分类器同归 all_busy，不落 queue_wait_timeout。"""
    _mk_engine(67196, broadcast=1, max_concurrent=1)
    _mk_task("t_i6719_on_busy_holder", pool=[67196], runtime_id=67196, status="running")
    _mk_task("t_i6719_on_busy", pool=[67196], source="scene", explicit=1, ago=4200,
             errors=f"x\n{qs._WARN_MARKER}{_now()}")
    n = qs.sweep_queue_starved_once(
        task_ids=["t_i6719_on_busy"], warn_seconds=1800, cancel_seconds=3600,
        min_age_seconds=120)
    assert n == 1
    status, result_text, errors = _row("t_i6719_on_busy")
    assert status == "cancelled"
    assert "all_busy" in (errors or "")
    assert "queue_wait_timeout" not in (errors or "")


# ── 派发侧 ──────────────────────────────────────────────────────────────────

def _mk_dispatch_engine(rid: int, *, broadcast: int):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_credentials "
            "(id, token_hash, name, device_name, scope, owner_id, owner_name, status) "
            "VALUES (?,?,?,?, 'global', '', 'tester', 'active')",
            (rid, f"h{rid}", f"c-{rid}", f"dev-{rid}"))
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes "
            "(id, name, display_name, credential_id, status, healthy, installed, "
            "probe_status, last_seen_at, scope, owner_id, broadcast_enabled) "
            "VALUES (?,?,?,?, 'online', 1, 1, 'ok', ?, 'global', '', ?)",
            (rid, f"eng-{rid}", f"eng-{rid}", rid, _now(), broadcast))
        c.execute(
            "INSERT OR REPLACE INTO engine_capabilities "
            "(runtime_id, tag, enabled) VALUES (?, 'coding', 1)", (rid,))
        db.commit()


def _mk_scene(scene_id: str, engine_ids: list):
    from src.domains.mgmt.pipeline_config import create_custom_scene
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR IGNORE INTO user_repos "
            "(user_id, repo_key, owner, name, is_join) "
            "VALUES (1, 'gitcode:bk6719/repo', 'bk6719', 'repo', 1)")
        db.commit()
    create_custom_scene(
        scene_id=scene_id, name=scene_id, description="",
        repo_key="bk6719/repo",
        nodes=[{"id": "coding", "tag": "coding", "skill": "test-skill",
                "mode": "emit", "next": "done", "handoff": "complete",
                "engine_runtime_ids": engine_ids}])


def test_dispatch_pool_excludes_broadcast_off_engines():
    _mk_dispatch_engine(67196, broadcast=1)
    _mk_dispatch_engine(67197, broadcast=0)
    _mk_scene("t6719-mixed", [67196, 67197])

    pool = svc_engine_select().get_scene_pool_engine_ids(
        "t6719-mixed", "coding", repo_key="bk6719/repo", user_id=1)

    assert json.loads(pool) == [67196], "显式池应排除广播关闭引擎"


def test_dispatch_only_broadcast_off_falls_back_to_directed_single():
    _mk_dispatch_engine(67198, broadcast=0)
    _mk_scene("t6719-off", [67198])

    pool = svc_engine_select().get_scene_pool_engine_ids(
        "t6719-off", "coding", repo_key="bk6719/repo", user_id=1)

    assert json.loads(pool) == [67198], "仅剩广播关闭引擎时按任务级定向下发"


def test_dispatch_only_broadcast_off_picks_min_runtime_id_deterministically():
    """多台关闭广播引擎时单元素定向取最小 runtime_id，不依赖 SQL 无序返回。"""
    _mk_dispatch_engine(67199, broadcast=0)
    _mk_dispatch_engine(67198, broadcast=0)
    _mk_scene("t6719-off-multi", [67199, 67198])

    pool = svc_engine_select().get_scene_pool_engine_ids(
        "t6719-off-multi", "coding", repo_key="bk6719/repo", user_id=1)

    assert json.loads(pool) == [67198]


def svc_engine_select():
    from src.domains.runtime.engine import engine_select
    return engine_select