import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

_PREFIX = "i6501-rt-"


@pytest.fixture()
def engines():
    from src.kernel.session_manager import db, db_lock

    tag = uuid.uuid4().hex[:6]
    now = datetime.now(timezone.utc).isoformat()

    def _add(c, suffix, *, credential_id, installed, healthy, status="online",
             probe_status="ok", worker_version="1.0.0", runtime_type="local",
             runtime_info="", max_concurrent=2, last_seen_at=None,
             backend_status=""):
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, "
            "healthy, installed, last_seen_at, probe_status, worker_version, "
            "runtime_type, runtime_info, max_concurrent, backend_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (_PREFIX + tag + suffix, suffix, credential_id, status, healthy,
             installed, last_seen_at or now, probe_status, worker_version,
             runtime_type, runtime_info, max_concurrent, backend_status))

    with db_lock:
        c = db.cursor()
        _cleanup(c, tag)
        _add(c, "-idle", credential_id=0, installed=1, healthy=1)
        _add(c, "-unverified", credential_id=1, installed=1, healthy=1,
             probe_status="spawn_failed", worker_version="")
        _add(c, "-backend", credential_id=1, installed=1, healthy=1,
             backend_status="degraded")
        _add(c, "-saturated", credential_id=0, installed=1, healthy=1,
             max_concurrent=1)
        _add(c, "-low", credential_id=1, installed=1, healthy=1)
        _add(c, "-low-unverified", credential_id=1, installed=1, healthy=1,
             probe_status="spawn_failed", worker_version="")
        _add(c, "-capacity", credential_id=1, installed=1, healthy=1,
             runtime_type="cloud", runtime_info='{"provider_id": "p6501"}',
             max_concurrent=5)
        db.commit()
        c.execute("SELECT id, name FROM agent_runtimes WHERE name LIKE ?",
                  (_PREFIX + tag + "%",))
        rows = {r[1]: r[0] for r in c.fetchall()}
        for _key, _rid in rows.items():
            if _key.endswith(("-low", "-low-unverified")):
                c.execute(
                    "INSERT OR REPLACE INTO runtime_health_scores "
                    "(runtime_id, health_score, total_tasks, failed_tasks, "
                    "completed_tasks, consecutive_failures, failure_rate, "
                    "last_status, window_days, updated_at) "
                    "VALUES (?, 10, 50, 40, 10, 0, 0.8, '', 7, ?)", (_rid, now))
            elif not _key.endswith("-unverified"):
                c.execute(
                    "INSERT OR REPLACE INTO runtime_health_scores "
                    "(runtime_id, health_score, total_tasks, failed_tasks, "
                    "completed_tasks, consecutive_failures, failure_rate, "
                    "last_status, window_days, updated_at) "
                    "VALUES (?, 100, 50, 0, 50, 0, 0.0, '', 7, ?)", (_rid, now))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, status) "
            "VALUES (?, '', ?, 'x', 'running')",
            ("t6501-" + tag, rows[_PREFIX + tag + "-saturated"]))
        db.commit()

    yield {"tag": tag, "rows": rows}
    with db_lock:
        c = db.cursor()
        _cleanup(c, tag)
        db.commit()


def _cleanup(c, tag):
    like = _PREFIX + tag + "%"
    c.execute("DELETE FROM agent_tasks WHERE agent_session_id='' AND id LIKE ?",
              ("t6501-" + tag + "%",))
    c.execute("DELETE FROM runtime_health_scores WHERE runtime_id IN "
              "(SELECT id FROM agent_runtimes WHERE name LIKE ?)", (like,))
    c.execute("DELETE FROM agent_runtimes WHERE name LIKE ?", (like,))


def _rid(engines, suffix):
    return engines["rows"][_PREFIX + engines["tag"] + suffix]


def test_healthy_idle_engine_is_not_blocked(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-idle"))
    assert dec["reachable"] is True
    assert dec["eligible"] is True
    assert dec["dispatch_blocked"] is False
    assert dec["dispatch_block_reason"] == ""
    assert dec["dispatch_block_detail"] == {}


def test_executor_unverified_blocked_with_detail(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-unverified"))
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "executor_unverified"
    detail = dec["dispatch_block_detail"]
    assert detail["probe_status"] == "spawn_failed"
    assert detail["worker_version"] == ""


def test_backend_degraded_blocked_as_executor_unverified(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-backend"))
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "executor_unverified"
    assert dec["dispatch_block_detail"]["backend_status"] == "degraded"


def test_engine_saturated_blocked_with_concurrency_numbers(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-saturated"))
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "engine_saturated"
    detail = dec["dispatch_block_detail"]
    assert detail["active"] == 1
    assert detail["max_concurrent"] == 1


def _cap_reader(specs):
    from src.domains.runtime.public import machine_health_capacity_reader
    return machine_health_capacity_reader(specs)


def test_provider_at_capacity_blocked_with_numbers(engines, monkeypatch):
    from src.domains.runtime import public as runtime_public
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    monkeypatch.setattr(
        runtime_public, "sandbox_provider_capacity_snapshot",
        lambda pids: [{"provider_id": "p6501", "platform": "", "max": 1,
                       "active": 1, "ledger_active": 1, "inflight_claims": 0,
                       "at_capacity": True}])
    monkeypatch.setattr(mgmt_public, "sandbox_provider_uid",
                        lambda provider_id: "uid-" + provider_id)
    dec = evaluate_engine_dispatch(_rid(engines, "-capacity"),
                                   provider_capacity_reader=_cap_reader)
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "provider_at_capacity"
    detail = dec["dispatch_block_detail"]
    assert detail["provider_uid"] == "uid-p6501"
    assert "provider_id" not in detail
    assert detail["active"] == 1
    assert detail["max_sandboxes"] == 1


def test_no_reader_means_no_provider_capacity_and_no_mgmt_read(engines, monkeypatch):
    from src.domains.runtime import public as runtime_public
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    def _boom(*a, **k):
        raise AssertionError("engine dispatch must not read provider capacity "
                             "without an injected reader")
    monkeypatch.setattr(runtime_public, "sandbox_provider_capacity_snapshot", _boom)
    dec = evaluate_engine_dispatch(_rid(engines, "-capacity"))
    assert dec["dispatch_blocked"] is False


def test_engine_dispatch_module_has_no_mgmt_public_reads():
    import inspect
    from src.domains.runtime.engine import dispatch_decision
    src = inspect.getsource(dispatch_decision)
    assert "src.domains.mgmt.public" not in src
    assert "claim_capacity" not in src
    assert "sandbox_provider_uid" not in src


def test_capacity_reader_batch_maps_per_rid(engines, monkeypatch):
    from src.domains.runtime import public as runtime_public
    from src.domains.mgmt import public as mgmt_public
    from src.domains.runtime.public import machine_health_capacity_reader

    monkeypatch.setattr(
        runtime_public, "sandbox_provider_capacity_snapshot",
        lambda pids: [{"provider_id": "p6501", "platform": "", "max": 1,
                       "active": 1, "ledger_active": 1, "inflight_claims": 0,
                       "at_capacity": True}])
    monkeypatch.setattr(mgmt_public, "sandbox_provider_uid",
                        lambda provider_id: "uid-" + provider_id)
    rid_cap = _rid(engines, "-capacity")
    rid_idle = _rid(engines, "-idle")
    caps = machine_health_capacity_reader([
        (rid_cap, "cloud", '{"provider_id": "p6501"}'),
        (rid_idle, "local", ""),
    ])
    assert caps[rid_cap] == {"active": 1, "max_sandboxes": 1,
                             "provider_uid": "uid-p6501"}
    assert caps[rid_idle] is None


def test_batch_health_preload_matches_single_and_skips_per_engine_queries(
        engines, monkeypatch):
    from src.domains.runtime.engine import dispatch_decision as dd
    from src.domains.runtime.engine import health_scorer

    _eng = engines["rows"]
    _tag = _PREFIX + engines["tag"]
    rid_low = _eng[_tag + "-low"]
    rid_sat = _eng[_tag + "-saturated"]
    rid_cap = _eng[_tag + "-capacity"]

    _calls = {"n": 0}

    def _counted(*a, **k):
        _calls["n"] += 1
        return health_scorer.get_health_score.__wrapped__(
            *a, **k) if hasattr(health_scorer.get_health_score, "__wrapped__") \
            else None

    monkeypatch.setattr(
        health_scorer, "get_health_score",
        lambda *a, **k: (_calls.__setitem__("n", _calls["n"] + 1),
                         {"health_score": 10, "total_tasks": 50,
                          "failed_tasks": 40, "consecutive_failures": 0,
                          "failure_rate": 0.8, "last_failure_at": "",
                          "heartbeat_alive": True, "health_abnormal": True,
                          "health_reason": "low_score"})[1])

    _healthy = {"health_score": 100, "total_tasks": 50,
                "failed_tasks": 0, "consecutive_failures": 0,
                "failure_rate": 0.0, "last_failure_at": "",
                "heartbeat_alive": True, "health_abnormal": False,
                "health_reason": ""}
    _low = {"health_score": 10, "total_tasks": 50,
            "failed_tasks": 40, "consecutive_failures": 0,
            "failure_rate": 0.8, "last_failure_at": "",
            "heartbeat_alive": True, "health_abnormal": True,
            "health_reason": "low_score"}
    _rows = {rid_low: _low, rid_sat: _healthy, rid_cap: _healthy}
    batch = dd.evaluate_engine_dispatch_batch(
        [rid_low, rid_sat, rid_cap], allow_compute=False,
        health_rows=_rows)
    assert _calls["n"] == 0, (
        f"batch path fell back to per-engine health queries: {_calls['n']} calls")
    for rid in (rid_low, rid_sat, rid_cap):
        single = dd._health_snapshot(rid, allow_compute=False,
                                     preloaded=_rows[rid])
        assert batch[rid]["health_score"] == single["health_score"]
        assert batch[rid]["failure_rate"] == single["failure_rate"]
        assert batch[rid]["consecutive_failures"] == single["consecutive_failures"]
    assert batch[rid_low]["dispatch_block_reason"] == "low_score"
    assert batch[rid_sat]["dispatch_block_reason"] == "engine_saturated"


def test_batch_evaluation_matches_single_path(engines, monkeypatch):
    from src.domains.runtime import public as runtime_public
    from src.domains.runtime.engine.dispatch_decision import (
        evaluate_engine_dispatch, evaluate_engine_dispatch_batch)

    monkeypatch.setattr(
        runtime_public, "sandbox_provider_capacity_snapshot",
        lambda pids: [{"provider_id": "p6501", "platform": "", "max": 1,
                       "active": 1, "ledger_active": 1, "inflight_claims": 0,
                       "at_capacity": True}])
    _eng = engines["rows"]
    _tag = _PREFIX + engines["tag"]
    rids = [_eng[_tag + sfx] for sfx in
            ("-idle", "-unverified", "-saturated", "-low", "-capacity")]
    batch = evaluate_engine_dispatch_batch(
        rids, allow_compute=False, provider_capacity_reader=_cap_reader)
    assert set(batch) == set(rids)
    for rid in rids:
        single = evaluate_engine_dispatch(
            rid, allow_compute=False, provider_capacity_reader=_cap_reader)
        assert batch[rid] == single
    assert batch[rids[-1]]["dispatch_block_reason"] == "provider_at_capacity"


def test_low_score_uses_health_reason_and_threshold_detail(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-low"))
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "low_score"
    detail = dec["dispatch_block_detail"]
    assert detail["health_score"] == 10
    assert detail["threshold"] == dec["health_threshold"]
    assert detail["gap"] < 0


def test_missing_engine_reports_engine_missing():
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(999999650)
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "engine_missing"


def test_scene_engine_status_entry_exposes_dispatch_block_fields(engines):
    from src.domains.mgmt.routes.scenes import _engine_health_entry

    entry = _engine_health_entry(_rid(engines, "-saturated"), "coding")
    assert entry["dispatch_blocked"] is True
    assert entry["dispatch_block_reason"] == "engine_saturated"
    assert entry["dispatch_block_detail"]["active"] == 1


def test_health_and_executor_both_fail_reports_health_first(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-low-unverified"))
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "low_score"
    assert dec["dispatch_block_detail"]["health_score"] == 10


def test_machine_health_batch_failure_fails_closed(engines, monkeypatch):
    import src.domains.runtime.routes.runtime as rt

    rows = [{"runtime_id": _rid(engines, "-idle"),
             "health_score": 100, "health_abnormal": False,
             "total_tasks": 5, "failed_tasks": 0, "failure_rate": 0.0,
             "consecutive_failures": 0, "last_failure_at": "",
             "heartbeat_alive": True, "health_reason": ""}]
    monkeypatch.setattr(rt, "_DISPATCH_BLOCK_CACHE_TTL", 0.0)
    from src.domains.runtime.engine import dispatch_decision as dd
    monkeypatch.setattr(
        dd, "evaluate_engine_dispatch_batch",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("probe boom")))

    rt._attach_dispatch_block(rows)

    assert rows[0]["dispatch_blocked"] is True, (
        "批量判定降级时条目静默缺省——fail-open 徽章会显健康（A8-2）")
    assert rows[0]["dispatch_block_reason"] == "health_unavailable"
    assert rows[0]["dispatch_block_detail"] == {"query_failed": True}


def test_busy_query_failure_blocks_like_claim(engines, monkeypatch):
    from src.domains.runtime.engine import dispatch_decision

    monkeypatch.setattr(
        dispatch_decision, "_engine_task_busy",
        lambda *a, **k: {"active": None, "max_concurrent": 2,
                         "query_failed": True, "blocked": True})
    dec = dispatch_decision.evaluate_engine_dispatch(_rid(engines, "-idle"))
    assert dec["dispatch_blocked"] is True
    assert dec["dispatch_block_reason"] == "engine_saturated"
    assert dec["dispatch_block_detail"]["query_failed"] is True


def test_dispatch_block_presentation_single_mapping_covers_reason_codes():
    from src.domains.runtime.engine.claim_predicate import (
        dispatch_block_presentation)

    expected = {
        "low_score": ("engine_blocked_anomaly", "engine_block_detail_low_score"),
        "consecutive_failures": ("engine_blocked_anomaly",
                                 "engine_block_detail_consecutive"),
        "heartbeat_lost": ("engine_blocked_anomaly",
                           "engine_block_detail_heartbeat"),
        "health_unavailable": ("engine_blocked_unavailable", ""),
        "engine_missing": ("engine_blocked_unavailable", ""),
        "executor_unverified": ("engine_blocked_executor",
                                "engine_block_detail_executor"),
        "engine_saturated": ("engine_blocked_capacity",
                             "engine_block_detail_concurrency"),
        "provider_at_capacity": ("engine_blocked_capacity",
                                 "engine_block_detail_capacity"),
        "worker_saturated": ("engine_blocked_capacity",
                             "engine_block_detail_worker"),
    }
    for code, (label_key, detail_key) in expected.items():
        out = dispatch_block_presentation(code, {})
        assert out["label_key"] == label_key
        assert out["detail_key"] == detail_key
    unknown = dispatch_block_presentation("unmapped_new_reason", {})
    assert unknown["label_key"] == "engine_blocked_anomaly"
    assert unknown["detail_key"] == ""
    assert unknown["detail_params"] == {}


def test_dispatch_block_presentation_locale_keys_exist():
    import json
    from pathlib import Path
    from src.domains.runtime.engine.claim_predicate import (
        DISPATCH_BLOCK_SPECS, DEFAULT_DISPATCH_BLOCK_SPEC)

    root = Path(__file__).resolve().parents[2]
    zh = json.loads((root / "src/api/frontend/shell/locales/zh/dashboard.json")
                    .read_text(encoding="utf-8"))
    en = json.loads((root / "src/api/frontend/shell/locales/en/dashboard.json")
                    .read_text(encoding="utf-8"))
    specs = list(DISPATCH_BLOCK_SPECS.values()) + [DEFAULT_DISPATCH_BLOCK_SPEC]
    keys = sorted({key for spec in specs
                   for key in (spec["label_key"], spec["detail_key"]) if key})
    for key in keys:
        assert zh.get(key), f"zh missing {key}"
        assert en.get(key), f"en missing {key}"


def test_blocked_verdict_exposes_single_mapping_presentation(engines):
    from src.domains.runtime.engine.dispatch_decision import evaluate_engine_dispatch

    dec = evaluate_engine_dispatch(_rid(engines, "-unverified"))
    assert dec["dispatch_block_label_key"] == "engine_blocked_executor"
    assert dec["dispatch_block_detail_key"] == "engine_block_detail_executor"
    assert dec["dispatch_block_detail_params"] == {"probe": "spawn_failed"}
    ok = evaluate_engine_dispatch(_rid(engines, "-idle"))
    assert ok["dispatch_block_label_key"] == ""
    assert ok["dispatch_block_detail_key"] == ""
    assert ok["dispatch_block_detail_params"] == {}


def test_dispatch_block_presentation_empty_detail_value_renders_dash():
    from src.domains.runtime.engine.claim_predicate import (
        dispatch_block_presentation)

    out = dispatch_block_presentation(
        "executor_unverified", {"probe_status": ""})
    assert out["detail_params"]["probe"] == "-"


def test_machine_health_import_failure_emits_degraded_fields(engines, monkeypatch):
    import sys
    import src.domains.runtime.routes.runtime as rt

    rows = [{"runtime_id": _rid(engines, "-idle"),
             "health_score": 100, "health_abnormal": False,
             "total_tasks": 5, "failed_tasks": 0, "failure_rate": 0.0,
             "consecutive_failures": 0, "last_failure_at": "",
             "heartbeat_alive": True, "health_reason": ""}]
    monkeypatch.setattr(rt, "_DISPATCH_BLOCK_CACHE_TTL", 0.0)
    monkeypatch.setitem(
        sys.modules, "src.domains.runtime.engine.claim_predicate", None)
    monkeypatch.setitem(
        sys.modules, "src.domains.runtime.engine.dispatch_decision", None)

    rt._attach_dispatch_block(rows)

    assert rows[0]["dispatch_blocked"] is True
    assert rows[0]["dispatch_block_reason"] == "health_unavailable"
    assert rows[0]["dispatch_block_detail"] == {"query_failed": True}
    assert rows[0]["dispatch_block_label_key"] == "engine_blocked_unavailable"
    assert rows[0]["dispatch_block_detail_key"] == ""
    assert rows[0]["dispatch_block_detail_params"] == {}


def test_scene_engine_entry_survives_presentation_import_failure(
        engines, monkeypatch):
    import sys
    from src.domains.mgmt.routes.scenes import _engine_health_entry
    from src.domains.runtime.engine import dispatch_decision

    monkeypatch.setattr(
        dispatch_decision, "evaluate_engine_dispatch",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("probe boom")))
    monkeypatch.setitem(
        sys.modules, "src.domains.runtime.engine.claim_predicate", None)

    entry = _engine_health_entry(_rid(engines, "-idle"), "coding")

    assert entry["dispatch_blocked"] is True
    assert entry["dispatch_block_reason"] == "health_unavailable"
    assert entry["dispatch_block_label_key"] == "engine_blocked_unavailable"
    assert entry["dispatch_block_detail_key"] == ""
    assert entry["dispatch_block_detail_params"] == {}
