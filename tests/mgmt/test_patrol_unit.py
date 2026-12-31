from __future__ import annotations

import os
import re
import json
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")

from src.api import patrol as patrol_mod
from src.api import patrol_compensate as pc

import src.kernel.session_manager as _sm

SENTINEL_REPO = "gitcode:patrol-test/r1"


def _iso(dt=None) -> str:
    dt = dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _old(minutes: int) -> str:
    return _iso(datetime.now(timezone.utc) - timedelta(minutes=minutes))




class _FakeCursor:
    def __init__(self, fake_db):
        self._db = fake_db
        self._rows = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        self._db.executed.append((sql, tuple(params) if not isinstance(params, tuple) else params))
        if sql.lstrip().upper().startswith("SELECT"):
            self._rows = self._db._take(sql, params)
        else:
            rc = self._db._rowcounts
            self.rowcount = rc.pop(0) if rc else 1
        return self

    def executemany(self, sql, seq_of_params=()):
        params = tuple(seq_of_params)
        self._db.executed.append((sql, params))
        rc = self._db._rowcounts
        self.rowcount = rc.pop(0) if rc else len(params)
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeDb:

    def __init__(self, results=(), rowcounts=()):
        self._results = [(frag, rows) for frag, rows in results]
        self._rowcounts = list(rowcounts)
        self.cursors = []
        self.executed = []
        self.commits = 0

    def cursor(self):
        c = _FakeCursor(self)
        self.cursors.append(c)
        return c

    def commit(self):
        self.commits += 1

    def _take(self, sql, params=()):
        for i, (frag, rows) in enumerate(self._results):
            if frag in sql:
                if ("ORDER BY completed_at, id" in sql and "completed_at = ?" in sql
                        and "LIMIT 1" not in sql and len(params) >= 3):
                    cur = (str(params[-3]), str(params[-2]))
                    page = [r for r in rows if (str(r[4] or ""), str(r[0])) > cur]
                    return page[:params[-1]]
                if "ORDER BY id" in sql and "id > ?" in sql and len(params) >= 2:
                    cursor = params[-2]
                    page = [r for r in rows if str(r[0]) > str(cursor)]
                    return page[:params[-1]]
                return rows
        return []




def _cand_row(tid, issue="#101", repo=SENTINEL_REPO, agent="coding",
              result_text="", completed_at=None):
    return (tid, repo, issue, agent, result_text, completed_at or _old(60))


def _run_row(tid, started_at=None, created_at=None, stream_ended=0):
    return (tid, SENTINEL_REPO, "#101", "coding", 1,
            started_at or _old(10), created_at or _old(70), stream_ended)


def _queued_row(tid, created_at=None):
    return (tid, SENTINEL_REPO, "#101", "coding", 1, created_at or _old(10))


def _scan_db(candidates):
    frag5 = [(r[0], r[1], r[2], r[3], r[5]) for r in candidates]
    texts = [(r[0], r[4]) for r in candidates if r[4]]
    scripts = [("FROM agent_tasks WHERE status='completed'", frag5)]
    if texts:
        scripts.append(("id IN", texts))
    return FakeDb(scripts)


def _detect(candidates, l1=False, l2=False, terminal="", subtask_parent="",
            confirm_minutes=10):
    fake = _scan_db(candidates)
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", __import__("threading").Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": confirm_minutes}), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: terminal), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: l1), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: l2), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: subtask_parent):
        return patrol_mod.detect_broken_chains("")




def test_t7_extract_next_step_and_target():
    rt = json.dumps({"next_step": "a2a-qa", "conclusion": "done"})
    assert patrol_mod.extract_next_step(rt) == "a2a-qa"
    assert patrol_mod.parse_target_agent("a2a-qa") == "qa"
    assert patrol_mod.parse_target_agent("a2a:sre") == "sre"
    assert patrol_mod.extract_next_step("not json") == ""
    assert patrol_mod.parse_target_agent("a2a-") == ""


def test_t7_pr_subscription_chain_excluded():
    assert patrol_mod._is_pr_subscription_chain("#pr_123") is True
    assert patrol_mod._is_pr_subscription_chain("#101") is False




def test_t1_broken_chain_detected():
    tid = "u-1"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}))])
    hit = [f for f in findings if f["task_id"] == tid]
    assert hit, "L1 空 + L2 空 + 超窗 → 应命中断链"
    assert hit[0]["suggestion"].startswith("补发交棒")


def test_t2_within_window_silent():
    tid = "u-2"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}),
                                  completed_at=_old(5))])
    assert not [f for f in findings if f["task_id"] == tid], "未超窗应静默"


def test_t3_non_a2a_prefix_not_reported():
    tid = "u-3"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "review"}))])
    assert not [f for f in findings if f["task_id"] == tid]


def test_t11_normal_chain_no_finding():
    tid = "u-4"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}))],
                       l1=True)
    assert not [f for f in findings if f["task_id"] == tid]


def test_t1f_l2_completed_downstream_counts():
    tid = "u-5"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}))],
                       l2=True)
    assert not [f for f in findings if f["task_id"] == tid]


def test_t1b_l2_stale_correlation_not_evidence():
    tid = "u-6"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}))],
                       l2=False)
    assert [f for f in findings if f["task_id"] == tid], "无关联下游 → 断链照报"


def test_t14_pr_subscription_excluded_from_candidates():
    tid = "u-7"
    findings = _detect([_cand_row(tid, issue="#pr_77",
                                  result_text=json.dumps({"next_step": "a2a-qa"}))])
    assert not [f for f in findings if f["task_id"] == tid], "PR 订阅链零 finding（D17）"


def test_t1_unparseable_target_suggestion_manual():
    tid = "u-8"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-"}))])
    hit = [f for f in findings if f["task_id"] == tid]
    assert hit and "人工" in hit[0]["suggestion"]




def test_t6_stalled_issue_is_aggregate_view():
    broken = [{"kind": "broken_chain", "task_id": "u-a", "event_seq": 0,
               "repo_key": SENTINEL_REPO, "issue_id": "#104",
               "detail": "{}", "suggestion": "s"}]
    stalled = patrol_mod.derive_stalled_issues(broken)
    hit = [s for s in stalled if s["issue_id"] == "#104" and s["repo_key"] == SENTINEL_REPO]
    assert hit, "断链应聚合出 stalled_issue"
    assert "u-a" in json.loads(hit[0]["detail"])["broken_task_ids"]
    broken.append({"kind": "broken_chain", "task_id": "u-b", "event_seq": 0,
                   "repo_key": SENTINEL_REPO, "issue_id": "#104",
                   "detail": "{}", "suggestion": "s"})
    broken.append({"kind": "broken_chain", "task_id": "u-c", "event_seq": 0,
                   "repo_key": "gitcode:patrol-test/r2", "issue_id": "#105",
                   "detail": "{}", "suggestion": "s"})
    stalled = patrol_mod.derive_stalled_issues(broken)
    assert len([s for s in stalled if s["issue_id"] == "#104"]) == 1
    assert len(stalled) == 2




def _detect_zombies(running=(), queued=(), engine_unreachable=False, scene_missing=False):
    fake = FakeDb([
        ("FROM agent_tasks WHERE status='running'", list(running)),
        ("FROM agent_tasks WHERE status='queued'", list(queued)),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", __import__("threading").Lock()), \
         patch.object(patrol_mod, "_engine_unreachable", lambda rid: engine_unreachable), \
         patch.object(patrol_mod, "_scene_missing", lambda rk, iid: scene_missing):
        return patrol_mod.detect_zombies()


def test_t5_zombie_running_signal_tier():
    findings = _detect_zombies(running=[_run_row("u-z1", stream_ended=1)])
    hit = [f for f in findings if f["task_id"] == "u-z1"]
    assert hit and hit[0]["kind"] == "zombie_running_signal", "stream_ended=1 确定性高置信档"


def test_t5_zombie_running_window_tier():
    findings = _detect_zombies(running=[_run_row("u-z2", started_at=_old(130), stream_ended=0)])
    hit = [f for f in findings if f["task_id"] == "u-z2"]
    assert hit and hit[0]["kind"] == "zombie_running_window", "2h 无信号低置信档"


def test_t5_zombie_running_fresh_not_reported():
    findings = _detect_zombies(running=[_run_row("u-z3", started_at=_old(10), stream_ended=0)])
    assert not [f for f in findings if f["task_id"] == "u-z3"], "阈值内不报"


def test_t5_zombie_queued_dead_engine():
    findings = _detect_zombies(queued=[_queued_row("u-q1")], engine_unreachable=True)
    hit = [f for f in findings if f["task_id"] == "u-q1"]
    assert hit and hit[0]["kind"] == "zombie_queued_dead"
    assert json.loads(hit[0]["detail"])["cause"] == "engine_unreachable"


def test_t5_zombie_queued_local_healthy_not_dead():
    findings = _detect_zombies(queued=[_queued_row("u-q2", created_at=_old(10))],
                               engine_unreachable=False, scene_missing=False)
    dead = [f for f in findings if f["task_id"] == "u-q2" and f["kind"] == "zombie_queued_dead"]
    assert not dead, "引擎健康 → 不归永不调度"


def test_t5_zombie_queued_window_fallback():
    findings = _detect_zombies(queued=[_queued_row("u-q3", created_at=_old(60 * 25))])
    hit = [f for f in findings if f["task_id"] == "u-q3"]
    assert hit and hit[0]["kind"] == "zombie_queued_window", "引擎在线超窗 → 观察档"


def test_t5_zombie_queued_scene_missing():
    findings = _detect_zombies(queued=[_queued_row("u-q4")], scene_missing=True)
    hit = [f for f in findings if f["task_id"] == "u-q4"]
    assert hit and hit[0]["kind"] == "zombie_queued_dead"
    assert json.loads(hit[0]["detail"])["cause"] == "scene_missing"


def test_t5_engine_unreachable_predicate_forms():
    def _engine_row(cred_id, status="online", last_seen=None, installed=1, healthy=1):
        return (cred_id, status, last_seen, installed, healthy)

    def _probe(row):
        fake = FakeDb([("FROM agent_runtimes WHERE id=?", [row] if row else [])])
        with patch.object(patrol_mod, "db", fake), \
             patch.object(patrol_mod, "db_lock", __import__("threading").Lock()):
            return patrol_mod._engine_unreachable(123)

    assert _probe(_engine_row(5, status="offline")) is True
    assert _probe(_engine_row(5, status="online", last_seen=_iso())) is False
    assert _probe(_engine_row(5, status="online", last_seen=_old(60))) is True
    assert _probe(_engine_row(0, installed=1, healthy=1)) is False
    assert _probe(_engine_row(0, installed=0, healthy=1)) is True
    assert _probe(None) is True
    assert patrol_mod._engine_unreachable(0) is False


def test_t5_scene_missing_predicate():
    calls = {}

    def _fake_stage(repo, issue):
        calls["stage"] = (repo, issue)
        return {"scene_id": _scene_id_holder[0]}

    def _fake_cfg(scene_id, repo_key=None):
        calls["cfg"] = scene_id
        return _cfg_holder[0]

    import src.api.session_store as _ss
    import src.domains.mgmt.pipeline_config as _pconf
    _scene_id_holder = [""]
    _cfg_holder = [None]
    with patch.object(_ss, "get_issue_stage", _fake_stage), \
         patch.object(_pconf, "get_pipeline_config", _fake_cfg):
        _scene_id_holder[0] = ""
        assert patrol_mod._scene_missing(SENTINEL_REPO, "#401") is False, "无场景绑定不判死"
        _scene_id_holder[0] = "gone-scene"
        _cfg_holder[0] = None
        assert patrol_mod._scene_missing(SENTINEL_REPO, "#401") is True, "解析不到真实场景"
        _cfg_holder[0] = {"fallback": True}
        assert patrol_mod._scene_missing(SENTINEL_REPO, "#401") is True, "回退 default 即场景不存在"
        _cfg_holder[0] = {"fallback": False, "nodes": ["issue", "qa"]}
        assert patrol_mod._scene_missing(SENTINEL_REPO, "#401") is False
    assert calls["cfg"] == "gone-scene"




def test_t9_config_file_bad_values_fall_back():
    import tempfile as _tf
    bad = {"interval_seconds": "banana", "confirm_minutes": -5,
           "lookback_mode": "banana", "compensate_enabled": "yes", "未知键": 1}
    with _tf.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(bad, f)
        p = f.name
    try:
        cfg = patrol_mod._load_patrol_config(p)
        assert cfg == patrol_mod._DEFAULTS, f"坏值应逐键回落默认: {cfg}"
        with open(p, "w") as f:
            json.dump({"interval_seconds": 120, "compensate_enabled": False}, f)
        cfg2 = patrol_mod._load_patrol_config(p)
        assert cfg2["interval_seconds"] == 120
        assert cfg2["compensate_enabled"] is False
        assert cfg2["confirm_minutes"] == patrol_mod._DEFAULTS["confirm_minutes"]
        with open(p, "w") as f:
            f.write("{not-json")
        assert patrol_mod._load_patrol_config(p) == patrol_mod._DEFAULTS
        with open(p, "w") as f:
            f.write("[1,2]")
        assert patrol_mod._load_patrol_config(p) == patrol_mod._DEFAULTS
    finally:
        os.remove(p)


def test_t9b_no_env_reads_config_file_only():
    src = open(os.path.join(ROOT, "src", "api", "patrol.py"), encoding="utf-8").read()
    assert not re.findall(r"os\.environ", src), "patrol 不应读环境变量"
    assert patrol_mod._DEFAULTS["compensate_enabled"] is True


def test_t10_runtime_config_meta_is_source_of_truth():
    _meta = {}

    def _fake_meta(key):
        return _meta.get(key, "")

    with patch.object(patrol_mod, "_meta_value", _fake_meta), \
         patch.object(patrol_mod, "_cfg", dict(patrol_mod._DEFAULTS)):
        rc = patrol_mod.patrol_runtime_config()
        assert rc["interval_seconds"] == 300 and rc["confirm_minutes"] == 10
        assert rc["lookback_mode"] == "runtime" and rc["compensate_enabled"] is True
        _meta.update({"patrol:interval_seconds": "600",
                      "patrol:confirm_minutes": "7",
                      "patrol:lookback_mode": "audit"})
        rc2 = patrol_mod.patrol_runtime_config()
        assert rc2["interval_seconds"] == 600 and rc2["confirm_minutes"] == 7
        assert rc2["lookback_mode"] == "audit"
        _meta.update({"patrol:interval_seconds": "banana",
                      "patrol:lookback_mode": "banana"})
        rc3 = patrol_mod.patrol_runtime_config()
        assert rc3["interval_seconds"] == 300 and rc3["lookback_mode"] == "runtime"


def test_t19_dynamic_switch_and_blocklist():
    _meta = {}

    def _fake_meta(key):
        return _meta.get(key, "")

    with patch.object(patrol_mod, "_meta_value", _fake_meta):
        assert patrol_mod.compensate_enabled() is True
        assert patrol_mod.compensate_repo_blocked(SENTINEL_REPO) is False
        _meta["patrol:compensate_enabled"] = "false"
        assert patrol_mod.compensate_enabled() is False
        _meta["patrol:compensate_enabled"] = "banana"
        assert patrol_mod.compensate_enabled() is False
        _meta["patrol:compensate_enabled"] = "true"
        _meta["patrol:compensate_blocklist"] = SENTINEL_REPO
        assert patrol_mod.compensate_repo_blocked(SENTINEL_REPO) is True
        assert patrol_mod.compensate_repo_blocked("gitcode:other/r") is False
        _meta["patrol:compensate_blocklist"] = "*"
        assert patrol_mod.compensate_repo_blocked("gitcode:any/r") is True
        _meta["patrol:compensate_blocklist"] = "gitcode:a/r1, gitcode:b/r2"
        assert patrol_mod.compensate_repo_blocked("gitcode:b/r2") is True
        assert patrol_mod.compensate_repo_blocked("gitcode:c/r3") is False


def test_t19b_scan_enabled_switch_gates_auto_scan_only():
    _meta = {}

    def _fake_meta(key):
        return _meta.get(key, "")

    with patch.object(patrol_mod, "_meta_value", _fake_meta):
        assert patrol_mod.scan_enabled() is True
        _meta["patrol:scan_enabled"] = "false"
        assert patrol_mod.scan_enabled() is False
        _meta["patrol:scan_enabled"] = "banana"
        assert patrol_mod.scan_enabled() is False
        _meta["patrol:scan_enabled"] = "true"
        assert patrol_mod.scan_enabled() is True
    src = open(os.path.join(ROOT, "src", "api", "patrol.py"), encoding="utf-8").read()
    body = src[src.find("async def patrol_loop"):src.find("def _hostname")]
    assert 'if rc["scan_enabled"]:' in body
    j_scan_gate = body.find('if rc["scan_enabled"]:')
    assert body.find('if rc["compensate_enabled"]') < j_scan_gate
    assert body.find("reclaim_stale_claimings") < j_scan_gate
    assert body.find("reconcile_queued_a2a") < j_scan_gate
    assert body.find("run_patrol_once", j_scan_gate) > j_scan_gate


def test_s14_3_confirm_window_runtime_change():
    tid = "u-cw"
    with patch.object(patrol_mod, "db",
                      _scan_db([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}),
                                          completed_at=_old(5))])), \
         patch.object(patrol_mod, "db_lock", __import__("threading").Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""):
        with patch.object(patrol_mod, "patrol_runtime_config",
                          lambda: {"confirm_minutes": 10}):
            assert not [f for f in patrol_mod.detect_broken_chains("") if f["task_id"] == tid]
        with patch.object(patrol_mod, "patrol_runtime_config",
                          lambda: {"confirm_minutes": 3}):
            hits = [f for f in patrol_mod.detect_broken_chains("") if f["task_id"] == tid]
            assert hits, "confirm=3 应即时生效（5 分钟前完成已超 3 分钟窗）"




def test_s15_1_issue_terminal_excluded_from_detection():
    tid = "u-it"
    for terminal in ("completed", "pending_review"):
        findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}))],
                           terminal=terminal)
        assert not [f for f in findings if f["task_id"] == tid], f"issue 终态 {terminal} 不报"
    findings = _detect([_cand_row(tid, result_text=json.dumps({"next_step": "a2a-qa"}))],
                       terminal="")
    assert [f for f in findings if f["task_id"] == tid], "active 不拦"


def test_s15_2_issue_terminal_always_exempts_awaiting_input():
    with patch.object(patrol_mod, "_evidence", lambda: None), \
         patch.object(patrol_mod, "_rt_patrol") as rt, \
         patch("src.domains.runtime.awaiting_input.is_awaiting_input_exempt",
               lambda *a, **k: False):
        rt.read_one_any.return_value = ("awaiting_input",)
        assert patrol_mod.issue_terminal(SENTINEL_REPO, "13911") == "awaiting_input", \
            "awaiting_input 无论等待多久/是否挂问题都应跳过（不依赖 72h/pending_question 豁免判断）"


def test_s15_3_issue_terminal_does_not_exempt_active():
    with patch.object(patrol_mod, "_evidence", lambda: None), \
         patch.object(patrol_mod, "_rt_patrol") as rt:
        rt.read_one_any.return_value = ("processing",)
        assert patrol_mod.issue_terminal(SENTINEL_REPO, "13911") == ""


def test_s16_1_subtask_l2_key_wired():
    seen = {}

    def _fake_l2(repo_key, issue_id, target_agent, completed_at, parent_issue=""):
        seen["parent"] = parent_issue
        return parent_issue == "#P1"

    with patch.object(patrol_mod, "db",
                      _scan_db([_cand_row("u-st", issue="#S1",
                                          result_text=json.dumps({"next_step": "a2a-qa"}))])), \
         patch.object(patrol_mod, "db_lock", __import__("threading").Lock()), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", _fake_l2), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: "#P1"):
        hits = [f for f in patrol_mod.detect_broken_chains("") if f["task_id"] == "u-st"]
        assert not hits, "parent_issue 正确传入且命中 → 交棒证据成立，不报"
    assert seen["parent"] == "#P1", "_subtask_parent 返回值必须透传到 L2（UC1-12 接线）"


def test_s17_1_subtask_parent_reads_stage():
    import src.api.session_store as _ss

    def _stage(repo, issue):
        return _stage_holder[0]

    _stage_holder = [{}]
    with patch.object(_ss, "get_issue_stage", _stage):
        _stage_holder[0] = {"is_subtask_mode": 1, "parent_issue_id": "#P707"}
        assert patrol_mod._subtask_parent(SENTINEL_REPO, "#707") == "#P707"
        _stage_holder[0] = {"is_subtask_mode": 1, "parent_issue_id": ""}
        assert patrol_mod._subtask_parent(SENTINEL_REPO, "#707") == ""
        _stage_holder[0] = {"is_subtask_mode": 0, "parent_issue_id": "#P707"}
        assert patrol_mod._subtask_parent(SENTINEL_REPO, "#707") == ""
        _stage_holder[0] = {"parent_issue_id": "#P707"}
        assert patrol_mod._subtask_parent(SENTINEL_REPO, "#707") == ""
    assert patrol_mod._subtask_parent("", "#707") == ""




def test_gate_handler_switch_and_blocklist():
    ctx = pc.CompensateContext(finding_id="x", repo_key=SENTINEL_REPO)
    with patch.object(patrol_mod, "compensate_enabled", lambda: False):
        assert pc.GateHandler().handle(ctx) is False and ctx.verdict == "disabled"
    with patch.object(patrol_mod, "compensate_enabled", lambda: True), \
         patch.object(patrol_mod, "compensate_repo_blocked", lambda rk: False):
        assert pc.GateHandler().handle(ctx) is True
    with patch.object(patrol_mod, "compensate_enabled", lambda: True), \
         patch.object(patrol_mod, "compensate_repo_blocked", lambda rk: rk == SENTINEL_REPO):
        assert pc.GateHandler().handle(ctx) is False and ctx.verdict == "repo_blocklisted"
        ctx2 = pc.CompensateContext(finding_id="y", repo_key="gitcode:other/r")
        assert pc.GateHandler().handle(ctx2) is True


def test_recheck_handler_evidence_and_guards():
    task_row = (_old(60), "coding", json.dumps({"next_step": "a2a-qa"}))

    def _mk(evidence_l1=False, evidence_l2=False, terminal=""):
        ctx = pc.CompensateContext(finding_id="f1", task_id="t1",
                                   repo_key=SENTINEL_REPO, issue_id="#202", status="claiming")
        recorder = []

        def _rec(fid, status, meta):
            recorder.append((status, meta))

        fake = FakeDb([("FROM agent_tasks WHERE id=?", [task_row])])
        with patch.object(_sm, "db", fake), \
             patch.object(_sm, "db_lock", __import__("threading").Lock()), \
             patch.object(pc, "_set_finding", _rec), \
             patch.object(patrol_mod, "issue_terminal", lambda *a: terminal), \
             patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: evidence_l1), \
             patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: evidence_l2), \
             patch.object(patrol_mod, "_subtask_parent", lambda *a: ""):
            ok = pc.RecheckHandler().handle(ctx)
        return ok, ctx, recorder

    ok, ctx, rec = _mk(terminal="completed")
    assert ok is False and ctx.verdict == "false_positive" and rec[0][0] == "false_positive"
    ok, ctx, rec = _mk(evidence_l1=True)
    assert ok is False and ctx.verdict == "false_positive" and "L1" in rec[0][1]
    ok, ctx, rec = _mk(evidence_l2=True)
    assert ok is False and ctx.verdict == "false_positive" and "L2" in rec[0][1]
    ok, ctx, rec = _mk()
    assert ok is True and ctx.target_agent == "qa" and ctx.result_text
    ctx = pc.CompensateContext(finding_id="f2", task_id="t2", status="claiming")
    rec = []
    with patch.object(_sm, "db", FakeDb([("FROM agent_tasks WHERE id=?", [])])), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()), \
         patch.object(pc, "_set_finding",
                      lambda fid, status, meta: rec.append(status)):
        assert pc.RecheckHandler().handle(ctx) is False
    assert ctx.verdict == "task_missing" and rec[0] == "needs_human"
    ctx = pc.CompensateContext(finding_id="f3", task_id="t3", status="claiming")
    rec = []
    row_bad = (_old(60), "coding", json.dumps({"next_step": "a2a-"}))
    with patch.object(_sm, "db", FakeDb([("FROM agent_tasks WHERE id=?", [row_bad])])), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()), \
         patch.object(pc, "_set_finding",
                      lambda fid, status, meta: rec.append((status, meta))), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""):
        assert pc.RecheckHandler().handle(ctx) is False
    assert ctx.verdict == "target_unresolvable" and rec[0][0] == "needs_human"


def test_recheck_pipeline_terminal_labels_and_coding_scope():
    import src.api.watchdog_redispatch_guard as wdg

    task_row = (_old(60), "qa", json.dumps({"next_step": "a2a-coding"}))

    def _run(target):
        ctx = pc.CompensateContext(finding_id="f4334", task_id="t4334",
                                   repo_key=SENTINEL_REPO, issue_id="#4334",
                                   status="claiming")
        rec, captured = [], {}

        def _fake_terminal(repo, num, payload=None, labels=()):
            captured.update(repo=repo, num=num, labels=list(labels))
            return {"terminal": True, "reason": "external_block",
                    "criteria_source": "issue.label",
                    "matched_marker": "external-block"}

        def _fake_skip(*a, **k):
            captured.setdefault("skips", []).append((a, k))

        fake = FakeDb([("FROM agent_tasks WHERE id=?", [task_row])])
        with patch.object(_sm, "db", fake), \
             patch.object(_sm, "db_lock", __import__("threading").Lock()), \
             patch.object(pc, "_set_finding",
                          lambda fid, status, meta: rec.append((status, meta))), \
             patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
             patch.object(patrol_mod, "structured_handoff_exists",
                          lambda *a, **k: False), \
             patch.object(patrol_mod, "resolve_handoff_target",
                          lambda *a, **k: (target, pc.TARGET_SOURCE_TEXT)), \
             patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
             patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
             patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
             patch.object(wdg, "load_issue_labels", lambda *a, **k: ["external-block"]), \
             patch.object(wdg, "resolve_pipeline_terminal_state", _fake_terminal), \
             patch.object(wdg, "record_redispatch_skip", _fake_skip):
            ok = pc.RecheckHandler().handle(ctx)
        return ok, ctx, rec, captured

    ok, ctx, rec, cap = _run("coding")
    assert ok is False and ctx.verdict == "false_positive"
    assert cap["labels"] == ["external-block"] and cap["num"] == "#4334"
    assert cap.get("skips"), "命中终态必须留痕"
    assert rec and rec[0][0] == "false_positive"

    ok2, ctx2, _rec2, cap2 = _run("qa")
    assert ok2 is True, "非 coding 目标不得进入 pipeline 终态预检"
    assert "labels" not in cap2


def test_identity_handler_strategy_chain():
    class _S:
        def __init__(self, uid=None):
            self.uid = uid

        def resolve(self, repo_key):
            return ({"id": self.uid, "auth_type": "jwt", "username": f"u{self.uid}"}
                    if self.uid else None)

    ctx = pc.CompensateContext(finding_id="x", repo_key="r")
    h = pc.IdentityHandler()
    h.strategies = [_S(777), _S(888)]
    assert h.handle(ctx) is True and ctx.caller_user["id"] == 777
    h.strategies = [_S(None), _S(888)]
    ctx2 = pc.CompensateContext(finding_id="y", repo_key="r")
    assert h.handle(ctx2) is True and ctx2.caller_user["id"] == 888
    h.strategies = [_S(None), _S(None)]
    ctx3 = pc.CompensateContext(finding_id="z", repo_key="r")
    rec = []
    with patch.object(pc, "_set_finding", lambda fid, status, meta: rec.append(status)):
        assert h.handle(ctx3) is False
    assert ctx3.verdict == "auth_unavailable" and rec[0] == "open"


def test_identity_strategy_sql_seam():
    fake = FakeDb([("FROM managed_repos WHERE repo_key=?", [(777,)])])
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()):
        user = pc.HostUserStrategy().resolve("gitcode:patrol-test/b")
        assert user and user["id"] == "777" and user["auth_type"] == "jwt"
    fake = FakeDb([("FROM managed_repos WHERE repo_key=?", [(0,)])])
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()):
        assert pc.HostUserStrategy().resolve("gitcode:patrol-test/a") is None
    fake = FakeDb([("FROM user_repos WHERE repo_key=?", [(888,)])])
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()):
        fb = pc.ManagedUserFallbackStrategy().resolve("gitcode:patrol-test/a")
        assert fb and fb["id"] == "888"
    fake = FakeDb([("FROM user_repos WHERE repo_key=?", [])])
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()):
        assert pc.ManagedUserFallbackStrategy().resolve("gitcode:patrol-test/a") is None


def test_mode_handler_subtask_recovery():
    import src.api.session_store as _ss
    _stage_holder = [{}]
    _carried = {}

    with patch.object(_ss, "get_issue_stage", lambda rk, iid: _stage_holder[0]), \
         patch.object(_ss, "get_carried_context", lambda rk, num: _carried):
        _stage_holder[0] = {"is_subtask_mode": 1, "parent_issue_id": "#300"}
        ctx = pc.CompensateContext(finding_id="x", repo_key="r", issue_id="#301")
        assert pc.ModeHandler().handle(ctx) is True
        assert ctx.mode_payload["is_subtask_mode"] is True
        assert ctx.mode_payload["parent_issue"] == "#300"
        assert ctx.mode_payload["carried_context"] == _carried
        _stage_holder[0] = {"is_subtask_mode": 1, "parent_issue_id": ""}
        ctx2 = pc.CompensateContext(finding_id="y", repo_key="r", issue_id="#302")
        rec = []
        with patch.object(pc, "_set_finding", lambda fid, status, meta: rec.append(status)):
            assert pc.ModeHandler().handle(ctx2) is False
        assert ctx2.verdict == "mode_unrecoverable" and rec[0] == "needs_human"
        _stage_holder[0] = {"is_subtask_mode": 0, "parent_issue_id": ""}
        ctx3 = pc.CompensateContext(finding_id="z", repo_key="r", issue_id="#303")
        assert pc.ModeHandler().handle(ctx3) is True
        assert ctx3.mode_payload["is_subtask_mode"] is False
        ctx4 = pc.CompensateContext(finding_id="w", repo_key="r", issue_id="#pr_x")
        assert pc.ModeHandler().handle(ctx4) is True
        assert ctx4.mode_payload["carried_context"] == {}


def test_dispatch_conclusion_and_key_and_marker():
    calls = {}

    async def fake_endpoint(request, body, user):
        calls["body"] = body
        calls["user"] = user
        return {"status": "ok", "seq": 9001}

    ctx = pc.CompensateContext(
        finding_id="f", task_id="t-abc", repo_key="github:owner/rep",
        issue_id="#701", agent_type="coding", target_agent="qa",
        result_text=json.dumps({"next_step": "a2a-qa", "conclusion": "修复完成"}),
        caller_user={"id": 9, "auth_type": "jwt", "username": "u9"},
        mode_payload={"is_subtask_mode": True, "parent_issue": "#P", "carried_context": {"k": 1}})
    rec = []
    with patch("src.domains.runtime.routes.webhook.a2a_endpoint", fake_endpoint), \
         patch.object(pc, "_set_finding", lambda fid, status, meta: rec.append((status, meta))):
        import asyncio
        ok = asyncio.run(pc.DispatchHandler().handle(ctx))
    assert ok is True and ctx.verdict == "compensated"
    body = calls["body"]
    assert body.agent == "qa"
    p = body.payload
    assert p["repository"] == "owner/rep" and p["account"] == "owner"
    assert p["issue_number"] == "701"
    assert "compensated_by=patrol:" in p["context"]
    assert "修复完成" in p["context"] and '"next_step"' not in p["context"]
    assert p["idempotency_key"] == "handoff:t-abc:qa"
    assert p["is_subtask_mode"] is True and p["parent_issue"] == "#P"
    assert calls["user"]["id"] == 9
    assert rec[0][0] == "compensated"


def test_dispatch_verdict_buckets():
    import asyncio

    def _ctx():
        return pc.CompensateContext(
            finding_id="f", task_id="t", repo_key="gitcode:o/r", issue_id="#1",
            target_agent="qa", result_text="{}", caller_user={"id": 1})

    async def _r403(*a, **k):
        class _R:
            status_code = 403
            body = b'{"code":403}'
        return _R()

    async def _r500(*a, **k):
        class _R:
            status_code = 500
            body = b'{"error":"boom"}'
        return _R()

    async def _dup(*a, **k):
        return {"ok": False, "error": "duplicate_handoff"}

    async def _boom(*a, **k):
        raise RuntimeError("net down")

    for fake, want_verdict, want_status in (
            (_r403, "dispatch_permanent_failure", "permanent_failure"),
            (_r500, "dispatch_failed", "open"),
            (_dup, "false_positive", "false_positive"),
            (_boom, "dispatch_error", "open")):
        rec = []
        ctx = _ctx()
        with patch("src.domains.runtime.routes.webhook.a2a_endpoint", fake), \
             patch.object(pc, "_set_finding", lambda fid, status, meta: rec.append(status)):
            asyncio.run(pc.DispatchHandler().handle(ctx))
        assert ctx.verdict == want_verdict, f"{fake} → {ctx.verdict}"
        assert rec[0] == want_status, f"{fake} 落库 {rec[0]}"


def test_compensate_open_findings_order_and_batch():
    import asyncio
    fake = FakeDb([
        ("FROM grape_t_patrol_findings WHERE kind='broken_chain' AND status='open'",
         [("f-new",), ("f-old",), ("f-mid",)]),
    ])

    async def _fake_cf(fid):
        return "compensated"

    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", __import__("threading").Lock()), \
         patch.object(pc, "compensate_finding", _fake_cf):
        counts = asyncio.run(pc.compensate_open_findings(limit=3))
    assert counts == {"compensated": 3}


def test_compensate_batch_order_sql_pinned():
    from src.domains.mgmt import public as _mp
    sql = _mp._ANY_QUERIES["patrol_findings_open_ids"]
    assert "ORDER BY created_at" in sql
    assert "status='open'" in sql


def test_reclaim_stale_claimings_lease_logic():
    fake = FakeDb([
        ("status='claiming'", [("f1", "旧回执")]),
    ])
    fake2 = FakeDb([
        ("status='claiming'", []),
    ])
    import threading
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()):
        assert pc.reclaim_stale_claimings() == 1
    with patch.object(_sm, "db", fake2), \
         patch.object(_sm, "db_lock", threading.Lock()):
        assert pc.reclaim_stale_claimings() == 0




def test_s19_3_summarize_jsonresponse_contract():
    from fastapi.responses import JSONResponse
    r409 = JSONResponse(status_code=409, content={"status": "skipped", "skipped": "not_in_scene"})
    ok, summary = pc.DispatchHandler._summarize(r409)
    assert ok is False and "409" in summary and "not_in_scene" in summary
    r200 = JSONResponse(status_code=200, content={"status": "ok", "seq": 5})
    ok2, summary2 = pc.DispatchHandler._summarize(r200)
    assert ok2 is True and "seq" in summary2
    okd, summaryd = pc.DispatchHandler._summarize({"ok": False, "error": "duplicate_handoff"})
    assert okd is False and "duplicate_handoff" in summaryd


def test_s21_1_handoff_key_single_source_and_nonempty_guard():
    assert patrol_mod.handoff_idempotency_key("t-abc", "qa") == "handoff:t-abc:qa"
    assert patrol_mod.HANDOFF_KEY_TEMPLATE == "handoff:{task_id}:{target_agent}"
    for bad in (("", "qa"), ("t-abc", ""), (" ", "qa"), ("t-abc", "  ")):
        with pytest.raises(ValueError):
            patrol_mod.handoff_idempotency_key(*bad)


def test_s22_1_mysql_dialect_compliance():
    from src.kernel.mysql_compat import _CONCAT_RE, _SQLITE_MASTER_SQL_RE
    from src.domains.mgmt import public as _mp
    reopen_sql = _mp._ANY_QUERIES["patrol_finding_reopen"]
    assert "action_meta=action_meta||" not in reopen_sql
    assert "||" not in reopen_sql
    assert "SET status='open', action_meta=? WHERE id=?" in reopen_sql
    src_comp = open(os.path.join(ROOT, "src", "api", "patrol_compensate.py"),
                    encoding="utf-8").read()
    assert "grape_t_patrol_findings" not in src_comp
    mig_sql = "SELECT sql FROM sqlite_master WHERE type='table' AND name='grape_t_patrol_findings'"
    assert _SQLITE_MASTER_SQL_RE.match(mig_sql)
    assert not _CONCAT_RE.search("UPDATE grape_t_patrol_findings SET action_meta=action_meta||' | x'")


def test_t15_patrol_module_has_no_terminal_write():
    src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    src = re.sub(r'"""[\s\S]*?"""', '""', src)
    src = "\n".join(l.split("#")[0] for l in src.splitlines())
    assert "UPDATE agent_tasks SET status" not in src, "patrol 禁止终态化写（D18）"
    src2 = open(os.path.join(ROOT, "src/api/patrol_compensate.py"), encoding="utf-8").read()
    src2 = re.sub(r'"""[\s\S]*?"""', '""', src2)
    assert "UPDATE agent_tasks SET status" not in src2, "补偿模块同样禁止终态化写（D18）"


def test_s23_1_a6_table_name_and_unconditional_reclaim():
    for f in ("src/api/patrol.py", "src/api/patrol_compensate.py",
              "src/domains/mgmt/routes/patrol.py", "src/api/db_setup.py"):
        src = open(os.path.join(ROOT, f), encoding="utf-8").read()
        bad = re.findall(r"(FROM|INTO|UPDATE|TABLE)\s+(?:IF NOT EXISTS\s+)?patrol_findings\b", src)
        assert not bad, f"{f} 存在裸名表引用: {bad[:3]}"
    loop_src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    i = loop_src.find("reclaim_stale_claimings")
    j = loop_src.find('if rc["compensate_enabled"]')
    assert 0 < i < j, "reclaim 必须在补偿开关判定之前无条件执行"


def test_s20_1_github_key_forms():
    GH = "github:patrol-test/gh-form"
    _meta = {"patrol:compensate_blocklist": GH}

    with patch.object(patrol_mod, "_meta_value", lambda k: _meta.get(k, "")):
        assert patrol_mod.compensate_repo_blocked(GH) is True
        assert patrol_mod.compensate_repo_blocked(SENTINEL_REPO) is False
    assert GH.split(":", 1)[1] == "patrol-test/gh-form"
    repository = GH.split(":", 1)[1] if ":" in GH else GH
    assert repository == "patrol-test/gh-form"
    assert repository.split("/", 1)[0] == "patrol-test"




def test_s24_1_first_cycle_immediate():
    src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    body = src[src.find("async def patrol_loop"):src.find("def _hostname")]
    i_scan = body.find("run_patrol_once")
    i_sleep = body.find('await asyncio.sleep(rc["interval_seconds"])')
    assert 0 < i_scan < i_sleep, "周期 sleep 必须在扫描之后（首轮立即执行）"


def test_s24_2_findings_list_stable_order():
    src = open(os.path.join(ROOT, "src/domains/mgmt/routes/patrol.py"), encoding="utf-8").read()
    assert "ORDER BY (owner=0) DESC, created_at DESC" in src, \
        "findings 清单必须按 created_at 倒序（id 仅兜底）"


def test_s24_3_queued_zombie_single_engine_probe():
    calls = []

    def _counting_probe(rid):
        calls.append(rid)
        return True

    fake = FakeDb([
        ("FROM agent_tasks WHERE status='running'", []),
        ("FROM agent_tasks WHERE status='queued'", [_queued_row("q-1")]),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", __import__("threading").Lock()), \
         patch.object(patrol_mod, "_engine_unreachable", _counting_probe), \
         patch.object(patrol_mod, "_scene_missing", lambda rk, iid: False):
        findings = patrol_mod.detect_zombies()
    assert calls == [1], f"同一 runtime 只允许一次探活，实际调用 {calls}"
    assert findings and findings[0]["kind"] == "zombie_queued_dead"
    assert json.loads(findings[0]["detail"])["cause"] == "engine_unreachable"




class _RouteCursor:

    def __init__(self, owner):
        self._owner = owner
        self._rows = []
        self.rowcount = 0

    def execute(self, sql, params=()):
        if sql.lstrip().upper().startswith("SELECT"):
            self._rows = self._owner._take(sql)
        else:
            self.rowcount = self._owner._updates.pop(0) if self._owner._updates else 1
        return self

    def executemany(self, sql, seq_of_params=()):
        params = tuple(seq_of_params)
        self._db.executed.append((sql, params))
        rc = self._db._rowcounts
        self.rowcount = rc.pop(0) if rc else len(params)
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _RouteDb:
    def __init__(self, results=(), updates=()):
        self._results = list(results)
        self._updates = list(updates)

    def cursor(self):
        return _RouteCursor(self)

    def commit(self):
        pass

    def _take(self, sql):
        for frag, rows in self._results:
            if frag in sql:
                return rows
        return []


def _finding_row(fid, kind="broken_chain", owner=0, status="open", created="2026-11-02T00:00:00+00:00"):
    return (fid, kind, "task-" + fid, 0, SENTINEL_REPO, "#1", owner,
            "{}", "suggest", status, "", created, created)


def test_s25_1_list_findings_contract_and_unowned_pin():
    from src.domains.mgmt.routes import patrol as routes_mod
    rows = [_finding_row("f-unowned", owner=0),
            _finding_row("f-str", owner="9"),
            _finding_row("f-owned", owner=7)]
    fake = _RouteDb([("FROM admin_accounts", [(7,)]),
                     ("FROM grape_t_patrol_findings", rows)])
    with patch.object(routes_mod, "db", fake), \
         patch.object(routes_mod, "db_lock", __import__("threading").Lock()):
        res = routes_mod.list_findings(status="", kind="", limit=100,
                                       user={"id": 7, "auth_type": "jwt"})
    assert res["status"] == "ok" and res["total"] == 3
    owners = [f["owner"] for f in res["findings"]]
    assert owners[0] == 0, "unowned 必须置顶（ORDER BY (owner=0) DESC 语义）"
    assert owners == [0, 0, 7] and isinstance(res["findings"][1]["owner"], int)
    keys = {"id", "kind", "task_id", "event_seq", "repo_key", "issue_id", "owner",
            "detail", "suggestion", "status", "action_meta", "created_at", "updated_at"}
    assert keys <= set(res["findings"][0])


def test_s25_2_list_findings_filters():
    from src.domains.mgmt.routes import patrol as routes_mod
    rows = [_finding_row("f2", kind="zombie_queued_dead", status="open")]
    fake = _RouteDb([("status=? AND kind=? AND owner=?", rows)])
    with patch.object(routes_mod, "db", fake), \
         patch.object(routes_mod, "db_lock", __import__("threading").Lock()):
        res = routes_mod.list_findings(status="open", kind="zombie_queued_dead", limit=100,
                                       user={"id": 1, "auth_type": "jwt"})
    assert res["total"] == 1 and res["findings"][0]["kind"] == "zombie_queued_dead"


def test_s25_3_dismiss_ok_then_404():
    from src.domains.mgmt.routes import patrol as routes_mod
    import pytest
    fake = _RouteDb([("SELECT owner FROM grape_t_patrol_findings", [(1,)])], updates=[1, 0])
    with patch.object(routes_mod, "db", fake), \
         patch.object(routes_mod, "db_lock", __import__("threading").Lock()):
        res = routes_mod.dismiss_finding("fid-1", None, {"id": 1, "auth_type": "jwt"})
        assert res == {"status": "ok", "id": "fid-1", "finding_status": "dismissed"}
        with pytest.raises(Exception) as ei:
            routes_mod.dismiss_finding("fid-1", None, {"id": 1, "auth_type": "jwt"})
        assert getattr(ei.value, "status_code", None) == 404
    fake2 = _RouteDb([("SELECT owner FROM grape_t_patrol_findings", [(7,)])], updates=[1])
    with patch.object(routes_mod, "db", fake2), \
         patch.object(routes_mod, "db_lock", __import__("threading").Lock()):
        with pytest.raises(Exception) as ei2:
            routes_mod.dismiss_finding("fid-2", None, {"id": 1, "auth_type": "jwt"})
        assert getattr(ei2.value, "status_code", None) == 403




def test_s26_1_resolve_owner_path_a_fallback():
    import threading
    fake = FakeDb([
        ("FROM managed_repos WHERE repo_key=?", [(0,)]),
        ("FROM user_repos WHERE repo_key=? AND is_admin=1", [(888,)]),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod._resolve_owner(SENTINEL_REPO) == "888"


def test_s26_2_resolve_owner_host_user_wins_and_unowned():
    import threading
    fake = FakeDb([("FROM managed_repos WHERE repo_key=?", [(77,)]),
                   ("FROM user_repos WHERE repo_key=? AND is_admin=1", [(999,)])])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod._resolve_owner(SENTINEL_REPO) == "77"
    fake2 = FakeDb([("FROM managed_repos WHERE repo_key=?", [(0,)]),
                    ("FROM user_repos WHERE repo_key=? AND is_admin=1", [])])
    with patch.object(patrol_mod, "db", fake2), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod._resolve_owner(SENTINEL_REPO) == 0




def test_s27_1_leader_gate_before_reclaim_and_compensate():
    src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    body = src[src.find("async def patrol_loop"):src.find("def _hostname")]
    i_claim = body.find("claim_patrol_leader(")
    i_reclaim = body.find("reclaim_stale_claimings")
    i_comp = body.find("compensate_open_findings()")
    i_scan = body.find("run_patrol_once")
    assert 0 < i_claim < i_reclaim, "选主必须先于孤儿回收（非主 skip 整轮）"
    assert 0 < i_claim < i_comp, "选主必须先于补偿批处理（非主 skip 整轮）"
    assert 0 < i_claim < i_scan, "选主必须先于扫描（既有语义钉死）"
    j_switch = body.find('if rc["compensate_enabled"]')
    assert 0 < i_reclaim < j_switch, "reclaim 必须在补偿开关判定之前无条件执行"




class _LockDb:

    def __init__(self, lock_rows, updates=()):
        self._rows = lock_rows
        self._updates = list(updates)
        self.executed = []

    def cursor(self):
        return _LockCursor(self)

    def commit(self):
        pass


class _LockCursor:
    def __init__(self, owner):
        self._o = owner
        self.rowcount = 0
        self._rows = []

    def execute(self, sql, params=()):
        self._o.executed.append((sql, params))
        if sql.lstrip().upper().startswith("SELECT"):
            for frag, rows in self._o._rows:
                if frag in sql:
                    self._rows = rows
                    break
            else:
                self._rows = []
        else:
            self.rowcount = self._o._updates.pop(0) if self._o._updates else 0
        return self

    def executemany(self, sql, seq_of_params=()):
        params = tuple(seq_of_params)
        self._db.executed.append((sql, params))
        rc = self._db._rowcounts
        self.rowcount = rc.pop(0) if rc else len(params)
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


def test_s28_1_holder_identity_includes_pid():
    assert re.match(r"^.+#\d+$", patrol_mod._hostname()), \
        "持有者标识必须是 hostname#pid"
    assert "#" in patrol_mod._hostname() and "|" not in patrol_mod._hostname()


def test_s28_2_same_host_diff_pid_cannot_renew():
    import threading
    fresh = _iso()
    fake = _LockDb([("SELECT value FROM meta", [("h#111|" + fresh,)])], updates=[0])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod.claim_patrol_leader("h#222", 300) is False
    upd = [(s, p) for (s, p) in fake.executed if s.lstrip().upper().startswith("UPDATE")][0]
    assert upd[1][3] == "h#222|", f"自续约前缀参数应含 pid: {upd[1]}"


def test_s28_3_same_holder_self_renews():
    import threading
    fake = _LockDb([("SELECT value FROM meta", [("h#111|" + _old(1),)])], updates=[1])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod.claim_patrol_leader("h#111", 300) is True




def test_s29_1_not_selfhealing_verdicts_are_terminal():
    import threading
    ctx = pc.CompensateContext(finding_id="f3", task_id="t3",
                               repo_key=SENTINEL_REPO, issue_id="#202", status="claiming")
    row_bad = (_old(60), "coding", json.dumps({"next_step": "a2a"}))
    rec = []
    with patch.object(_sm, "db", FakeDb([("FROM agent_tasks WHERE id=?", [row_bad])])), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(pc, "_set_finding", lambda fid, status, meta: rec.append((status, meta))), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""):
        assert pc.RecheckHandler().handle(ctx) is False
    assert ctx.verdict == "target_unresolvable" and rec[0][0] == "needs_human"
    from src.domains.mgmt import public as _mp
    sel = _mp._ANY_QUERIES["patrol_findings_open_ids"]
    sel = sel[:sel.find("ORDER BY")]
    assert "status='open'" in sel and "needs_human" not in sel


def test_s29_2_batch_cooldown_excludes_recent_failures():
    from src.domains.mgmt import public as _mp
    assert "AND (action_meta='' OR updated_at < ?)" in _mp._ANY_QUERIES["patrol_findings_open_ids"], \
        "冷却谓词必须在捞单 SQL 里"
    src = open(os.path.join(ROOT, "src/api/patrol_compensate.py"), encoding="utf-8").read()
    assert "_RETRY_COOLDOWN_MINUTES = 30" in src
    import threading
    now = datetime.now(timezone.utc)
    rows = [("f-old-failed",), ("f-fresh",)]
    fake = FakeDb([("FROM grape_t_patrol_findings WHERE kind='broken_chain'", rows)])
    got = []
    with patch.object(_sm, "db", fake), \
         patch.object(_sm, "db_lock", threading.Lock()), \
         patch.object(pc, "_load_finding", lambda fid: pc.CompensateContext(
             finding_id=fid, kind="broken_chain", status="open")):
        async def _fake_comp(fid):
            got.append(fid)
            return "compensated"
        with patch.object(pc, "compensate_finding", _fake_comp):
            import asyncio
            counts = asyncio.run(pc.compensate_open_findings(limit=10))
    assert got == ["f-old-failed", "f-fresh"] and counts == {"compensated": 2}


def test_s30_1_dismiss_owner_or_admin_only():
    from src.domains.mgmt.routes import patrol as routes_mod
    import threading
    fake = _RouteDb([("SELECT owner FROM grape_t_patrol_findings", [(7,)]),
                     ("FROM admin_accounts WHERE id=?", [(1,)])], updates=[1])
    with patch.object(routes_mod, "db", fake), \
         patch.object(routes_mod, "db_lock", threading.Lock()):
        res = routes_mod.dismiss_finding("fid-3", None, {"id": 1, "auth_type": "jwt"})
    assert res["status"] == "ok" and res["finding_status"] == "dismissed"


def test_s31_1_known_findings_short_circuit_rescan():
    import threading
    known_rows = [("broken_chain", "t-known"), ("zombie_queued_dead", "z-known")]
    fake = FakeDb([
        ("SELECT kind, task_id FROM grape_t_patrol_findings", known_rows),
        ("FROM agent_tasks WHERE status='completed'",
         [("t-known", SENTINEL_REPO, "#101", "coding", _old(60)),
          ("t-new", SENTINEL_REPO, "#102", "coding", _old(60))]),
        ("id IN", [("t-new", json.dumps({"next_step": "a2a-qa"}))]),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        out = patrol_mod.detect_broken_chains("")
    tids = [f["task_id"] for f in out]
    assert "t-new" in tids and "t-known" not in tids, \
        "已落库任务必须被短路（不重查不重产出）"
    fake2 = FakeDb([
        ("SELECT kind, task_id FROM grape_t_patrol_findings", known_rows),
        ("FROM agent_tasks WHERE status='running'", []),
        ("FROM agent_tasks WHERE status='queued'",
         [("z-known", SENTINEL_REPO, "#101", "qa", 999, _old(90))]),
    ])
    with patch.object(patrol_mod, "db", fake2), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        zout = patrol_mod.detect_zombies()
    assert all(z["task_id"] != "z-known" for z in zout), "已知僵尸不重复登记"


def test_s32_1_l1_agent_filter():
    import threading
    ev_rows = [(_old(59), "reviewer")]
    fake = FakeDb([("FROM events WHERE repo_key=? AND issue_id=? AND event_type='a2a_event'", ev_rows)])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod.l1_event_exists(SENTINEL_REPO, "#101", _old(60), "qa") is False
        assert patrol_mod.l1_event_exists(SENTINEL_REPO, "#101", _old(60), "reviewer") is True
    with patch.object(patrol_mod, "db", FakeDb(
            [("FROM events WHERE repo_key=? AND issue_id=? AND event_type='a2a_event'", ev_rows)])), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod.l1_event_exists(SENTINEL_REPO, "#101", _old(60), "") is True




def test_s33_1_race_detected_aligns_and_records():
    import asyncio
    import src.domains.runtime.routes.issues as issues_mod

    async def _ok_endpoint(*a, **k):
        return {"status": "ok"}

    ctx = pc.CompensateContext(finding_id="f1", task_id="t1",
                               repo_key=SENTINEL_REPO, issue_id="#202",
                               target_agent="qa", result_text="{}",
                               caller_user={"id": 7})
    calls, rec, sched = [], [], []

    def _fake_delayed(rk, iid):
        sched.append((rk, iid))
        async def _noop():
            return 0
        return _noop()

    with patch("src.domains.runtime.routes.webhook.a2a_endpoint", _ok_endpoint), \
         patch.object(issues_mod, "_sync_issue_pipeline_terminal",
                      lambda rk, num: calls.append((rk, num)) or 2), \
         patch.object(pc, "_align_convergence_delayed", _fake_delayed), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: "completed"), \
         patch.object(pc, "_set_finding",
                      lambda fid, status, meta: rec.append((status, meta))):
        ok = asyncio.run(pc.DispatchHandler().handle(ctx))
    assert ok is True and ctx.verdict == "compensated"
    assert calls == [(SENTINEL_REPO, 202)]
    assert rec and rec[0][0] == "compensated" and \
        "race_detected:completed→aligned:2" in rec[0][1]
    assert sched == [(SENTINEL_REPO, "#202")]


def test_s33_2_non_terminal_zero_action():
    import asyncio
    import src.domains.runtime.routes.issues as issues_mod

    async def _ok_endpoint(*a, **k):
        return {"status": "ok"}

    ctx = pc.CompensateContext(finding_id="f2", task_id="t2",
                               repo_key=SENTINEL_REPO, issue_id="#203",
                               target_agent="qa", result_text="{}",
                               caller_user={"id": 7})
    calls, rec = [], []

    def _fake_delayed(rk, iid):
        calls.append(("delayed", rk, iid))
        async def _noop():
            return 0
        return _noop()

    with patch("src.domains.runtime.routes.webhook.a2a_endpoint", _ok_endpoint), \
         patch.object(issues_mod, "_sync_issue_pipeline_terminal",
                      lambda rk, num: calls.append((rk, num)) or 0), \
         patch.object(pc, "_align_convergence_delayed", _fake_delayed), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(pc, "_set_finding",
                      lambda fid, status, meta: rec.append((status, meta))):
        ok = asyncio.run(pc.DispatchHandler().handle(ctx))
    assert ok is True
    assert calls == [], "非终态不得触发对齐收敛/延迟扫"
    assert rec and "race_detected" not in rec[0][1]


def test_s33_3_align_delegates_to_sync_and_guards():
    import src.domains.runtime.routes.issues as issues_mod
    calls = []
    with patch.object(issues_mod, "_sync_issue_pipeline_terminal",
                      lambda rk, num: calls.append((rk, num)) or 1):
        assert pc._align_convergence_once(SENTINEL_REPO, "#202") == 1
        assert pc._align_convergence_once(SENTINEL_REPO, "#pr_123") == 0
        assert pc._align_convergence_once("", "#202") == 0
    assert calls == [(SENTINEL_REPO, 202)]
    for f in ("src/api/patrol.py", "src/api/patrol_compensate.py"):
        src = open(os.path.join(ROOT, f), encoding="utf-8").read()
        src = re.sub(r'"""[\s\S]*?"""', '""', src)
        src = "\n".join(l.split("#")[0] for l in src.splitlines())
        assert "UPDATE agent_tasks SET status" not in src, \
            f"{f} 不得写 agent_tasks（D18/UC7-5）"


def test_s33_4_delayed_resweep_runs_and_idempotent():
    import asyncio
    import src.domains.runtime.routes.issues as issues_mod
    calls = []
    with patch.object(issues_mod, "_sync_issue_pipeline_terminal",
                      lambda rk, num: calls.append((rk, num)) or 1):
        n = asyncio.run(pc._align_convergence_delayed(SENTINEL_REPO, "#204", delay=0))
        n2 = asyncio.run(pc._align_convergence_delayed(SENTINEL_REPO, "#204", delay=0))
    assert n == 1 and n2 == 1 and calls == [(SENTINEL_REPO, 204), (SENTINEL_REPO, 204)]
    assert pc._RACE_ALIGN_DELAY_SECONDS > 0




def test_s34_1_retention_deletes_only_terminal_old():
    import threading
    fake = FakeDb([], rowcounts=[3])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_meta_value", lambda k: "90"):
        n = patrol_mod.cleanup_terminal_findings()
    assert n == 3
    assert len(fake.executed) == 1, "清理必须恰好一条 DELETE（随轮一次）"
    sql, params = fake.executed[0]
    assert sql.startswith("DELETE FROM grape_t_patrol_findings")
    for st in ("dismissed", "false_positive", "compensated", "permanent_failure"):
        assert st in params, f"终态 {st} 必须在删除名单"
    for st in ("open", "claiming", "needs_human"):
        assert st not in params, f"非终态 {st} 不得进删除名单（零危害口径）"
    cutoff = datetime.fromisoformat(params[-1])
    age_days = (datetime.now(timezone.utc) - cutoff).days
    assert 89 <= age_days <= 90, "cutoff 必须按 retention_days=90 回溯"


def test_s34_2_retention_zero_disables():
    import threading
    fake = FakeDb([], rowcounts=[0])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_meta_value", lambda k: "0"):
        assert patrol_mod.cleanup_terminal_findings() == 0
    assert fake.executed == [], "retention=0 不得发出任何 DELETE"


def test_s34_3_retention_bad_value_falls_back():
    import threading
    fake = FakeDb([], rowcounts=[1])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_meta_value", lambda k: "abc"):
        assert patrol_mod.cleanup_terminal_findings() == 1
    assert len(fake.executed) == 1
    cutoff = datetime.fromisoformat(fake.executed[0][1][-1])
    age_days = (datetime.now(timezone.utc) - cutoff).days
    assert 89 <= age_days <= 90, "坏值必须回落默认 90，不得静默跳过清理"


def test_s34_4_run_once_reports_purged():
    with patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"lookback_mode": "runtime"}), \
         patch.object(patrol_mod, "_scan_probe_has_candidates", lambda c, *a, **k: True), \
         patch.object(patrol_mod, "detect_broken_chains", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "detect_zombies", lambda known=None: []), \
         patch.object(patrol_mod, "detect_no_handoff_tasks", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "derive_stalled_issues", lambda b: []), \
         patch.object(patrol_mod, "cleanup_terminal_findings", lambda d=-1: 7):
        stats = patrol_mod.run_patrol_once()
    assert stats["purged"] == 7
    assert set(stats) == {"broken", "zombie", "stalled", "inserted",
                          "purged", "duration_ms"}, "回执契约字段钉死（S34-4）"




def test_s35_1_scan_endpoint_contract_and_offload():
    import asyncio
    from src.domains.mgmt.routes import patrol as routes_mod
    called = []

    def _fake_scan(mode=""):
        called.append(mode)
        return {"broken": 1, "zombie": 0, "stalled": 0, "inserted": 1,
                "purged": 2, "duration_ms": 5}

    with patch.object(routes_mod, "run_patrol_once", _fake_scan):
        res = asyncio.run(routes_mod.scan_run(user={"id": 7, "auth_type": "jwt"}))
    assert res["status"] == "ok"
    assert res["scan"]["broken"] == 1 and res["scan"]["purged"] == 2
    assert called == [""], "手动轮必须以空 mode（运行真源档）触发一轮扫描"
    src = open(os.path.join(ROOT, "src/domains/mgmt/routes/patrol.py"), encoding="utf-8").read()
    assert "asyncio.to_thread(run_patrol_once" in src


def test_s35_2_scan_endpoint_failure_isolated():
    import asyncio
    from src.domains.mgmt.routes import patrol as routes_mod
    from fastapi import HTTPException

    def _boom(mode=""):
        raise RuntimeError("db exploded")

    with patch.object(routes_mod, "run_patrol_once", _boom):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(routes_mod.scan_run(user={"id": 7, "auth_type": "jwt"}))
    assert ei.value.status_code == 500




def test_s36_1_loop_offloads_scan_to_thread():
    src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    body = src[src.find("async def patrol_loop"):src.find("def _hostname")]
    assert "await asyncio.to_thread(run_patrol_once)" in body, \
        "扫描必须经 to_thread 卸载出事件循环（D23）"
    assert "run_patrol_once()" not in body, "不得保留裸调形态（D23 防回退）"




def test_s37_1_handoff_key_template_frozen():
    assert patrol_mod.HANDOFF_KEY_TEMPLATE == "handoff:{task_id}:{target_agent}"
    assert patrol_mod.handoff_idempotency_key("t-abc", "qa") == \
        patrol_mod.HANDOFF_KEY_TEMPLATE.format(task_id="t-abc", target_agent="qa")
    assert patrol_mod.handoff_idempotency_key("t-abc", "qa") == \
        patrol_mod.handoff_idempotency_key("t-abc", "qa")


def test_s37_2_handoff_key_whitespace_normalized():
    assert patrol_mod.handoff_idempotency_key(" t-abc ", " qa ") == "handoff:t-abc:qa"
    assert patrol_mod.handoff_idempotency_key(" t-abc ", "qa ") == \
        patrol_mod.handoff_idempotency_key("t-abc", "qa")


def test_s37_3_handoff_key_none_rejected():
    for bad in ((None, "qa"), ("t-abc", None), (None, None)):
        with pytest.raises(ValueError):
            patrol_mod.handoff_idempotency_key(*bad)




def test_s38_1_non_admin_sees_own_rows_only():
    from src.domains.mgmt.routes import patrol as routes_mod
    rows = [_finding_row("f-mine", owner=7)]
    fake = _RouteDb([("owner=?", rows)])
    with patch.object(routes_mod, "db", fake), \
         patch.object(routes_mod, "db_lock", __import__("threading").Lock()):
        res = routes_mod.list_findings(status="", kind="", limit=100,
                                       user={"id": 7, "auth_type": "jwt"})
    assert res["total"] == 1 and res["findings"][0]["owner"] == 7


def test_s38_2_admin_gate_query_failure_degrades_to_owner_filter():
    from src.domains.mgmt.routes import patrol as routes_mod

    class _BoomDb:
        def cursor(self):
            raise RuntimeError("db gone")

        def commit(self):
            pass

    rows = [_finding_row("f-mine", owner=7)]
    fake = _RouteDb([("owner=?", rows)])
    class _SwitchDb:
        def __init__(self, first, second):
            self._first, self._second = first, second
            self._n = 0

        def cursor(self):
            self._n += 1
            return self._first.cursor() if self._n == 1 else self._second.cursor()

        def commit(self):
            pass

    switch = _SwitchDb(_BoomDb(), fake)
    with patch.object(routes_mod, "db", switch), \
         patch.object(routes_mod, "db_lock", __import__("threading").Lock()):
        res = routes_mod.list_findings(status="", kind="", limit=100,
                                       user={"id": 7, "auth_type": "jwt"})
    assert res["total"] == 1 and res["findings"][0]["owner"] == 7, \
        "admin 查询失败必须降级为 owner 过滤（fail-safe）"




def test_s39_1_concurrent_scan_second_gets_409():
    import asyncio
    import time as _time
    from fastapi import HTTPException
    from src.domains.mgmt.routes import patrol as routes_mod

    def _slow_scan(mode=""):
        _time.sleep(0.25)
        return {"broken": 0, "zombie": 0, "stalled": 0, "inserted": 0,
                "purged": 0, "duration_ms": 250}

    async def _run():
        first = asyncio.create_task(routes_mod.scan_run(user={"id": 7, "auth_type": "jwt"}))
        await asyncio.sleep(0.08)
        with pytest.raises(HTTPException) as ei:
            await routes_mod.scan_run(user={"id": 7, "auth_type": "jwt"})
        res = await first
        return res, ei.value

    with patch.object(routes_mod, "run_patrol_once", _slow_scan):
        res, err = asyncio.run(_run())
    assert res["status"] == "ok" and res["scan"]["duration_ms"] == 250
    assert err.status_code == 409
    assert routes_mod._scan_in_flight is False, "闸必须在轮完成后释放"


def test_s39_2_gate_released_on_error():
    import asyncio
    from fastapi import HTTPException
    from src.domains.mgmt.routes import patrol as routes_mod

    calls = []

    def _boom(mode=""):
        calls.append(mode)
        raise RuntimeError("scan exploded")

    with patch.object(routes_mod, "run_patrol_once", _boom):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(routes_mod.scan_run(user={"id": 7, "auth_type": "jwt"}))
        assert ei.value.status_code == 500
        assert routes_mod._scan_in_flight is False, "异常路径必须释放闸（finally）"
        with pytest.raises(HTTPException) as ei2:
            asyncio.run(routes_mod.scan_run(user={"id": 7, "auth_type": "jwt"}))
        assert ei2.value.status_code == 500
    assert calls == ["", ""]




def test_s40_1_slow_scan_warns_and_does_not_block():
    class _LogRec:
        def __init__(self):
            self.warnings, self.infos = [], []

        def warning(self, msg):
            self.warnings.append(msg)

        def info(self, msg):
            self.infos.append(msg)

    rec = _LogRec()
    with patch.object(patrol_mod, "log", rec), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"lookback_mode": "runtime"}), \
         patch.object(patrol_mod, "detect_broken_chains", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "detect_zombies", lambda known=None: []), \
         patch.object(patrol_mod, "detect_no_handoff_tasks", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "derive_stalled_issues", lambda b: []), \
         patch.object(patrol_mod, "cleanup_terminal_findings", lambda d=-1: 0), \
         patch.object(patrol_mod, "_SLOW_SCAN_WARN_MS", -1):
        stats = patrol_mod.run_patrol_once()
    assert any("slow scan" in w for w in rec.warnings), "超阈值必须 warning 告警"
    assert stats["broken"] == 0 and stats["duration_ms"] >= 0, "告警不熔断（回执照常返回）"
    assert patrol_mod._SLOW_SCAN_WARN_MS == 30000, "默认阈值钉死（无调参依据前不漂移）"


def test_s40_2_threshold_boundary_strict():
    class _LogRec:
        def __init__(self):
            self.warnings = []

        def warning(self, msg):
            self.warnings.append(msg)

        def info(self, msg):
            pass

    rec = _LogRec()
    with patch.object(patrol_mod, "log", rec), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"lookback_mode": "runtime"}), \
         patch.object(patrol_mod, "detect_broken_chains", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "detect_zombies", lambda known=None: []), \
         patch.object(patrol_mod, "detect_no_handoff_tasks", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "derive_stalled_issues", lambda b: []), \
         patch.object(patrol_mod, "cleanup_terminal_findings", lambda d=-1: 0), \
         patch.object(patrol_mod, "_SLOW_SCAN_WARN_MS", 10 ** 9):
        patrol_mod.run_patrol_once()
    assert rec.warnings == [], "未超阈值不得告警（噪音防线）"




def test_s41_1_function_level_gate_blocks_second_entry():
    import threading
    import time as _time
    entered = []

    def _slow_inner(mode):
        entered.append(mode)
        _time.sleep(0.2)
        return {"broken": 0, "zombie": 0, "stalled": 0, "inserted": 0,
                "purged": 0, "duration_ms": 200}

    with patch.object(patrol_mod, "_run_patrol_once_inner", _slow_inner):
        t = threading.Thread(target=patrol_mod.run_patrol_once, args=("",))
        t.start()
        _time.sleep(0.05)
        with pytest.raises(patrol_mod.PatrolScanInProgress):
            patrol_mod.run_patrol_once()
        t.join()
    assert entered == [""], "第二发必须被闸挡住（不进 inner）"
    assert patrol_mod._scan_gate_busy is False, "轮完成后闸必须释放"


def test_s41_2_gate_released_on_inner_error():
    calls = []

    def _boom(mode):
        calls.append(mode)
        raise RuntimeError("inner exploded")

    with patch.object(patrol_mod, "_run_patrol_once_inner", _boom):
        with pytest.raises(RuntimeError):
            patrol_mod.run_patrol_once()
        assert patrol_mod._scan_gate_busy is False
        with patch.object(patrol_mod, "_run_patrol_once_inner",
                          lambda m: {"broken": 0, "zombie": 0, "stalled": 0,
                                     "inserted": 0, "purged": 0, "duration_ms": 1}):
            stats = patrol_mod.run_patrol_once()
    assert calls == [""] and stats["broken"] == 0


def test_s41_3_loop_skip_is_benign_not_backoff():
    src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    body = src[src.find("async def patrol_loop"):src.find("def _hostname")]
    i_gate = body.find("except PatrolScanInProgress")
    i_skip = body.find("auto scan skipped: manual scan in flight")
    assert 0 < i_gate and 0 < i_skip < i_gate + 200, \
        "闸命中分支必须存在且紧邻 skip 日志（良性跳过语义）"




def test_s42_1_reclaim_offloaded_to_thread():
    src = open(os.path.join(ROOT, "src/api/patrol.py"), encoding="utf-8").read()
    body = src[src.find("async def patrol_loop"):src.find("def _hostname")]
    assert "await asyncio.to_thread(reclaim_stale_claimings)" in body, \
        "reclaim 必须经 to_thread 卸载（S42）"
    assert "reclaim_stale_claimings()" not in body, "不得保留裸调形态（防回退）"
    i_claim = body.find("claim_patrol_leader(")
    i_reclaim = body.find("reclaim_stale_claimings")
    j_switch = body.find('if rc["compensate_enabled"]')
    assert 0 < i_claim < i_reclaim < j_switch, \
        "顺序约束不变：选主 → 回收 → 补偿开关（S23/S27 语义保持）"



_UUID_RE = __import__("re").compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def test_s43_1_insert_finding_uuid_owner_and_defaults():
    import threading
    fake = FakeDb([], rowcounts=[1])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_resolve_owner", lambda rk: 7):
        ok = patrol_mod.insert_finding(kind="broken_chain", task_id="t-uuid-1",
                                       repo_key=SENTINEL_REPO, issue_id="#101",
                                       detail="d", suggestion="s")
    assert ok is True
    sql, params = fake.executed[0]
    assert sql.startswith("INSERT OR IGNORE INTO grape_t_patrol_findings")
    assert _UUID_RE.match(str(params[0])), "主键必须为 UUID 形态（R6 禁自增）"
    assert params[1] == "broken_chain" and params[2] == "t-uuid-1"
    assert params[6] == 7, "owner 归属必须随行落库（R8/D16）"
    assert params[9] == "open", "新 finding 默认 open"
    assert params[11] and params[12] and params[11] == params[12], \
        "created_at/updated_at 同刻落库"


def test_s43_2_insert_duplicate_rowcount_zero():
    import threading
    fake = FakeDb([], rowcounts=[0])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_resolve_owner", lambda rk: 0):
        assert patrol_mod.insert_finding(kind="stalled_issue", task_id="",
                                         issue_id="#202") is False


def test_s43_3_insert_error_swallowed_not_raising():
    import threading

    class _BoomDb:
        def cursor(self):
            raise RuntimeError("db gone")

        def commit(self):
            pass

    with patch.object(patrol_mod, "db", _BoomDb()), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        assert patrol_mod.insert_finding(kind="broken_chain") is False




def test_s44_1_chain_order_frozen():
    chain = pc.build_chain()
    order = [type(h).__name__ for h in chain]
    assert order == ["GateHandler", "ClaimHandler", "RecheckHandler",
                     "IdentityHandler", "ModeHandler"], \
        f"责任链顺序被改动: {order}"


def test_s44_2_dispatch_handler_not_in_sync_chain():
    chain = pc.build_chain()
    assert all(type(h).__name__ != "DispatchHandler" for h in chain), \
        "DispatchHandler 不得进同步责任链（async 签名不兼容）"
    src = open(os.path.join(ROOT, "src/api/patrol_compensate.py"),
               encoding="utf-8").read()
    body = src[src.find("async def compensate_finding"):]
    assert "build_chain()" in body and "await" in body and "DispatchHandler" in src, \
        "派发段必须在同步链之后单独 await（六段编排不变）"




def test_s45_1_result_text_fetched_only_for_survivors():
    import threading
    known_rows = [("broken_chain", "t-known")]
    fake = FakeDb([
        ("SELECT kind, task_id FROM grape_t_patrol_findings", known_rows),
        ("FROM agent_tasks WHERE status='completed'",
         [("t-known", SENTINEL_REPO, "#101", "coding", _old(60)),
          ("t-new", SENTINEL_REPO, "#102", "coding", _old(60))]),
        ("id IN", [("t-new", json.dumps({"next_step": "a2a-qa"}))]),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        out = patrol_mod.detect_broken_chains("")
    in_queries = [p for (sql, p) in fake.executed
                  if "id IN" in sql and "result_text" in sql]
    assert in_queries == [("t-new",)], "回捞必须只含幸存候选 id"
    phase1 = [sql for (sql, _) in fake.executed
              if "status='completed'" in sql]
    assert phase1 and all("result_text" not in sql for sql in phase1)
    assert [f["task_id"] for f in out] == ["t-new"]


def test_s45_2_batch_chunking_500():
    import threading
    n = 1001
    rows = [(f"t-{i:05d}", SENTINEL_REPO, "#102", "coding", _old(60))
            for i in range(n)]
    texts = [(f"t-{i:05d}", json.dumps({"next_step": "a2a-qa"}))
             for i in range(n)]
    fake = FakeDb([
        ("SELECT kind, task_id FROM grape_t_patrol_findings", []),
        ("FROM agent_tasks WHERE status='completed'", rows),
        ("id IN", texts),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: True), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        patrol_mod.detect_broken_chains("")
    in_queries = [p for (sql, p) in fake.executed
                  if "id IN" in sql and "result_text" in sql]
    sizes = [len(p) for p in in_queries]
    assert sizes == [500, 500, 1], f"分块必须 500/批，实际 {sizes}"


def test_s45_3_fetch_error_swallowed():
    import threading

    class _BoomOnIN(FakeDb):
        def __init__(self):
            super().__init__()
            self._in_seen = False

        def cursor(self):
            c = super().cursor()
            return c

    fake = _BoomOnIN()
    rows = [("t-new", SENTINEL_REPO, "#102", "coding", _old(60))]
    fake._results = [
        ("SELECT kind, task_id FROM grape_t_patrol_findings", []),
        ("FROM agent_tasks WHERE status='completed'", rows),
    ]

    class _Cursor(_FakeCursor):
        def execute(self, sql, params=()):
            if "id IN" in sql and "result_text" in sql:
                raise RuntimeError("fetch exploded")
            return super().execute(sql, params)

    orig_cursor = fake.cursor

    def cursor():
        c = _Cursor(fake)
        fake.cursors.append(c)
        return c

    fake.cursor = cursor
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        out = patrol_mod.detect_broken_chains("")
    assert len(out) == 1 and out[0]["task_id"] == "t-new", \
        "回捞异常必须被吞掉（不得炸整轮），候选仍按 #2050 停滞口径落 finding"
    _detail = json.loads(out[0]["detail"])
    assert _detail["reason"] == "no_handoff_text"
    assert "人工" in out[0]["suggestion"], "无声明交棒的停滞只告警/转人工，不自动猜目标"




def test_s46_1_runtime_window_pushed_into_phase1_sql():
    import threading
    fake = _scan_db([_cand_row("t-rt", issue="#102",
                               result_text=json.dumps({"next_step": "a2a-qa"}))])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        out = patrol_mod.detect_broken_chains("2026-10-26T00:00:00+00:00")
    phase1 = [(sql, p) for (sql, p) in fake.executed
              if "status='completed'" in sql]
    assert 1 <= len(phase1) <= 2, "数据页 + 至多一条取尽探针页"
    sql, params = phase1[0]
    assert "completed_at > ?" in sql, "runtime 分支必须带窗口谓词（防谓词丢失=全历史扫描）"
    assert params[0] == "2026-10-26T00:00:00+00:00", "窗口参数必须以绑定参数承载"
    assert params[-1] == 500 and "ORDER BY completed_at, id" in sql, \
        "Issue #4355 复合游标分页形态（排序与联合索引列序一致）"
    assert ("completed_at = ?" in sql and "id > ?" in sql), \
        "runtime 分支游标必须是 (completed_at, id) 二元组（防回退为单 id 游标=PRIMARY 区间扫描）"
    assert "result_text" not in sql, "阶段 1 不得拉大字段（P1 两分支同语义）"
    if len(phase1) == 2:
        assert phase1[1][1][-2] == "t-rt", "第二页游标=首页末行 id（keyset 次级键）"
    in_q = [p for (sql, p) in fake.executed if "id IN" in sql and "result_text" in sql]
    assert in_q == [("t-rt",)], "幸存者仍走 IN 回捞"
    assert [f["task_id"] for f in out] == ["t-rt"]


def test_s46_2_audit_branch_has_no_window_filter():
    import threading
    fake = _scan_db([_cand_row("t-au", issue="#103",
                               result_text=json.dumps({"next_step": "a2a-qa"}))])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        patrol_mod.detect_broken_chains("")
    phase1 = [(sql, p) for (sql, p) in fake.executed
              if "status='completed'" in sql]
    sql, params = phase1[0]
    assert "completed_at >" not in sql, "audit 分支不得带窗口谓词（全历史口径）"
    assert len(params) == 2 and params[0] == "" and params[1] == 500, \
        "audit 分支仅分页游标+页大小参数"
    assert "result_text" not in sql




def test_s47_1_queued_probe_dedup_by_runtime_and_issue():
    import threading
    rt_calls, scene_calls = [], []

    def _rt_probe(rid):
        rt_calls.append(rid)
        return False

    def _scene_probe(rk, iid):
        scene_calls.append((rk, iid))
        return False

    queued = [_queued_row("q-a", created_at=_old(60)),
              _queued_row("q-b", created_at=_old(60)),
              _queued_row("q-c", created_at=_old(60))]
    fake = FakeDb([
        ("FROM agent_tasks WHERE status='running'", []),
        ("FROM agent_tasks WHERE status='queued'", queued),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_engine_unreachable", _rt_probe), \
         patch.object(patrol_mod, "_scene_missing", _scene_probe):
        patrol_mod.detect_zombies()
    assert rt_calls == [1], f"同 runtime 三任务只允许一次探活，实际 {rt_calls}"
    assert scene_calls == [(SENTINEL_REPO, "#101")], \
        f"同 (repo,issue) 只允许一次场景解析，实际 {scene_calls}"
    with patch.object(patrol_mod, "db", FakeDb([
            ("FROM agent_tasks WHERE status='running'", []),
            ("FROM agent_tasks WHERE status='queued'", [_queued_row("q-d")])])), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_engine_unreachable", _rt_probe), \
         patch.object(patrol_mod, "_scene_missing", _scene_probe):
        patrol_mod.detect_zombies()
    assert len(rt_calls) == 2, "缓存生命周期=单轮（跨轮重探）"


def test_s47_2_terminal_query_skipped_for_within_window():
    term_calls = []

    def _term(rk, iid):
        term_calls.append((rk, iid))
        return ""
    import threading
    fake = _scan_db([
        _cand_row("u-in-window", issue="#201", completed_at=_old(5),
                  result_text=json.dumps({"next_step": "a2a-qa"})),
        _cand_row("u-beyond", issue="#202", completed_at=_old(60),
                  result_text=json.dumps({"next_step": "a2a-qa"})),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", _term), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        out = patrol_mod.detect_broken_chains("")
    assert ("gitcode:patrol-test/r1", "#201") not in term_calls, \
        "未超窗候选不得触发 issue 表查询（查询白做）"
    assert ("gitcode:patrol-test/r1", "#202") in term_calls, \
        "超窗候选照常做 issue 终态判定"
    assert [f["task_id"] for f in out] == ["u-beyond"], \
        "结果集与产出顺序不变（纯谓词重排语义等价）"




def _finding_desc(tid, repo=SENTINEL_REPO, issue="#101"):
    return {"kind": "broken_chain", "task_id": tid, "event_seq": 0,
            "repo_key": repo, "issue_id": issue, "detail": "{}",
            "suggestion": ""}


def test_s48_1_batch_insert_single_commit_per_chunk():
    import threading
    fake = FakeDb([])
    descs = [_finding_desc(f"t-{i:03d}") for i in range(100)]
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_resolve_owner", lambda rk: 7):
        n = patrol_mod.insert_findings_batch(descs)
    assert n == 100
    assert fake.commits == 1, f"100 条 finding 必须恰好 1 次 commit，实际 {fake.commits}"
    many = [p for (sql, p) in fake.executed
            if sql.startswith("INSERT OR IGNORE") and isinstance(p, tuple)
            and len(p) > 13]
    assert len(many) == 1 and len(many[0]) == 100, "必须 executemany 一批写入"
    assert all(_UUID_RE.match(str(r[0])) for r in many[0])
    assert all(r[6] == 7 and r[9] == "open" for r in many[0])


def test_s48_2_owner_resolved_once_per_distinct_repo():
    import threading
    calls = []
    fake = FakeDb([])
    descs = [_finding_desc(f"t-{i:03d}", repo=SENTINEL_REPO if i % 2 else
                           "gitcode:patrol-test/r2") for i in range(10)]
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_resolve_owner",
                      lambda rk: calls.append(rk) or 7):
        patrol_mod.insert_findings_batch(descs)
    assert sorted(calls) == [SENTINEL_REPO, "gitcode:patrol-test/r2"], \
        f"两个仓 10 条 finding 只允许 2 次 owner 解析，实际 {calls}"


def test_s48_3_chunk_failure_isolated():
    import threading

    fake = FakeDb()
    descs = ([_finding_desc(f"t-a{i:03d}") for i in range(500)] +
             [_finding_desc(f"t-b{i:03d}") for i in range(10)])
    orig_executemany = _FakeCursor.executemany
    state = {"n": 0}

    def _exec(self, sql, seq=()):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("chunk 0 exploded")
        return orig_executemany(self, sql, seq)

    _FakeCursor.executemany = _exec
    try:
        with patch.object(patrol_mod, "db", fake), \
             patch.object(patrol_mod, "db_lock", threading.Lock()), \
             patch.object(patrol_mod, "_resolve_owner", lambda rk: 0):
            n = patrol_mod.insert_findings_batch(descs)
    finally:
        _FakeCursor.executemany = orig_executemany
    assert n == 10, f"首块失败后第二块照常落库，实际 {n}"




def test_s49_1_keyset_pagination_terminates_and_orders():
    import threading
    rows = [(f"t-{i:03d}", SENTINEL_REPO, "#101", "coding", _old(60))
            for i in range(3)]
    fake = FakeDb([("FROM agent_tasks WHERE status='completed'", rows)])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        got = list(patrol_mod._iter_completed_tasks("", chunk=2))
    assert [r[0] for r in got] == ["t-000", "t-001", "t-002"]
    pages = [p for (sql, p) in fake.executed
             if "status='completed'" in sql and "ORDER BY id" in sql]
    assert [p[-2] for p in pages] == ["", "t-001", "t-002"], \
        f"游标必须逐页推进至取尽（含终止探针页），实际 {[p[-2] for p in pages]}"


def test_s49_2_detect_streaming_semantics_unchanged():
    import threading
    rows = [(f"t-{i:03d}", SENTINEL_REPO, "#101", "coding", _old(60))
            for i in range(4)]
    texts = [(f"t-{i:03d}", json.dumps({"next_step": "a2a-qa"}))
             for i in range(4)]
    known_rows = [("broken_chain", "t-000"), ("broken_chain", "t-002")]
    fake = FakeDb([
        ("SELECT kind, task_id FROM grape_t_patrol_findings", known_rows),
        ("FROM agent_tasks WHERE status='completed'", rows),
        ("id IN", texts),
    ])
    real_iter = patrol_mod._iter_completed_tasks
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}), \
         patch.object(patrol_mod, "_iter_completed_tasks",
                      lambda cutoff, chunk=500: real_iter(cutoff, 2)):
        out = patrol_mod.detect_broken_chains("")
    assert [f["task_id"] for f in out] == ["t-001", "t-003"], \
        "已知跨页分布，幸存判定不受页边界影响"






def test_s50_1_run_once_wires_detect_to_batch_insert():
    d1 = {"kind": "broken_chain", "task_id": "t-1", "event_seq": 0,
          "repo_key": SENTINEL_REPO, "issue_id": "#1", "detail": "",
          "suggestion": ""}
    z1 = {"kind": "zombie_queued_dead", "task_id": "t-2", "event_seq": 0,
          "repo_key": SENTINEL_REPO, "issue_id": "#1", "detail": "",
          "suggestion": ""}
    seen = []

    def _batch(findings, chunk=500):
        seen.append([f["task_id"] for f in findings])
        return 5
    with patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"lookback_mode": "runtime"}), \
         patch.object(patrol_mod, "_scan_probe_has_candidates", lambda c, *a, **k: True), \
         patch.object(patrol_mod, "detect_broken_chains", lambda c, known=None, **k: [d1]), \
         patch.object(patrol_mod, "detect_zombies", lambda known=None: [z1]), \
         patch.object(patrol_mod, "detect_no_handoff_tasks", lambda c, known=None, **k: []), \
         patch.object(patrol_mod, "derive_stalled_issues", lambda b: []), \
         patch.object(patrol_mod, "insert_findings_batch", _batch), \
         patch.object(patrol_mod, "cleanup_terminal_findings", lambda d=-1: 0):
        stats = patrol_mod.run_patrol_once()
    assert seen == [["t-1", "t-2"]], "检测产物必须整批进 insert_findings_batch"
    assert stats["inserted"] == 5, "回执 inserted=批量返回值（接线钉死）"


def test_s50_2_seed_skips_existing_meta_keys():
    set_calls = []
    import src.domains.mgmt.user.db as udb

    def _get(mkey):
        return {"patrol:interval_seconds": "999"}.get(mkey, "")

    def _set(mkey, val):
        set_calls.append((mkey, val))
    with patch.object(udb, "get_meta_value", _get), \
         patch.object(udb, "set_meta_value", _set), \
         patch.object(patrol_mod, "_cfg",
                      {"interval_seconds": 300, "confirm_minutes": 10,
                       "lookback_mode": "runtime", "compensate_enabled": True}):
        n = patrol_mod._seed_meta_from_file()
    assert n == 3, "只 seed 三个空键（interval 已有值跳过）"
    assert set_calls == [
        (patrol_mod._CONFIRM_META, "10"),
        (patrol_mod._LOOKBACK_META, "runtime"),
        (patrol_mod._COMPENSATE_ENABLED_META, "true")], \
        f"已有键不得覆盖；bool 序列化小写，实际 {set_calls}"


def test_s50_3_seed_failure_swallowed():
    import src.domains.mgmt.user.db as udb
    with patch.object(udb, "get_meta_value",
                      lambda mkey: (_ for _ in ()).throw(RuntimeError("db gone"))), \
         patch.object(patrol_mod, "_cfg", {"interval_seconds": 300}):
        assert patrol_mod._seed_meta_from_file() == 0




def test_s51_1_known_set_shared_within_round():
    seen = []

    def _broken(cutoff, known=None, **k):
        seen.append(("broken", id(known), known))
        return []

    def _zombies(known=None):
        seen.append(("zombie", id(known), known))
        return []
    calls = []

    def _known():
        calls.append(1)
        return {("broken_chain", "t-x")}
    with patch.object(patrol_mod, "_known_task_ids", _known), \
         patch.object(patrol_mod, "detect_broken_chains", _broken), \
         patch.object(patrol_mod, "detect_zombies", _zombies), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"lookback_mode": "runtime"}), \
         patch.object(patrol_mod, "_scan_probe_has_candidates", lambda c, *a, **k: True), \
         patch.object(patrol_mod, "insert_findings_batch", lambda fs, chunk=500: 0), \
         patch.object(patrol_mod, "cleanup_terminal_findings", lambda d=-1: 0):
        patrol_mod.run_patrol_once()
    assert len(calls) == 1, f"轮内必须恰好一次集合拉取，实际 {len(calls)}"
    assert seen[0][2] is seen[1][2], "双检测必须共享同一集合对象（引用而非拷贝）"
    assert seen[0][2] == {("broken_chain", "t-x")}, "集合内容透传"


def test_s51_2_standalone_calls_still_compute_known():
    import threading
    known_rows = [("broken_chain", "t-known")]
    fake = FakeDb([
        ("SELECT kind, task_id FROM grape_t_patrol_findings", known_rows),
        ("FROM agent_tasks WHERE status='running'", []),
        ("FROM agent_tasks WHERE status='queued'", []),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()):
        out = patrol_mod.detect_zombies()
    assert out == []
    known_q = [sql for (sql, _) in fake.executed
               if "kind, task_id FROM grape_t_patrol_findings" in sql]
    assert len(known_q) == 1, "独立调用自行拉取一次"




def test_s52_1_broken_detect_honors_shared_known():
    import threading
    fake = _scan_db([_cand_row("t-1", issue="#101",
                               result_text=json.dumps({"next_step": "a2a-qa"})),
                     _cand_row("t-2", issue="#102",
                               result_text=json.dumps({"next_step": "a2a-qa"}))])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "issue_terminal", lambda *a: ""), \
         patch.object(patrol_mod, "l1_event_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "l2_downstream_exists", lambda *a, **k: False), \
         patch.object(patrol_mod, "_subtask_parent", lambda *a: ""), \
         patch.object(patrol_mod, "patrol_runtime_config",
                      lambda: {"confirm_minutes": 10}):
        out = patrol_mod.detect_broken_chains(
            "", known={("broken_chain", "t-1")})
    assert [f["task_id"] for f in out] == ["t-2"], "传入 known 必须生效（t-1 短路）"
    known_q = [sql for (sql, _) in fake.executed
               if "kind, task_id FROM grape_t_patrol_findings" in sql]
    assert known_q == [], "传入 known 时不得再自查 findings 表（共享语义）"


def test_s52_2_zombie_detect_honors_shared_known():
    import threading
    fake = FakeDb([
        ("FROM agent_tasks WHERE status='running'", []),
        ("FROM agent_tasks WHERE status='queued'",
         [_queued_row("q-1", created_at=_old(90)),
          _queued_row("q-2", created_at=_old(90))]),
    ])
    with patch.object(patrol_mod, "db", fake), \
         patch.object(patrol_mod, "db_lock", threading.Lock()), \
         patch.object(patrol_mod, "_engine_unreachable", lambda rid: True), \
         patch.object(patrol_mod, "_scene_missing", lambda rk, iid: False):
        out = patrol_mod.detect_zombies(known={("zombie_queued_dead", "q-1")})
    assert [f["task_id"] for f in out] == ["q-2"], "传入 known 必须生效（q-1 短路）"
    known_q = [sql for (sql, _) in fake.executed
               if "kind, task_id FROM grape_t_patrol_findings" in sql]
    assert known_q == [], "传入 known 时不得再自查 findings 表"


def test_s52_3_meta_mode_bad_value_falls_back():
    with patch.object(patrol_mod, "_cfg",
                      {"interval_seconds": 300, "confirm_minutes": 10,
                       "lookback_mode": "runtime", "compensate_enabled": True}), \
         patch.object(patrol_mod, "_meta_value",
                      lambda k: "garbage" if k == patrol_mod._LOOKBACK_META else ""):
        rc = patrol_mod.patrol_runtime_config()
    assert rc["lookback_mode"] == "runtime", "meta 坏值必须回落 _cfg 默认"
    with patch.object(patrol_mod, "_cfg",
                      {"interval_seconds": 300, "confirm_minutes": 10,
                       "lookback_mode": "runtime", "compensate_enabled": True}), \
         patch.object(patrol_mod, "_meta_value",
                      lambda k: "audit" if k == patrol_mod._LOOKBACK_META else ""):
        rc2 = patrol_mod.patrol_runtime_config()
    assert rc2["lookback_mode"] == "audit", "合法 meta 值必须透传（t10 语义回归）"




def test_s53_1_main_shutdown_cancels_patrol_task():
    src = open(os.path.join(ROOT, "src/api/server_tasks.py"), encoding="utf-8").read()
    i_task = src.find("_patrol_task = asyncio.create_task(patrol_loop())")
    i_cancel = src.find("_patrol_task.cancel()")
    i_wait = src.find("wait_for(_patrol_task, timeout=5)")
    assert 0 < i_task < i_cancel, "启动创建的 patrol 任务必须在 shutdown 被 cancel"
    assert 0 < i_cancel < i_wait, "cancel 后必须等待收口（同 obs 三循环口径）"
    assert src.find("async def stop_mgmt_tasks") < i_cancel, "cancel 必须在关闭段"


def test_s53_2_compensate_sync_chain_offloaded():
    import asyncio
    import threading
    main_thread = threading.get_ident()
    seen = {}

    class _Ctx:
        verdict = "chain_passed"

    class _H:
        name = "fake_handler"

        def handle(self, ctx):
            seen["chain_thread"] = threading.get_ident()
            return True

    class _D:
        async def handle(self, ctx):
            seen["dispatched"] = True
            return True

    with patch.object(pc, "_load_finding", lambda fid: _Ctx()), \
         patch.object(pc, "build_chain", lambda: [_H()]), \
         patch.object(pc, "DispatchHandler", _D):
        verdict = asyncio.run(pc.compensate_finding("f-1"))
    assert seen["chain_thread"] != main_thread, "同步链必须在工作线程执行（D23）"
    assert seen.get("dispatched") and verdict == "chain_passed", \
        "链跑完未短路必须派发且返回 verdict"


def test_s53_3_short_circuit_skips_dispatch():
    import asyncio
    seen = {}

    class _Ctx:
        verdict = "not_open"

    class _H:
        name = "gate"

        def handle(self, ctx):
            return False

    class _D:
        async def handle(self, ctx):
            seen["dispatched"] = True
            return True

    with patch.object(pc, "_load_finding", lambda fid: _Ctx()), \
         patch.object(pc, "build_chain", lambda: [_H()]), \
         patch.object(pc, "DispatchHandler", _D):
        verdict = asyncio.run(pc.compensate_finding("f-2"))
    assert verdict == "not_open" and "dispatched" not in seen, \
        "短路路径不得派发（六段编排不变）"


def test_s53_4_missing_finding_returns_early():
    import asyncio
    with patch.object(pc, "_load_finding", lambda fid: None):
        assert asyncio.run(pc.compensate_finding("f-404")) == "missing"



def _stalled_event_row(seq, status, runtime="", result="", payload="{}", age_min=30,
                       agent="coding", issue="#2327"):
    return (seq, SENTINEL_REPO, issue, agent, status, runtime, result, payload,
            _old(age_min), _old(age_min), _old(age_min))


def _detect_dispatch_stalled(rows, cutoff=""):
    def _fake_read_all_any(name, params=()):
        if name == "patrol_a2a_unclaimed_rows":
            return [r for r in rows if r[4] == "running" and not str(r[5] or "").strip()]
        if name == "patrol_a2a_failed_dispatch_rows":
            return [r for r in rows if r[4] == "failed"]
        return []

    with patch.object(patrol_mod._rt_patrol, "read_all_any", _fake_read_all_any):
        return patrol_mod.detect_dispatch_stalled(cutoff, set())


def test_issue_2327_dispatch_stalled_silent_running_without_runtime():
    findings = _detect_dispatch_stalled([
        _stalled_event_row(101, "running", runtime="", age_min=30),
        _stalled_event_row(102, "running", runtime="engine-ok", age_min=30),
    ])
    hits = [f for f in findings if f["event_seq"] == 101]
    assert hits, "running + runtime 空超阈值 → 应报 dispatch_stalled"
    detail = json.loads(hits[0]["detail"])
    assert detail["reason"] == "no_runtime_unclaimed"
    assert not [f for f in findings if f["event_seq"] == 102], "runtime 非空不报"


def test_issue_2327_dispatch_stalled_queue_timeout_failed_distinguishable():
    timeout_text = ("绑定的 1 台引擎（opencode）在 900s 内未被认领，任务停止派发，"
                    "标签=coding（Issue #1487 排队超时）")
    findings = _detect_dispatch_stalled([
        _stalled_event_row(201, "failed", result=timeout_text, age_min=20),
        _stalled_event_row(202, "failed", result="普通执行失败", age_min=20),
        _stalled_event_row(203, "running", runtime="", age_min=30),
    ])
    by_seq = {f["event_seq"]: json.loads(f["detail"]) for f in findings}
    assert by_seq[201]["reason"] == "queue_timeout_unclaimed"
    assert by_seq[203]["reason"] == "no_runtime_unclaimed"
    assert 201 in by_seq and 203 in by_seq
    assert by_seq[201]["reason"] != by_seq[203]["reason"], "两形态 reason 必须可区分"
    assert 202 not in by_seq, "普通失败不应被误报为排队超时"


def test_issue_2327_dispatch_stalled_dispatch_failed_marker():
    findings = _detect_dispatch_stalled([
        _stalled_event_row(301, "failed", result="[dispatch_failed] 跨流水线派发失败",
                           payload=json.dumps({"_fail_diag": {"code": "dispatch_failed"}})),
    ])
    assert findings
    assert json.loads(findings[0]["detail"])["reason"] == "dispatch_failed"


def test_issue_2327_dispatch_stalled_reads_through_runtime_domain_public():
    calls = []

    def _fake_read_all_any(name, params=()):
        calls.append(name)
        return []

    with patch.object(patrol_mod._rt_patrol, "read_all_any", _fake_read_all_any):
        assert patrol_mod.detect_dispatch_stalled("", set()) == []
    assert calls == ["patrol_a2a_unclaimed_rows", "patrol_a2a_failed_dispatch_rows"]


def test_issue_2327_dispatch_stalled_lookback_and_audit_window():
    row = _stalled_event_row(401, "running", runtime="", age_min=30 * 24 * 60)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    assert not _detect_dispatch_stalled([row], cutoff)
    assert _detect_dispatch_stalled([row], "")
    assert patrol_mod.dispatch_stall_seconds() >= 30


def test_issue_2327_dispatch_stalled_threshold_source():
    import src.domains.runtime.public as rt_public
    from src.domains.runtime.engine.service import _STALE_QUEUED_THRESHOLD
    assert rt_public.patrol_dispatch_stall_threshold_seconds() == int(_STALE_QUEUED_THRESHOLD)
    assert patrol_mod._DISPATCH_STALL_MIN_SECONDS == 2 * patrol_mod._ENGINE_HEARTBEAT_SECONDS


def test_compensate_context_bounded_to_persisted_cap():
    import src.api.patrol_compensate as pc
    marker = f"patrol:t_d8e288a3b631:2026-11-26T09:30:00+08:00"
    long_concl = "结论" * 400
    ctx_text = pc._compensate_context(
        marker, "t_d8e288a3b631", "coding", long_concl, finding_id="f-123")
    assert len(ctx_text) <= pc._REDISPATCH_CONTEXT_DB_CAP
    assert f"compensated_by={marker}" in ctx_text
    assert ctx_text.endswith("finding=f-123")
    assert "原任务结论：" in ctx_text
    fb_text = pc._compensate_context(marker, "t_d8e288a3b631", "coding", long_concl)
    assert len(fb_text) <= pc._REDISPATCH_CONTEXT_DB_CAP
    assert f"compensated_by={marker}" in fb_text
    assert "原任务结论：" in fb_text
    short_text = pc._compensate_context(marker, "t_d8e288a3b631", "coding", "修复完成", finding_id="f-1")
    assert "修复完成" in short_text and len(short_text) <= pc._REDISPATCH_CONTEXT_DB_CAP
    empty_text = pc._compensate_context(marker, "t_d8e288a3b631", "coding", "")
    assert "无可读结论" in empty_text
