"""Issue #5276：QA 门禁命令按 repo_key 解析真实脚本，缺失回退并给可探测说明。

背景：平台为 QA 场景下发的任务 prompt/被审 PR head 锚点写死 ``scripts/run-checks.sh``，
而本仓真实脚本为 ``scripts/check-all.sh``，QA 按 prompt 执行必然 ``No such file``。

覆盖三类存在性分支（仅 check-all / 仅 run-checks / 都不存在）+ prompt 锚点产出
+ 派发前探测接线。
"""
from __future__ import annotations

from src.kernel.prompt_builder import (
    QA_GATE_FALLBACK_SCRIPT,
    QA_GATE_PROBE_HINT,
    QA_GATE_SCRIPT_CANDIDATES,
    build_devops_agent_prompt,
    resolve_qa_gate_script,
)


# ---------------------------------------------------------------- 纯解析三分支


def test_resolve_prefers_check_all_when_present():
    """分支一：仓库有 check-all.sh → 用 check-all.sh（即使 run-checks 也在）。"""
    info = resolve_qa_gate_script(
        ["scripts/run-checks.sh", "scripts/check-all.sh"])
    assert info == {"script": "scripts/check-all.sh", "source": "repo", "hint": ""}


def test_resolve_uses_run_checks_when_only_it_exists():
    """分支二：仓库仅存在 run-checks.sh → 兼容识别，使用 run-checks.sh。"""
    info = resolve_qa_gate_script(["scripts/run-checks.sh"])
    assert info == {"script": "scripts/run-checks.sh", "source": "repo", "hint": ""}


def test_resolve_falls_back_with_probe_hint_when_none_exists():
    """分支三：两者都不存在/未探测 → 回退已知真实脚本 + 可探测兜底说明。"""
    info = resolve_qa_gate_script([])
    assert info["script"] == QA_GATE_FALLBACK_SCRIPT == "scripts/check-all.sh"
    assert info["source"] == "fallback"
    assert "ls scripts/" in info["hint"]
    # 未探测（None）同样走回退，不下发死命令
    assert resolve_qa_gate_script(None) == info


def test_resolve_normalizes_leading_dot_slash():
    info = resolve_qa_gate_script(["./scripts/check-all.sh"])
    assert info["source"] == "repo" and info["script"] == "scripts/check-all.sh"


# ---------------------------------------------------------------- prompt 锚点


def _qa_evt():
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": "gitcode:owner/repo",
        "issue_id": "#5276",
        "payload": {"pull_request": {"number": 5276, "title": "t", "body": "b",
                                     "head": {"sha": "a" * 40, "ref": "feat/x"}}},
    }


def _qa_prompt(existing=None):
    evt = _qa_evt()
    if existing is not None:
        evt["_qa_gate_scripts_existing"] = existing
    return build_devops_agent_prompt(evt, [], "", ["qa"], agent_type="qa")


def test_prompt_uses_resolved_check_all_and_not_missing_run_checks():
    """仓库实测有 check-all.sh 时，复跑指令锚定 check-all.sh，不把 run-checks 当门禁。

    变基到 weekly-mys 后基线 #5321 的存在性判断段落会合法提及 `scripts/run-checks.sh`
    这一候选（存在/不存在两分支），故此处只断言「不存在把 run-checks 当门禁复跑」的
    指令，而非任何提及；语义仍是优先实测存在的 check-all.sh。
    """
    prompt = _qa_prompt(["scripts/check-all.sh"])
    assert "门禁 `scripts/check-all.sh` 在该 head 上复跑" in prompt
    assert "`scripts/run-checks.sh` 在该 head 上复跑" not in prompt
    assert QA_GATE_PROBE_HINT not in prompt


def test_prompt_uses_run_checks_when_repo_only_has_it():
    prompt = _qa_prompt(["scripts/run-checks.sh"])
    assert "门禁 `scripts/run-checks.sh` 在该 head 上复跑" in prompt


def test_prompt_falls_back_with_probe_hint_when_unknown():
    prompt = _qa_prompt(None)
    assert "门禁 `scripts/check-all.sh` 在该 head 上复跑" in prompt
    assert QA_GATE_PROBE_HINT in prompt
    # 兜底路径不得把不存在的 run-checks 当成命令下发
    assert "门禁 `scripts/run-checks.sh`" not in prompt


# ---------------------------------------------------------------- 派发前探测


def test_probe_returns_only_existing_candidates_in_order(monkeypatch):
    from src.domains.runtime.vcs import repo_scripts
    from src.domains.runtime.vcs import api_client

    class _Client:
        def __init__(self, files):
            self._files = files

        def get_file(self, path, ref=""):
            if path in self._files:
                return {"content": "#!/bin/bash\n", "endpoint": "contents"}
            return {"content": "", "endpoint": ""}

    existing = api_client.create_client
    monkeypatch.setattr(
        repo_scripts, "QA_GATE_SCRIPT_CANDIDATES",
        ["scripts/check-all.sh", "scripts/run-checks.sh"])
    monkeypatch.setattr(
        api_client, "create_client", lambda repo_key, token="": _Client(
            {"scripts/run-checks.sh"}))
    try:
        got = repo_scripts.probe_qa_gate_scripts(
            "gitcode:owner/repo", ref="a" * 40)
    finally:
        monkeypatch.setattr(api_client, "create_client", existing)
    assert got == ["scripts/run-checks.sh"]


def test_inject_qa_gate_script_probe_only_for_qa_with_pr(monkeypatch):
    from src.domains.runtime.pipeline import event_pipeline
    from src.domains.runtime.vcs import repo_scripts

    calls = []

    def _fake_probe(repo_key, ref="", token=""):
        calls.append((repo_key, ref))
        return ["scripts/check-all.sh"]

    monkeypatch.setattr(repo_scripts, "probe_qa_gate_scripts", _fake_probe)

    qa_evt = _qa_evt()
    event_pipeline._inject_qa_gate_script_probe(qa_evt, "gitcode:owner/repo", "qa")
    assert qa_evt["_qa_gate_scripts_existing"] == ["scripts/check-all.sh"]
    assert calls == [("gitcode:owner/repo", "a" * 40)]

    # 非 qa 不探测
    coding_evt = _qa_evt()
    event_pipeline._inject_qa_gate_script_probe(coding_evt, "gitcode:owner/repo", "coding")
    assert "_qa_gate_scripts_existing" not in coding_evt
    assert len(calls) == 1


def test_create_failed_task_probes_and_persists_real_gate_script(monkeypatch):
    """失败快照/重派路径必须同样探测真实脚本（QA 复审 Required）。

    `_create_failed_task` 落库的 prompt 会被 direct_executor 的 `_reused_prompt`
    直接复用，不重建；故 prompt 必须已按探测结果解析真实门禁命令，否则目标仓库
    仅有 ``scripts/run-checks.sh`` 时会以 fallback 的 ``scripts/check-all.sh`` 下发。
    """
    from src.domains.runtime.pipeline import event_pipeline as ep
    from src.domains.runtime.vcs import repo_scripts
    from src.kernel.session_manager import db, db_lock
    import src.kernel.prompt_builder as pb

    repo = "gitcode:owner/test-5276-failed-snapshot"
    seq = 95276

    def _clean():
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo,))
            c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (repo,))
            db.commit()

    _clean()
    try:
        monkeypatch.setattr(
            repo_scripts, "probe_qa_gate_scripts",
            lambda repo_key, ref="", token="": ["scripts/run-checks.sh"])
        orig_build = pb.build_devops_agent_prompt
        monkeypatch.setattr(
            pb, "build_devops_agent_prompt",
            lambda evt, *a, **k: orig_build(evt, *a, **k))

        evt = {
            "type": "pull_request_opened",
            "repository": "owner/test-5276-failed-snapshot",
            "source": "gitcode",
            "repo_key": repo,
            "issue_id": "#5276",
            "payload": {"pull_request": {"number": 5276, "title": "t", "body": "b",
                                         "head": {"sha": "a" * 40, "ref": "feat/x"}}},
        }
        ep._create_failed_task(repo, seq, "qa", "opencode", "qa", skill_path="",
                               skill_id=0, evt=evt, issue_id="#5276", runtime_id=0)
        with db_lock:
            row = db.cursor().execute(
                "SELECT prompt FROM agent_tasks WHERE repo_key=? AND event_seq=?",
                (repo, seq)).fetchone()
        assert row is not None, "失败快照必须落库（重派唯一参数来源）"
        prompt = row[0] or ""
        assert "门禁 `scripts/run-checks.sh` 在该 head 上复跑" in prompt
        assert "门禁 `scripts/check-all.sh`" not in prompt
    finally:
        _clean()