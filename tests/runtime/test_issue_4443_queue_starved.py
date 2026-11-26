"""Issue #4443：池内无可认领引擎 → 派发前置闸门 + 排队龄期收敛。

事故形状：sre 池 6 个 `pull_request_merged` 触发的任务创建后从未被认领
（`runtime_id=0`、`started_at=NULL`），滞留 1h35m–2h53m；全库 215 个健康在线引擎，
但带 sre 能力的唯一一台是 `scope=repo` 且 owner 指向别的仓库 —— 数学上无候选，
而 `claim_by_tag()` 静默 `return None`，全程零日志零告警。

覆盖点：
1. `probe_claim_candidates` 三态（无 tag 能力 / 有 tag 无 scope 覆盖 / 有覆盖=瞬态）；
2. 结构性空 → `apply_structural_gate` 立即 failed + 结构化 result_text + 事件终态；
3. 瞬态（引擎离线）→ 不误杀，只走龄期监控；
4. 软阈值只告警一次（指标 +1 一次，重启后不重复），硬阈值自动 cancelled；
5. 已认领任务（dispatched/running）不受影响。
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import queue_starve as qs

RT_SRE_WRONG_REPO = 94431
RT_SRE_COVER = 94432
RT_ALL = 94433
CRED_WRONG_REPO = 94431
CRED_COVER = 94432
CRED_ALL = 94433
REPO = "gitcode:Lingxi-HandsOn/gallery"


def _iso(seconds_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _clean():
    with db_lock:
        c = db.cursor()
        for tid in ("94431", "94432", "94433"):
            for t, col in (("engine_capabilities", "runtime_id"), ("agent_runtimes", "id"),
                           ("runtime_credentials", "id")):
                try:
                    c.execute(f"DELETE FROM {t} WHERE {col}=?", (int(tid),))
                except Exception:
                    pass
        c.execute("DELETE FROM agent_tasks WHERE id LIKE 't_4443%'")
        c.execute("DELETE FROM events WHERE seq IN (944301, 944302, 944303, 944304, 944305, "
                  "944306, 944307)")
        db.commit()


def _mk_cred(cid: int, *, name: str, scope: str, owner_id: str = "", owner_name: str = ""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO runtime_credentials (id, token_hash, name, device_name, "
            "scope, owner_id, owner_name, status) VALUES (?,?,?,?,?,?,?, 'active')",
            (cid, f"h{cid}", name, f"dev-{name}", scope, owner_id, owner_name))
        db.commit()


def _mk_engine(rid: int, *, credential_id: int, status: str = "online", healthy: int = 1):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_runtimes (id, name, display_name, credential_id, "
            "status, healthy, installed, probe_status, last_seen_at, scope, owner_id) "
            "VALUES (?,?,?,?,?,?,1,'ok',?,'global','')",
            (rid, f"eng-{rid}", f"eng-{rid}", credential_id, status, healthy, _iso(5)))
        db.commit()


def _mk_cap(rid: int, tag: str):
    with db_lock:
        c = db.cursor()
        c.execute("INSERT OR REPLACE INTO engine_capabilities (runtime_id, tag, enabled) "
                  "VALUES (?,?,1)", (rid, tag))
        db.commit()


def _mk_task(tid: str, *, status: str = "queued", runtime_id: int = 0,
             pool_tag: str = "sre", pool_agent_type: str | None = None,
             repo_key: str = REPO, seconds_ago: float = 0, errors: str = "",
             event_seq: int = 0):
    if pool_agent_type is None:
        pool_agent_type = pool_tag
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "repo_key, agent_type, pool_tag, pool_agent_type, event_type, status, prompt, cwd, "
            "skill_files, env_extra, issue_id, created_at, errors) "
            "VALUES (?,?,?,?,?,?,?,?,'pull_request_merged',?,'x','','{}','{}','',?,?)",
            (tid, f"sess-{tid}", runtime_id, event_seq, repo_key, "sre", pool_tag,
             pool_agent_type, status, _iso(seconds_ago), errors))
        db.commit()


def _mk_event(seq: int, *, status: str = "running"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO events (seq, repo_key, issue_id, event_type, agent_type, "
            "status, created_at) VALUES (?,?,?,?,?,?,?)",
            (seq, REPO, "#4443", "pull_request_merged", "sre", status, _iso(4200)))
        db.commit()


def _event_row(seq: int):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, exit_code FROM events WHERE seq=?", (seq,))
        return c.fetchone()


def _task_row(tid: str):
    with db_lock:
        c = db.cursor()
        c.execute("SELECT status, result_text, errors, exit_code, stream_ended, completed_at "
                  "FROM agent_tasks WHERE id=?", (tid,))
        return c.fetchone()


def _probe(**kw):
    with db_lock:
        c = db.cursor()
        return qs.probe_claim_candidates(c, **kw)


def _sweep(tids, **kw):
    """只扫本用例创建的 task id：共享测试库其它滞留 queued 行不参与断言。"""
    kw.setdefault("warn_seconds", 1800)
    kw.setdefault("cancel_seconds", 3600)
    kw.setdefault("min_age_seconds", 120)
    return qs.sweep_queue_starved_once(task_ids=list(tids), **kw)


@pytest.fixture(autouse=True)
def _reset():
    _clean()
    yield
    _clean()


# ── 1. 候选探测三态 ──────────────────────────────────────────────────────────

def test_no_tag_capability_is_structural():
    """全库无任何 sre（也无 all 通配）能力引擎 → no_tag_capability。"""
    _mk_cred(CRED_WRONG_REPO, name="c-4443-a", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "coding")  # 能力数据面有行，但没有 sre
    probe = _probe(pool_tag="sre", repo_key=REPO)
    assert probe.reason_code == qs.REASON_NO_TAG_CAPABILITY
    assert probe.structural is True
    assert probe.tag_engines == 0


def test_tag_but_no_scope_coverage_is_structural():
    """有 sre 引擎但 scope=repo 指向别的仓库 → no_scope_coverage（生产事故形状）。"""
    _mk_cred(CRED_WRONG_REPO, name="c-4443-b", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    probe = _probe(pool_tag="sre", repo_key=REPO)
    assert probe.reason_code == qs.REASON_NO_SCOPE_COVERAGE
    assert probe.structural is True
    assert probe.tag_engines == 1
    assert probe.scope_engines == 0


def test_scope_covered_engine_is_not_structural():
    """有 scope 覆盖的引擎（即使离线）→ 不判结构性空，交龄期监控。"""
    _mk_cred(CRED_COVER, name="c-4443-c", scope="global")
    _mk_engine(RT_SRE_COVER, credential_id=CRED_COVER, status="offline", healthy=0)
    _mk_cap(RT_SRE_COVER, "sre")
    probe = _probe(pool_tag="sre", repo_key=REPO)
    assert probe.reason_code == ""
    assert probe.structural is False
    assert probe.scope_engines == 1


def test_all_wildcard_engine_counts_as_candidate():
    """'all' 通配引擎可认领任意池 → 有候选。"""
    _mk_cred(CRED_ALL, name="c-4443-d", scope="global")
    _mk_engine(RT_ALL, credential_id=CRED_ALL)
    _mk_cap(RT_ALL, "all")
    probe = _probe(pool_tag="sre", repo_key=REPO)
    assert probe.reason_code == ""
    assert probe.scope_engines == 1


class _ScriptedCursor:
    """最小 fake cursor：按 SQL 分支返回脚本化结果（仅用于探测分支的确定性断言）。"""

    def __init__(self, *, runtimes: int, caps_enabled: int, tag_rows=None):
        self.runtimes = runtimes
        self.caps_enabled = caps_enabled
        self.tag_rows = tag_rows or []
        self._one = None
        self._many = []

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        if "COUNT(*) FROM agent_runtimes" in s:
            self._one = (self.runtimes,)
        elif "COUNT(*) FROM engine_capabilities" in s:
            self._one = (self.caps_enabled,)
        elif "DISTINCT ec.runtime_id" in s:
            self._many = list(self.tag_rows)
        else:
            self._one = None
        return self

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._many


def test_cold_registry_is_transient():
    """注册表 0 行（冷启动）→ 不判定，避免误杀首批任务。"""
    probe = qs.probe_claim_candidates(
        _ScriptedCursor(runtimes=0, caps_enabled=5), pool_tag="sre", repo_key=REPO)
    assert probe.reason_code == ""
    assert probe.total_runtimes == 0
    assert probe.structural is False


def test_empty_capability_table_is_transient():
    """引擎已注册但能力表全空（数据面未回填）→ 按瞬态处理，不判死。"""
    probe = qs.probe_claim_candidates(
        _ScriptedCursor(runtimes=3, caps_enabled=0), pool_tag="sre", repo_key=REPO)
    assert probe.reason_code == ""
    assert probe.total_runtimes == 3


# ── 2. 派发前置闸门 ──────────────────────────────────────────────────────────

def test_gate_fails_task_with_structured_reason():
    _mk_cred(CRED_WRONG_REPO, name="c-4443-f", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443gate", seconds_ago=1)
    probe = _probe(pool_tag="sre", repo_key=REPO)
    with db_lock:
        c = db.cursor()
        assert qs.apply_structural_gate(c, task_id="t_4443gate", probe=probe) is True
    row = _task_row("t_4443gate")
    assert row[0] == "failed"
    _txt = row[1] or ""
    for key in ("repo_key=", "pool_tag=", "candidate_count=", "waited_seconds=", "reason_code="):
        assert key in _txt, f"result_text 缺结构化字段 {key}: {_txt}"
    assert qs.REASON_NO_SCOPE_COVERAGE in _txt
    assert row[3] == 1 and row[5], "失败任务必须有 exit_code/completed_at"


def test_gate_does_not_touch_running_task():
    _mk_cred(CRED_WRONG_REPO, name="c-4443-g", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443run", status="running", runtime_id=RT_SRE_WRONG_REPO, seconds_ago=1)
    probe = _probe(pool_tag="sre", repo_key=REPO)
    with db_lock:
        c = db.cursor()
        assert qs.apply_structural_gate(c, task_id="t_4443run", probe=probe) is False
    assert _task_row("t_4443run")[0] == "running"


def test_should_gate_only_for_pool_tasks():
    assert qs.should_gate(runtime_id=0, pool_tag="sre") is True
    assert qs.should_gate(runtime_id=0, pool_agent_type="sre") is True
    assert qs.should_gate(runtime_id=94431, pool_tag="sre") is False, "显式定向任务不走池闸门"
    assert qs.should_gate(runtime_id=0, pool_tag="") is False


def test_gate_disabled_by_env(monkeypatch):
    monkeypatch.setenv("QUEUE_STARVED_GATE", "0")
    assert qs.should_gate(runtime_id=0, pool_tag="sre") is False


# ── 3. 龄期扫描：软阈值只告警一次 / 硬阈值取消 ────────────────────────────────

def _starved_total(tag: str, repo: str) -> float:
    from src.domains.insight.observability import TASK_QUEUE_STARVED
    return TASK_QUEUE_STARVED.labels(pool_tag=tag, repo_key=repo)._value.get()


def test_soft_threshold_warns_once(monkeypatch):
    """超软阈值 → 一条 WARN + 指标 +1；再次扫描/重启不重复告警。"""
    monkeypatch.setenv("QUEUE_STARVED_GATE", "1")
    _mk_cred(CRED_COVER, name="c-4443-h", scope="global")
    _mk_engine(RT_SRE_COVER, credential_id=CRED_COVER, status="online", healthy=1)
    _mk_cap(RT_SRE_COVER, "sre")
    _mk_task("t_4443warn", seconds_ago=2000)
    before = _starved_total("sre", REPO)

    assert _sweep(["t_4443warn"]) == 0, "软阈值不改变任务状态"
    row = _task_row("t_4443warn")
    assert row[0] == "queued", "软阈值只告警，不取消"
    assert qs.already_warned(row[2] or ""), "必须落持久化告警标记"
    assert _starved_total("sre", REPO) == before + 1

    _sweep(["t_4443warn"])
    assert _starved_total("sre", REPO) == before + 1, "同一任务只告警一次（重启后也不重复）"


def test_hard_threshold_cancels_task():
    """超硬阈值仍无引擎认领 → 自动 cancelled + 可追溯原因。"""
    _mk_cred(CRED_COVER, name="c-4443-i", scope="global")
    _mk_engine(RT_SRE_COVER, credential_id=CRED_COVER, status="offline", healthy=0)
    _mk_cap(RT_SRE_COVER, "sre")
    _mk_task("t_4443cancel", seconds_ago=4200, errors=f"x\n{qs._WARN_MARKER}2026-01-01T00:00:00+00:00")
    n = _sweep(["t_4443cancel"])
    assert n == 1
    row = _task_row("t_4443cancel")
    assert row[0] == "cancelled"
    assert qs.REASON_WAIT_TIMEOUT in (row[1] or "")
    assert "waited_seconds=" in (row[1] or "")


def test_sweep_fails_structural_empty_immediately():
    """结构性空候选 → 龄期扫描里不等阈值，立即 failed。"""
    _mk_cred(CRED_WRONG_REPO, name="c-4443-j", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443struct", seconds_ago=300)
    n = _sweep(["t_4443struct"])
    assert n == 1
    row = _task_row("t_4443struct")
    assert row[0] == "failed"
    assert qs.REASON_NO_SCOPE_COVERAGE in (row[1] or "")


def test_sweep_skips_just_enqueued_and_running():
    """刚入队（低于扫描下限）与已认领（running）任务都不动。"""
    _mk_cred(CRED_WRONG_REPO, name="c-4443-k", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443fresh", seconds_ago=5)
    _mk_task("t_4443run2", status="running", runtime_id=RT_SRE_WRONG_REPO, seconds_ago=5400)
    assert _sweep(["t_4443fresh", "t_4443run2"]) == 0
    assert _task_row("t_4443fresh")[0] == "queued"
    assert _task_row("t_4443run2")[0] == "running"


def test_sweep_disabled_by_env(monkeypatch):
    monkeypatch.setenv("QUEUE_STARVED_SWEEP", "0")
    _mk_cred(CRED_WRONG_REPO, name="c-4443-l", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443off", seconds_ago=5400)
    assert _sweep(["t_4443off"]) == 0
    assert _task_row("t_4443off")[0] == "queued"


def test_reason_text_contains_issue_ref():
    probe = qs.CandidateProbe(pool_tag="sre", repo_key=REPO, total_runtimes=3,
                              tag_engines=1, scope_engines=0,
                              reason_code=qs.REASON_NO_SCOPE_COVERAGE)
    txt = qs.reason_text(probe, waited_seconds=120)
    assert "#4443" in txt and "candidate_count=0" in txt and "waited_seconds=120" in txt

# ── 4. 诊断落盘形态 + 入队端到端 ─────────────────────────────────────────────

def test_diag_append_keeps_json_list_parseable():
    """`errors` 是入队时的诊断 JSON 列表 → 追加标记后仍须可解析（UI 归因摘要依赖）。"""
    import json
    _mk_cred(CRED_COVER, name="c-4443-m", scope="global")
    _mk_engine(RT_SRE_COVER, credential_id=CRED_COVER)
    _mk_cap(RT_SRE_COVER, "sre")
    _seed_errors = json.dumps([{"diagnostic": True, "note": "token diag"}], ensure_ascii=False)
    _mk_task("t_4443json", seconds_ago=2000, errors=_seed_errors)
    _sweep(["t_4443json"])
    errs = _task_row("t_4443json")[2] or ""
    parsed = json.loads(errs)
    assert isinstance(parsed, list)
    assert any("queue_starved_warn_at=" in json.dumps(e) for e in parsed)
    # 真实原因通道不受诊断条目污染
    from src.domains.runtime.public import summarize_task_errors
    assert all("queue_starved_warn_at=" not in s for s in summarize_task_errors(errs))


def test_enqueue_gate_fails_pool_task_end_to_end():
    """入队入口端到端：池任务无 scope 覆盖引擎 → 落 failed + 结构化原因（非永久 queued）。"""
    from src.domains.runtime.engine import service as svc
    _mk_cred(CRED_WRONG_REPO, name="c-4443-n", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    tid = svc.enqueue_task(agent_session_id="sess-4443e2e", runtime_id=0,
                           pool_agent_type="sre", pool_tag="sre",
                           prompt="deploy", repo_key=REPO, event_type="pull_request_merged")
    row = _task_row(tid)
    assert row[0] == "failed", f"结构性空候选必须入队即判死（Issue #4443），实际 {row[0]}"
    assert qs.REASON_NO_SCOPE_COVERAGE in (row[1] or "")
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        db.commit()


def test_gate_uses_injected_commit_callback():
    """提交回调由调用方注入（游标所属连接），不依赖无条件提交主库。"""
    _mk_cred(CRED_WRONG_REPO, name="c-4443-o", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443commit", seconds_ago=1)
    probe = _probe(pool_tag="sre", repo_key=REPO)
    calls = []

    def _commit():
        calls.append(1)
        db.commit()

    with db_lock:
        c = db.cursor()
        assert qs.apply_structural_gate(
            c, task_id="t_4443commit", probe=probe, commit=_commit) is True
    assert calls == [1], "必须使用调用方注入的提交回调"
    assert _task_row("t_4443commit")[0] == "failed"


def test_hard_threshold_cancels_linked_event_as_cancelled():
    """任务 cancelled → 关联事件按 final_status 收敛为 cancelled（不再固定 failed）。"""
    _mk_cred(CRED_COVER, name="c-4443-p", scope="global")
    _mk_engine(RT_SRE_COVER, credential_id=CRED_COVER, status="offline", healthy=0)
    _mk_cap(RT_SRE_COVER, "sre")
    _mk_event(944306, status="running")
    _mk_task("t_4443casevt", seconds_ago=4200, event_seq=944306,
             errors=f"x\n{qs._WARN_MARKER}2026-01-01T00:00:00+00:00")
    assert _sweep(["t_4443casevt"]) == 1
    assert _task_row("t_4443casevt")[0] == "cancelled"
    ev = _event_row(944306)
    assert ev and ev[0] == "cancelled", f"事件终态应随任务 cancelled，实际 {ev}"
    assert ev[1] == -1


def test_sweep_uses_pool_agent_type_when_pool_tag_empty():
    """仅 pool_agent_type 的池任务也进入龄期扫描（与入队闸门标签来源一致）。"""
    _mk_cred(CRED_WRONG_REPO, name="c-4443-q", scope="repo", owner_id="hwScilab/sci-space")
    _mk_engine(RT_SRE_WRONG_REPO, credential_id=CRED_WRONG_REPO)
    _mk_cap(RT_SRE_WRONG_REPO, "sre")
    _mk_task("t_4443agtype", pool_tag="", pool_agent_type="sre", seconds_ago=300)
    n = _sweep(["t_4443agtype"])
    assert n == 1
    row = _task_row("t_4443agtype")
    assert row[0] == "failed"
    assert qs.REASON_NO_SCOPE_COVERAGE in (row[1] or "")
