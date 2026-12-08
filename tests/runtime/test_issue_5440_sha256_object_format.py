"""Issue #5440：worker 基线阶段支持 SHA-256 对象格式仓库。

覆盖：
- 远端 object format 检出（SHA-1=40 / SHA-256=64 位 oid）；
- `ensure_repo_base` 按远端格式 `git init --bare --object-format`；
- 已有 base 与远端格式不一致时幂等清理重建（复用 corrupt 自愈路径）；
- SHA-1 仓行为无回归；
- `a2a_sha_authority._SHA_RE` 放宽到 64 位且保留 a-f/边界约束；
- 纳管前置校验：SHA-256 + git<2.29 拦截并给迁移指引。
"""
from __future__ import annotations

import os
import subprocess

import pytest

from src.domains.runtime.engine import repogit


def _git(args, cwd=None):
    return subprocess.run(["git", "-C", cwd] + args if cwd else ["git"] + args,
                          check=False, capture_output=True, text=True)


def _make_source(path, object_format="sha1"):
    path.mkdir()
    _git(["init", "-q", "-b", "main", f"--object-format={object_format}", str(path)])
    _git(["config", "user.email", "test@example.com"], str(path))
    _git(["config", "user.name", "Test User"], str(path))
    (path / "a.txt").write_text("v1", encoding="utf-8")
    _git(["add", "-A"], str(path))
    _git(["commit", "-m", "init"], str(path))
    return path


@pytest.fixture(autouse=True)
def _workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path / "ws"))
    yield


def _bind_clone_url(monkeypatch, src):
    monkeypatch.setattr(repogit, "clone_url_for", lambda repo_key: str(src))


sha256_supported = pytest.mark.skipif(
    not repogit.object_format_supported("sha256"),
    reason="本机 git<2.29，不支持 SHA-256 对象格式")


# ---------------------------------------------------------------------------
# 格式检出
# ---------------------------------------------------------------------------

def test_detect_remote_object_format_sha1(tmp_path, monkeypatch):
    src = _make_source(tmp_path / "src-sha1", "sha1")
    _bind_clone_url(monkeypatch, src)
    assert repogit.detect_remote_object_format("gitcode:owner/repo") == "sha1"


@sha256_supported
def test_detect_remote_object_format_sha256(tmp_path, monkeypatch):
    src = _make_source(tmp_path / "src-sha256", "sha256")
    _bind_clone_url(monkeypatch, src)
    assert repogit.detect_remote_object_format("gitcode:owner/repo") == "sha256"


def test_oid_object_format_lengths():
    assert repogit.oid_object_format("a" * 40) == "sha1"
    assert repogit.oid_object_format("a" * 64) == "sha256"
    assert repogit.oid_object_format("a" * 12) == ""
    assert repogit.oid_object_format("") == ""


def test_object_format_supported_version_gate():
    assert repogit.object_format_supported("sha1", version=(2, 20, 0)) is True
    assert repogit.object_format_supported("sha256", version=(2, 28, 0)) is False
    assert repogit.object_format_supported("sha256", version=(2, 29, 0)) is True
    assert repogit.object_format_supported("md5", version=(2, 34, 0)) is False


# ---------------------------------------------------------------------------
# 建仓 / 重建
# ---------------------------------------------------------------------------

@sha256_supported
def test_ensure_repo_base_builds_sha256_base(tmp_path, monkeypatch):
    src = _make_source(tmp_path / "src-sha256", "sha256")
    _bind_clone_url(monkeypatch, src)

    base = repogit.ensure_repo_base("gitcode:owner/repo")
    assert base and os.path.isdir(base)
    assert repogit.repo_object_format(base) == "sha256"
    log = _git(["log", "--oneline", "-1", "origin/main"], base)
    assert "init" in log.stdout


@sha256_supported
def test_ensure_repo_base_rebuilds_on_format_mismatch(tmp_path, monkeypatch):
    sha1_src = _make_source(tmp_path / "src-sha1", "sha1")
    _bind_clone_url(monkeypatch, sha1_src)
    base = repogit.ensure_repo_base("gitcode:owner/repo")
    assert repogit.repo_object_format(base) == "sha1"

    sha256_src = _make_source(tmp_path / "src-sha256", "sha256")
    _bind_clone_url(monkeypatch, sha256_src)
    base2 = repogit.ensure_repo_base("gitcode:owner/repo")
    assert base2 == base
    assert repogit.repo_object_format(base2) == "sha256"
    log = _git(["log", "--oneline", "-1", "origin/main"], base2)
    assert "init" in log.stdout


def test_ensure_repo_base_sha1_unchanged(tmp_path, monkeypatch):
    src = _make_source(tmp_path / "src-sha1", "sha1")
    _bind_clone_url(monkeypatch, src)

    base = repogit.ensure_repo_base("gitcode:owner/repo")
    assert repogit.repo_object_format(base) == "sha1"
    log = _git(["log", "--oneline", "-1", "origin/main"], base)
    assert "init" in log.stdout


# ---------------------------------------------------------------------------
# SHA 识别放宽
# ---------------------------------------------------------------------------

def test_extract_reference_sha_supports_64_hex():
    from src.domains.runtime.engine.a2a_sha_authority import extract_reference_sha

    sha256 = "a" * 63 + "b"  # 64 位，含 a-f
    assert extract_reference_sha(f"以 {sha256} 为基准") == sha256
    # 不截断为 40 位
    assert len(extract_reference_sha(f"以 {sha256} 为基准")) == 64


def test_extract_reference_sha_keeps_boundaries():
    from src.domains.runtime.engine.a2a_sha_authority import extract_reference_sha

    # 65 位连续十六进制不应命中（边界断言仍在）
    assert extract_reference_sha("以 " + "a" * 65 + " 为基准") == ""
    # 纯数字 issue 号不误判（至少含一个 a-f）
    assert extract_reference_sha("以 12345678 为基准") == ""
    # SHA-1 长度仍可用
    assert extract_reference_sha("以 477b9aa 为基准") == "477b9aa"


# ---------------------------------------------------------------------------
# 纳管前置校验
# ---------------------------------------------------------------------------

def test_preflight_blocks_sha256_when_git_too_old(monkeypatch):
    from src.domains.runtime import onboarding

    monkeypatch.setattr(repogit, "detect_remote_object_format",
                        lambda *a, **k: "sha256")
    monkeypatch.setattr(repogit, "git_version_tuple", lambda: (2, 28, 0))

    res = onboarding.preflight_object_format("gitcode:owner/repo", token="t")
    assert res["ok"] is False
    assert res["reason"] == onboarding.OBJECT_FORMAT_BLOCK_REASON
    assert res["remote_object_format"] == "sha256"
    assert "2.29" in res["migration"]
    assert res["message"]


def test_preflight_allows_sha256_when_git_supported(monkeypatch):
    from src.domains.runtime import onboarding

    monkeypatch.setattr(repogit, "detect_remote_object_format",
                        lambda *a, **k: "sha256")
    monkeypatch.setattr(repogit, "git_version_tuple", lambda: (2, 34, 1))

    res = onboarding.preflight_object_format("gitcode:owner/repo", token="t")
    assert res["ok"] is True
    assert res["migration"] == ""


def test_preflight_allows_sha1_on_old_git(monkeypatch):
    from src.domains.runtime import onboarding

    monkeypatch.setattr(repogit, "detect_remote_object_format",
                        lambda *a, **k: "sha1")
    monkeypatch.setattr(repogit, "git_version_tuple", lambda: (2, 20, 0))

    res = onboarding.preflight_object_format("gitcode:owner/repo", token="t")
    assert res["ok"] is True


def test_preflight_allows_unknown_format(monkeypatch):
    from src.domains.runtime import onboarding

    monkeypatch.setattr(repogit, "detect_remote_object_format",
                        lambda *a, **k: "")
    monkeypatch.setattr(repogit, "git_version_tuple", lambda: (2, 20, 0))

    res = onboarding.preflight_object_format("gitcode:owner/repo", token="t")
    assert res["ok"] is True


def test_preflight_logs_migration_for_blocked_onboarding(monkeypatch):
    from src.domains.runtime import onboarding

    monkeypatch.setattr(onboarding, "preflight_object_format",
                        lambda *a, **k: {"ok": False, "reason": "x",
                                         "message": "暂不支持 SHA-256 对象格式仓库纳管",
                                         "migration": "upgrade git",
                                         "remote_object_format": "sha256",
                                         "git_version": "2.28.0"})
    monkeypatch.setattr(onboarding, "_load_onboarding_template",
                        lambda *a, **k: pytest.fail("不应继续创建引导任务"))
    res = onboarding._create_onboarding_tasks("gitcode:owner/repo", "owner")
    assert res["ok"] is False
    assert res["reason"] == "x"
    assert res["message"]
    assert res["migration"] == "upgrade git"


def test_trigger_onboarding_returns_blocked_result(monkeypatch):
    from src.domains.runtime import onboarding

    blocked = {"ok": False, "reason": onboarding.OBJECT_FORMAT_BLOCK_REASON,
               "message": "暂不支持 SHA-256 对象格式仓库纳管",
               "migration": "upgrade git", "remote_object_format": "sha256",
               "git_version": "2.28.0", "created": 0}
    monkeypatch.setattr(onboarding, "_create_onboarding_tasks",
                        lambda *a, **k: blocked)
    res = onboarding.trigger_onboarding("gitcode:owner/repo", "owner")
    assert res == blocked


# ---------------------------------------------------------------------------
# 40 位硬编码残留放宽（QA Required-1）
# ---------------------------------------------------------------------------

SHA256_HEX = "".join(f"{i:02x}" for i in range(32))
SHA1_HEX = SHA256_HEX[:40]


def test_node_artifacts_recognizes_sha256_commit():
    from src.domains.runtime.engine.node_artifacts import extract_commit_refs

    assert extract_commit_refs(["commit: " + SHA256_HEX]) == [SHA256_HEX]
    assert extract_commit_refs([SHA256_HEX]) == [SHA256_HEX]
    assert extract_commit_refs(["commit: " + SHA1_HEX]) == [SHA1_HEX]


def test_qa_guard_extracts_sha256_head():
    from src.domains.runtime.engine import qa_verdict_dispatch_guard as qg

    assert qg._extract_sha_from_text("被审 head: " + SHA256_HEX) == SHA256_HEX
    assert qg._extract_sha_from_text("commit: " + SHA1_HEX) == SHA1_HEX


def test_runs_shapes_sha256_as_commit():
    from src.domains.runtime.routes import runs

    assert runs._shape_commits([SHA256_HEX]) == [{"sha": SHA256_HEX, "branch": ""}]
    assert runs._shape_commits(["feat/issue-1"]) == [{"sha": "", "branch": "feat/issue-1"}]


def test_issues_center_accepts_sha1_and_sha256_candidates():
    from src.domains.runtime.issues_center import _is_full_sha

    assert _is_full_sha(SHA1_HEX) is True
    assert _is_full_sha(SHA256_HEX) is True
    assert _is_full_sha(SHA1_HEX[:12]) is False
    assert _is_full_sha(SHA1_HEX + "zz") is False


# ---------------------------------------------------------------------------
# AC1 端到端：SHA-256 仓基线成功产出 project-graph / project-capabilities
# ---------------------------------------------------------------------------

@sha256_supported
def test_sha256_repo_baseline_produces_project_info(tmp_path, monkeypatch):
    src = _make_source(tmp_path / "src-sha256", "sha256")
    _bind_clone_url(monkeypatch, src)
    base = repogit.ensure_repo_base("gitcode:owner/repo")
    assert base
    head_sha = _git(["rev-parse", "origin/main"], base).stdout.strip()
    assert len(head_sha) == 64

    from src.domains.runtime.project_info import builder
    monkeypatch.setattr(builder, "_codegraph_available", lambda: False)
    monkeypatch.setattr(builder, "_write_to_obs", lambda *a, **k: None)
    monkeypatch.setattr(builder, "_api_tree_paths", lambda *a, **k: [])

    res = builder.build_project_info("gitcode:owner/repo", token="")
    assert res["ok"] is True
    pi_dir = builder._pi_dir("gitcode:owner/repo")
    graph = os.path.join(pi_dir, "project-graph.md")
    cap = os.path.join(pi_dir, "project-capabilities.md")
    assert os.path.isfile(graph)
    assert os.path.isfile(cap)
    with open(graph, encoding="utf-8") as f:
        assert f.read().startswith("# Project Graph: owner/repo")


# ---------------------------------------------------------------------------
# builder 无 40 位硬编码
# ---------------------------------------------------------------------------

def test_project_info_builder_has_no_40_hex_assumption():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "src",
                        "domains", "runtime", "project_info", "builder.py")
    with open(os.path.abspath(path), encoding="utf-8") as f:
        source = f.read()
    for hardcoded in ("{40}", "{7,40}", "{40,}", "[:40]", "== 40", "!= 40"):
        assert hardcoded not in source