# -*- coding: utf-8 -*-
"""Issue #6695：绑定技能未物化 → 按注册源重拉自愈 + 失败归类。

根因：绑定的技能只在注册源里（repo/user scope），工位本地没有它的快照；执行前
一致性门禁于是判「绑定未物化」并 fail-closed，而失败归类把它当任务内容错误落
终态——重派到另一个引擎/worker 就好的问题被反复判死。

覆盖：
  1. 门禁按注册源重拉后放行（不再拒执行）；
  2. 重拉未落地 → 拒执行文案带可重试原因码，失败归类为可重派；
  3. 注册源没有该技能（绑定非法）→ 不带原因码，保持 #887 拒执行终态；
  4. 重拉限速：窗口内超限即跳过，不再读注册源。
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
    # 重拉前的判定已上报（ok=False），重拉后必须补一份复检结论
    assert client.reported[0][1][0]["data"]["skill_source"]["ok"] is False
    assert client.reported[-1][1][0]["data"]["skill_source"]["ok"] is True


def test_repull_failure_is_retryable_dispatch_error(tmp_path):
    # 注册源有它（skill_id）+ 本轮没有取包通道 → 重拉未落地，但归类为可重派
    skill_dir = str(tmp_path / ".skills")
    os.makedirs(skill_dir, exist_ok=True)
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