import asyncio
import os
import sys
import threading
import time

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import skill_materialize as sm


def _mk_skill(skill_dir: str, name: str) -> str:
    d = os.path.join(skill_dir, name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(f"# {name}\n")
    return d


def _delayed_write(skill_dir: str, name: str, delay: float) -> threading.Thread:
    def _w():
        d = os.path.join(skill_dir, name)
        os.makedirs(d, exist_ok=True)
        time.sleep(delay)
        with open(os.path.join(d, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(f"# {name}\n")

    t = threading.Thread(target=_w, daemon=True)
    t.start()
    return t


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


def _run_gate(task: dict, skill_dir: str):
    from src.domains.runtime.engine.agent import _skill_consistency_gate
    client, res = _FakeClient(), _FakeRes()
    err = asyncio.run(
        _skill_consistency_gate(client, task.get("id", "t-6862"), task, skill_dir, res))
    return err, client, res


def _direct_materialize(tmp_path, skill_name: str) -> dict:
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 0, "_skill_path": ""}
    _materialize_direct_workdir(str(tmp_path), "gitcode:acme/repo", "qa",
                                skill_name, evt, "", "prompt")
    return evt



def test_worker_gate_passes_when_skill_lands_late(tmp_path):
    skill_dir = str(tmp_path / ".skills")
    _mk_skill(skill_dir, "casegen-prep")
    _delayed_write(skill_dir, "caserun-prep", 1.2)
    task = {"id": "t-6862-w", "skill": "caserun-prep"}
    err, client, res = _run_gate(task, skill_dir)
    assert err is None, f"timing race must not refuse execution: {err}"
    assert res.disposed is False
    last = client.reported[-1][1][0]["data"]
    assert last["skill_source"]["source"] == "materialized"
    assert last["skill_source"]["ok"] is True
    assert "retries" in last["skill_source"]["reason"]


def test_direct_materialize_passes_when_skill_lands_late(tmp_path, monkeypatch):
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    monkeypatch.setattr("src.domains.mgmt.public.resolve_official_checker_skill",
                        lambda at: None)
    skill_dir = tmp_path / ".skills"
    _mk_skill(str(skill_dir), "casegen-prep")
    _delayed_write(str(skill_dir), "caserun-prep", 1.2)
    evt = _direct_materialize(tmp_path, "caserun-prep")
    sv = evt.get(sm.SKILL_CONSISTENCY_KEY) or {}
    assert sv.get("ok") is True, f"timing race must not refuse execution: {sv}"
    assert sv.get("source") == "materialized"
    assert int(sv.get("retries") or 0) >= 1



def test_worker_gate_refuses_past_budget_with_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "0.4")
    monkeypatch.setenv(sm.VERIFY_BACKOFF_ENV, "0.1")
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    skill_dir = str(tmp_path / ".skills")
    _mk_skill(skill_dir, "casegen-prep")
    task = {"id": "t-6862-w2", "skill": "caserun-prep"}
    err, client, res = _run_gate(task, skill_dir)
    assert err is not None and err["_error"].startswith("[skill_mismatch]")
    assert res.disposed is True
    body = err["_error"]
    assert f"expected_dir={os.path.join(skill_dir, 'caserun-prep')}" in body
    assert "actual_contents=[casegen-prep]" in body
    assert "category=materialized_elsewhere" in body
    assert "checked_at=" in body


def test_direct_materialize_refusal_carries_timing_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "0.2")
    monkeypatch.setenv(sm.VERIFY_BACKOFF_ENV, "0.05")
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    monkeypatch.setattr("src.domains.mgmt.public.resolve_official_checker_skill",
                        lambda at: None)
    skill_dir = tmp_path / ".skills"
    _mk_skill(str(skill_dir), "casegen-prep")
    evt = _direct_materialize(tmp_path, "caserun-prep")
    sv = evt.get(sm.SKILL_CONSISTENCY_KEY) or {}
    assert sv.get("ok") is False
    assert sv.get("source") == "local_cache"
    assert sv.get("category") == "materialized_elsewhere"
    assert sv.get("expected_dir") == os.path.abspath(
        os.path.join(str(skill_dir), "caserun-prep"))
    body = sm.skill_mismatch_error(sv)
    assert "expected_dir=" in body and "actual_contents=[casegen-prep]" in body
    assert "checked_at=" in body



def test_wait_budget_zero_keeps_single_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "0")
    monkeypatch.setenv(sm.VERIFY_BACKOFF_ENV, "0.05")
    skill_dir = str(tmp_path / ".skills")
    _mk_skill(skill_dir, "casegen-prep")
    _delayed_write(skill_dir, "caserun-prep", 0.5)
    _t0 = time.monotonic()
    sv = sm.verify_skill_execution_consistency("caserun-prep", skill_dir)
    _elapsed = time.monotonic() - _t0
    assert sv["ok"] is False
    assert sv["retries"] == 0
    assert _elapsed < 0.4, f"budget=0 must not wait (waited {_elapsed:.2f}s)"


def test_wait_env_knobs_are_bounded(monkeypatch):
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "999")
    assert sm.verify_wait_budget() == sm._VERIFY_WAIT_MAX
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "-5")
    assert sm.verify_wait_budget() == 0.0
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "not-a-number")
    assert sm.verify_wait_budget() == sm._VERIFY_WAIT_DEFAULT
    monkeypatch.setenv(sm.VERIFY_BACKOFF_ENV, "nan")
    assert sm.verify_backoff_interval() == sm._VERIFY_BACKOFF_DEFAULT



def test_worker_gate_wait_runs_off_event_loop(tmp_path, monkeypatch):
    from src.domains.runtime.engine.agent import _skill_consistency_gate

    skill_dir = str(tmp_path / ".skills")

    def _slow_verify(*_a, **_kw):
        time.sleep(0.3)
        return {"ok": True, "bound": "caserun-prep", "actual": "caserun-prep",
                "source": "bound", "reason": "stubbed slow verify",
                "retries": 0, "waited_sec": 0.3}

    monkeypatch.setattr(sm, "verify_skill_execution_consistency", _slow_verify)

    ticks = [0]

    async def _run():
        _stop = asyncio.Event()

        async def _ticker():
            while not _stop.is_set():
                ticks[0] += 1
                await asyncio.sleep(0.01)

        _t = asyncio.create_task(_ticker())
        try:
            err = await _skill_consistency_gate(
                _FakeClient(), "t-6862-loop",
                {"id": "t-6862-loop", "skill": "caserun-prep"}, skill_dir, _FakeRes())
        finally:
            _stop.set()
            await _t
        return err

    assert asyncio.run(_run()) is None
    assert ticks[0] >= 5, f"event loop blocked during bounded wait (ticks={ticks[0]})"


def test_mismatch_error_is_pure_and_only_wait_expiry_counts(tmp_path):
    import time as _time
    from prometheus_client import CollectorRegistry
    from src.kernel import batch_fault_metrics as bfm
    import src.domains.runtime.engine.skill_materialize as sm

    saved, bfm._FAULT = bfm._FAULT, None
    try:
        reg = CollectorRegistry()
        bfm.install(reg)
        c = bfm._FAULT.labels(kind="skill_materialize_timeout", detail="wait_budget_expired")
        b0 = c._value.get()
        for cat in ("materializing", "materialized_elsewhere", "not_materialized"):
            body = sm.skill_mismatch_error({"reason": "r", "category": cat})
            assert body.startswith("[skill_mismatch]")
        assert c._value.get() - b0 == 0
        out = sm._wait_for_bound_skill(str(tmp_path), "no_such_skill", budget=0.05)
        assert out["found"] is False and out["attempts"] >= 1
        assert c._value.get() - b0 == 1
    finally:
        bfm._FAULT = saved
