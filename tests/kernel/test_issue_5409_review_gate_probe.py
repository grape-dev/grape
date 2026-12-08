"""Issue #5409（复审）：门禁判定单一入口——映射优先 + 统一记录格式。

背景：变基后基线 #5264/#5321 与本 PR #5409 的门禁实现并集保留，一次 QA prompt
出现三套并行且相互矛盾的门禁段。修复后收敛为单一入口：

1. **探测单一原语**：复用基线 `repogit.probe_gate_entry`（按被审 head ref 探测、
   校验 Makefile 目标、缺失则回退组成脚本），删除默认分支资产探测；
2. **映射优先**：场景 `REVIEW_GATE_COMMANDS` > `configs/review-gate-mapping.json`；
3. **统一记录格式**：`gate_source` / `executed` / `not_observed`，一次 QA prompt
   只呈现一套门禁口径。
"""
from __future__ import annotations

import json

from src.kernel import review_gate as rg
from src.kernel.ports import pipeline as pipeline_port


# ---------------------------------------------------------------- 映射归一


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


# ---------------------------------------------------------------- 探测结果归一


def test_plan_from_probe_entry_hit_and_miss():
    hit = rg.plan_from_probe_entry({
        "found": True, "command": "make test",
        "commands": ["make test"], "path": "Makefile", "detail": "makefile_target"})
    assert hit["source"] == rg.SOURCE_PROBE
    assert hit["commands"] == ["make test"]
    miss = rg.plan_from_probe_entry({"found": False, "detail": "not_found"})
    assert miss is None


def test_degraded_plan_keeps_detail_and_pr_commands():
    plan = rg.degraded_gate_plan({
        "found": False, "detail": "not_found", "pr_commands": ["make test"]})
    assert plan["source"] == rg.SOURCE_DEGRADED
    assert plan["commands"] == []
    assert plan["detail"] == "not_found"
    assert plan["pr_commands"] == ["make test"]
    assert set(plan["not_observed"]) == set(rg.STANDARD_NOT_OBSERVED)


# ---------------------------------------------------------------- 渲染


def test_render_generic_chain_when_probe_unavailable():
    text = rg.render_gate_section(None)
    assert "单一入口" in text
    assert "按以下顺序探测" in text
    assert "目标缺失则继续回退" in text
    assert "门禁 `scripts/run-checks.sh` 在该 head 上复跑" not in text
    assert "gate_source:" in text and "not_observed:" in text


def test_render_mapping_section_lists_commands():
    text = rg.render_gate_section(rg.mapped_gate_plan(["make lint", "make test"]))
    assert "优先于自动探测" in text
    assert "`make lint`" in text and "`make test`" in text


def test_render_probe_section_lists_concrete_commands():
    plan = rg.plan_from_probe_entry({
        "found": True, "command": "bash scripts/check-flyway.sh",
        "commands": ["bash scripts/check-flyway.sh"], "path": "scripts/check-flyway.sh"})
    text = rg.render_gate_section(plan)
    assert "已按被审 head 预探测" in text
    assert "门禁 `bash scripts/check-flyway.sh`" in text
    assert "`make lint`" not in text
    assert "唯一门禁口径" in text
    assert "gate_source:" in text


def test_render_degraded_section_lists_not_observed():
    text = rg.render_gate_section(rg.degraded_gate_plan({"detail": "not_found"}))
    assert "门禁入口探测未命中" in text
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


def _build(monkeypatch, probe_result, mapped=()):
    monkeypatch.setattr(
        "src.kernel.prompt_builder._resolve_review_gate_mapping",
        lambda *a, **k: list(mapped))
    if isinstance(probe_result, Exception):
        def _probe(*a, **k):
            raise probe_result
    else:
        def _probe(*a, **k):
            return dict(probe_result)
    monkeypatch.setattr(pipeline_port, "probe_gate_entry", _probe)
    from src.kernel.prompt_builder import build_devops_agent_prompt
    return build_devops_agent_prompt(_qa_review_evt(), [], "", ["qa"], agent_type="qa")


def test_qa_prompt_single_gate_caliber_for_grape(monkeypatch):
    """grape 仓（Makefile 有 test 目标）只出现一套门禁口径：make test。"""
    prompt = _build(monkeypatch, {
        "found": True, "command": "make test", "commands": ["make test"],
        "path": "Makefile", "detail": "makefile_target", "pr_commands": [],
    })
    assert prompt.count("## PR 审查门禁") == 1
    assert "门禁 `make test`" in prompt
    # 不再并行下发 #5321 静态清单里的 make lint / check-arch 等矛盾命令
    assert "`make lint`" not in prompt
    assert "门禁入口按仓库形态判断是否存在" not in prompt


def test_qa_prompt_uses_probed_head_assets(monkeypatch):
    """被审 head 预探测命中 VOD 的 check-flyway.sh → 给出该仓可执行命令。"""
    prompt = _build(monkeypatch, {
        "found": True, "command": "bash scripts/check-flyway.sh",
        "commands": ["bash scripts/check-flyway.sh"],
        "path": "scripts/check-flyway.sh", "detail": "fallback_scripts", "pr_commands": [],
    })
    assert "已按被审 head 预探测" in prompt
    assert "`bash scripts/check-flyway.sh`" in prompt
    assert "标准降级" not in prompt


def test_qa_prompt_prefers_scene_mapping(monkeypatch):
    """映射存在 → 列出映射命令并声明优先于自动探测（不再探测）。"""
    prompt = _build(monkeypatch, AssertionError("mapped plan must skip probe"), mapped=[
        "mvn -o compile", "bash scripts/check-flyway.sh"])
    assert "优先于自动探测" in prompt
    assert "`mvn -o compile`" in prompt
    assert "`bash scripts/check-flyway.sh`" in prompt


def test_qa_prompt_degrades_when_probe_misses(monkeypatch):
    prompt = _build(monkeypatch, {
        "found": False, "path": "", "command": "", "commands": [],
        "detail": "not_found", "pr_commands": [],
    })
    assert "门禁入口探测未命中" in prompt
    assert "未发现门禁脚本，采用 <替代验证方式>" in prompt
    assert "gate_probe_missing: scripts/run-checks.sh" in prompt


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
        pipeline_port, "probe_gate_entry",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sre must not probe")))
    from src.kernel.prompt_builder import build_devops_agent_prompt
    prompt = build_devops_agent_prompt(_qa_review_evt(), [], "", ["sre"], agent_type="sre")
    assert "PR 审查门禁" not in prompt