# -*- coding: utf-8 -*-
"""Issue #6695：绑定技能未物化 → 按注册源重拉自愈 + 失败归类。

根因：绑定的技能只在注册源里（repo/user scope），工位本地没有它的快照；执行前
一致性门禁于是判「绑定未物化」并 fail-closed，而失败归类把它当任务内容错误落
终态——重派到另一个引擎/worker 就好的问题被反复判死。

覆盖：
  1. 门禁按注册源重拉后放行（不再拒执行）；
  2. 重拉未落地 → 拒执行文案带可重试原因码，失败归类为可重派；
  3. 注册源没有该技能（绑定非法）→ 不带原因码，保持 #887 拒执行终态；
  4. 重拉限速：窗口内超限即跳过，不再读注册源；
  5. direct 侧存量行（skill_id=0，仅带 OBS 键）取包失败同样落可重派，且一次重拉
     只取一次包；
  6. 重拉落地后不留可重派原因码；
  7. 重派轨迹（次数/预算耗尽）进入收敛评论。
"""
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
    # 工位为空 + 绑定技能只在注册目录里 → 重拉落地，门禁放行（不再判 mismatch）
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    _mk_skill(skill_dir, "casegen-prep")  # 本地残留的异名缓存不得冒充绑定
    registry = _mk_skill(str(tmp_path / "registry"), "registry-only-skill")
    task = {"id": "t-6695-heal", "skill": "registry-only-skill",
            "skill_id": 42, "skill_scope": "repo", "skill_path": registry}
    err, client, res = _run_gate(task, skill_dir)
    assert err is None
    assert res.disposed is False
    assert os.path.isfile(os.path.join(skill_dir, "registry-only-skill", "SKILL.md"))


def test_repull_failure_is_retryable_dispatch_error(tmp_path):
    # 本地缓存持有异名技能 → 门禁判 ok=False（缓存不得覆盖绑定），此时才进拒执行分支
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    _mk_skill(skill_dir, "casegen-prep")
    # 注册源有它（skill_id）+ 本轮没有取包通道 → 重拉未落地，但归类为可重派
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
    # 注册源里根本没有这个名字 → 不带码，#887 拒执行终态语义不变（不重试）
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
    # 注册源是共享读资源：窗口内超限即跳过，不再发起取包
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
    # 登记口径是「缺省/非法/<1 回落默认值」：0 与负数不得夹到 1，否则运维按
    # 文档设 0 会拿到 1s 窗口/1 次额度，限速静默退化且看不出是配置错。
    monkeypatch.setenv(sm.REPULL_MAX_ENV, "0")
    monkeypatch.setenv(sm.REPULL_WINDOW_ENV, "-5")
    assert sm._repull_int_env(sm.REPULL_MAX_ENV, sm._REPULL_MAX_DEFAULT) == sm._REPULL_MAX_DEFAULT
    assert sm._repull_int_env(sm.REPULL_WINDOW_ENV, sm._REPULL_WINDOW_DEFAULT) == sm._REPULL_WINDOW_DEFAULT

    monkeypatch.setenv(sm.REPULL_MAX_ENV, "not-a-number")
    assert sm._repull_int_env(sm.REPULL_MAX_ENV, sm._REPULL_MAX_DEFAULT) == sm._REPULL_MAX_DEFAULT

    monkeypatch.setenv(sm.REPULL_WINDOW_ENV, " 60 ")
    assert sm._repull_int_env(sm.REPULL_WINDOW_ENV, sm._REPULL_WINDOW_DEFAULT) == 60


def test_successful_repull_carries_no_dispatch_cause(tmp_path):
    # 落了地就不该留可重派原因码：否则复检若仍不通过，会被当瞬时错误反复重派
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
    registry = _mk_skill(str(tmp_path / "registry"), "registry-only-skill")
    out = sm.repull_registered_skill(skill_dir, "registry-only-skill", skill_id=42,
                                     source_dir=registry, stage="test")
    assert out["status"] == "ok"
    assert out["cause"] == ""


def test_direct_repull_uses_obs_key_as_registry_evidence(tmp_path, monkeypatch):
    # direct 侧存量行（skill_id=0，只带 _skill_obs_key）：OBS 键即注册源证据。
    # 本次代拉失败属瞬时取包失败，必须落可重派，而不是 binding_invalid 判死；
    # 一次重拉只取一次包（重拉本身就是这次取包的唯一重试）。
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
    # 重派轨迹必须出现在收敛文案里：只写「一次失败」时，下游会把同一个注册源/
    # 取包问题重复派发，看不到预算已耗尽。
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
    # 预算耗尽码集只有一个定义源：新增/改名耗尽码时，摘要判定与收敛文案必须同变。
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
    # autopilot 直发终态面同样消费 cause：可重派故障回队，不落 failed。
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
    # 绑定非法（无原因码）→ 保持 #887 拒执行终态，不重派。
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
