import json
import os

import pytest


@pytest.fixture(autouse=True)
def _tmp_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("src.kernel.config.WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.project_info.builder.WORKSPACE_DIR", str(tmp_path))
    yield tmp_path


def _classify_block():
    return (
        "```python\n"
        "def classify(value):\n"
        "    if value:\n"
        "        return {\"label\": value}\n"
        "    return {\"label\": \"none\"}\n"
        "```"
    )


def test_cap_uses_structural_truncation_not_mid_codeblock():
    from src.domains.runtime.project_info.builder import _TRUNC_MARKER, _cap

    text = (
        "# Graph\n\n## Contract\nintro paragraph\n\n"
        + _classify_block()
        + "\n\n## Footer\ntail paragraph\n"
    )
    limit = text.index("def classify") + 12
    out = _cap(text, limit)
    assert out.endswith(_TRUNC_MARKER)
    assert out[:-len(_TRUNC_MARKER)] == "# Graph\n\n## Contract\nintro paragraph"
    assert "def classify" not in out
    assert _cap(text, 0) == text.strip()


def test_generated_graph_includes_key_function_return_structures(monkeypatch):
    from src.domains.runtime.project_info import builder
    from src.kernel.repo_key import workspace_repo_dir

    block = _classify_block()
    key_section = "### classify\n" + block
    queries = []
    monkeypatch.setattr(builder, "_codegraph_available", lambda: True)
    monkeypatch.setattr(builder, "_ensure_analysis_worktree",
                        lambda repo_key, token="", default_branch="": "/fake/work")

    def _explore(work, query, max_files=10):
        queries.append(query)
        if "key function" in query:
            return key_section
        return f"explore:{query}"

    monkeypatch.setattr(builder, "_codegraph_explore", _explore)
    monkeypatch.setattr(builder, "_codegraph_files", lambda work: "file-tree")
    monkeypatch.setattr(builder, "_codegraph_files_section",
                        lambda work, directory, max_depth=3: "")
    monkeypatch.setattr(builder, "_fetch_branches",
                        lambda repo_key, owner, rname, token="": (["main", "release/1.0"], "main"))
    monkeypatch.setattr(builder, "_fetch_latest_commit",
                        lambda repo_key, owner, rname, token="": "abc123")

    r = builder.build_project_info("gitcode:org/test")
    assert r["degraded"] is False
    pi = os.path.join(workspace_repo_dir("gitcode:org/test"), "project-info")
    with open(os.path.join(pi, "project-graph.md"), encoding="utf-8") as f:
        graph = f.read()
    assert "## Key Function Return Structures" in graph
    assert key_section in graph
    assert any("key function" in query for query in queries)
    with open(os.path.join(pi, ".metadata.json"), encoding="utf-8") as f:
        meta = json.load(f)
    assert meta["sections_available"]["graph.key_functions"] is True
    assert meta["sections_char_counts"]["graph_key_functions"] == len(key_section)
