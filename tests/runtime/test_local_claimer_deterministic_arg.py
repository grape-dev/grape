"""Regression guard: local_claimer deterministic claim must pass keyword arg.

2026-11-25 实证（a local verification host 本机 codearts-acp id=39 派单实证发现）：service.claim
签名在 Issue #520 插入 expected_task_id / expected_event_seq 位置参数后，
local_claimer._claim_deterministic_locally 里的 `claim(rid, True)` 的 True
错位传给 expected_task_id → claim 走 bound 分支 `WHERE id=True AND event_seq=NULL`
恒空 → 本机直连引擎绑定的 queued 任务确定性认领全链失效（任务 queued 到
Issue #253 判死无人执行）。修复 = keyword 传参 `claim(rid, deterministic_only=True)`。

守卫口径（双层，防回归）：
1. 源级：local_claimer.py 不得再出现对 service.claim 的位置布尔调用
   （`claim, rid, True` / `claim(rid, True)`）——inspect.getsource 断言，
   仓内源级守卫惯例（同 test_d37 脱敏守卫手法）。
2. 行为级：monkeypatch service.claim，断言 _claim_deterministic_locally 调用
   收到的 deterministic_only=True（而非 expected_task_id=True）。
"""
import asyncio
import inspect

from src.domains.runtime.engine import local_claimer
from src.domains.runtime.engine.local_claimer import _claim_deterministic_locally


def test_source_no_positional_bool_claim_call():
    """源级守卫：deterministic claim 只允许 keyword 传参。"""
    src = inspect.getsource(local_claimer)
    assert "claim, rid, True" not in src, (
        "local_claimer 对 service.claim 的确定性认领不得用位置布尔调用——"
        "claim(rid, True) 的 True 会错位传给 expected_task_id（#520 插参回归），"
        "必须 claim(rid, deterministic_only=True)"
    )
    assert "claim(rid, True)" not in src


def test_deterministic_claim_passes_keyword(monkeypatch):
    """行为级守卫：claim 收到 deterministic_only=True，不被错位成 expected_task_id。"""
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
    # local_claimer 函数体内 `from ...service import claim` 是局部 import，
    # monkeypatch service 模块属性即可生效。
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
