import pytest

from src.domains.runtime.engine import engine_select


@pytest.fixture(autouse=True)
def _guard_on(monkeypatch):
    monkeypatch.setenv("DISPATCH_TMP_HEADROOM_GUARD", "on")
    monkeypatch.setenv("DISPATCH_TMP_MAX_USED_RATIO", "0.9")


def _members():
    return [
        {"runtime_id": 1, "credential_id": 11},
        {"runtime_id": 2, "credential_id": 12},
        {"runtime_id": 3, "credential_id": 0},
        {"runtime_id": 4, "credential_id": 99},
    ]


def test_filters_node_at_or_above_90_percent():
    kept = engine_select._filter_by_tmp_headroom(
        _members(), ratios={11: 1.0, 12: 0.5})
    assert [m["runtime_id"] for m in kept] == [2, 3, 4]


def test_local_and_missing_ratio_are_allowed():
    kept = engine_select._filter_by_tmp_headroom(_members(), ratios={11: 0.95})
    assert 3 in [m["runtime_id"] for m in kept]
    assert 4 in [m["runtime_id"] for m in kept]


def test_all_full_returns_empty():
    kept = engine_select._filter_by_tmp_headroom(
        [{"runtime_id": 1, "credential_id": 11}], ratios={11: 0.92})
    assert kept == []


def test_guard_off_disables_filter(monkeypatch):
    monkeypatch.setenv("DISPATCH_TMP_HEADROOM_GUARD", "off")
    members = _members()
    assert engine_select._filter_by_tmp_headroom(members, ratios={11: 0.99}) == members


def test_query_failure_fail_open(monkeypatch):
    monkeypatch.setattr(engine_select, "_tmp_used_ratios_by_credential",
                        lambda ids: None)
    members = _members()
    assert engine_select._filter_by_tmp_headroom(members) == members

def test_blocked_out_param_reports_ratio_and_threshold():
    blocked = []
    kept = engine_select._filter_by_tmp_headroom(
        _members(), ratios={11: 0.95, 12: 0.5}, blocked=blocked)
    assert [m["runtime_id"] for m in kept] == [2, 3, 4]
    assert blocked == [(1, pytest.approx(0.95), pytest.approx(0.9))], blocked
    assert isinstance(blocked[0][1], float)


def test_binding_failure_code_distinguishes_tmp_exhausted(monkeypatch):
    from src.domains.runtime.engine import scheduler as S

    probe = {"mode": "ids", "ids": [7], "uids": [],
             "members": [{"runtime_id": 7}], "healthy": [],
             "tmp_blocked": [(7, 0.92, 0.9)], "error": ""}
    code, msg = S._binding_failure_code(probe)
    assert code == S.ERROR_TMP_HEADROOM_EXHAUSTED, (code, msg)
    assert "92.0%" in msg and "90%" in msg, msg
    assert S._OFFLINE_LOG_FINGERPRINT not in msg, "容量不足不得带「全离线」指纹"


def test_binding_failure_code_offline_when_no_headroom_block():
    from src.domains.runtime.engine import scheduler as S

    probe = {"mode": "ids", "ids": [7], "uids": [], "members": [{"runtime_id": 7}],
             "healthy": [], "tmp_blocked": [], "error": ""}
    code, msg = S._binding_failure_code(probe)
    assert code == S.ERROR_ENGINE_OFFLINE, (code, msg)
    assert S._OFFLINE_LOG_FINGERPRINT in msg


def test_binding_failure_code_mixed_offline_and_tmp_stays_offline():
    from src.domains.runtime.engine import scheduler as S

    probe = {"mode": "ids", "ids": [7, 8], "uids": [],
             "members": [{"runtime_id": 7}, {"runtime_id": 8}],
             "healthy": [], "tmp_blocked": [(7, 0.95, 0.9)], "error": ""}
    code, msg = S._binding_failure_code(probe)
    assert code == S.ERROR_ENGINE_OFFLINE, (code, msg)
    assert S._OFFLINE_LOG_FINGERPRINT in msg, msg
    assert "1/2" in msg and "95.0%" in msg and "90%" in msg, msg
    assert S._TMP_HEADROOM_LOG_FINGERPRINT not in msg, msg


def test_binding_failure_code_all_members_tmp_blocked_is_headroom():
    from src.domains.runtime.engine import scheduler as S

    probe = {"mode": "ids", "ids": [7, 8], "uids": [],
             "members": [{"runtime_id": 7}, {"runtime_id": 8}],
             "healthy": [], "tmp_blocked": [(7, 0.91, 0.9), (8, 0.97, 0.9)],
             "error": ""}
    code, msg = S._binding_failure_code(probe)
    assert code == S.ERROR_TMP_HEADROOM_EXHAUSTED, (code, msg)
    assert "97.0%" in msg, msg


def test_classify_env_error_recovers_tmp_headroom_from_fingerprint():
    from src.domains.runtime.engine import scheduler as S

    err = ("task engines [7] /tmp usage 92.0% >= 90% (available <10%), dispatch refused; "
           + S._TMP_HEADROOM_LOG_FINGERPRINT)
    assert S._classify_env_error("", err) == S.ERROR_TMP_HEADROOM_EXHAUSTED
    assert S.ERROR_TMP_HEADROOM_EXHAUSTED in S._ENV_FAILURE_CODES

