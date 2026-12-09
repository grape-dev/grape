# -*- coding: utf-8 -*-
"""Issue #6209：任务物化技能快照与任务书仓内基线版本一致性校验。

覆盖：
  1. resolve_taskbook_skill_baseline：任务书目标仓/分支内基线解析（命中/缺失）；
  2. build_taskbook_version_check：一致 / 版本分叉 / 不可用（不阻断）；
  3. verify_skill_execution_consistency：分叉经门禁 fail-closed，对齐不阻断；
  4. materialize_skill_with_fallback：物化结果不携带 taskbook（比对在调用点完成）；
  5. direct / worker 调用点集成（taskbook 结论透传门禁）；
  6. dispatch_decision 派发单结构化明细（payload_dispatch_guard 既有放行契约不变）。
"""
import asyncio
import json
import os

from src.domains.runtime.engine import skill_materialize as sm
from src.domains.runtime.engine import dispatch_decision as dd
from src.domains.runtime.engine import payload_dispatch_guard as pg


SKILL_V150 = """---
name: analysis-coding-score
version: 1.5.0
---
# analysis-coding-score
See references/runbook.md
"""
SKILL_V140 = SKILL_V150.replace("1.5.0", "1.4.0")


def _write_skill(root, name, files):
    d = os.path.join(root, name)
    os.makedirs(d, exist_ok=True)
    for rel, content in files.items():
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
    return d


# ── 1. 任务书仓内基线解析 ────────────────────────────────────────

def test_resolve_taskbook_baseline_hits_repo_path():
    calls = []

    def fetch(repo, path, ref):
        calls.append((repo, path, ref))
        if path == ".grape/skills/coding/analysis-coding-score/SKILL.md":
            return SKILL_V140
        return ""

    base = sm.resolve_taskbook_skill_baseline(
        "analysis-coding-score", repo_key="gitcode:acme/vod-repo",
        branch="wanglei-vod-1", agent_type="coding", fetch_file=fetch)
    assert base["available"] is True
    assert base["source"] == sm.TASKBOOK_BASELINE_SOURCE
    assert base["repo_key"] == "gitcode:acme/vod-repo"
    assert base["branch"] == "wanglei-vod-1"
    assert base["version"] == "1.4.0"
    assert base["path"].endswith("analysis-coding-score/SKILL.md")
    # 优先按 agent_type 分层路径
    assert calls[0][1] == ".grape/skills/coding/analysis-coding-score/SKILL.md"


def test_resolve_taskbook_baseline_missing_is_unavailable():
    base = sm.resolve_taskbook_skill_baseline(
        "analysis-coding-score", repo_key="gitcode:acme/vod-repo",
        branch="wanglei-vod-1",
        fetch_file=lambda repo, path, ref: "")
    assert base["available"] is False
    assert base["reason"].startswith("taskbook_baseline_not_found")
    # 无仓 → 不可用
    assert sm.resolve_taskbook_skill_baseline(
        "x", repo_key="", fetch_file=lambda *a: SKILL_V140)["available"] is False


# ── 2. 版本比对 ─────────────────────────────────────────────────

def _baseline(version="1.4.0", available=True):
    return {"available": available, "source": sm.TASKBOOK_BASELINE_SOURCE,
            "repo_key": "gitcode:acme/vod-repo", "branch": "wanglei-vod-1",
            "path": ".grape/skills/coding/analysis-coding-score/SKILL.md",
            "version": version, "reason": "taskbook_baseline_resolved"}


def test_version_check_fork(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    check = sm.build_taskbook_version_check(root, "analysis-coding-score", _baseline())
    assert check["fork"] is True
    assert check["kind"] == "version_fork"
    assert check["package"] == "1.5.0" and check["baseline"] == "1.4.0"
    # 两处版本与来源都要点名
    assert "1.5.0" in check["reason"] and "1.4.0" in check["reason"]
    assert "taskbook_repo" in check["reason"]
    assert "gitcode:acme/vod-repo@wanglei-vod-1" in check["reason"]


def test_version_check_aligned(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    check = sm.build_taskbook_version_check(
        root, "analysis-coding-score", _baseline("1.5.0"))
    assert check["fork"] is False and check["kind"] == "aligned"


def test_version_check_content_fork_same_version(tmp_path):
    # 版本相同但内容摘要不同 → 第二重比对拦为 content_fork（review [低]）
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    base = _baseline("1.5.0")
    base["content"] = SKILL_V150 + "\n# local repo divergence\n"
    check = sm.build_taskbook_version_check(root, "analysis-coding-score", base)
    assert check["fork"] is True and check["kind"] == "content_fork"
    assert check["package_digest"] and check["baseline_digest"]
    assert check["package_digest"] != check["baseline_digest"]


def test_version_check_content_same_aligned(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    base = _baseline("1.5.0")
    base["content"] = SKILL_V150
    check = sm.build_taskbook_version_check(root, "analysis-coding-score", base)
    assert check["fork"] is False and check["kind"] == "aligned"


def test_version_check_trailing_blank_lines_aligned(tmp_path):
    # AC2 零副作用：同一内容仅尾随空行/最终换行差异 → 不得判 content_fork
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    base = _baseline("1.5.0")
    base["content"] = SKILL_V150 + "\n\n\n   \n"
    check = sm.build_taskbook_version_check(root, "analysis-coding-score", base)
    assert check["fork"] is False and check["kind"] == "aligned"
    assert check["package_digest"] == check["baseline_digest"]


def test_version_check_unavailable_not_block(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    check = sm.build_taskbook_version_check(
        root, "analysis-coding-score", {"available": False, "version": "unknown"})
    assert check["fork"] is False
    assert check["kind"] == "baseline_unavailable"


# ── 3. 门禁 fail-closed ─────────────────────────────────────────

def test_gate_blocks_on_fork(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    fork = sm.build_taskbook_version_check(root, "analysis-coding-score", _baseline())
    v = sm.verify_skill_execution_consistency(
        "analysis-coding-score", root, taskbook_check=fork)
    assert v["ok"] is False
    assert v["source"] == "taskbook_version_fork"
    assert v["taskbook"]["fork"] is True
    err = sm.skill_mismatch_error(v)
    assert err.startswith("[skill_mismatch]")
    assert "1.5.0" in err and "1.4.0" in err


def test_gate_aligned_not_block(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    ok = sm.build_taskbook_version_check(
        root, "analysis-coding-score", _baseline("1.5.0"))
    v = sm.verify_skill_execution_consistency(
        "analysis-coding-score", root, taskbook_check=ok)
    assert v["ok"] is True and v["source"] == "bound"
    assert v["taskbook"]["kind"] == "aligned"


# ── 4. 物化结果不携带 taskbook（比对在调用点） ──────────────────

def test_materialize_result_does_not_carry_taskbook(tmp_path):
    src = _write_skill(str(tmp_path / "src"), "analysis-coding-score",
                       {"SKILL.md": SKILL_V150,
                        "references/runbook.md": "# runbook"})
    res = sm.materialize_skill_with_fallback(
        str(tmp_path / ".skills"), "analysis-coding-score",
        lambda: ("dir", src), scope="repo")
    assert res["status"] == "ok"
    # 物化本身不再耦合 taskbook 比对（比对由调用点经 evaluate_taskbook_version 完成）
    assert "taskbook" not in res


def test_evaluate_taskbook_version_forks(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    base, check = sm.evaluate_taskbook_version(
        root, "analysis-coding-score", repo_key="gitcode:acme/vod-repo",
        branch="wanglei-vod-1", fetch_file=lambda *a: SKILL_V140)
    assert base["available"] is True
    assert check["fork"] is True and check["kind"] == "version_fork"


def test_evaluate_taskbook_version_aligned(tmp_path):
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    base, check = sm.evaluate_taskbook_version(
        root, "analysis-coding-score", repo_key="gitcode:acme/vod-repo",
        branch="wanglei-vod-1", fetch_file=lambda *a: SKILL_V150)
    assert check["fork"] is False and check["kind"] == "aligned"


# ── 5. 调用点集成 ──────────────────────────────────────────────

def test_direct_materialize_blocks_on_taskbook_fork(tmp_path, monkeypatch):
    skill_src = _write_skill(str(tmp_path / "src"), "analysis-coding-score",
                             {"SKILL.md": SKILL_V150,
                              "references/runbook.md": "# runbook"})
    import src.domains.mgmt.public as mp

    monkeypatch.setattr(mp, "get_skill_by_id", lambda sid: {
        "id": sid, "skill_name": "analysis-coding-score", "scope": "repo",
        "owner_id": "gitcode:acme/vod-repo", "skill_path": "analysis-coding-score",
        "file_path": ""})
    monkeypatch.setattr(mp, "get_skill_path",
                        lambda sid: os.path.join(skill_src, "SKILL.md"))
    monkeypatch.setattr(
        sm, "resolve_taskbook_skill_baseline",
        lambda *a, **k: _baseline("1.4.0"))
    from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir
    evt = {"_skill_id": 42, "_skill_path": "",
           "_target_repo": "gitcode:acme/vod-repo",
           "_target_repo_branch": "wanglei-vod-1"}
    _materialize_direct_workdir(str(tmp_path), "gitcode:acme/vod-repo", "coding",
                                "analysis-coding-score", evt, "",
                                "{{SKILL_DIR}}/analysis-coding-score/SKILL.md")
    mat = evt.get("_skill_materialize") or {}
    assert mat["taskbook"]["fork"] is True
    sv = evt.get(sm.SKILL_CONSISTENCY_KEY) or {}
    assert sv["ok"] is False and sv["source"] == "taskbook_version_fork"
    assert evt.get("_skill_version_fork", {}).get("fork") is True


def test_worker_materialize_records_taskbook_fork(tmp_path, monkeypatch):
    import src.domains.mgmt.public as mp
    import src.domains.runtime.engine.agent as ra

    monkeypatch.setattr(mp, "get_skill_by_id", lambda sid: {
        "id": sid, "scope": "repo", "owner_id": "gitcode:acme/vod-repo",
        "skill_path": "analysis-coding-score"})
    monkeypatch.setattr(
        sm, "resolve_taskbook_skill_baseline",
        lambda *a, **k: _baseline("1.4.0"))
    task = {"id": "t-6209", "cwd": str(tmp_path),
            "skill": "analysis-coding-score", "skill_id": 42,
            "agent_type": "coding",
            "skill_files": json.dumps({
                "analysis-coding-score": {
                    "SKILL.md": SKILL_V150,
                    "references/runbook.md": "# runbook"}})}
    env = {"GRAPE_TARGET_REPO": "gitcode:acme/vod-repo",
           "GRAPE_TARGET_REPO_BRANCH": "wanglei-vod-1"}
    ra._materialize_worker_skill(task, env, "p", str(tmp_path / ".skills"))
    meta = task.get("_skill_materialize_meta") or {}
    assert meta["taskbook"]["fork"] is True
    assert meta["version_ok"] is False


def test_worker_uses_payload_scope_when_db_unavailable(tmp_path, monkeypatch):
    """Issue #6209 review：worker 无库 get_skill_by_id 抛错时，任务载荷携带的
    skill_scope=repo 仍应启用任务书比对，不得 fail-open 跳过。"""
    import src.domains.mgmt.public as mp
    import src.domains.runtime.engine.agent as ra

    def _raise(sid):
        raise RuntimeError("worker db unavailable")

    monkeypatch.setattr(mp, "get_skill_by_id", _raise)
    monkeypatch.setattr(
        sm, "resolve_taskbook_skill_baseline",
        lambda *a, **k: _baseline("1.4.0"))
    task = {"id": "t-6209-nodb", "cwd": str(tmp_path),
            "skill": "analysis-coding-score", "skill_id": 42,
            "agent_type": "coding", "skill_scope": "repo",
            "skill_owner": "gitcode:acme/vod-repo",
            "skill_path": "analysis-coding-score",
            "skill_files": json.dumps({
                "analysis-coding-score": {
                    "SKILL.md": SKILL_V150,
                    "references/runbook.md": "# runbook"}})}
    env = {"GRAPE_TARGET_REPO": "gitcode:acme/vod-repo",
           "GRAPE_TARGET_REPO_BRANCH": "wanglei-vod-1"}
    ra._materialize_worker_skill(task, env, "p", str(tmp_path / ".skills"))
    meta = task.get("_skill_materialize_meta") or {}
    assert meta["taskbook"]["fork"] is True
    assert meta["version_ok"] is False


def test_worker_gate_blocks_with_taskbook_fork(tmp_path, monkeypatch):
    import src.domains.runtime.engine.agent as ra
    root = str(tmp_path / ".skills")
    _write_skill(root, "analysis-coding-score", {"SKILL.md": SKILL_V150})
    fork = sm.build_taskbook_version_check(root, "analysis-coding-score", _baseline())

    class _Res:
        def dispose(self):
            pass

    class _Client:
        async def report_messages(self, tid, msgs):
            pass

    task = {"skill": "analysis-coding-score",
            "_skill_materialize_meta": {"taskbook": fork}}
    out = asyncio.run(ra._skill_consistency_gate(
        _Client(), "t-6209-gate", task, root, _Res(), env={}, engine_name=""))
    assert out and out.get("_started") is False
    assert out["_error"].startswith("[skill_mismatch]")


def test_worker_gate_fork_not_selfhealed_by_official(tmp_path, monkeypatch):
    """Issue #6209 review AC1：仓内技能与官方同名（resolve_official_skill_path 命中）
    时，分叉不得经官方源自愈绕过 fail-closed。"""
    import src.domains.runtime.engine.agent as ra
    import src.kernel.config as cfg
    root = str(tmp_path / ".skills")
    # 绑定技能未物化 + 本地缓存持有其它技能 → core 判 ok=False；
    # 叠加 taskbook 分叉 → source=taskbook_version_fork。
    _write_skill(root, "casegen-prep", {"SKILL.md": "# other skill"})
    off = _write_skill(str(tmp_path / "official"), "analysis-coding-score",
                       {"SKILL.md": SKILL_V150,
                        "references/runbook.md": "# runbook"})
    monkeypatch.setattr(
        cfg, "resolve_official_skill_path",
        lambda name: os.path.join(off, "SKILL.md"))

    class _Res:
        def dispose(self):
            pass

    class _Client:
        async def report_messages(self, tid, msgs):
            pass

    task = {"skill": "analysis-coding-score",
            "_skill_materialize_meta": {"taskbook": {
                "fork": True, "reason": "skill version fork (regression)"}}}
    out = asyncio.run(ra._skill_consistency_gate(
        _Client(), "t-6209-heal", task, root, _Res(), env={}, engine_name=""))
    assert out and out.get("_started") is False
    assert out["_error"].startswith("[skill_mismatch]")
    # 自愈被禁止：同名官方技能未被落盘到任务技能目录
    assert not os.path.isfile(
        os.path.join(root, "analysis-coding-score", "SKILL.md"))


# ── 6. 派发单结构化明细 ──────────────────────────────────────────

def test_dispatch_fork_detail_structured():
    fork = {"fork": True, "kind": "version_fork", "available": True,
            "package": "1.5.0", "baseline": "1.4.0",
            "source": sm.TASKBOOK_BASELINE_SOURCE,
            "repo_key": "gitcode:acme/vod-repo", "branch": "wanglei-vod-1",
            "path": "analysis-coding-score/SKILL.md", "reason": "fork"}
    detail = dd.build_skill_version_fork_detail(fork)
    assert detail["reason_code"] == dd.REASON_SKILL_VERSION_FORK
    assert detail["fork"] is True
    assert detail["package"] == "1.5.0" and detail["baseline"] == "1.4.0"
    assert "分叉" in detail["summary"]
    line = dd.format_skill_version_fork_detail(fork)
    assert "package=1.5.0" in line and "baseline=1.4.0" in line
    assert "branch=wanglei-vod-1" in line
    # 对齐/不可用不报分叉原因码
    assert dd.build_skill_version_fork_detail(
        {"fork": False, "available": True})["reason_code"] == \
        dd.REASON_SKILL_VERSION_ALIGNED
    # 基线不可用不得误标「已对齐」——独立原因码
    _unavail = dd.build_skill_version_fork_detail(
        {"fork": False, "available": False, "reason": "baseline_unavailable"})
    assert _unavail["reason_code"] == dd.REASON_SKILL_VERSION_BASELINE_UNAVAILABLE


def test_payload_guard_record_dispatch_unchanged():
    # Issue #6209 复审：版本分叉不再伪造不可达的 dead-letter 台账路径；
    # record_dispatch 保持既有「空 payload 放行」契约（不写库）。
    assert pg.record_dispatch("")["allowed"] is True