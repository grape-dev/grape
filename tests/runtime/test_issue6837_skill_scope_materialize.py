# -*- coding: utf-8 -*-
"""Issue #6837：同名 skill 跨 scope 物化确定化（#21233 复发治本）。

覆盖验收口径：
- 同名 user + repo 两档进入同一 skills_root → 两个不同目录，内容不互相覆盖；
- 同一档重复物化幂等；
- 升级兼容：仅旧 `<name>` 目录时仍可解析到内容；
- 跨档校验：绑定档未物化、仅存在同名其它档 → 判不一致。
"""
import os

import pytest

from src.domains.runtime.engine import skill_materialize as sm


def _files(marker: str) -> dict:
    return {
        "SKILL.md": f"---\nname: demo-skill\n---\n# demo {marker}\n",
        "references/runbook.md": f"runbook {marker}",
    }


@pytest.fixture
def skills_root(tmp_path):
    d = tmp_path / ".skills"
    d.mkdir()
    return str(d)


def test_same_name_user_and_repo_do_not_overwrite(skills_root):
    ok_u, r_u = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("user"), scope="user", owner_id="1001")
    ok_r, r_r = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("repo"), scope="repo",
        owner_id="gitcode:o/r")
    assert ok_u, r_u
    assert ok_r, r_r

    user_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", "user", "1001")
    repo_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", "repo",
                                           "gitcode:o/r")
    assert user_dir != repo_dir
    with open(os.path.join(user_dir, "SKILL.md"), encoding="utf-8") as f:
        assert "demo user" in f.read()
    with open(os.path.join(repo_dir, "SKILL.md"), encoding="utf-8") as f:
        assert "demo repo" in f.read()

    assert sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="user", owner_id="1001")["reason"] == \
        "bound skill materialized"
    assert sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="gitcode:o/r")["reason"] == \
        "bound skill materialized"


def test_repeated_materialize_same_scope_is_idempotent(skills_root):
    ok1, _ = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("v1"), scope="repo", owner_id="o/r")
    ok2, _ = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("v1"), scope="repo", owner_id="o/r")
    assert ok1 and ok2
    dirs = [p for p in os.listdir(skills_root) if not p.startswith(sm.TMP_PREFIX)]
    assert dirs == [sm.materialized_dir_name("repo", "o/r", "demo-skill")]
    assert not [p for p in os.listdir(skills_root) if p.startswith(sm.TMP_PREFIX)]
    with open(os.path.join(skills_root, dirs[0], "SKILL.md"), encoding="utf-8") as f:
        assert "demo v1" in f.read()


def test_legacy_name_dir_still_resolves_for_read(skills_root):
    # 升级期仅有旧 `<name>` 目录：按档读取应回退旧目录（兼容读）。
    legacy = os.path.join(skills_root, "demo-skill")
    os.makedirs(os.path.join(legacy, "references"))
    with open(os.path.join(legacy, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# legacy\n")
    assert sm.resolve_materialized_dir(
        skills_root, "demo-skill", "repo", "o/r") == legacy
    assert sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="o/r")["reason"] == \
        "bound skill materialized"


def test_cross_scope_not_treated_as_materialized(skills_root):
    ok, r = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("user"), scope="user", owner_id="1001")
    assert ok, r
    # 绑定 repo 档，仅有同名 user 档 → 不得判「bound skill materialized」。
    sv = sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="o/r")
    assert sv["ok"] is False
    assert sv["source"] == "scope_mismatch"
    assert sv["reason"] != "bound skill materialized"


def _collide_both_tiers(skills_root: str) -> str:
    """同名 user + repo 两档并存入同一 root，返回 repo 档目录。"""
    ok_u, r_u = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("user"), scope="user", owner_id="1001")
    ok_r, r_r = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("repo"), scope="repo",
        owner_id="gitcode:o/r")
    assert ok_u, r_u
    assert ok_r, r_r
    return sm.resolve_materialized_dir(skills_root, "demo-skill", "repo",
                                       "gitcode:o/r")


def test_prompt_path_points_at_bound_tier_when_names_collide(skills_root):
    """读侧漏传档位时 prompt 会指回不存在的 `<root>/<name>`（#4186 症状回落）。"""
    from src.domains.runtime.engine import agent as runtime_agent

    repo_dir = _collide_both_tiers(skills_root)
    prompt = (f"Skill file: {skills_root}/demo-skill/SKILL.md\n"
              f"Skill content location: DEVOPS_SKILLS_DIR environment variable points "
              f"to the same directory as {skills_root}; layout: demo-skill/SKILL.md "
              f"(main) plus demo-skill/references/ files under the same directory.\n")
    task = {"skill": "demo-skill", "skill_scope": "repo",
            "skill_owner": "gitcode:o/r"}

    out = runtime_agent._normalize_prompt_skill_path(task, {}, prompt, skills_root)

    assert f"Skill file: {repo_dir}/SKILL.md" in out
    assert f"layout: {os.path.basename(repo_dir)}/SKILL.md" in out
    assert f"Skill file: {skills_root}/demo-skill/SKILL.md" not in out
    assert "(degraded)" not in out


def test_requeue_ready_uses_bound_tier_when_names_collide(skills_root):
    """requeue 就绪预检不带档位时把已物化的档位判 not_ready（REQUEUE 误重派）。"""
    from src.domains.runtime.engine import scheduler

    _collide_both_tiers(skills_root)
    assert scheduler._skill_materialized_ready(
        skills_root, "demo-skill", scope="repo", owner_id="gitcode:o/r") is True
    assert scheduler._assert_requeue_workspace_ready(
        os.path.dirname(skills_root), is_git=False, skill_root=skills_root,
        skill_name="demo-skill", scope="repo", owner_id="gitcode:o/r") == []


def test_cli_card_not_emitted_when_pack_ships_reference_across_tiers(skills_root):
    """同名跨档并存时按名探测找不到 references，会误判 external_skill 而多发包卡。"""
    files = dict(_files("repo"))
    files["references/grape-cli-reference.md"] = "cli reference"
    for scope, owner in (("user", "1001"), ("repo", "gitcode:o/r")):
        ok, r = sm.materialize_skill_files_atomic(
            skills_root, "demo-skill", files, scope=scope, owner_id=owner)
        assert ok, r

    verdict = sm.needs_cli_card("demo-skill", skills_root, "coding",
                                scope="repo", owner_id="gitcode:o/r")
    assert verdict["needs"] is False, verdict["detail"]


def test_autopilot_prompt_zh_lines_point_at_bound_tier(skills_root):
    """远端 autopilot 的中文技能行不纳入同源化时同样读不到档位目录（scheduler 模板）。"""
    from src.domains.runtime.engine import agent as runtime_agent

    repo_dir = _collide_both_tiers(skills_root)
    subdir = os.path.basename(repo_dir)
    prompt = (f"## Skill: demo-skill\n"
              f"Skill 文件：{skills_root}/demo-skill/SKILL.md\n"
              f"技能内容位置：环境变量 DEVOPS_SKILLS_DIR 与 {skills_root} 指向同一目录；"
              f"布局为 demo-skill/SKILL.md（主文件）与 demo-skill/references/ "
              f"参考文件（同目录下）。\n")
    task = {"skill": "demo-skill", "skill_scope": "repo",
            "skill_owner": "gitcode:o/r"}

    out = runtime_agent._normalize_prompt_skill_path(task, {}, prompt, skills_root)

    assert f"Skill 文件：{repo_dir}/SKILL.md" in out
    assert f"布局为 {subdir}/SKILL.md（主文件）与 {subdir}/references/" in out


def test_sandbox_egress_policy_probes_tier_dir(skills_root, monkeypatch):
    """沙箱出网策略按技能名探测 `.skills/<name>/SKILL.md` 时会丢失 egress 声明。"""
    import src.domains.runtime.agents.sandbox.isolation.policy as policy

    files = {"SKILL.md": "---\nname: demo-skill\negress:\n  - host: api.example.com\n"
                         "    type: domain\n    ports: [443]\n---\nbody\n"}
    ok, r = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", files, scope="repo", owner_id="gitcode:o/r")
    assert ok, r
    seen = {}
    monkeypatch.setenv("SANDBOX_EGRESS_ENABLED", "1")
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: "")
    monkeypatch.setattr(policy.PolicyEngine, "apply",
                        lambda self, **kw: seen.update(kw) or "policy")

    assert policy.load_skill_egress(
        "demo-skill", 0, cwd=os.path.dirname(skills_root)) == "policy"
    assert seen["skill_dir"] == sm.resolve_materialized_dir(
        skills_root, "demo-skill", "repo", "gitcode:o/r")


def test_sandbox_egress_policy_resolves_tier_by_skill_id(skills_root, monkeypatch):
    """非 0 skill_id 才走「技能行解析档位」分支；同名跨档并存时它必须命中绑定档。"""
    import src.domains.runtime.agents.sandbox.isolation.policy as policy

    files = {"SKILL.md": "---\nname: demo-skill\negress:\n  - host: api.example.com\n"
                         "    type: domain\n    ports: [443]\n---\nbody\n"}
    for scope, owner in (("user", "1001"), ("repo", "gitcode:o/r")):
        ok, r = sm.materialize_skill_files_atomic(
            skills_root, "demo-skill", files, scope=scope, owner_id=owner)
        assert ok, r
    seen = {}
    monkeypatch.setenv("SANDBOX_EGRESS_ENABLED", "1")
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: "")
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_path",
                        lambda *_a, **_k: "")
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id",
                        lambda _sid: {"id": _sid, "scope": "repo",
                                      "owner_id": "gitcode:o/r"})
    monkeypatch.setattr(policy.PolicyEngine, "apply",
                        lambda self, **kw: seen.update(kw) or "policy")

    assert policy.load_skill_egress(
        "demo-skill", 4711, cwd=os.path.dirname(skills_root)) == "policy"
    assert seen["skill_dir"] == sm.resolve_materialized_dir(
        skills_root, "demo-skill", "repo", "gitcode:o/r")


def _official_pack(tmp_path, skill_name: str = "demo-skill") -> str:
    """构造官方技能包（目录名即落盘名），返回其 SKILL.md 路径。"""
    d = tmp_path / "official" / skill_name
    (d / "references").mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {skill_name}\n---\n# official {skill_name}\n", encoding="utf-8")
    (d / "references" / "runbook.md").write_text("official runbook", encoding="utf-8")
    return str(d / "SKILL.md")


def _tier_prompt(root: str, name: str) -> str:
    return (f"Skill file: {root}/{name}/SKILL.md\n"
            f"Skill content location: DEVOPS_SKILLS_DIR environment variable points to "
            f"the same directory as {root}; layout: {name}/SKILL.md (main) plus "
            f"{name}/references/ files under the same directory.\n"
            f"Skill 文件：{root}/{name}/SKILL.md\n"
            f"布局为 {name}/SKILL.md（主文件）与 {name}/references/ 参考文件（同目录下）。\n")


@pytest.mark.parametrize("scope,owner", [("repo", "gitcode:o/r"), ("user", "1001")])
def test_bound_tier_primary_failure_degrades_without_official_fallback(
        skills_root, tmp_path, monkeypatch, scope, owner):
    """user/repo 档主来源失败 + 同名官方包：degraded + FALLBACK.md，不执行官方包。"""
    import asyncio

    from src.domains.runtime.engine import agent as runtime_agent

    official_md = _official_pack(tmp_path)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: official_md)
    task = {"skill": "demo-skill", "skill_scope": scope,
            "skill_owner": owner, "agent_type": "coding"}
    env = {}

    prompt = runtime_agent._materialize_worker_skill(
        task, env, _tier_prompt(skills_root, "demo-skill"), skills_root)

    official_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", "official")
    assert not os.path.isfile(os.path.join(official_dir, "SKILL.md"))
    bound_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", scope, owner)
    assert os.path.isfile(os.path.join(bound_dir, sm.FALLBACK_FILENAME))
    assert not os.path.isfile(os.path.join(bound_dir, "SKILL.md"))
    assert f"to restore `{bound_dir}`" in prompt
    assert f"to restore `{skills_root}/demo-skill`" not in prompt
    assert not task.get("skill_fallback")
    assert not (task.get("_skill_materialize_meta") or {}).get("source")

    out = runtime_agent._normalize_prompt_skill_path(task, env, prompt, skills_root)
    assert "(degraded)" in out
    assert f"Skill file: {official_dir}/SKILL.md" not in out

    class _Client:
        def __init__(self):
            self.msgs = []

        async def report_messages(self, _tid, msgs):
            self.msgs.extend(msgs)

    class _Res:
        def dispose(self):
            pass

    client = _Client()
    gate = asyncio.run(runtime_agent._skill_consistency_gate(
        client, "tid-1", task, skills_root, _Res()))
    assert gate is None
    source = client.msgs[0]["data"]["skill_source"]
    assert source["source"] == "degraded_recovery"
    assert source["ok"] is True


@pytest.mark.parametrize("scope,owner", [("official", ""), ("", "")])
def test_same_name_official_fallback_allowed_for_official_or_untiered_payload(
        skills_root, tmp_path, monkeypatch, scope, owner):
    """同名官方回退仅限 official 档或无档位旧载荷，落盘后读侧可用。"""
    from src.domains.runtime.engine import agent as runtime_agent

    official_md = _official_pack(tmp_path)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: official_md)
    task = {"skill": "demo-skill", "agent_type": "coding"}
    if scope:
        task["skill_scope"] = scope
        task["skill_owner"] = owner
    env = {}

    prompt = runtime_agent._materialize_worker_skill(
        task, env, _tier_prompt(skills_root, "demo-skill"), skills_root)

    actual_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", scope, owner)
    assert os.path.isfile(os.path.join(actual_dir, "SKILL.md"))
    assert task["skill_fallback"] == {"skill_name": "demo-skill", "skill_id": 0}
    assert (task["_skill_materialize_meta"]["source"]["scope"] == "official")

    out = runtime_agent._normalize_prompt_skill_path(task, env, prompt, skills_root)
    assert f"Skill file: {actual_dir}/SKILL.md" in out
    assert "(degraded)" not in out


def test_gate_self_heal_does_not_backfill_bound_tier(skills_root, tmp_path, monkeypatch):
    """user/repo 绑定档门禁失败时，自愈不得按名把官方包复制进绑定档。"""
    import asyncio

    from src.domains.runtime.engine import agent as runtime_agent

    official_md = _official_pack(tmp_path)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: official_md)
    ok, r = sm.materialize_skill_dir_atomic(
        skills_root, "demo-skill", os.path.dirname(official_md),
        scope=sm.SCOPE_OFFICIAL)
    assert ok, r
    task = {"skill": "demo-skill", "skill_scope": "repo",
            "skill_owner": "gitcode:o/r"}

    class _Client:
        def __init__(self):
            self.msgs = []

        async def report_messages(self, _tid, msgs):
            self.msgs.extend(msgs)

    class _Res:
        def __init__(self):
            self.disposed = False

        def dispose(self):
            self.disposed = True

    gate = asyncio.run(runtime_agent._skill_consistency_gate(
        _Client(), "tid-2", task, skills_root, _Res()))
    assert gate and "[skill_mismatch]" in gate.get("_error", "")
    bound_dir = os.path.join(
        skills_root, sm.materialized_dir_name("repo", "gitcode:o/r", "demo-skill"))
    assert not os.path.exists(bound_dir)


def test_untiered_payload_binding_uses_materialized_scope_without_declared_fallback(
        skills_root, tmp_path):
    """无档位旧载荷未声明回退名时，读侧仍按写侧落盘档位定位，不得回落到 degraded。"""
    from src.domains.runtime.engine import agent as runtime_agent

    ok_o, r_o = sm.materialize_skill_dir_atomic(
        skills_root, "demo-skill", os.path.dirname(_official_pack(tmp_path)),
        scope=sm.SCOPE_OFFICIAL)
    assert ok_o, r_o
    ok_u, r_u = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("user"), scope="user", owner_id="1001")
    assert ok_u, r_u
    task = {"skill": "demo-skill",
            "_skill_materialize_meta": {"source": {"scope": "official",
                                                  "skill_id": 0}}}

    out = runtime_agent._normalize_prompt_skill_path(
        task, {}, _tier_prompt(skills_root, "demo-skill"), skills_root)

    official_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", "official")
    assert f"Skill file: {official_dir}/SKILL.md" in out
    assert "(degraded)" not in out


def test_bound_tier_prompt_does_not_bind_to_official_package(skills_root, tmp_path):
    """绑定 user/repo 档未物化时，即使同名 official 档存在也不得绑定官方内容。"""
    from src.domains.runtime.engine import agent as runtime_agent

    ok, r = sm.materialize_skill_dir_atomic(
        skills_root, "demo-skill", os.path.dirname(_official_pack(tmp_path)),
        scope=sm.SCOPE_OFFICIAL)
    assert ok, r
    task = {"skill": "demo-skill", "skill_scope": "repo",
            "skill_owner": "gitcode:o/r",
            "_skill_materialize_meta": {"source": {"scope": "official",
                                                  "skill_id": 0}}}

    out = runtime_agent._normalize_prompt_skill_path(
        task, {}, _tier_prompt(skills_root, "demo-skill"), skills_root)

    official_dir = sm.resolve_materialized_dir(skills_root, "demo-skill", "official")
    assert "(degraded)" in out
    assert f"Skill file: {official_dir}/SKILL.md" not in out


def test_direct_bound_tier_degrades_without_official_fallback(tmp_path, monkeypatch):
    """direct 链绑定 user/repo 档主来源缺失：degraded + 档位目录 FALLBACK.md，不落官方包。"""
    from src.domains.runtime.pipeline import event_pipeline as ep

    official_md = _official_pack(tmp_path)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: official_md)
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id",
                        lambda sid: {"id": sid, "scope": "repo",
                                     "owner_id": "gitcode:o/r", "file_path": ""})
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_path",
                        lambda *_a, **_k: "")
    monkeypatch.setattr("src.domains.runtime.engine.service.collect_knowledge_files",
                        lambda *_a, **_k: {})
    monkeypatch.setattr("src.domains.runtime.issues_center.collect_task_attachments",
                        lambda *_a, **_k: [])
    ws = tmp_path / "ws"
    ws.mkdir()
    evt = {"_skill_id": 4711, "_skill_path": ""}

    out = ep._materialize_direct_workdir(
        str(ws), "gitcode:o/r", "coding", "demo-skill", evt, "", "prompt",
        engine_name="")

    mat = evt.get("_skill_materialize") or {}
    assert mat.get("status") == "degraded"
    assert "(degraded)" in out
    skill_root = os.path.join(str(ws), ".skills")
    official_dir = sm.resolve_materialized_dir(skill_root, "demo-skill", "official")
    assert not os.path.isfile(os.path.join(official_dir, "SKILL.md"))
    bound_dir = sm.resolve_materialized_dir(
        skill_root, "demo-skill", "repo", "gitcode:o/r")
    assert os.path.isfile(os.path.join(bound_dir, sm.FALLBACK_FILENAME))
    sv = evt.get(sm.SKILL_CONSISTENCY_KEY) or {}
    assert sv.get("ok") is True
    assert sv.get("source") == "degraded_recovery"


def test_direct_chain_layout_lines_point_at_materialized_dir(tmp_path, monkeypatch):
    """direct 链只替换绝对路径时，相对 layout 行仍指旧名 → references 读取落空。"""
    from src.domains.runtime.pipeline import event_pipeline as ep

    official_md = _official_pack(tmp_path)
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: official_md)
    monkeypatch.setattr("src.domains.runtime.engine.service.collect_knowledge_files",
                        lambda *_a, **_k: {})
    monkeypatch.setattr("src.domains.runtime.issues_center.collect_task_attachments",
                        lambda *_a, **_k: [])
    ws = tmp_path / "ws"
    ws.mkdir()

    out = ep._materialize_direct_workdir(
        str(ws), "gitcode:o/r", "coding", "demo-skill", {}, "",
        _tier_prompt("{{SKILL_DIR}}", "demo-skill"), engine_name="")

    actual = sm.resolve_materialized_dir(
        os.path.join(str(ws), ".skills"), "demo-skill", "official")
    subdir = os.path.basename(actual)
    assert os.path.isfile(os.path.join(actual, "SKILL.md"))
    assert f"Skill file: {actual}/SKILL.md" in out
    assert f"layout: {subdir}/SKILL.md (main) plus {subdir}/references/" in out
    assert f"布局为 {subdir}/SKILL.md（主文件）与 {subdir}/references/" in out
    assert "layout: demo-skill/SKILL.md" not in out


def test_owner_slug_normalized_collision_keeps_both_packs(skills_root):
    """可见片段相同（`org/foo-bar` vs `org-foo/bar`）也必须落不同目录，否则仍互相覆盖。"""
    owner_a, owner_b = "gitcode:foo/bar-baz", "gitcode:foo-bar/baz"
    for owner, marker in ((owner_a, "a"), (owner_b, "b")):
        ok, r = sm.materialize_skill_files_atomic(
            skills_root, "demo-skill", _files(marker), scope="repo",
            owner_id=owner)
        assert ok, r

    dir_a = sm.resolve_materialized_dir(skills_root, "demo-skill", "repo", owner_a)
    dir_b = sm.resolve_materialized_dir(skills_root, "demo-skill", "repo", owner_b)
    assert dir_a != dir_b
    with open(os.path.join(dir_a, "SKILL.md"), encoding="utf-8") as f:
        assert "demo a" in f.read()
    with open(os.path.join(dir_b, "SKILL.md"), encoding="utf-8") as f:
        assert "demo b" in f.read()
    # 反解按固定分段还原技能名：owner 自带 `__` 也不得错位到 name。
    escaped = sm.materialized_dir_name("repo", "gitcode:o__x/y", "demo-skill")
    assert sm.parse_materialized_dir_name(escaped)[0] == "repo"
    assert sm.parse_materialized_dir_name(escaped)[2] == "demo-skill"


def test_gate_rematerialize_reverify_keeps_bound_tier(skills_root, tmp_path, monkeypatch):
    """重拉落地后的二次复验仍按绑定档判定（Issue #6837 第8轮 F1）。

    同名跨档目录并存 + .skills 另有异名技能时，无档复验落 local_cache 误拒执行，
    并等满等待预算误记 skill_materialize_timeout；重拉成功也会被门禁拒掉。
    """
    import asyncio

    from src.domains.runtime.engine import agent as runtime_agent
    from src.kernel import batch_fault_metrics as bfm

    ok_o, r_o = sm.materialize_skill_dir_atomic(
        skills_root, "demo-skill", os.path.dirname(_official_pack(tmp_path)),
        scope=sm.SCOPE_OFFICIAL)
    assert ok_o, r_o
    ok_other, r_other = sm.materialize_skill_files_atomic(
        skills_root, "other-skill", _files("other"), scope="repo",
        owner_id="gitcode:o/r")
    assert ok_other, r_other
    registry = tmp_path / "registry" / "demo-skill"
    (registry / "references").mkdir(parents=True)
    (registry / "SKILL.md").write_text(
        "---\nname: demo-skill\n---\n# demo registry\n", encoding="utf-8")
    (registry / "references" / "runbook.md").write_text(
        "registry runbook", encoding="utf-8")

    faults = []
    monkeypatch.setattr(bfm, "fault_inc",
                        lambda name, **_k: faults.append(name))
    monkeypatch.setenv(sm.VERIFY_WAIT_ENV, "0.05")
    task = {"id": "t-6837-reverify", "skill": "demo-skill",
            "skill_scope": "repo", "skill_owner": "gitcode:o/r",
            "skill_path": str(registry)}

    class _Client:
        async def report_messages(self, _tid, _msgs):
            return None

    class _Res:
        def __init__(self):
            self.disposed = False

        def dispose(self):
            self.disposed = True

    res = _Res()
    gate = asyncio.run(runtime_agent._skill_consistency_gate(
        _Client(), "t-6837-reverify", task, skills_root, res))
    assert gate is None
    assert res.disposed is False
    bound_dir = sm.resolve_materialized_dir(
        skills_root, "demo-skill", "repo", "gitcode:o/r")
    assert os.path.isfile(os.path.join(bound_dir, "SKILL.md"))
    assert "skill_materialize_timeout" not in faults


@pytest.mark.parametrize("scope,owner", [("repo", "gitcode:o/r"), ("user", "1001")])
def test_claim_blocks_official_fallback_for_bound_tier(
        tmp_path, monkeypatch, scope, owner):
    from src.domains.runtime.routes import runtime as runtime_mod
    from src.domains.runtime import storage as runtime_storage

    official_md = _official_pack(tmp_path)
    official_zip = os.path.join(os.path.dirname(official_md), "demo-skill.zip")
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id",
                        lambda sid: {"id": sid, "scope": scope,
                                     "owner_id": owner, "file_path": ""})
    monkeypatch.setattr("src.domains.mgmt.public.resolve_official_checker_skill",
                        lambda *_a, **_k: {"id": 0, "skill_name": "demo-skill",
                                           "file_path": official_zip})

    class _FakeStorage:
        def temporary_url(self, key, expires=0):
            return f"url:{key}"

    monkeypatch.setattr(runtime_storage, "get_storage", lambda: _FakeStorage())
    task = {"skill": "demo-skill", "skill_id": 4711, "skill_scope": scope,
            "skill_owner": owner, "agent_type": "coding"}

    runtime_mod._attach_skill_obs(task)

    assert not task.get("skill_fallback")
    assert "skill_key" not in task
    assert "skill_obs_url" not in task
    assert task.get("mode") != "obs"


@pytest.mark.parametrize("scope", ["official", ""])
def test_claim_allows_official_fallback_for_official_or_untiered(
        tmp_path, monkeypatch, scope):
    from src.domains.runtime.routes import runtime as runtime_mod
    from src.domains.runtime import storage as runtime_storage

    official_md = _official_pack(tmp_path)
    official_zip = os.path.join(os.path.dirname(official_md), "demo-skill.zip")
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id",
                        lambda sid: {"id": sid, "scope": scope or "official",
                                     "owner_id": "", "file_path": ""})
    monkeypatch.setattr("src.domains.mgmt.public.resolve_official_checker_skill",
                        lambda *_a, **_k: {"id": 0, "skill_name": "demo-skill",
                                           "file_path": official_zip})

    class _FakeStorage:
        def temporary_url(self, key, expires=0):
            return f"url:{key}"

    monkeypatch.setattr(runtime_storage, "get_storage", lambda: _FakeStorage())
    task = {"skill": "demo-skill", "skill_id": 4711, "agent_type": "coding"}
    if scope:
        task["skill_scope"] = scope

    runtime_mod._attach_skill_obs(task)

    assert task["skill_fallback"] == {"skill_name": "demo-skill", "skill_id": 0}
    assert task["skill_key"] == official_zip
    assert task["skill_obs_url"] == f"url:{official_zip}"
    assert task["mode"] == "obs"


@pytest.mark.parametrize("scope,owner", [("repo", "gitcode:o/r"), ("user", "1001")])
def test_requeue_not_ready_when_only_official_fallback_for_bound_tier(
        skills_root, scope, owner):
    from src.domains.runtime.engine import scheduler

    ok, r = sm.materialize_skill_files_atomic(
        skills_root, "checker-x", _files("official"), scope=sm.SCOPE_OFFICIAL)
    assert ok, r
    scheduler._write_skill_fallback(skills_root, "demo-skill", "checker-x")

    assert scheduler._skill_materialized_ready(
        skills_root, "demo-skill", scope=scope, owner_id=owner) is False
    assert scheduler._skill_materialized_ready(
        skills_root, "demo-skill", fallback_name="checker-x",
        scope=scope, owner_id=owner) is False
    assert scheduler._skill_materialized_ready(
        skills_root, "demo-skill", fallback_name="checker-x",
        scope=sm.SCOPE_OFFICIAL) is True
    assert scheduler._assert_requeue_workspace_ready(
        os.path.dirname(skills_root), is_git=False, skill_root=skills_root,
        skill_name="demo-skill", skill_fallback="checker-x",
        scope=scope, owner_id=owner) == [".skills/demo-skill"]

    ok_b, r_b = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", _files("bound"), scope=scope, owner_id=owner)
    assert ok_b, r_b
    assert scheduler._skill_materialized_ready(
        skills_root, "demo-skill", scope=scope, owner_id=owner) is True


def test_fallback_write_skips_when_legacy_dir_readable(skills_root):
    legacy = os.path.join(skills_root, "demo-skill")
    os.makedirs(legacy)
    with open(os.path.join(legacy, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# legacy\n")
    assert sm.write_skill_fallback(
        skills_root, "demo-skill", "obs down", "fetch",
        scope="repo", owner_id="o/r") is False
    assert sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="o/r")["reason"] == \
        "bound skill materialized"


def test_legacy_readable_dir_plus_tier_fallback_is_degraded(skills_root):
    legacy = os.path.join(skills_root, "demo-skill")
    os.makedirs(legacy)
    with open(os.path.join(legacy, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write("# legacy\n")
    tier = sm.resolve_materialized_dir(
        skills_root, "demo-skill", "repo", "o/r", for_write=True)
    os.makedirs(tier)
    with open(os.path.join(tier, sm.FALLBACK_FILENAME), "w", encoding="utf-8") as f:
        f.write("fallback\n")
    sv = sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="o/r")
    assert sv["ok"] is True
    assert sv["source"] == "degraded_recovery"


def test_fallback_recovery_guide_restores_tier_dir(skills_root, tmp_path, monkeypatch):
    import io
    import json
    import subprocess
    import sys
    import zipfile

    legacy = os.path.join(skills_root, "demo-skill")
    os.makedirs(legacy)
    detail_file = tmp_path / "detail.json"
    monkeypatch.setattr(sm, "SKILL_DETAIL_FILE", str(detail_file))
    assert sm.write_skill_fallback(
        skills_root, "demo-skill", "obs down", "fetch",
        scope="repo", owner_id="gitcode:o/r") is True
    bound = sm.resolve_materialized_dir(
        skills_root, "demo-skill", "repo", "gitcode:o/r", for_write=True)
    with open(os.path.join(bound, sm.FALLBACK_FILENAME), encoding="utf-8") as f:
        notice = f.read()
    assert f"Local directory: {bound}" in notice
    assert sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="gitcode:o/r"
    )["source"] == "degraded_recovery"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo-skill/SKILL.md",
                    "---\nname: demo-skill\n---\n# recovered\n")
        zf.writestr("demo-skill/references/runbook.md", "runbook")
    zip_path = tmp_path / "demo-skill.zip"
    zip_path.write_bytes(buf.getvalue())
    detail_file.write_text(
        json.dumps({"zip_url": zip_path.as_uri()}), encoding="utf-8")

    lines = notice.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.strip() == "python3 - <<'PY'")
    code_lines = []
    for line in lines[start + 1:]:
        if line.strip() == "PY":
            break
        code_lines.append(line[4:] if line.startswith("    ") else line)
    subprocess.run([sys.executable, "-c", "\n".join(code_lines)], check=True)

    restored = sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope="repo", owner_id="gitcode:o/r")
    assert restored["ok"] is True
    assert restored["source"] == "bound"
    assert restored["reason"] == "bound skill materialized"
    assert os.path.isfile(os.path.join(bound, sm.FALLBACK_FILENAME)) is False
    assert os.path.isdir(legacy)


def _recovery_script_from_notice(notice: str) -> str:
    lines = notice.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.strip() == "python3 - <<'PY'")
    code_lines = []
    for line in lines[start + 1:]:
        if line.strip() == "PY":
            break
        code_lines.append(line[4:] if line.startswith("    ") else line)
    return "\n".join(code_lines)


def _run_recovery_script(script: str):
    import subprocess
    import sys

    return subprocess.run([sys.executable, "-c", script],
                          capture_output=True, text=True)


@pytest.mark.parametrize("kind", [
    "top_level_name_mismatch",
    "missing_skill_md",
    "corrupt_zip",
])
def test_fallback_recovery_script_rejects_invalid_archive_preserving_fallback(
        skills_root, tmp_path, monkeypatch, kind):
    import io
    import json
    import zipfile

    scope, owner = "repo", "gitcode:o/r"
    detail_file = tmp_path / "detail.json"
    monkeypatch.setattr(sm, "SKILL_DETAIL_FILE", str(detail_file))
    assert sm.write_skill_fallback(
        skills_root, "demo-skill", "obs down", "fetch",
        scope=scope, owner_id=owner) is True
    bound = sm.resolve_materialized_dir(
        skills_root, "demo-skill", scope, owner, for_write=True)
    with open(os.path.join(bound, sm.FALLBACK_FILENAME),
              encoding="utf-8") as f:
        notice = f.read()

    zip_path = tmp_path / "demo-skill.zip"
    if kind == "corrupt_zip":
        zip_path.write_bytes(b"not a zip archive")
    else:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            if kind == "top_level_name_mismatch":
                zf.writestr("other-name/SKILL.md", "# other\n")
                zf.writestr("other-name/references/runbook.md", "runbook")
            else:
                zf.writestr("demo-skill/references/runbook.md", "runbook")
        zip_path.write_bytes(buf.getvalue())
    detail_file.write_text(
        json.dumps({"zip_url": zip_path.as_uri()}), encoding="utf-8")

    proc = _run_recovery_script(_recovery_script_from_notice(notice))

    assert proc.returncode != 0
    assert os.listdir(bound) == [sm.FALLBACK_FILENAME]
    sv = sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope=scope, owner_id=owner)
    assert sv["ok"] is True
    assert sv["source"] == "degraded_recovery"


def test_prompt_recovery_hint_restores_bound_tier_and_clears_fallback(
        skills_root, tmp_path):
    """prompt 侧恢复指引与 FALLBACK.md 同指绑定档；按指引解压后门禁转 bound。"""
    import io
    import json
    import subprocess
    import sys
    import zipfile

    from src.domains.runtime.engine import agent as runtime_agent

    scope, owner = "repo", "gitcode:o/r"
    task = {"skill": "demo-skill", "skill_scope": scope,
            "skill_owner": owner}
    detail_file = tmp_path / "detail.json"
    old_detail_file = sm.SKILL_DETAIL_FILE
    sm.SKILL_DETAIL_FILE = str(detail_file)
    try:
        bound = sm.resolve_materialized_dir(
            skills_root, "demo-skill", scope, owner, for_write=True)
        legacy = os.path.join(skills_root, "demo-skill")
        assert sm.write_skill_fallback(
            skills_root, "demo-skill", "obs down", "fetch",
            scope=scope, owner_id=owner) is True
        with open(os.path.join(bound, sm.FALLBACK_FILENAME),
                  encoding="utf-8") as f:
            notice = f.read()
        assert f"Local directory: {bound}" in notice
        assert f"(restores `{bound}`" in notice

        prompt = runtime_agent._normalize_prompt_skill_path(
            task, {}, "BASE", skills_root)
        assert "(degraded)" in prompt
        assert f"to restore `{bound}`" in prompt
        assert f"to restore `{legacy}`" not in prompt

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("demo-skill/SKILL.md",
                        "---\nname: demo-skill\n---\n# recovered\n")
            zf.writestr("demo-skill/references/runbook.md", "runbook")
        zip_path = tmp_path / "demo-skill.zip"
        zip_path.write_bytes(buf.getvalue())
        detail_file.write_text(
            json.dumps({"zip_url": zip_path.as_uri()}), encoding="utf-8")

        lines = prompt.splitlines()
        start = next(i for i, line in enumerate(lines)
                     if line.strip() == "python3 - <<'PY'")
        code_lines = []
        for line in lines[start + 1:]:
            if line.strip() == "PY":
                break
            code_lines.append(line)
        subprocess.run([sys.executable, "-c", "\n".join(code_lines)],
                       check=True)
    finally:
        sm.SKILL_DETAIL_FILE = old_detail_file

    restored = sm.verify_skill_execution_consistency(
        "demo-skill", skills_root, scope=scope, owner_id=owner)
    assert restored["ok"] is True
    assert restored["source"] == "bound"
    assert restored["reason"] == "bound skill materialized"
    assert os.path.isfile(os.path.join(bound, sm.FALLBACK_FILENAME)) is False


def test_cloud_sandbox_repull_reads_bound_tier_destination(tmp_path, monkeypatch):
    import asyncio
    import io
    import json
    import zipfile

    from src.domains.runtime.agents.materializer import skill as skill_mod

    class _Sink:
        def __init__(self, root):
            self.asset_dir = str(root)
            self.repo_dir = ""
            self.skill_dir = ""
            self.files = {}

        def write_file(self, dest_dir, rel, content):
            self.files[rel] = content

        def read_file(self, path):
            for rel, content in self.files.items():
                if path.endswith(f"/{rel}"):
                    return content
            return None

        def upload_skill(self, obs_url):
            pass

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo-skill/SKILL.md",
                    "---\nname: demo-skill\n---\n# demo\n")
        zf.writestr("demo-skill/references/a.md", "# a")
    zip_bytes = buf.getvalue()
    scope, owner = "repo", "gitcode:o/r"
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id", lambda _sid: {})
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_path", lambda _sid: "")
    monkeypatch.setattr("src.domains.runtime.storage.get_skill_zip_bytes",
                        lambda *_a, **_k: zip_bytes)
    sm.reset_skill_repull_window()
    try:
        sink = _Sink(tmp_path)
        mat = skill_mod.SkillMaterializer(sink, env={})
        mat._skill_dir = str(tmp_path / "skills")
        task = {
            "skill": "demo-skill", "skill_id": 4711,
            "skill_scope": scope, "skill_owner": owner,
            "skill_files": json.dumps(
                {"demo-skill": {"__obs_key__": "skills/demo.zip"}}),
        }
        ok = asyncio.run(mat._repull_registered_skill(task))
    finally:
        sm.reset_skill_repull_window()

    subdir = sm.materialized_dir_name(scope, owner, "demo-skill")
    assert ok
    assert sink.files[f"{subdir}/SKILL.md"].startswith("---\nname: demo-skill")
    assert sink.files[f"{subdir}/references/a.md"] == "# a"
    assert "demo-skill/SKILL.md" not in sink.files
    assert task["_skill_materialize"]["status"] == "recovered"


def test_cloud_sandbox_scoped_inline_uses_tier_subdir_and_prompt(tmp_path):
    import asyncio
    import json

    from src.domains.runtime.agents.materializer import skill as skill_mod

    class _Sink:
        def __init__(self, root):
            self.asset_dir = str(root)
            self.repo_dir = ""
            self.skill_dir = ""
            self.files = {}

        def write_file(self, dest_dir, rel, content):
            self.files[rel] = content

        def read_file(self, path):
            for rel, content in self.files.items():
                if path.endswith(f"/{rel}"):
                    return content
            return None

    scope, owner = "repo", "gitcode:o/r"
    sink = _Sink(tmp_path)
    mat = skill_mod.SkillMaterializer(sink, env={})
    task = {
        "skill": "demo-skill", "skill_scope": scope, "skill_owner": owner,
        "skill_files": json.dumps(
            {"demo-skill": {"SKILL.md": "# s", "references/a.md": "# a"}}),
    }
    prompt = (
        "Skill file: {{SKILL_DIR}}/demo-skill/SKILL.md\n"
        "Skill content location: DEVOPS_SKILLS_DIR environment variable "
        "points to the same directory as {{SKILL_DIR}}; layout: "
        "demo-skill/SKILL.md (main) plus demo-skill/references/ files under "
        "the same directory.\n"
    )
    out = asyncio.run(mat.materialize(task, prompt))
    root = str(tmp_path / "skills")
    subdir = sm.materialized_dir_name(scope, owner, "demo-skill")
    assert sink.files[f"{subdir}/SKILL.md"] == "# s"
    assert sink.files[f"{subdir}/references/a.md"] == "# a"
    assert f"Skill file: {root}/{subdir}/SKILL.md" in out
    assert f"layout: {subdir}/SKILL.md (main) plus {subdir}/references/" in out


def test_degrade_notice_skips_recovery_hint_for_invalid_skill_name(tmp_path):
    from src.domains.runtime.agents.materializer.skill import SkillMaterializer

    notice = SkillMaterializer._degrade_notice(
        str(tmp_path), "obs down", [], set(), set(), skill_name="../escape")
    assert "[Skill Materialization Notice]" in notice
    assert "How to recover" not in notice
    assert "python3 - <<'PY'" not in notice
    assert "../escape" not in notice


def test_sandbox_egress_prefers_bound_tier_over_official(skills_root, tmp_path,
                                                         monkeypatch):
    import src.domains.runtime.agents.sandbox.isolation.policy as policy

    scope, owner = "repo", "gitcode:o/r"
    files = {"SKILL.md": "---\nname: demo-skill\negress:\n  - host: api.repo.example.com\n"
                         "    type: domain\n    ports: [443]\n---\nbody\n"}
    ok, r = sm.materialize_skill_files_atomic(
        skills_root, "demo-skill", files, scope=scope, owner_id=owner)
    assert ok, r
    official_md = tmp_path / "official" / "demo-skill" / "SKILL.md"
    official_md.parent.mkdir(parents=True)
    official_md.write_text(
        "---\nname: demo-skill\negress:\n  - host: api.official.example.com\n"
        "    type: domain\n    ports: [443]\n---\nbody\n", encoding="utf-8")
    monkeypatch.setenv("SANDBOX_EGRESS_ENABLED", "1")
    monkeypatch.setattr("src.kernel.config.resolve_official_skill_path",
                        lambda *_a, **_k: str(official_md))
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_path",
                        lambda *_a, **_k: str(official_md))
    monkeypatch.setattr("src.domains.mgmt.public.get_skill_by_id",
                        lambda _sid: {"id": _sid, "scope": scope,
                                      "owner_id": owner})
    seen = {}
    monkeypatch.setattr(policy.PolicyEngine, "apply",
                        lambda self, **kw: seen.update(kw) or "policy")

    assert policy.load_skill_egress(
        "demo-skill", 4711, cwd=os.path.dirname(skills_root)) == "policy"
    assert seen["skill_dir"] == sm.resolve_materialized_dir(
        skills_root, "demo-skill", scope, owner)


def test_skill_recovery_renderers_require_resolved_dst():
    """恢复指引渲染器必须收到显式 dst，禁止空串静默回落旧 `<root>/<name>`。"""
    import ast
    import pathlib

    repo_src = pathlib.Path(__file__).resolve().parents[2] / "src"
    bare = []
    for path in sorted(repo_src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = (fn.id if isinstance(fn, ast.Name)
                    else fn.attr if isinstance(fn, ast.Attribute) else "")
            if name not in {"skill_recovery_hint_text",
                            "skill_recovery_steps_text",
                            "skill_fallback_notice_text"}:
                continue
            if "dst" in {k.arg for k in node.keywords}:
                continue
            bare.append(f"{path.relative_to(repo_src)}:{node.lineno}")
    assert bare == []
