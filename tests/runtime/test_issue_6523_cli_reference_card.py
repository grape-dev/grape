"""Issue #6523：soul-only 节点物化职责 CLI 命令卡（worker + direct 两链）。

看护点：
- soul-only（skill 空 + Soul 标记）→ 卡落到 ``<skills>/.skills/_cli-reference/``，
  prompt 恰一行指针，DEVOPS_SKILLS_DIR 注入；
- skill 节点 / 老场景（无 Soul）→ 零卡、零指针，prompt 逐字节不变；
- 缺资产 → 降级不阻断，日志留痕 ``cli_reference_card_missing``；
- direct 链同样覆盖，且复用 unbound 技能一致性结论。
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


def _assets(tmp_path, with_card=True):
    d = tmp_path / "assets"
    d.mkdir()
    if with_card:
        (d / "cli-reference-coding.md").write_text(CARD, encoding="utf-8")
    return str(d)


def _task(**kw):
    task = {"id": "t1", "skill": "", "skill_files": "{}", "agent_type": "coding"}
    task.update(kw)
    return task


def test_soul_only_worker_materializes_card_and_pointer(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {"GRAPE_SOUL_NODE": "1"}
    prompt = _materialize_worker_skill(_task(), env, "BASE", skill_dir)

    card = os.path.join(skill_dir, "_cli-reference", "cli-reference-coding.md")
    with open(card, encoding="utf-8") as f:
        assert f.read() == CARD
    assert prompt.startswith("BASE")
    assert prompt.count(POINTER_HEAD) == 1
    assert card in prompt
    assert "——动手前用 read 工具按需查阅；认证与安装说明在文件头部。" in prompt
    assert POINTER_TAIL in prompt
    assert env["DEVOPS_SKILLS_DIR"] == skill_dir


def test_skill_node_has_no_card_or_pointer(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {"GRAPE_SOUL_NODE": "1"}
    files = {"demo": {"SKILL.md": "# demo",
                      "references/grape-cli-reference.md": "# cli"}}
    prompt = _materialize_worker_skill(
        _task(skill="demo", skill_files=json.dumps(files)), env, "BASE", skill_dir)

    assert not os.path.isdir(os.path.join(skill_dir, "_cli-reference"))
    assert POINTER_HEAD not in prompt


def test_old_scene_prompt_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    skill_dir = str(tmp_path / ".skills")
    env = {}
    prompt = _materialize_worker_skill(_task(), env, "BASE", skill_dir)

    assert prompt == "BASE"
    assert not os.path.isdir(os.path.join(skill_dir, "_cli-reference"))


def test_missing_card_degrades_with_trace(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path, with_card=False))
    skill_dir = str(tmp_path / ".skills")
    env = {"GRAPE_SOUL_NODE": "1"}
    with caplog.at_level(logging.WARNING):
        prompt = _materialize_worker_skill(_task(), env, "BASE", skill_dir)

    assert prompt == "BASE"
    assert "cli_reference_card_missing" in caplog.text
    assert "agent_type=coding" in caplog.text
    assert not os.path.isdir(os.path.join(skill_dir, "_cli-reference"))


def test_direct_soul_only_materializes_card(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_CLI_REFERENCE_ASSETS_DIR", _assets(tmp_path))
    from src.domains.runtime.engine import service
    monkeypatch.setattr(service, "collect_knowledge_files",
                        lambda *a, **k: {"project_info": {}, "knowledge": {}})
    ws = str(tmp_path / "ws")
    evt = {"_soul": "you are a reviewer"}

    prompt = _materialize_direct_workdir(
        ws, "gitcode:o/r", "coding", "", evt, "", "BASE {{SKILL_DIR}}")

    card = os.path.join(ws, ".skills", "_cli-reference", "cli-reference-coding.md")
    assert os.path.isfile(card)
    assert prompt.count(POINTER_HEAD) == 1
    assert POINTER_TAIL in prompt
    assert "{{SKILL_DIR}}" not in prompt
    assert evt[sm.SKILL_CONSISTENCY_KEY]["ok"] is True
    assert evt[sm.SKILL_CONSISTENCY_KEY]["source"] == "unbound"


def test_committed_assets_cover_all_roles():
    for role in sm.CLI_REFERENCE_ROLES:
        content, source = sm.read_cli_reference_asset(role)
        assert content, f"missing card for {role}: {source}"
        for cmd in ("grape tasks current", "grape tasks complete",
                    "grape git-repo issues comments create"):
            assert cmd in content, f"{role} card lacks {cmd}"


def _load_generator():
    import importlib.util
    path = os.path.join(ROOT, "scripts", "build-cli-reference-cards.py")
    spec = importlib.util.spec_from_file_location("build_cli_reference_cards", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generator_is_idempotent(tmp_path):
    skills = tmp_path / "skills"
    card = skills / "coding" / "s1" / "references" / "grape-cli-reference.md"
    card.parent.mkdir(parents=True)
    card.write_text(
        "```bash\ngrape tasks current --json-out\ngrape tasks current --json-out\n```\n"
        "| `grape git-repo issues comments create --json '{\"body\":\"x\"}'` | 回贴 |\n",
        encoding="utf-8")
    out = tmp_path / "out"
    gen = _load_generator()

    assert gen.main(["--skills-root", str(skills), "--out-dir", str(out)]) == 0
    first = (out / "cli-reference-coding.md").read_text(encoding="utf-8")
    assert first.count("grape tasks current --json-out") == 1
    assert gen.main(["--skills-root", str(skills), "--out-dir", str(out)]) == 0
    assert (out / "cli-reference-coding.md").read_text(encoding="utf-8") == first
    assert gen.main(["--skills-root", str(skills), "--out-dir", str(out),
                     "--check"]) == 0


def test_is_soul_only_flags():
    assert sm.is_soul_only_task("", env={"GRAPE_SOUL_NODE": "1"}) is True
    assert sm.is_soul_only_task("", evt={"_soul": "persona"}) is True
    assert sm.is_soul_only_task("demo", env={"GRAPE_SOUL_NODE": "1"}) is False
    assert sm.is_soul_only_task("", env={}) is False