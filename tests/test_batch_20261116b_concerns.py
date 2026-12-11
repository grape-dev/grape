"""Batch acceptance 2026-11-16 (evening increment): concern probes.

Each probe answers one concern raised during the per-issue review. Executed for
real where the concern is behavioural; labelled STATIC where driving the full
path needs an external component or a live endpoint.

Run: cd /root/grape-oss && .venv/bin/python -m pytest -q tests/test_batch_20261116b_concerns.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
SCRATCH = "/root/.hermes/cache/scratch/c2514"


# ------------------------------------------------------------------ #2429 C1
def test_concern_2429_real_fail_samples_still_fail():
    """放宽后会放过真失败吗？现网形态的真失败样本必须仍判 fail。"""
    from src.api.qa_gate import _classify_qa_text
    real_fail = [
        "结论：不通过。存在 2 条 Critical 未修复。",
        "阻塞：Required 1 项未闭环，需返工。",
        "复审未通过，仍有 critical 遗留。",
        "3 条 Required 需修复，未通过验收。",
    ]
    for text in real_fail:
        assert _classify_qa_text(text) == "fail", text


def test_concern_2429_mixed_closed_and_open_line_still_fails():
    """混写「已修复 2 条 + 仍有 1 条未修复」不能被整段豁免掉。"""
    from src.api.qa_gate import _classify_qa_text
    mixed = [
        "已修复 2 条 Critical，仍有 1 条未修复。",
        "上轮 2 条 Required 已闭环，但新增 1 条 Required 待修复。",
    ]
    for text in mixed:
        assert _classify_qa_text(text) == "fail", text


# ------------------------------------------------------------------ #2429 C2
def test_concern_2429_explicit_link_suppresses_body_issue_chain():
    """STATIC: 显式关联存在时 body 的 #N 不再参与门禁（无兜底）。"""
    src = open(os.path.join(ROOT, "src/api/git_repo_api.py"), encoding="utf-8").read()
    assert "if _pr_body and not _rel_nums:" in src
    assert "if _pr_body:\n            _rel_nums.extend" not in src


# ------------------------------------------------------------------ #2555 C1
def test_concern_2555_repo_mismatch_check_is_fail_open():
    """STATIC: 归属校验异常只 warning，不会产出 repo_mismatch（误报形态仍在）。"""
    src = open(os.path.join(ROOT, "src/domains/runtime/routes/webhook.py"),
               encoding="utf-8").read()
    start = src.index("if not _issue_exists_in_db(repo_key, issue_number):")
    block = src[start:start + 2000]
    assert "except Exception as _rm_e:" in block
    assert "log.warning" in block
    # 异常分支里没有任何 return -> 落到后续判定（可能是取消判定）
    except_tail = block[block.index("except Exception as _rm_e:"):]
    assert "return " not in except_tail.split("\n\n")[0]


# ------------------------------------------------------------------ #2514 C1
def _git(*args, cwd):
    ident = ["-c", "user.name=probe", "-c", "user.email=probe@example.invalid"]
    r = subprocess.run(["git", *ident, *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr[-400:])
    return r


def test_concern_2514_diverged_workspace_blocks_the_second_round():
    """多回合任务：本地 ahead + 基线前进 behind → 默认配置下闸门抛错。"""
    from src.domains.runtime.engine.repogit import _validate_issue_baseline, WorkspaceBaselineError

    shutil.rmtree(SCRATCH, ignore_errors=True)
    os.makedirs(SCRATCH)
    origin = os.path.join(SCRATCH, "origin.git")
    seed = os.path.join(SCRATCH, "seed")
    issue_dir = os.path.join(SCRATCH, "issues", "1", "coding")
    other = os.path.join(SCRATCH, "other")

    _git("init", "--bare", "-q", origin, cwd=SCRATCH)
    _git("init", "-q", seed, cwd=SCRATCH)
    open(os.path.join(seed, "f.txt"), "w").write("a\n")
    _git("add", ".", cwd=seed)
    _git("commit", "-qm", "a", cwd=seed)
    _git("branch", "-M", "main", cwd=seed)
    _git("remote", "add", "origin", origin, cwd=seed)
    _git("push", "-q", "origin", "main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=origin)

    _git("clone", "-q", origin, issue_dir, cwd=SCRATCH)          # 第一回合的工作区
    open(os.path.join(issue_dir, "f.txt"), "a").write("round1\n")
    _git("commit", "-qam", "round1: agent work pushed", cwd=issue_dir)   # → ahead 1

    _git("clone", "-q", origin, other, cwd=SCRATCH)              # 基线在别人手里前进
    open(os.path.join(other, "g.txt"), "w").write("b\n")
    _git("add", ".", cwd=other)
    _git("commit", "-qm", "b", cwd=other)
    _git("push", "-q", "origin", "main", cwd=other)              # → behind 1

    with pytest.raises(WorkspaceBaselineError) as err:
        _validate_issue_baseline(issue_dir, 1, "coding", "main")
    assert "diverged" in str(err.value)
    # STRICT=0 时同一输入不抛，只降级（这就是唯一的出口）
    _validate_issue_baseline(issue_dir, 1, "coding", "main", strict_override=False)


# ------------------------------------------------------------------ #2514 C2
def test_concern_2514_refuse_reuse_has_no_inflight_guard():
    """STATIC: 拒绝复用 = remove --force，判据里没有 active 目录/在跑任务白名单。"""
    from src.domains.runtime.engine import repogit as rg
    src = open(rg.__file__, encoding="utf-8").read()
    start = src.index("def _refuse_reuse(")
    body = src[start:start + 1600]
    assert "worktree\", \"remove\", \"--force\"" in body
    assert "active" not in body.lower()


# ------------------------------------------------------------------ #2649 C1
def test_concern_2649_frame_key_ignores_any_other_data_dimension():
    """帧身份只有 7 维：新增维度若改变数据子集，切换时不会清空旧帧。"""
    js = open(os.path.join(ROOT, "src/api/static/js/pages/issues.js"), encoding="utf-8").read()
    body = js[js.index("function _boardFrameKey()"): js.index("// Issue #2649：按 id 跨列聚合")]
    for missing in ("_boardCols", "page", "_tasksShowArchived"):
        assert missing not in body


# ------------------------------------------------------------------ #2717 C1
