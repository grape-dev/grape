"""Issue #6722：CLI 命令卡物化判定扩展为 needs_cli_card 两分支。

看护点：
- 分支 A（soul-only）保持 #6523 口径；
- 分支 B（skill 非空且技能包未自带 CLI 指导文件）在 worker 与 direct 两链都发卡 + 指针；
- 官方技能自带任一 CLI 指导文件 → 不发卡、prompt 逐字节不变；
- references 目录缺失按无自带处理（fail-open 发卡）；
- 非 CLI_REFERENCE_ROLES 角色降级不阻断并留痕 cli_reference_card_missing。
"""
import json
import logging
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine import skill_materialize as sm
from src.domains.runtime.engine.agent import _materialize_worker_skill
from src.domains.runtime.pipeline.event_pipeline import _materialize_direct_workdir

CARD = "# grape CLI 命令全集（coding）\n\ngrape tasks complete --json '{}'\n"
POINTER_HEAD = "grape CLI 命令全集（本职责）"
POINTER_TAIL = ("涉及平台操作（建 PR / 评论 / 查任务 / 收尾等）时，"
                "一律用本卡中的 grape 命令执行。")


def _assets(tmp_path):
    d = tmp_path / "assets"
    d.mkdir()
    (d / "cli-reference-coding.md").write_text(CARD, encoding="utf-8")
    (d / "cli-reference-mystery.md").write_text(CARD, encoding="utf-8")
    return str(d)


def _skill_files(with_reference=False):
    files = {"ext-skill": {"SKILL.md": "# ext-skill"}}
    if with_reference:
        files["ext-skill"]["references/grape-cli-reference.md"] = "# cli"
    return json.dumps(files)


def _task(**kw):
    task = {"id": "t1", "skill": "", "skill_files": "{}", "agent_type": "coding"}
    task.update(kw)
    return task


def test_needs_cli_card_soul_only_branch():
    result = sm.needs_cli_card("", "/skills", "coding",
                               env={"GRAPE_SOUL_NODE": "1"})
    assert result["needs"] is True
    assert result["branch"] == "soul_only"


def test_needs_cli_card_external_skill_branch(tmp_path):
    result = sm.needs_cli_card("ext-skill", str(tmp_path / ".skills"), "coding")
    assert result["needs"] is True
    assert result["branch"] == "external_skill"
    assert "references" in result["detail"]


def test_needs_cli_card_official_skill_not_hit(tmp_path):
    skill_dir = tmp_path / ".skills"
    refs = skill_dir / "ext-skill" / "references"
    refs.mkdir(parents=True)
    for shipped in sm.CLI_REFERENCE_SHIPPED_FILES:
        (refs / shipped).write_text("# cli", encoding="utf-8")
        result = sm.needs_cli_card("ext-skill", str(skill_dir), "coding")
        assert result["needs"] is False
        (refs / shipped).unlink()


def test_needs_cli_card_missing_references_fail_open(tmp_path):
    result = sm.needs_cli_card("ext-skill", str(tmp_path / ".skills"), "coding")
    assert result["needs"] is True
    assert "missing" in result["detail"]


def test_worker_external_skill_materializes_card(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {}
    prompt = _materialize_worker_skill(
        _task(skill="ext-skill", skill_files=_skill_files()), env, "BASE", skill_dir)

    card = os.path.join(skill_dir, "_cli-reference", "cli-reference-coding.md")
    with open(card, encoding="utf-8") as f:
        assert f.read() == CARD
    assert prompt.count(POINTER_HEAD) == 1
    assert card in prompt
    assert POINTER_TAIL in prompt
    assert env["DEVOPS_SKILLS_DIR"] == skill_dir


def test_worker_official_skill_prompt_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {}
    prompt = _materialize_worker_skill(
        _task(skill="ext-skill", skill_files=_skill_files(with_reference=True)),
        env, "BASE", skill_dir)

    assert prompt == "BASE"
    assert not os.path.isdir(os.path.join(skill_dir, "_cli-reference"))


def test_worker_non_role_degrades_with_trace(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {}
    with caplog.at_level(logging.WARNING):
        prompt = _materialize_worker_skill(
            _task(skill="ext-skill", skill_files=_skill_files(),
                  agent_type="mystery"),
            env, "BASE", skill_dir)

    assert prompt == "BASE"
    assert "cli_reference_card_missing" in caplog.text
    assert "agent_type=mystery" in caplog.text
    assert not os.path.isdir(os.path.join(skill_dir, "_cli-reference"))


def _direct_skill_dir(tmp_path, with_reference=False):
    d = tmp_path / "source" / "ext-skill"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("# ext-skill", encoding="utf-8")
    if with_reference:
        refs = d / "references"
        refs.mkdir()
        (refs / "grape-cli-installation.md").write_text("# cli", encoding="utf-8")
    return str(d)


def _direct(ws, evt, skill_name, tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    import src.kernel.config as cfg
    monkeypatch.setattr(cfg, "resolve_official_skill_path", lambda name: "")
    from src.domains.runtime.engine import service
    monkeypatch.setattr(service, "collect_knowledge_files",
                        lambda *a, **k: {"project_info": {}, "knowledge": {}})
    evt.setdefault("_skill_id", 0)
    return _materialize_direct_workdir(
        ws, "gitcode:o/r", "coding", skill_name, evt, "", "BASE {{SKILL_DIR}}")


def test_direct_external_skill_materializes_card(tmp_path, monkeypatch):
    ws = str(tmp_path / "ws")
    evt = {"_skill_path": _direct_skill_dir(tmp_path)}
    prompt = _direct(ws, evt, "ext-skill", tmp_path, monkeypatch)

    card = os.path.join(ws, ".skills", "_cli-reference", "cli-reference-coding.md")
    assert os.path.isfile(card)
    assert prompt.count(POINTER_HEAD) == 1
    assert POINTER_TAIL in prompt
    assert "{{SKILL_DIR}}" not in prompt


def test_direct_official_skill_prompt_unchanged(tmp_path, monkeypatch):
    ws = str(tmp_path / "ws")
    evt = {"_skill_path": _direct_skill_dir(tmp_path, with_reference=True)}
    prompt = _direct(ws, evt, "ext-skill", tmp_path, monkeypatch)

    assert prompt == "BASE " + os.path.join(ws, ".skills")
    assert not os.path.isdir(os.path.join(ws, ".skills", "_cli-reference"))


def test_direct_and_worker_external_skill_consistent(tmp_path, monkeypatch):
    ws = str(tmp_path / "ws")
    evt = {"_skill_path": _direct_skill_dir(tmp_path)}
    direct_prompt = _direct(ws, evt, "ext-skill", tmp_path, monkeypatch)

    worker_dir = str(tmp_path / "worker-skills")
    worker_prompt = _materialize_worker_skill(
        _task(skill="ext-skill", skill_files=_skill_files()), {}, "BASE", worker_dir)

    assert POINTER_TAIL in direct_prompt
    assert POINTER_TAIL in worker_prompt
    assert direct_prompt.count(POINTER_HEAD) == worker_prompt.count(POINTER_HEAD) == 1


def test_worker_fallback_official_checker_no_card(tmp_path, monkeypatch):
    """CS5-16：#617 异名回退物化**自带 CLI references** 的官方检查器（qa-cli）后，
    判定必须用实际落盘名——不因请求名 references 缺失而 fail-open 多发卡。"""
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {}
    # 主物化失败（请求名 missing-name 无 skill_files）→ #617 回退到异名官方检查器
    import src.domains.mgmt.public as mgmt_public
    checker_dir = tmp_path / "official" / "qa-cli"
    (checker_dir / "references").mkdir(parents=True)
    (checker_dir / "SKILL.md").write_text("# qa-cli", encoding="utf-8")
    (checker_dir / "references" / "grape-cli-reference.md").write_text("# cli",
                                                                     encoding="utf-8")
    monkeypatch.setattr(mgmt_public, "resolve_official_checker_skill",
                        lambda at: {"skill_name": "qa-cli", "id": 42})
    monkeypatch.setattr(mgmt_public, "get_skill_path",
                        lambda sid: str(checker_dir / "SKILL.md"))
    prompt = _materialize_worker_skill(
        _task(skill="missing-name", skill_files="{}"), env, "BASE", skill_dir)

    assert not os.path.isdir(os.path.join(skill_dir, "_cli-reference"))
    assert POINTER_HEAD not in prompt
    # 回退说明（fallback Notice）仍在，功能语义不变
    assert "Skill Materialization Notice" in prompt


def test_direct_fallback_official_checker_no_card(tmp_path, monkeypatch):
    """CS5-16 direct 链同口径：异名回退后判定用落盘名，不发卡。"""
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    ws = str(tmp_path / "ws")
    import src.domains.mgmt.public as mgmt_public
    checker_dir = tmp_path / "official" / "qa-cli"
    (checker_dir / "references").mkdir(parents=True)
    (checker_dir / "SKILL.md").write_text("# qa-cli", encoding="utf-8")
    (checker_dir / "references" / "grape-cli-reference.md").write_text("# cli",
                                                                     encoding="utf-8")
    monkeypatch.setattr(mgmt_public, "resolve_official_checker_skill",
                        lambda at: {"skill_name": "qa-cli", "id": 42})
    monkeypatch.setattr(mgmt_public, "get_skill_path",
                        lambda sid: str(checker_dir / "SKILL.md"))
    evt = {"_skill_path": ""}
    prompt = _materialize_direct_workdir(
        ws, "gitcode:o/r", "coding", "missing-name", evt, "", "BASE {{SKILL_DIR}}")

    assert not os.path.isdir(os.path.join(ws, ".skills", "_cli-reference"))
    assert POINTER_HEAD not in prompt
    assert "{{SKILL_DIR}}" not in prompt


def test_pointer_lines_separated_and_neutral(tmp_path, monkeypatch):
    """CS2-07：指针追加半句独立成行；措辞不绑定「技能中」（soul-only 无技能）。"""
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {}
    prompt = _materialize_worker_skill(
        _task(skill="ext-skill", skill_files=_skill_files()), env, "BASE", skill_dir)

    assert "在文件头部。\n涉及平台操作" in prompt
    assert "技能中提到的平台操作" not in prompt
