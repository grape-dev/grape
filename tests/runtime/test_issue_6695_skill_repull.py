import asyncio
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

from src.domains.runtime.engine import skill_materialize as sm


def _mk_skill(skill_dir: str, name: str) -> str:
    d = os.path.join(skill_dir, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(f"# {name}\n")
    with open(os.path.join(d, "references.md"), "w", encoding="utf-8") as f:
        f.write("refs\n")
    return d


class _FakeClient:
    def __init__(self):
        self.reported = []

    async def report_messages(self, tid, msgs):
        self.reported.append((tid, msgs))
        return {"status": "ok"}


class _FakeRes:
    def __init__(self):
        self.disposed = False

    def dispose(self):
        self.disposed = True


@pytest.fixture(autouse=True)
def _fresh_repull_window():
    sm.reset_skill_repull_window()
    os.environ.pop(sm.REPULL_MAX_ENV, None)
    os.environ.pop(sm.REPULL_WINDOW_ENV, None)
    yield
    sm.reset_skill_repull_window()
    os.environ.pop(sm.REPULL_MAX_ENV, None)
    os.environ.pop(sm.REPULL_WINDOW_ENV, None)


def _run_gate(task, skill_dir):
    from src.domains.runtime.engine.agent import _skill_consistency_gate
    client = _FakeClient()
    res = _FakeRes()
    err = asyncio.run(
        _skill_consistency_gate(client, task.get("id", "t-6695"), task, skill_dir, res))
    return err, client, res


def test_gate_repulls_bound_skill_from_registry(tmp_path):
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    _mk_skill(skill_dir, "casegen-prep")
    registry = _mk_skill(str(tmp_path / "registry"), "registry-only-skill")
    task = {"id": "t-6695-heal", "skill": "registry-only-skill",
            "skill_id": 42, "skill_scope": "repo", "skill_path": registry}
    err, client, res = _run_gate(task, skill_dir)
    assert err is None
    assert res.disposed is False
    assert os.path.isfile(os.path.join(
        sm.resolve_materialized_dir(skill_dir, "registry-only-skill", "repo"),
        "SKILL.md"))


def test_repull_failure_is_retryable_dispatch_error(tmp_path):
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    _mk_skill(skill_dir, "casegen-prep")
    task = {"id": "t-6695-retry", "skill": "registry-only-skill",
            "skill_id": 42, "skill_scope": "repo"}
    err, _client, res = _run_gate(task, skill_dir)
    assert err is not None
    assert res.disposed is True
    assert sm.SKILL_REPULL_CAUSE in err["_error"]

    from src.domains.runtime.engine.transient_retry import (
        SKILL_MATERIALIZE, classify_stream_failure)
    cls = classify_stream_failure(1, err["_error"], False)
    assert cls["error_class"] == SKILL_MATERIALIZE
    assert cls["transient"] is True
    assert cls["category"] == "skill_materialize"


def test_binding_without_registry_record_stays_fail_closed(tmp_path):
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    _mk_skill(skill_dir, "casegen-prep")
    task = {"id": "t-6695-invalid", "skill": "ghost-skill"}
    err, _client, res = _run_gate(task, skill_dir)
    assert err is not None
    assert res.disposed is True
    assert sm.SKILL_REPULL_CAUSE not in err["_error"]

    from src.domains.runtime.engine.transient_retry import SKILL_MATERIALIZE, classify_stream_failure
    cls = classify_stream_failure(1, err["_error"], False)
    assert cls["error_class"] != SKILL_MATERIALIZE
    assert cls["transient"] is False


def test_repull_is_rate_limited(tmp_path):
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    os.environ[sm.REPULL_MAX_ENV] = "1"
    calls = []

    def _fetch():
        calls.append(1)
        return None

    first = sm.repull_registered_skill(skill_dir, "registry-only-skill",
                                       skill_id=42, fetch_zip=_fetch, stage="test")
    second = sm.repull_registered_skill(skill_dir, "registry-only-skill",
                                        skill_id=42, fetch_zip=_fetch, stage="test")
    assert first["status"] == "failed"
    assert first["cause"] == sm.SKILL_REPULL_CAUSE
    assert second["status"] == "skipped"
    assert second["rate_limited"] is True
    assert len(calls) == 1


def test_repull_env_out_of_range_falls_back_to_default(monkeypatch):
    monkeypatch.setenv(sm.REPULL_MAX_ENV, "0")
    monkeypatch.setenv(sm.REPULL_WINDOW_ENV, "-5")
    assert sm._repull_int_env(sm.REPULL_MAX_ENV, sm._REPULL_MAX_DEFAULT) == sm._REPULL_MAX_DEFAULT
    assert sm._repull_int_env(sm.REPULL_WINDOW_ENV, sm._REPULL_WINDOW_DEFAULT) == sm._REPULL_WINDOW_DEFAULT

    monkeypatch.setenv(sm.REPULL_MAX_ENV, "not-a-number")
    assert sm._repull_int_env(sm.REPULL_MAX_ENV, sm._REPULL_MAX_DEFAULT) == sm._REPULL_MAX_DEFAULT

    monkeypatch.setenv(sm.REPULL_WINDOW_ENV, " 60 ")
    assert sm._repull_int_env(sm.REPULL_WINDOW_ENV, sm._REPULL_WINDOW_DEFAULT) == 60


def test_successful_repull_carries_no_dispatch_cause(tmp_path):
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    registry = _mk_skill(str(tmp_path / "registry"), "registry-only-skill")
    out = sm.repull_registered_skill(skill_dir, "registry-only-skill", skill_id=42,
                                     source_dir=registry, stage="test")
    assert out["status"] == "ok"
    assert out["cause"] == ""


def test_direct_repull_uses_obs_key_as_registry_evidence(tmp_path, monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline as ep
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    fetched = []

    def _fake_zip(key, task_id=""):
        fetched.append(key)
        return None

    monkeypatch.setattr("src.domains.runtime.storage.get_skill_zip_bytes", _fake_zip)
    out = ep._direct_repull_skill(
        skill_dir=skill_dir, skill_name="obs-only-skill",
        evidence={"obs_key": "skill/obs/only.zip"}, materialize_result={})
    assert fetched == ["skill/obs/only.zip"]
    assert out["status"] == "failed"
    assert out["cause"] == sm.SKILL_REPULL_CAUSE


def test_repull_trail_reaches_convergence_comment(tmp_path):
    from src.domains.runtime.engine.skill_mismatch_converge import build_comment
    status = {"status": "failed", "degrade": False, "degrade_reason": ""}
    body = build_comment("grape-dev/grape", 6695, 12, "skill not materialized",
                         {"bound": "registry-only-skill", "actual": "casegen-prep"},
                         status, "coding",
                         trail={"attempts": 3, "max": 3, "exhausted": True,
                                "error_class": sm.SKILL_REPULL_CAUSE})
    assert "重派轨迹" in body
    assert "3/3 次" in body
    assert "重派预算已耗尽" in body


def test_retry_trail_exhausted_derives_from_shared_code_set():
    from src.domains.runtime.engine.transient_retry import (
        EXHAUSTED_ERROR_CODES, resolve_failure_retry_record)
    for code in EXHAUSTED_ERROR_CODES:
        rec = resolve_failure_retry_record([{
            "error_code": code, "error_class": sm.SKILL_REPULL_CAUSE,
            "attempts": 3, "max": 3}])
        assert rec["exhausted"] is True
    rec = resolve_failure_retry_record([{
        "error_code": "TRANSIENT_RETRY", "error_class": sm.SKILL_REPULL_CAUSE,
        "attempts": 1, "max": 3}])
    assert rec["exhausted"] is False


def test_autopilot_gate_requeues_retryable_cause(monkeypatch):
    from src.domains.runtime.engine import scheduler, transient_retry
    requeued, finalized = [], []
    monkeypatch.setattr(transient_retry, "retry_transient_task",
                        lambda tid, code, err: requeued.append(tid) or True)
    monkeypatch.setattr(scheduler, "_finalize_autopilot_task",
                        lambda *a, **k: finalized.append(a))
    sv = {"ok": False, "cause": sm.SKILL_REPULL_CAUSE,
          "bound": "registry-only-skill", "actual": "casegen-prep",
          "reason": "skill not materialized"}
    assert scheduler._refuse_autopilot_skill_consistency(7, "t-autopilot", sv) == "requeued"
    assert requeued == ["t-autopilot"]
    assert finalized == []


def test_autopilot_gate_binding_invalid_stays_failed(monkeypatch):
    from src.domains.runtime.engine import scheduler, transient_retry
    requeued, finalized = [], []
    monkeypatch.setattr(transient_retry, "retry_transient_task",
                        lambda tid, code, err: requeued.append(tid) or True)
    monkeypatch.setattr(scheduler, "_finalize_autopilot_task",
                        lambda *a, **k: finalized.append(a))
    sv = {"ok": False, "cause": "", "bound": "ghost-skill",
          "reason": "skill not materialized"}
    assert scheduler._refuse_autopilot_skill_consistency(8, "t-autopilot-bad", sv) == "failed"
    assert requeued == []
    assert finalized
