"""回归测试：场景标识/默认场景两个写路径不得静默错配。

背景（grape-kit × 宿主测试报告 P3/P4/P5）：
- `POST /api/scenes/apply/{owner}/{repo}` 在 scene_id 未命中时，get_pipeline_config 会回落到
  pipelines.json 的 default（带 fallback=True）。此前 apply_scene 不看这个标记，于是传市场
  数字 id（如 "41"）或拼错的名字都会 200「场景 '通用开发' 已应用」，把 default 的节点技能与
  引擎绑定写进仓库——调用方以为切了 A 场景，实际被改成 default，且响应体毫无提示。
- 平台此前没有任何通用端点能写 managed_repos.dev_scene（只有模板建仓/组织供给/悬空清理写）。
  「应用市场场景」只创建副本，「scenes/apply」只写节点绑定，于是 WebUI 与各宿主工具都无法
  完成「切换仓库默认场景」，新单仍走旧场景。新增 PUT /api/repos/{owner}/{repo}/default-scene。

本测试只覆盖契约判定，不触碰真实 DB：DB 访问点全部 monkeypatch。
"""
import pytest
from fastapi import HTTPException

from src.domains.mgmt.routes import repos as repos_route
from src.domains.mgmt.routes import scenes as scenes_route
from src.domains.mgmt.routes.scenes import ApplySceneRequest


# ── apply_scene：拒绝静默回退 ────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _repo_access_allowed(monkeypatch):
    """QA round-7 F1：新写端点已挂 check_repo_access 仓库鉴权——测试用户非仓库托管人，
    真实实现会抛 unhosted 403。mock 为「鉴权通过」，各用例专注场景语义本身。"""
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None)


def test_apply_scene_rejects_silent_default_fallback(monkeypatch):
    """未命中的 scene_id 必须 404，且把仓内可用 scene_id 一并返回。"""
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda sid, repo_key="", **kw: {
            "name": "通用开发",
            "nodes": [{"id": "vod", "skill": "vod-cli"}],
            "fallback": True,
            "fallback_source": {"scene_id": "default"},
        })
    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_scenes",
        lambda repo_key="": [{"id": "custom-abc123"}, {"id": "default"}])

    with pytest.raises(HTTPException) as ei:
        scenes_route.apply_scene(
            "o", "r", ApplySceneRequest(scene_id="41"), {"id": 1})

    assert ei.value.status_code == 404
    assert "静默回退" in ei.value.detail["message"]
    assert ei.value.detail["scene_ids"] == ["custom-abc123", "default"]


def test_apply_scene_allows_exact_match(monkeypatch):
    """精确命中的场景（fallback 缺省）继续走应用流程，不被新护栏误伤。"""
    applied = {}

    monkeypatch.setattr(
        "src.domains.mgmt.pipeline_config.get_pipeline_config",
        lambda sid, repo_key="", **kw: {
            "name": "Skill 开发",
            "nodes": [{"id": "coding", "skill": "coding-cli", "enabled": True}],
        })
    monkeypatch.setattr(scenes_route, "_validate_scene_skill_scope", lambda *a, **k: None)
    monkeypatch.setattr(scenes_route, "_resolve_repo_key", lambda *a, **k: "gitcode:o/r")
    monkeypatch.setattr(scenes_route, "_collect_plugin_credential_requirements", lambda *a, **k: [])

    class _FakeCur:
        def execute(self, *a, **k):
            return None

        def fetchone(self):
            return None

    class _FakeDb:
        def cursor(self): return _FakeCur()

        def commit(self): applied["committed"] = True

    class _FakeLock:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    # 函数体内的 import 走这些模块属性，必须打在源模块上
    monkeypatch.setattr("src.kernel.session_manager.db", _FakeDb())
    monkeypatch.setattr("src.kernel.session_manager.db_lock", _FakeLock())
    monkeypatch.setattr("src.api.session_store.upsert_agent_session",
                        lambda **kw: applied.setdefault("sessions", []).append(kw))
    monkeypatch.setattr("src.domains.mgmt.user.db.resolve_skill_id", lambda *a, **k: 1)
    monkeypatch.setattr("src.domains.runtime.public.runtime_status_healthy",
                        lambda eid: ("online", 1))
    monkeypatch.setattr("src.domains.runtime.public.devops_session_runtime_id",
                        lambda *a: 7)

    out = scenes_route.apply_scene(
        "o", "r", ApplySceneRequest(scene_id="custom-ok"), {"id": 1})

    assert applied.get("committed") is True
    assert out.get("updated") == 1


# ── default-scene：写 dev_scene 的显式入口 ──────────────────────────────────

def _stub_default_scene(monkeypatch, *, exists, readback):
    import src.domains.mgmt.pipeline_config as pc
    import src.domains.mgmt.user.db as udb

    writes = []
    monkeypatch.setattr(repos_route, "_resolve_scene_recommend_repo_key",
                        lambda owner, repo: f"gitcode:{owner}/{repo}")
    monkeypatch.setattr(pc, "scene_exists_in_repo", lambda sid, repo_key: exists(sid))
    monkeypatch.setattr(pc, "get_scenes", lambda repo_key="": [{"id": "custom-abc123"}])
    monkeypatch.setattr(udb, "set_repo_scene", lambda repo_key, sid: writes.append((repo_key, sid)))
    monkeypatch.setattr(udb, "get_repo_scene", lambda repo_key: readback)
    monkeypatch.setattr(repos_route, "log_audit", lambda *a, **k: None)
    return writes


def test_default_scene_rejects_foreign_scene(monkeypatch):
    """不属于本仓库的场景（含市场数字 id）→ 404 + 可用 scene_ids，不落库。"""
    writes = _stub_default_scene(monkeypatch, exists=lambda sid: False, readback="")

    with pytest.raises(HTTPException) as ei:
        repos_route.set_default_scene("o", "r",
                                     repos_route.SetDefaultSceneBody(scene_id="41"), {"id": 1})

    assert ei.value.status_code == 404
    assert ei.value.detail["scene_ids"] == ["custom-abc123"]
    assert "数字 market id" in ei.value.detail["message"]
    assert writes == []


def test_default_scene_writes_and_reads_back(monkeypatch):
    writes = _stub_default_scene(monkeypatch, exists=lambda sid: True, readback="custom-abc123")

    out = repos_route.set_default_scene(
        "o", "r", repos_route.SetDefaultSceneBody(scene_id="custom-abc123"), {"id": 1, "username": "u"})

    assert writes == [("gitcode:o/r", "custom-abc123")]
    assert out["dev_scene"] == "custom-abc123"
    assert "dev_scene" in out and "只影响后续" in out["scope_note"]


def test_default_scene_readback_mismatch_is_error(monkeypatch):
    """写后回读不一致（仓库行缺失等）→ 500，不谎报成功。"""
    _stub_default_scene(monkeypatch, exists=lambda sid: True, readback="")

    with pytest.raises(HTTPException) as ei:
        repos_route.set_default_scene("o", "r",
                                     repos_route.SetDefaultSceneBody(scene_id="custom-abc123"), {"id": 1})

    assert ei.value.status_code == 500
    assert "未生效" in ei.value.detail["message"]


def test_default_scene_empty_clears(monkeypatch):
    """空串 = 清空默认场景（回落智能推荐）。"""
    writes = _stub_default_scene(monkeypatch, exists=lambda sid: False, readback="")

    out = repos_route.set_default_scene("o", "r", repos_route.SetDefaultSceneBody(scene_id=""), {"id": 1})

    assert writes == [("gitcode:o/r", "")]
    assert "已清空" in out["message"]

# ── 场景复制：不得把 create_custom_scene 不接受的入参传进去（宿主实测 C5） ──────────
# 现象：复制场景必 500（"create_custom_scene() got an unexpected keyword argument
# 'advanced_options'"）；TypeError 被 copy 路由的 except 捕获后包成 500。
# 这里用静态检查守住「调用参数 ⊆ 函数签名」，成本低且能拦住同类回归。

def _create_custom_scene_params() -> set:
    import ast
    src = open("src/domains/mgmt/pipeline_config.py", encoding="utf-8").read()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == "create_custom_scene":
            args = [a.arg for a in node.args.args] + [a.arg for a in node.args.kwonlyargs]
            return set(args)
    raise AssertionError("没找到 create_custom_scene 定义")


def test_create_custom_scene_calls_pass_only_real_params():
    import ast
    params = _create_custom_scene_params()
    src = open("src/domains/mgmt/routes/scenes.py", encoding="utf-8").read()
    offenders = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "create_custom_scene":
            for kw in node.keywords:
                if kw.arg and kw.arg not in params:
                    offenders.append(f"line {kw.value.lineno}: {kw.arg}")
    assert not offenders, f"传了 create_custom_scene 不接受的入参（会让复制/应用直接 500）：{offenders}"


def test_copy_scene_route_reports_advanced_options_not_copied():
    """复制响应必须显式说明高级选项未复制（避免副本「看起来一样、变量没带过来」）。"""
    src = open("src/domains/mgmt/routes/scenes.py", encoding="utf-8").read()
    assert "advanced_options_copied" in src
    assert "advanced_options_not_copied" in src
    assert "高级选项未随副本复制" in src


# ── C3 定案（评审）：高级选项只挂仓库级场景副本，404 文案必须给出可执行路径 ──────

def test_advanced_options_404_explains_scope(monkeypatch):
    from src.domains.mgmt.routes import scenes as sr

    monkeypatch.setattr("src.domains.mgmt.pipeline_config._query_scene_by_id", lambda sid, repo_key="": None)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.get_scenes", lambda repo_key="": [{"id": "custom-abc123"}])
    monkeypatch.setattr(sr, "_resolve_repo_key", lambda r: "gitcode:o/r")

    with pytest.raises(HTTPException) as ei:
        sr.save_advanced_options(
            "default", sr.AdvancedOptionsRequest(work_branch="main"), {"id": 1, "username": "u"}, repo="o/r")

    assert ei.value.status_code == 404
    msg = ei.value.detail["message"]
    assert "仓库级场景副本" in msg, "必须说清只接受仓库副本（作用域语义），而不是含糊的「场景不存在」"
    assert "custom-xxxxxxxx" in msg, "必须给出副本 id 形状，用户才知道下一步去哪拿"
    assert ei.value.detail["scene_ids"] == ["custom-abc123"]


# ── C4：创建场景接受 body.repo（query 优先，body 兜底） ──────────────────────

def test_create_scene_body_accepts_repo_field():
    from src.domains.mgmt.routes.scenes import CreateSceneRequest
    body = CreateSceneRequest(name="x", repo="o/r")
    assert body.repo == "o/r", "repo 必须能从 body 传（宿主实测：放 body 被忽略则报「需要先选择仓库」）"
    # query 为空时才用 body 兜底：函数里顺序是 repo → body.repo → app_current_repo
    src = open("src/domains/mgmt/routes/scenes.py", encoding="utf-8").read()
    idx_repo = src.index("def create_scene(")
    seg = src[idx_repo: idx_repo + 2000]
    assert "getattr(body, \"repo\", \"\")" in seg, "create_scene 必须读 body.repo 兜底"


# ── D5：节点级换技能（只动目标节点 + 三条校验 + 写后回读） ──────────────────

def test_set_scene_node_skill_updates_only_target_node(monkeypatch):
    from src.domains.mgmt.routes import scenes as sr

    state = {"nodes": [
        {"id": "vod", "tag": "vod", "skill": "vod-cli", "skill_id": 2753},
        {"id": "coding", "tag": "coding", "skill": "coding-cli", "skill_id": 2754,
         "engine_runtime_ids": [12], "enabled": True},
    ]}
    written = {}

    def fake_query(sid, repo_key=""):
        return {"scene_id": sid, "name": "通用开发", "nodes": [dict(n) for n in state["nodes"]]}

    def fake_update(scene_id, repo_key, nodes, **kw):
        state["nodes"] = [dict(n) for n in nodes]
        written["nodes"] = nodes
        return 1

    monkeypatch.setattr(sr, "_resolve_repo_key", lambda r: f"gitcode:{r}")
    monkeypatch.setattr("src.domains.mgmt.pipeline_config._query_scene_by_id", fake_query)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.update_custom_scene", fake_update)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config.invalidate_scene_cache", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.mgmt.pipeline_config._query_scenes_from_db", lambda repo_key="": [{"id": "custom-abc"}])
    monkeypatch.setattr(sr, "_validate_scene_node_roles", lambda nodes: None)
    monkeypatch.setattr(sr, "_validate_scene_engine_ids", lambda *a, **k: None)
    monkeypatch.setattr(sr, "_validate_scene_skill_scope", lambda *a, **k: None)
    monkeypatch.setattr(sr._rt_scenes, "skills_by_ids",
                        lambda ids: [(3625, "deploy-playbook", "部署手册", "sre", "", "repo")])

    out = sr.set_scene_node_skill("custom-abc", "coding",
                                  sr.SceneNodeSkillBody(skill_id=3625), {"id": 1, "username": "u"},
                                  repo="o/r")

    coding = next(n for n in state["nodes"] if n["id"] == "coding")
    vod = next(n for n in state["nodes"] if n["id"] == "vod")
    assert coding["skill_id"] == 3625 and coding["skill"] == "deploy-playbook"
    assert coding["engine_runtime_ids"] == [12] and coding["enabled"] is True, "其它字段必须原样保留"
    assert vod == {"id": "vod", "tag": "vod", "skill": "vod-cli", "skill_id": 2753}, "非目标节点不得改动"
    assert out["before"]["skill_id"] == 2754
    assert out["node"]["skill_id"] == 3625
    assert len(out["nodes"]) == 2


def test_set_scene_node_skill_rejects_unknown_scene_node_and_skill(monkeypatch):
    from src.domains.mgmt.routes import scenes as sr

    monkeypatch.setattr(sr, "_resolve_repo_key", lambda r: f"gitcode:{r}")
    monkeypatch.setattr("src.domains.mgmt.pipeline_config._query_scene_by_id",
                        lambda sid, repo_key="": {"scene_id": sid, "nodes": [{"id": "vod"}]})
    monkeypatch.setattr("src.domains.mgmt.pipeline_config._query_scenes_from_db",
                        lambda repo_key="": [{"id": "custom-abc"}])
    monkeypatch.setattr(sr._rt_scenes, "skills_by_ids", lambda ids: [])

    # 节点不存在 → 404 + 可用节点 id
    with pytest.raises(HTTPException) as e1:
        sr.set_scene_node_skill("custom-abc", "sre", sr.SceneNodeSkillBody(skill_id=1), {"id": 1}, repo="o/r")
    assert e1.value.status_code == 404 and e1.value.detail["node_ids"] == ["vod"]

    # 技能不存在 → 404
    with pytest.raises(HTTPException) as e2:
        sr.set_scene_node_skill("custom-abc", "vod", sr.SceneNodeSkillBody(skill_id=99999), {"id": 1}, repo="o/r")
    assert e2.value.status_code == 404 and "不存在或已停用" in e2.value.detail["message"]
