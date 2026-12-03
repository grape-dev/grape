"""Issue #5409：PR 审查 gate 段探测式门禁链三分支回归。

背景：任务模板/任务锚点 gate 段硬编码 `scripts/run-checks.sh`，目标仓缺失时
整段门禁降级。修复后门禁命令按「映射优先 + 探测回退链」确定：

1. 有 `scripts/run-checks.sh` → 只跑该脚本（行为不变）；
2. 无脚本但有约定门禁（Makefile / check-all.sh / check-arch.py）→ 逐个执行；
3. 均无 → 标准降级，命令置空并统一记录未观察项。
"""
from __future__ import annotations

import json

from src.kernel import review_gate as rg


# ---------------------------------------------------------------- 探测三分支


def test_probe_prefers_run_checks_and_keeps_behaviour():
    """分支一：有 run-checks.sh 时只跑它，即使同仓还有 Makefile/check-all。"""
    plan = rg.probe_gate_plan(
        {"scripts/run-checks.sh", "Makefile", "scripts/check-all.sh", "scripts/check-arch.py"})
    assert plan["source"] == rg.SOURCE_PROBE
    assert plan["commands"] == ["bash scripts/run-checks.sh"]
    assert plan["not_observed"] == []


def test_probe_falls_back_to_makefile():
    """分支二：无 run-checks.sh 但存在 Makefile → make lint / make test。"""
    plan = rg.probe_gate_plan({"Makefile", "scripts/check-arch.py"})
    assert plan["source"] == rg.SOURCE_PROBE
    assert plan["commands"] == ["make lint", "make test"]
    assert plan["not_observed"] == []


def test_probe_falls_back_to_check_all_and_check_arch():
    """分支二：无 Makefile 但存在 check-all.sh / check-arch.py → 逐个执行。"""
    both = rg.probe_gate_plan({"scripts/check-all.sh", "scripts/check-arch.py"})
    assert both["commands"] == ["bash scripts/check-all.sh", "python3 scripts/check-arch.py"]
    only_arch = rg.probe_gate_plan({"scripts/check-arch.py"})
    assert only_arch["commands"] == ["python3 scripts/check-arch.py"]
    only_all = rg.probe_gate_plan({"./scripts/check-all.sh"})
    assert only_all["commands"] == ["bash scripts/check-all.sh"]


def test_probe_falls_back_to_flyway():
    """分支二：只有 scripts/check-flyway.sh（VOD-Project 实际门禁）→ 执行该脚本。"""
    plan = rg.probe_gate_plan({"scripts/check-flyway.sh", "scripts/check-flyway.sql"})
    assert plan["source"] == rg.SOURCE_PROBE
    assert plan["commands"] == ["bash scripts/check-flyway.sh"]
    assert plan["not_observed"] == []


def test_probe_degrades_when_no_gate_asset():
    """分支三：仓库没有任何约定门禁 → 标准降级，不声称通过。"""
    plan = rg.probe_gate_plan({"README.md", "src/main.py"})
    assert plan["source"] == rg.SOURCE_DEGRADED
    assert plan["commands"] == []
    assert set(plan["not_observed"]) == set(rg.STANDARD_NOT_OBSERVED)


# ---------------------------------------------------------------- 映射优先


def test_mapping_normalization_and_priority():
    assert rg.mapped_gate_plan("make lint")["commands"] == ["make lint"]
    assert rg.mapped_gate_plan({"commands": ["a", "a", "b"]})["commands"] == ["a", "b"]
    assert rg.mapped_gate_plan({"review_gate_commands": "make test"})["commands"] == ["make test"]
    assert rg.mapped_gate_plan([]) is None
    assert rg.mapped_gate_plan("   ") is None
    assert rg.normalize_mapping_commands(None) == []


def test_normalize_mapping_commands_rejects_invalid_items():
    """Issue #5409 复审：dict 元素不得被 str() 成伪命令。"""
    assert rg.normalize_mapping_commands([{"cmd": "make lint"}, {"command": "make test"}]) == \
        ["make lint", "make test"]
    assert rg.normalize_mapping_commands([{"foo": "bar"}, 123, ""]) == []


def test_load_repo_gate_mapping_prefers_repo_then_default(tmp_path):
    cfg = tmp_path / "review-gate-mapping.json"
    cfg.write_text(json.dumps({
        "gitcode:owner/repo": ["mvn -o compile"],
        "default": ["make test"],
    }), encoding="utf-8")
    assert rg.load_repo_gate_mapping("gitcode:owner/repo", str(cfg)) == ["mvn -o compile"]
    assert rg.load_repo_gate_mapping("gitcode:other/repo", str(cfg)) == ["make test"]
    assert rg.load_repo_gate_mapping("gitcode:owner/repo", str(tmp_path / "missing.json")) == []


# ---------------------------------------------------------------- 渲染


def test_render_probe_chain_no_hardcoded_requirement():
    """探测段不得再要求固定 run-checks.sh 复跑，且包含统一记录格式。"""
    text = rg.render_gate_section(None)
    assert "PR 审查门禁（探测式门禁链，Issue #5409）" in text
    assert "探测" in text and "均无" in text
    assert "门禁 `scripts/run-checks.sh` 在该 head 上复跑" not in text
    assert "gate_source:" in text and "not_observed:" in text


def test_render_mapping_section_lists_commands():
    text = rg.render_gate_section(rg.mapped_gate_plan(["make lint", "make test"]))
    assert "优先于自动探测" in text
    assert "`make lint`" in text and "`make test`" in text


def test_render_probe_section_lists_concrete_commands():
    """生成侧探测命中 → 直接列出该仓可执行命令，不再只给通用指引。"""
    plan = rg.probe_gate_plan({"scripts/check-flyway.sh"})
    text = rg.render_gate_section(plan)
    assert "已按仓库资产预探测" in text
    assert "`bash scripts/check-flyway.sh`" in text
    assert "`make lint`" not in text
    assert "gate_source:" in text


def test_render_degraded_section_lists_not_observed():
    plan = rg.probe_gate_plan({"README.md"})
    text = rg.render_gate_section(plan)
    assert "标准降级" in text
    assert "unit/integration test suite" in text


# ---------------------------------------------------------------- prompt 集成


def _qa_review_evt():
    return {
        "type": "pull_request_opened",
        "repository": "owner/repo",
        "source": "gitcode",
        "repo_key": "gitcode:owner/repo",
        "issue_id": "#5409",
        "payload": {"pull_request": {
            "number": 11769, "title": "t", "body": "b",
            "head": {"sha": "a" * 40, "ref": "feat/x"},
        }},
    }


def test_qa_prompt_emits_probe_gate_section(monkeypatch):
    """无映射且探测不可用 → QA prompt 注入通用探测回退链，旧硬编码措辞消失。"""
    monkeypatch.setattr(
        "src.kernel.prompt_builder._resolve_review_gate_mapping", lambda *a, **k: [])
    monkeypatch.setattr(
        "src.kernel.prompt_builder._probe_repo_gate_assets", lambda *a, **k: None)
    from src.kernel.prompt_builder import build_devops_agent_prompt

    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")
    assert "PR 审查门禁（探测式门禁链，Issue #5409）" in prompt
    assert "门禁 `scripts/run-checks.sh` 在该 head 上复跑" not in prompt
    assert "按以下顺序探测" in prompt
    assert "标准降级" in prompt


def test_qa_prompt_uses_probed_repo_assets(monkeypatch):
    """生成时预探测命中 VOD 的 check-flyway.sh → prompt 给出该仓可执行命令。"""
    monkeypatch.setattr(
        "src.kernel.prompt_builder._resolve_review_gate_mapping", lambda *a, **k: [])
    monkeypatch.setattr(
        "src.kernel.prompt_builder._probe_repo_gate_assets",
        lambda *a, **k: ["scripts/check-flyway.sh"])
    from src.kernel.prompt_builder import build_devops_agent_prompt

    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")
    assert "已按仓库资产预探测" in prompt
    assert "`bash scripts/check-flyway.sh`" in prompt
    assert "标准降级" not in prompt


def test_qa_prompt_prefers_scene_mapping(monkeypatch):
    """映射存在 → prompt 列出映射命令并声明优先于自动探测（不再探测）。"""
    monkeypatch.setattr(
        "src.kernel.prompt_builder._resolve_review_gate_mapping",
        lambda *a, **k: ["mvn -o compile", "bash scripts/check-flyway.sh"])
    monkeypatch.setattr(
        "src.kernel.prompt_builder._probe_repo_gate_assets",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("mapped plan must skip probe")))
    from src.kernel.prompt_builder import build_devops_agent_prompt

    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")
    assert "优先于自动探测" in prompt
    assert "`mvn -o compile`" in prompt
    assert "`bash scripts/check-flyway.sh`" in prompt


def test_scene_custom_field_review_gate_commands(monkeypatch):
    """场景高级选项 custom_fields.REVIEW_GATE_COMMANDS 可写路径端到端可读。"""
    import src.kernel.prompt_builder as pb
    monkeypatch.setattr("src.api.session_store.resolve_scene_id", lambda *a, **k: "scene-x")
    monkeypatch.setattr(
        "src.api.session_store.get_scene_advanced_options",
        lambda *a, **k: {"work_branch": "main", "custom_fields": [
            {"name": "REVIEW_GATE_COMMANDS", "value": "make lint,make test"}]})
    assert pb._resolve_review_gate_mapping("gitcode:VodTeam/VOD-Project", "") == \
        ["make lint", "make test"]


def test_file_mapping_read_end_to_end(monkeypatch, tmp_path):
    """无场景配置时，模板层映射文件读取可用（VOD 映射 check-flyway）。"""
    import src.kernel.prompt_builder as pb
    cfg = tmp_path / "review-gate-mapping.json"
    cfg.write_text(json.dumps({
        "gitcode:VodTeam/VOD-Project": ["bash scripts/check-flyway.sh"],
    }), encoding="utf-8")
    monkeypatch.setattr(pb._review_gate, "MAPPING_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(pb, "_scene_advanced_options", lambda *a, **k: ({}, ""))
    assert pb._resolve_review_gate_mapping("gitcode:VodTeam/VOD-Project", "") == \
        ["bash scripts/check-flyway.sh"]


def test_gate_section_only_for_qa(monkeypatch):
    monkeypatch.setattr(
        "src.kernel.prompt_builder._resolve_review_gate_mapping", lambda *a, **k: [])
    monkeypatch.setattr(
        "src.kernel.prompt_builder._probe_repo_gate_assets", lambda *a, **k: None)
    from src.kernel.prompt_builder import build_devops_agent_prompt

    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["sre"], agent_type="sre")
    assert "PR 审查门禁（探测式门禁链，Issue #5409）" not in prompt
