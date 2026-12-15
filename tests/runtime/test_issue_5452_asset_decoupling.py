"""Issue #5452：云沙箱平台资产与代码检出目录解耦。

覆盖：
- asset_paths 单一事实源常量
- CloudSandboxSink 转发 repo 外资产目录（未提供时回退空串）
- SkillMaterializer / KnowledgeMaterializer 物化到资产目录且占位符同源
- bootstrap 耗时结构化日志字段（AC4）
"""
from __future__ import annotations

import asyncio
import json

from src.domains.runtime.agents.materializer import asset_paths
from src.domains.runtime.agents.materializer.knowledge import KnowledgeMaterializer
from src.domains.runtime.agents.materializer.skill import SkillMaterializer
from src.domains.runtime.agents.materializer.sink_cloud import CloudSandboxSink
from src.domains.runtime.engine.cloud_worker import _bootstrap_log_detail, _cloud_repo_state


class _FakeSandbox:
    def __init__(self, *, repo_dir="/home/user/repo", skill_dir="",
                 asset_dir="", project_info_dir="", knowledge_dir=""):
        self.repo_dir = repo_dir
        self.skill_dir = skill_dir
        self.asset_dir = asset_dir
        self.project_info_dir = project_info_dir
        self.knowledge_dir = knowledge_dir
        self.writes = []

    def write_file(self, path, content):
        self.writes.append((path, content))

    def upload_skill(self, obs_url):
        self.skill_dir = self.asset_dir + "/skills" if self.asset_dir else ""


class _RecordingSink:
    def __init__(self, *, repo_dir="/home/user/repo", skill_dir="",
                 asset_dir="", project_info_dir="", knowledge_dir=""):
        self.repo_dir = repo_dir
        self.skill_dir = skill_dir
        self.asset_dir = asset_dir
        self.project_info_dir = project_info_dir
        self.knowledge_dir = knowledge_dir
        self.writes = []

    def write_file(self, dest_dir, rel, content):
        self.writes.append((dest_dir, rel, content))

    def upload_skill(self, obs_url):  # pragma: no cover - 本组用例走 skill_files 降级
        raise AssertionError("upload_skill should not be called")


def test_asset_paths_single_source():
    assert asset_paths.REPO_DIR == "/home/user/repo"
    assert asset_paths.ASSET_ROOT_DIR == "/home/user/.grape-assets"
    assert asset_paths.SKILLS_DIR == "/home/user/.grape-assets/skills"
    assert asset_paths.PROJECT_INFO_DIR == "/home/user/.grape-assets/project-info"
    assert asset_paths.KNOWLEDGE_DIR == "/home/user/.grape-assets/knowledge"
    # repo 根下不再有平台资产目录
    for sub in (".skills", ".project-info", ".knowledge"):
        assert sub in asset_paths.LEGACY_REPO_ASSET_DIRS


def test_sink_forwards_asset_dirs():
    sb = _FakeSandbox(
        asset_dir="/home/user/.grape-assets",
        skill_dir="/home/user/.grape-assets/skills",
        project_info_dir="/home/user/.grape-assets/project-info",
        knowledge_dir="/home/user/.grape-assets/knowledge",
    )
    sink = CloudSandboxSink(sb)
    assert sink.asset_dir == "/home/user/.grape-assets"
    assert sink.skill_dir == "/home/user/.grape-assets/skills"
    assert sink.project_info_dir == "/home/user/.grape-assets/project-info"
    assert sink.knowledge_dir == "/home/user/.grape-assets/knowledge"


def test_sink_asset_dirs_empty_when_sandbox_not_migrated():
    """未迁移 sink（如 DevBox）返回空串，Materializer 回退 repo 根。"""
    sink = CloudSandboxSink(_FakeSandbox())
    assert sink.asset_dir == ""
    assert sink.project_info_dir == ""
    assert sink.knowledge_dir == ""


def test_skill_materializes_into_asset_dir_and_replaces_placeholder():
    skill_files = json.dumps({"demo": {"SKILL.md": "# demo"}})
    sink = _RecordingSink(
        skill_dir="", asset_dir="/home/user/.grape-assets")
    mat = SkillMaterializer(sink, env={})
    out = asyncio.run(mat.materialize({"skill_files": skill_files}, "dir={{SKILL_DIR}}"))
    assert sink.writes == [("/home/user/.grape-assets/skills", "demo/SKILL.md", "# demo")]
    assert out == "dir=/home/user/.grape-assets/skills"


def test_skill_placeholder_uses_sink_skill_dir_when_present():
    sink = _RecordingSink(skill_dir="/home/user/.grape-assets/skills")
    mat = SkillMaterializer(sink, env={})
    out = asyncio.run(mat.materialize({}, "dir={{SKILL_DIR}}"))
    assert out == "dir=/home/user/.grape-assets/skills"
    assert sink.writes == []


def test_knowledge_materializes_into_asset_dirs_and_replaces_placeholders():
    sink = _RecordingSink(
        asset_dir="/home/user/.grape-assets",
        project_info_dir="/home/user/.grape-assets/project-info",
        knowledge_dir="/home/user/.grape-assets/knowledge",
    )
    mat = KnowledgeMaterializer(sink)
    task = {
        "project_info_files": json.dumps({"project-graph.md": "# graph"}),
        "knowledge_files": json.dumps({"agent-note.md": "# note"}),
    }
    out = asyncio.run(mat.materialize(task, "p={{PROJECT_INFO_DIR}} k={{KNOWLEDGE_DIR}}"))
    assert ("/home/user/.grape-assets/project-info", "project-graph.md", "# graph") in sink.writes
    assert ("/home/user/.grape-assets/knowledge", "agent-note.md", "# note") in sink.writes
    assert out == (
        "p=/home/user/.grape-assets/project-info "
        "k=/home/user/.grape-assets/knowledge"
    )


def test_knowledge_falls_back_to_repo_root_for_legacy_sink():
    sink = _RecordingSink(repo_dir="/home/devbox/repo")
    mat = KnowledgeMaterializer(sink)
    out = asyncio.run(mat.materialize({}, "p={{PROJECT_INFO_DIR}} k={{KNOWLEDGE_DIR}}"))
    assert out == "p=/home/devbox/repo/.project-info k=/home/devbox/repo/.knowledge"


def test_bootstrap_log_detail_structured_fields():
    detail = _bootstrap_log_detail(
        elapsed_ms=1234.6, repo_state="empty",
        repo_dir="/home/user/repo", asset_root="/home/user/.grape-assets")
    assert "bootstrap_ms=1234" in detail
    assert "bootstrap_repo_state=empty" in detail
    assert "bootstrap_repo_dir=/home/user/repo" in detail
    assert "bootstrap_asset_root=/home/user/.grape-assets" in detail
    # key=value 可直接被日志检索
    fields = dict(part.split("=", 1) for part in detail.split(" "))
    assert fields["bootstrap_ms"] == "1234"

def test_cloud_wrappers_default_cwd_to_repo_dir():
    """AC3：终端 cwd 默认与 GRAPE_TASK_CWD 的 repo_dir 契约一致。

    wrapper 是沙箱内 stdlib-only 独立脚本（不 import src），缺省值以字面量镜像
    asset_paths.REPO_DIR——本用例把它钉在单一事实源上，改常量而不改 wrapper 即变红。
    """
    from pathlib import Path
    base = Path(__file__).resolve().parents[2] / "src" / "domains" / "runtime" / "agents" / "sandbox" / "wrappers"
    for name in ("opencode_wrapper.py", "codearts_wrapper.py", "acp_wrapper.py"):
        text = (base / name).read_text(encoding="utf-8")
        assert f'GRAPE_TASK_CWD", "{asset_paths.REPO_DIR}"' in text, name


def test_repo_dir_literal_confined_to_asset_paths_and_standalone_wrappers():
    """复审 F5：repo 目录字面量只允许出现在单一事实源与沙箱独立脚本里。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "src"
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "asset_paths.py":
            continue
        if asset_paths.REPO_DIR in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(root)))
    # wrapper 在沙箱内独立执行（stdlib-only，无 src 包），其缺省值由上一用例钉住
    assert all("/wrappers/" in o for o in offenders), offenders


# ---- 复审 F4：探针缺席不得写成「空目录可直接 clone」 ----


def test_cloud_repo_state_probe_absent_is_unknown():
    class _NoProbe:
        pass

    assert asyncio.run(_cloud_repo_state(_NoProbe())) == "unknown"


def test_cloud_repo_state_probe_values():
    class _Probe:
        def __init__(self, value):
            self._value = value

        def _is_repo_cloned(self):
            return self._value

    assert asyncio.run(_cloud_repo_state(_Probe(True))) == "cloned"
    assert asyncio.run(_cloud_repo_state(_Probe(False))) == "empty"


def test_cloud_repo_state_probe_error_is_unknown():
    class _Boom:
        def _is_repo_cloned(self):
            raise RuntimeError("sdk unreachable")

    assert asyncio.run(_cloud_repo_state(_Boom())) == "unknown"
    # 日志字段同口径：unknown 不落成空串
    assert "bootstrap_repo_state=unknown" in _bootstrap_log_detail(
        elapsed_ms=1, repo_state="unknown", repo_dir="", asset_root="")


# ---- 复审 F6：skill 目录推导两路同源（含 repo/asset 全空的极端 sink） ----


def test_skill_dir_derivation_shared_for_extreme_empty_sink():
    sink = _RecordingSink(repo_dir="", skill_dir="", asset_dir="")
    mat = SkillMaterializer(sink, env={})
    skill_files = json.dumps({"demo": {"SKILL.md": "# demo"}})
    out = asyncio.run(mat.materialize({"skill_files": skill_files}, "dir={{SKILL_DIR}}"))
    assert sink.writes == [(asset_paths.SKILLS_DIR, "demo/SKILL.md", "# demo")]
    assert out == f"dir={asset_paths.SKILLS_DIR}"
    # 无文件写入路径（纯占位符替换）与物化目标同值
    assert mat._skill_target_dir() == asset_paths.SKILLS_DIR
