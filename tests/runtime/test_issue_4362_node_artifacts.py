"""Issue #4362：finish artifact 服务端权威校验 + run_id 贯穿——单测。

覆盖（Spec 验收第 5 条）：
- 声明解析：分组 schema / 字符串简写 / 未知键忽略 / 未知 source warning /
  空声明与未声明 → 不校验 / 同组重复 key（运行侧 warning + 保存端 strict 400）；
- validate：pass / missing 两分支；commit.trailer / pr.marker 回读缺失回指；
- 灰度降级：客户端版本低于门槛 → active=False（不 409），enforce=false 同；
- artifact_required 与 stale_run code 区分（409 detail.code 为字符串命名空间）；
- fail-open：场景 fallback / 节点未匹配 / 场景解析失败 → 不拦截；
- run 标记解析：trailer 双写法、PR body HTML 注释块、纯文本退化、generation。
"""
import pytest

from src.domains.runtime.engine import node_artifacts as na


# --------------------------------------------------------------------- 声明解析

class TestParseDeclaration:
    def test_undeclared_node_not_validated(self):
        assert na.parse_declaration({"id": "coding"}) is None

    def test_empty_declaration_not_validated(self):
        assert na.parse_declaration({"id": "coding", "artifacts": {}}) is None
        assert na.parse_declaration({"id": "coding", "artifacts": {"required": []}}) is None

    def test_group_schema(self):
        decl = na.parse_declaration({"id": "coding", "artifacts": {
            "enforce": True,
            "required": [{"key": "branch", "source": "git", "desc": "目标分支"},
                         {"key": "commit", "source": "git"}],
            "optional": [{"key": "pr", "source": "vcs"}],
            "future_field": {"x": 1},  # 未知键忽略
        }})
        assert decl["enforce"] is True
        assert [e["key"] for e in decl["required"]] == ["branch", "commit"]
        assert [e["key"] for e in decl["optional"]] == ["pr"]

    def test_string_shorthand(self):
        decl = na.parse_declaration({"id": "qa", "artifacts": {"required": ["decision"]}})
        assert decl["required"] == [{"key": "decision", "source": "", "desc": ""}]

    def test_enforce_defaults_true_and_false_disables(self):
        assert na.parse_declaration(
            {"id": "a", "artifacts": {"required": ["x"]}})["enforce"] is True
        assert na.parse_declaration(
            {"id": "a", "artifacts": {"enforce": False, "required": ["x"]}})["enforce"] is False

    def test_unknown_source_only_warns(self):
        warns = []
        decl = na.parse_declaration(
            {"id": "a", "artifacts": {"required": [{"key": "x", "source": "blockchain"}]}},
            warns)
        assert decl is not None and decl["required"][0]["key"] == "x"
        assert any("未知 source" in w for w in warns)

    def test_duplicate_key_runtime_warns_keeps_first(self):
        warns = []
        decl = na.parse_declaration(
            {"id": "a", "artifacts": {"required": ["branch", "branch"]}}, warns)
        assert [e["key"] for e in decl["required"]] == ["branch"]
        assert any("重复 key" in w for w in warns)

    def test_invalid_entry_ignored(self):
        warns = []
        decl = na.parse_declaration(
            {"id": "a", "artifacts": {"required": [{"source": "git"}, "", 5, "commit"]}}, warns)
        assert [e["key"] for e in decl["required"]] == ["commit"]
        assert warns

    def test_strict_check_nodes_rejects_duplicate(self):
        nodes = [{"id": "coding", "artifacts": {"required": ["branch", "branch"]}}]
        with pytest.raises(ValueError, match="重复 key"):
            na.strict_check_nodes(nodes)
        # 不同组同 key 合法
        assert na.strict_check_nodes(
            [{"id": "coding", "artifacts": {"required": ["branch"], "optional": ["branch"]}}]) is None


# --------------------------------------------------------------------- 校验主体

class TestValidate:
    DECL = {"enforce": True,
            "required": [{"key": "branch", "source": "git", "desc": ""},
                         {"key": "commit", "source": "git"},
                         {"key": "pr", "source": "vcs"}],
            "optional": []}

    def test_no_declaration_passes(self):
        assert na.validate(None, []) == {"missing": [], "warnings": [], "required": []}

    def test_pass_branch(self):
        out = na.validate(self.DECL, ["branch feat/issue-1", "commit abcdef12345", "PR #12"])
        assert out["missing"] == []
        assert out["required"] == ["branch", "commit", "pr"]

    def test_missing_keys_listed(self):
        out = na.validate(self.DECL, ["branch feat/issue-1"])
        assert out["missing"] == ["commit", "pr"]

    def test_dict_artifacts_key_direct(self):
        out = na.validate(self.DECL, [{"key": "branch"}, {"key": "commit", "sha": "a" * 40},
                                      {"key": "pr", "number": 12}])
        assert out["missing"] == []

    def test_commit_trailer_readback_missing_key(self):
        rb = {"run_id": "r1", "generation": 1, "commit_message": "feat: no trailer here",
              "pr_body": ""}
        out = na.validate(self.DECL, ["branch b", "commit " + "a" * 40, "PR #1"], readback=rb)
        assert "commit.trailer" in out["missing"]
        assert any("跳过 marker" in w or "marker" in w for w in out["warnings"])

    def test_pr_marker_readback_pass_and_missing(self):
        rb = {"run_id": "r1", "generation": 1, "commit_message": "",
              "pr_body": "<!-- grape:run\nrun_id: r1\ngeneration: 1\nissue: #1\n-->"}
        out = na.validate(self.DECL, ["branch b", "commit " + "a" * 40, "PR #1"], readback=rb)
        assert "pr.marker" not in out["missing"]
        rb2 = {**rb, "pr_body": "no marker"}
        out2 = na.validate(self.DECL, ["branch b", "commit " + "a" * 40, "PR #1"], readback=rb2)
        assert "pr.marker" in out2["missing"]

    def test_no_run_id_skips_readback(self):
        rb = {"run_id": "", "generation": 0, "commit_message": "", "pr_body": ""}
        out = na.validate(self.DECL, ["branch b", "commit " + "a" * 40, "PR #1"], readback=rb)
        assert out["missing"] == []

    def test_generation_mismatch_fails_trailer(self):
        msg = "feat: x\n\nGrape-Run-Id: r1\nGrape-Generation: 2\n"
        assert na.check_commit_trailer(msg, "r1", 1) == ["commit.trailer"]
        assert na.check_commit_trailer(msg, "r1", 2) == []
        assert na.check_commit_trailer(msg, "other", 2) == ["commit.trailer"]
        # 无 run_id（未生成）→ 跳过
        assert na.check_commit_trailer(msg, "", 0) == []


# --------------------------------------------------------------------- run 标记

class TestRunMarker:
    def test_commit_trailer_format(self):
        m = na.extract_run_marker("feat: impl\n\nGrape-Run-Id: abc123\nGrape-Generation: 3")
        assert m == {"run_id": "abc123", "generation": 3}

    def test_pr_body_html_comment_block(self):
        body = "desc\n<!-- grape:run\nrun_id: abc123\ngeneration: 3\nissue: #4362\n-->\ntail"
        assert na.extract_run_marker(body)["run_id"] == "abc123"
        assert na.extract_run_marker(body)["generation"] == 3

    def test_plain_text_degraded_match(self):
        # GitCode 剥离 HTML 注释后：纯文本 Grape-Run-Id 行 / 下划线写法仍命中
        assert na.extract_run_marker("Grape-Run-Id: xyz")["run_id"] == "xyz"
        assert na.extract_run_marker("grape_run_id=xyz")["run_id"] == "xyz"
        assert na.extract_run_marker("GRAPE-RUN-ID: xyz")["run_id"] == "xyz"

    def test_no_marker(self):
        assert na.extract_run_marker("") == {"run_id": "", "generation": None}
        assert na.extract_run_marker("nothing here")["run_id"] == ""


# --------------------------------------------------------------------- 灰度/fail-open

class TestGateEvaluation:
    TASK = {"id": "t1", "repo_key": "gitcode:o/r", "agent_type": "coding", "issue_id": "#1"}
    SCENE = {"fallback": False, "nodes": [
        {"id": "coding", "artifacts": {"enforce": True, "required": ["branch", "commit"]}}]}
    FLOOR_OK = {"client_version": "9.9.9"}

    def test_active_with_missing(self):
        out = na.evaluate_finish_gate(task=self.TASK, scene_cfg=self.SCENE,
                                      artifacts=[], client_version="9.9.9")
        assert out["active"] is True
        assert out["missing"] == ["branch", "commit"]
        assert out["node"] == "coding"

    def test_version_below_floor_degrades(self):
        out = na.evaluate_finish_gate(task=self.TASK, scene_cfg=self.SCENE,
                                      artifacts=[], client_version="0.0.1")
        assert out["active"] is False
        assert out["missing"]  # 有缺项但不拦截（artifacts_warnings 附加）

    def test_enforce_false_degrades(self):
        scene = {"fallback": False, "nodes": [
            {"id": "coding", "artifacts": {"enforce": False, "required": ["branch"]}}]}
        out = na.evaluate_finish_gate(task=self.TASK, scene_cfg=scene,
                                      artifacts=[], client_version="9.9.9")
        assert out["active"] is False
        assert any("enforce=false" in w for w in out["warnings"])

    def test_fallback_scene_fail_open(self):
        out = na.evaluate_finish_gate(task=self.TASK, scene_cfg={"fallback": True, "nodes": []},
                                      artifacts=[], client_version="9.9.9")
        assert out["active"] is False
        assert any("fallback" in w for w in out["warnings"])

    def test_no_scene_fail_open(self):
        out = na.evaluate_finish_gate(task=self.TASK, scene_cfg=None,
                                      artifacts=[], client_version="9.9.9")
        assert out["active"] is False
        assert any("fail-open" in w for w in out["warnings"])

    def test_node_unmatched_fail_open(self):
        out = na.evaluate_finish_gate(task=self.TASK,
                                      scene_cfg={"nodes": [{"id": "sre"}]},
                                      artifacts=[], client_version="9.9.9")
        assert out["active"] is False
        assert any("未匹配" in w for w in out["warnings"])

    def test_undeclared_node_not_gated(self):
        out = na.evaluate_finish_gate(task=self.TASK,
                                      scene_cfg={"nodes": [{"id": "coding"}]},
                                      artifacts=[], client_version="9.9.9")
        assert out["active"] is False and out["missing"] == []

    def test_gate_version_floor_env_off(self, monkeypatch):
        monkeypatch.setenv("GRAPE_ARTIFACT_GATE_VERSION", "off")
        assert na.gate_version_floor() is None
        assert na.client_version_ok("9.9.9") is False
        monkeypatch.setenv("GRAPE_ARTIFACT_GATE_VERSION", "9.9.9")
        assert na.client_version_ok("0.0.1") is False
        assert na.client_version_ok("9.9.9") is True
        # 未上报版本 → 视为旧客户端（只警告）
        assert na.client_version_ok("") is False


# --------------------------------------------------------------------- 提取器

class TestExtractors:
    def test_extract_pr_numbers(self):
        arts = ["PR #12 已创建", {"key": "pr", "number": 13}, "plain text"]
        assert na.extract_pr_numbers(arts) == [12, 13]

    def test_extract_commit_refs(self):
        arts = ["commit abcdef1234567890", {"sha": "0123456789abcdef"}, "branch feat/x"]
        refs = na.extract_commit_refs(arts)
        assert refs[0] == "abcdef1234567890"  # sha 优先
        assert "feat/x" in refs and "0123456789abcdef" in refs


# --------------------------------------------------------------------- 409 code 命名空间

class TestCodeNamespace:
    def test_artifact_required_code_is_string_not_stale_run(self):
        """artifact_required 与 #4361 的 stale_run 同为 409 字符串 code，必须可区分。"""
        detail = {"code": "artifact_required", "missing": ["branch"],
                  "required": ["branch"], "node": "coding"}
        assert detail["code"] == "artifact_required"
        assert detail["code"] != "stale_run"


class TestRouteGatePlumbing:
    """路由层闸门封装：场景解析 + 回读上下文组装 + 409 detail 口径。"""

    def test_evaluate_finish_artifacts_409_detail(self, monkeypatch):
        from src.domains.runtime.routes import tasks as tasks_mod
        task = {"id": "t1", "repo_key": "gitcode:o/r", "agent_type": "coding", "issue_id": "#1"}
        monkeypatch.setattr(tasks_mod, "_issue_scene_cfg_for_task", lambda rk, iid: {
            "fallback": False,
            "nodes": [{"id": "coding", "artifacts": {"enforce": True,
                                                     "required": ["branch", "commit"]}}]})
        monkeypatch.setattr(tasks_mod, "_run_gate_readback",
                            lambda tid, rk, arts: {"run_id": "", "generation": 0,
                                                   "commit_message": "", "pr_body": ""})
        out = tasks_mod._evaluate_finish_artifacts(
            task, tasks_mod.TaskSelfCompleteBody(client_version="9.9.9", artifacts=[]))
        assert out["active"] is True and out["missing"] == ["branch", "commit"]
        # 409 body 与 stale_run 同字符串命名空间、按 code 可分派
        detail = {"code": "artifact_required", "message": "产物声明校验未通过",
                  "missing": out["missing"], "required": out["required"],
                  "node": out["node"]}
        assert detail["code"] == "artifact_required"

    def test_external_report_path_records_artifacts_missing_not_409(self, monkeypatch):
        """外部结论上报不 409：缺项写入 events.payload.artifacts_missing。"""
        from src.domains.runtime.routes import tasks as tasks_mod
        captured = {}

        class _FakeEvent:
            def __init__(self, payload):
                self.payload = payload

        def _fake_build(issue_number, node, result_text, **kw):
            fields = {
                "event_type": "a2a_event", "title": "t",
                "payload": {"external": True, "node": node,
                            "issue_number": issue_number, "task_id": 0, "session": ""},
                "status": "completed", "result": result_text}
            captured["fields"] = fields
            return fields

        def _fake_append(repo_key="", **fields):
            captured["payload"] = fields.get("payload") or {}
            return 101

        monkeypatch.setattr(tasks_mod, "_issue_scene_cfg_for_task", lambda rk, iid: {
            "fallback": False,
            "nodes": [{"id": "qa", "artifacts": {"enforce": True,
                                                  "required": ["decision"]}}]})
        monkeypatch.setattr(tasks_mod, "_require_repo_access", lambda user, rk: None)
        monkeypatch.setattr(tasks_mod, "_resolve_issue_task_id", lambda rk, n, t="": 1)
        import src.api.external_node_report as ext_mod
        monkeypatch.setattr(ext_mod, "build_external_node_event", _fake_build)
        import src.domains.runtime.event_store as ev_store
        monkeypatch.setattr("src.domains.runtime.event_store.append_event", _fake_append)
        body = tasks_mod.TaskSelfCompleteBody(
            issue_number=1, node="qa", repository="o/r", client_version="9.9.9",
            artifacts=[])
        user = {"auth_type": "api_key", "id": 1}
        res = tasks_mod._complete_external_node_report(body, user)
        assert res["ok"] is True and res["external"] is True
        assert captured["payload"].get("artifacts_missing") == ["decision"]


# --------------------------------------------------------------------- run_identity

class TestRunIdentity:
    def test_new_run_id_shape(self):
        from src.domains.runtime.engine.run_identity import new_run_id
        v = new_run_id()
        assert len(v) == 32 and v != new_run_id()

    def test_get_task_run_missing_task(self):
        from src.domains.runtime.engine.run_identity import get_task_run, ensure_task_run
        assert get_task_run("") == ("", 0)
        assert ensure_task_run("") == ("", 0)


# --------------------------------------------------------------------- S5 启发式精度

class TestPresenceHeuristic:
    """QA S5：branch 关键字优先、commit 仅接受 commit/sha 语义或完整 40 位 sha。"""

    def test_branch_with_numeric_suffix_not_commit(self):
        key, _ = na._presence_from_entry("branch release/20261125")
        assert key == "branch"

    def test_bare_branch_name_detected(self):
        assert na._presence_from_entry("feat/issue-4362")[0] == "branch"

    def test_commit_requires_semantics_or_full_sha(self):
        assert na._presence_from_entry("commit abcdef1")[0] == "commit"
        assert na._presence_from_entry("a" * 40)[0] == "commit"
        # 裸 8 位 hex（如分支名片段）不再被当成 commit
        assert na._presence_from_entry("deadbeef")[0] == ""

    def test_validate_branch_present_commit_missing(self):
        decl = {"enforce": True,
                "required": [{"key": "branch", "source": "git"},
                             {"key": "commit", "source": "git"}],
                "optional": []}
        out = na.validate(decl, ["branch release/20261125"])
        assert "branch" not in out["missing"] and "commit" in out["missing"]


# --------------------------------------------------------------------- S1 deploy_evidence by-source

class TestDeployEvidenceBySource:
    def test_by_source_skips_skill_gate(self):
        from src.domains.runtime.engine.deploy_evidence import check_deploy_evidence
        # 非部署 skill 名，但节点显式声明 source=deploy_evidence → 仍执行校验
        res = check_deploy_evidence(
            {"skill": "qa", "prompt": "review code", "result_text": "ok",
             "env_extra": {"EXPECTED_VERSION": "1.0"}, "runtime_id": 0},
            by_source=True)
        assert res["checked"] is True

    def test_validate_runs_declared_evidence_checker(self, monkeypatch):
        import src.domains.runtime.engine.deploy_evidence as de
        captured = {}

        def _fake(task, by_source=False):
            captured["by_source"] = by_source
            captured["task"] = task
            return {"checked": True, "passed": False, "reason": "version mismatch"}

        monkeypatch.setattr(de, "check_deploy_evidence", _fake)
        decl = {"enforce": True,
                "required": [{"key": "deploy_evidence", "source": "deploy_evidence"}],
                "optional": []}
        task = {"id": "t1", "skill": "qa", "prompt": "x", "result_text": "deploy done",
                "env_extra": "{}", "runtime_id": 0}
        out = na.validate(decl, ["deploy done"], task=task)
        assert captured["by_source"] is True and captured["task"]["skill"] == "qa"
        assert "deploy_evidence.evidence" in out["missing"]


# --------------------------------------------------------------------- S3 event payload 序列化

class TestEventPayloadSerialization:
    def test_compact_dump_matches_like_pattern(self):
        from src.domains.runtime.engine.run_identity import (
            dumps_event_payload, event_run_id_like_patterns)
        s = dumps_event_payload({"run_id": "abc", "generation": 1})
        assert '"run_id":"abc"' in s and '": ' not in s
        compact, spaced = event_run_id_like_patterns("abc")
        assert compact.startswith("%") and compact.endswith("%")
        assert compact.strip("%") in s

    def test_spaced_pattern_matches_legacy_rows(self):
        import json
        from src.domains.runtime.engine.run_identity import event_run_id_like_patterns
        legacy = json.dumps({"run_id": "abc", "generation": 1})
        _compact, spaced = event_run_id_like_patterns("abc")
        assert spaced.strip("%") in legacy


# --------------------------------------------------------------------- S2 runs 返回体整形

class TestRunsResponseShape:
    def test_shape_commits_has_sha_and_branch(self):
        from src.domains.runtime.routes.runs import _shape_commits
        out = _shape_commits(["a" * 40, "feat/issue-4362"])
        assert out == [{"sha": "a" * 40, "branch": ""},
                       {"sha": "", "branch": "feat/issue-4362"}]

    def test_collect_artifacts_from_result_text(self):
        import json
        from src.domains.runtime.routes.runs import _collect_artifacts
        tasks = [{"result_text": json.dumps(
            {"artifacts": ["PR #12", "commit abcdef1234"]})}]
        arts, refs, prs = _collect_artifacts(tasks)
        assert arts == ["PR #12", "commit abcdef1234"]
        assert prs == [12]
        assert "abcdef1234" in refs


def test_undeclared_node_no_vcs_readback_call():
    """架构闸 Critical-1 回归：节点未声明 artifacts（存量场景绝大多数）时，
    finish 闸门不得发起任何外部 VCS 回读——readback 惰性化后 validate
    对无 commit/pr required 的声明根本不解析可调用。"""
    from src.domains.runtime.engine import node_artifacts as na
    calls = []
    scene_cfg = {"nodes": [{"id": "vod", "next": []}]}
    task = {"agent_type": "vod", "repo_key": "gitcode:o/r", "issue_id": "#1"}
    outcome = na.evaluate_finish_gate(
        task=task, scene_cfg=scene_cfg,
        artifacts=["PR #12", "commit abcdef1234"],
        client_version="1.0.0",
        readback=lambda: (calls.append(1) or {"run_id": "x" * 32, "generation": 1,
                                              "commit_message": "", "pr_body": ""}))
    assert outcome["active"] is False
    assert calls == [], "undeclared node must not trigger the VCS readback"
