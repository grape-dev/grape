"""幽灵引擎闸门：未验证执行器的 runtime 不得认领任务（event seq=9491 事故回归）。"""
from src.domains.runtime.engine.service import _has_verified_executor


def test_executor_registered_engine_can_claim():
    assert _has_verified_executor("", "h-7ebafc2ff092", credential_id=9) is True
    assert _has_verified_executor("pending", "h-7ebafc2ff092", credential_id=9) is True


def test_probed_ok_engine_can_claim():
    assert _has_verified_executor("ok", "", credential_id=9, installed=True, healthy=1) is True


def test_pending_or_failed_without_version_cannot_claim():
    assert _has_verified_executor("pending", "", credential_id=9) is False
    assert _has_verified_executor("failed", "", credential_id=9) is False


def test_unknown_probe_state_keeps_legacy_behavior():
    # 老库/SQLite 缺列时 probe_status=""，不阻断认领
    assert _has_verified_executor("", "", credential_id=9) is True


def test_local_engine_requires_installed_and_healthy():
    assert _has_verified_executor("", "", credential_id=0, installed=True, healthy=1) is True
    assert _has_verified_executor("", "", credential_id=0, installed=False, healthy=1) is False
    assert _has_verified_executor("", "", credential_id=0, installed=True, healthy=0) is False


def test_expired_circuit_allows_one_half_open_trial():
    """Cooldown-gate parity with backend_health.claim_eligible (issue #98).

    An ``unavailable`` cloud engine whose circuit already expired used to be
    rejected forever: the claim gate never let it run, so it could never reach
    task_success recovery. After the cooldown expires (and dispatch candidate
    filtering already accepts it via claim_eligible) one half-open trial is
    allowed; a still-open circuit keeps rejecting.
    """
    assert _has_verified_executor(
        "ok", "2.0.0", credential_id=9, installed=True, healthy=1,
        backend_status="unavailable", cooldown_gate_passed=True) is True
    assert _has_verified_executor(
        "ok", "2.0.0", credential_id=9, installed=True, healthy=1,
        backend_status="unavailable", cooldown_gate_passed=False) is False
    assert _has_verified_executor(
        "ok", "2.0.0", credential_id=9, installed=True, healthy=1,
        backend_status="degraded", cooldown_gate_passed=True) is True
