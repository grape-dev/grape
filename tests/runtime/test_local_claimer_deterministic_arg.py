import asyncio
import inspect

from src.domains.runtime.engine import local_claimer
from src.domains.runtime.engine.local_claimer import _claim_deterministic_locally


def test_source_no_positional_bool_claim_call():
    src = inspect.getsource(local_claimer)
    assert "claim, rid, True" not in src, (
        "local_claimer 对 service.claim 的确定性认领不得用位置布尔调用——"
        "claim(rid, True) 的 True 会错位传给 expected_task_id（#520 插参回归），"
        "必须 claim(rid, deterministic_only=True)"
    )
    assert "claim(rid, True)" not in src


def test_deterministic_claim_passes_keyword(monkeypatch):
    calls = []

    def _fake_claim(runtime_id, expected_task_id=None, expected_event_seq=None,
                    deterministic_only=False):
        calls.append({
            "runtime_id": runtime_id,
            "expected_task_id": expected_task_id,
            "expected_event_seq": expected_event_seq,
            "deterministic_only": deterministic_only,
        })
        return {"id": "t_pos_guard", "runtime_id": runtime_id}

    import src.domains.runtime.engine.service as svc_mod
    monkeypatch.setattr(svc_mod, "claim", _fake_claim, raising=False)
    got = asyncio.run(_claim_deterministic_locally(39))
    assert got and got.get("id") == "t_pos_guard"
    assert calls, "claim 未被调用"
    assert calls[0]["deterministic_only"] is True, (
        f"deterministic_only 未以 keyword=True 传入: {calls[0]}"
    )
    assert calls[0]["expected_task_id"] is None, (
        f"expected_task_id 被错位赋值: {calls[0]}"
    )
    assert calls[0]["runtime_id"] == 39
