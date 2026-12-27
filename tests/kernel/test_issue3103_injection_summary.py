import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.delenv("PROJECT_INFO_SUMMARY_CHARS", raising=False)
    yield tmp_path


def _write_project_info(graph, caps="# Caps\n", meta=None):
    from src.kernel.repo_key import workspace_repo_dir

    pi = Path(workspace_repo_dir("gitcode:org/test")) / "project-info"
    pi.mkdir(parents=True, exist_ok=True)
    (pi / "project-graph.md").write_text(graph, encoding="utf-8")
    (pi / "project-capabilities.md").write_text(caps, encoding="utf-8")
    if meta is not None:
        (pi / ".metadata.json").write_text(json.dumps(meta), encoding="utf-8")


def test_default_limit_keeps_baseline_above_old_400_cap():
    graph = (
        "# Graph\n\n## Contract\n"
        + ("overview " * 120)
        + "\n\n```python\ndef classify(value):\n"
        "    return {\"label\": value}\n```\n"
    )
    assert 400 < len(graph) < 8000
    _write_project_info(graph)
    from src.kernel import prompt_builder

    sec = prompt_builder._build_project_info_section("gitcode:org/test", agent_type="coding")
    assert graph in sec
    assert "已截断" not in sec
    assert prompt_builder._PROJECT_INFO_SUMMARY_CHARS == 8000


def test_env_limit_is_call_time_structural_and_invalid_falls_back(monkeypatch):
    block = (
        "```python\n"
        "def classify(value):\n"
        "    if value:\n"
        "        return {\"label\": value}\n"
        "    return {\"label\": \"none\"}\n"
        "```"
    )
    graph = "# Graph\n\n## Contract\nintro paragraph\n\n" + block + "\n\ntail paragraph\n"
    _write_project_info(graph)
    from src.kernel import prompt_builder

    limit = graph.index("def classify") + 12
    monkeypatch.setenv("PROJECT_INFO_SUMMARY_CHARS", str(limit))
    sec = prompt_builder._build_project_info_section("gitcode:org/test", agent_type="coding")
    assert "已截断" in sec
    assert f"原文共 {len(graph)} 字符" in sec
    assert "intro paragraph" in sec
    assert "def classify" not in sec
    assert "{{PROJECT_INFO_DIR}}" in sec

    monkeypatch.setenv("PROJECT_INFO_SUMMARY_CHARS", "not-a-number")
    sec = prompt_builder._build_project_info_section("gitcode:org/test", agent_type="coding")
    assert graph in sec
    assert "已截断" not in sec

    monkeypatch.setenv("PROJECT_INFO_SUMMARY_CHARS", "0")
    sec = prompt_builder._build_project_info_section("gitcode:org/test", agent_type="coding")
    assert graph in sec
    assert "已截断" not in sec
