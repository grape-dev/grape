import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al
from src.domains.insight.observability import runtime_credential_rejects as rr

RULE = "runtime_credential_rejected_repeat"
FP = "sha256:0123456789ab"
FP2 = "sha256:ba9876543210"
IP = "203.0.113.9"
IP2 = "203.0.113.9"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_obs_runtime_credential_rejects")
        c.execute("DELETE FROM obs_alert_events WHERE rule_name=?", (RULE,))
        db.commit()


def _set_rule(**fields):
    from src.kernel.session_manager import db, db_lock
    sets = ", ".join(f"{k}=?" for k in fields)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE obs_alert_rules SET {sets} WHERE name=?", (*fields.values(), RULE))
        db.commit()


def _insert(n, token_fp=FP, ip=IP, seconds_ago=0, reason="not_found"):
    import uuid
    from src.kernel.session_manager import db, db_lock
    ts = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()
    with db_lock:
        c = db.cursor()
        for _ in range(n):
            c.execute("INSERT INTO grape_t_obs_runtime_credential_rejects (id, token_fp, ip, method, path,"
                      " reason, credential_id, credential_status, created_at)"
                      " VALUES (?,?,?,?,?,?,?,?,?)",
                      (uuid.uuid4().hex, token_fp, ip, "POST", "/api/runtime/claim", reason, 0, "", ts))
        db.commit()


def _age_all(minutes):
    from src.kernel.session_manager import db, db_lock
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_obs_runtime_credential_rejects SET created_at=?", (ts,))
        db.commit()


def _events(**kw):
    from src.kernel.session_manager import db, db_lock
    sql = "SELECT * FROM obs_alert_events WHERE rule_name=?"
    params = [RULE]
    for k, v in kw.items():
        sql += f" AND {k}=?"
        params.append(v)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _setup():
    _clean()
    al.seed_rules()
    _set_rule(for_sec=0, threshold=5, window_sec=600, enabled=1)
    al._pending.clear()


def _teardown():
    al._pending.clear()
    _clean()


class TestSeedRule:
    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_rule_definition_matches_spec(self):
        rule = next(r for r in al.SEED_RULES if r["name"] == RULE)
        assert rule["metric"] == "runtime_credential_rejected"
        assert rule["comparator"] == "gt"
        assert rule["threshold"] == 5
        assert rule["window_sec"] == 600, "10 分钟窗口（需求：稳定重试 8–9 次/10min 必须告警）"
        assert rule["severity"] == "warning"
        assert rule["level"] == "platform", "凭据拒绝无仓库上下文 → 平台级，不进用户面"
        assert rule["seed_source"] == "GrapeRuntimeCredentialRejectByReason"

    def test_seed_idempotent(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            db.cursor().execute("DELETE FROM obs_alert_rules WHERE name=?", (RULE,))
            db.commit()
        assert al.seed_rules() >= 1
        assert al.seed_rules() == 0
        row = next(r for r in al.list_rules() if r["name"] == RULE)
        assert row["metric"] == "runtime_credential_rejected" and int(row["enabled"]) == 1


class TestMetric:
    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_metric_is_per_dimension(self):
        _insert(3, FP, IP)
        _insert(1, FP2, IP2)
        m = al._platform_dim_metrics().get("runtime_credential_rejected") or {}
        assert m.get(rr.dim_key(FP, IP)) == 3.0, m
        assert m.get(rr.dim_key(FP2, IP2)) == 1.0, m
        assert len(m) == 2, "不同 (指纹, IP) 不得聚合"

    def test_empty_ledger_yields_no_metric(self):
        assert "runtime_credential_rejected" not in al._platform_dim_metrics()


class TestLifecycle:
    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_fires_per_dimension_and_ignores_low_volume(self):
        _insert(11, FP, IP)
        _insert(5, FP2, IP2)
        al.evaluate_rules()
        firing = [e for e in _events(status="firing")]
        assert len(firing) == 1, firing
        ev = firing[0]
        assert ev["dim_key"] == rr.dim_key(FP, IP)
        assert ev["level"] == "platform"
        assert ev["repo_key"] == "", "平台维度事件不带仓库上下文"
        assert float(ev["value"]) == 11.0

    def test_two_dimensions_fire_two_events(self):
        _insert(11, FP, IP)
        _insert(12, FP2, IP2)
        al.evaluate_rules()
        dims = {e["dim_key"] for e in _events(status="firing")}
        assert dims == {rr.dim_key(FP, IP), rr.dim_key(FP2, IP2)}

    def test_resolves_after_retries_stop(self):
        _insert(11, FP, IP)
        al.evaluate_rules()
        assert len(_events(status="firing")) == 1
        _age_all(minutes=15)
        al.evaluate_rules()
        assert len(_events(status="firing")) == 0, "拒绝停掉后必须收口"
        assert len(_events(status="resolved")) == 1

    def test_threshold_is_configurable(self):
        _set_rule(threshold=3)
        _insert(4, FP, IP)
        al.evaluate_rules()
        assert len(_events(status="firing")) == 1

    def test_field_rate_of_8_to_9_per_10min_fires(self):
        _insert(9, FP, IP)
        al.evaluate_rules()
        firing = _events(status="firing")
        assert len(firing) == 1, firing
        assert float(firing[0]["value"]) == 9.0

    def test_single_occasional_reject_does_not_fire(self):
        _insert(1, FP, IP)
        al.evaluate_rules()
        assert _events(status="firing") == []

    def test_event_text_shows_dimension_instead_of_platform_placeholder(self):
        ev = {"rule_name": RULE, "repo_key": "", "dim_key": rr.dim_key(FP, IP),
              "metric": "runtime_credential_rejected", "value": 9, "threshold": 5,
              "severity": "warning"}
        text = al._event_text(ev, {"description": "d"})
        assert rr.dim_key(FP, IP) in text, "平台多维事件必须把 (指纹, IP) 写进通知正文"
        assert "@ 平台" not in text

class TestDimensionCap:

    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_event_count_is_capped_and_excess_folded(self):
        for i in range(500):
            _insert(9, f"sha256:{i:012x}", f"203.0.{i // 256}.{i % 256}")
        al.evaluate_rules()
        firing = _events(status="firing")
        assert len(firing) <= al.PLATFORM_DIM_LIMIT, len(firing)
        assert any("folded" in e["dim_key"] for e in firing), "超限维度必须折叠成一条注明维度数"

    def test_folded_dimension_key_is_stable_across_rounds(self):
        for i in range(500):
            _insert(9, f"sha256:{i:012x}", f"203.0.{i // 256}.{i % 256}")
        al.evaluate_rules()
        folded = [e for e in _events(status="firing") if e["dim_key"] == al.FOLDED_DIM_KEY]
        assert len(folded) == 1, folded
        ev_id = folded[0]["id"]

        for i in range(500, 600):
            _insert(9, f"sha256:{i:012x}", f"203.0.{i // 256}.{i % 256}")
        al.evaluate_rules()
        folded2 = [e for e in _events(status="firing") if e["dim_key"] == al.FOLDED_DIM_KEY]
        assert len(folded2) == 1, folded2
        assert folded2[0]["id"] == ev_id, "折叠事件必须沿用同一行，不能每轮新建"

        text = al._event_text(folded2[0], {"description": "d"})
        assert "已折叠 401 维" in text, text


class TestOpenEventReconcile:

    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_open_event_resolves_after_dimension_disappears(self):
        _insert(9, FP, IP)
        al.evaluate_rules()
        assert len(_events(status="firing")) == 1
        _age_all(minutes=45)
        al.evaluate_rules()
        assert _events(status="firing") == [], "维度消失后开放事件必须收口"
        assert len(_events(status="resolved")) == 1
