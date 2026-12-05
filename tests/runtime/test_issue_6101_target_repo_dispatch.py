"""Issue #6101：场景实现仓声明 + coding 派发前目标仓校验（单元级）。

覆盖：
- 目标实现仓解析（显式字符串/对象、linked_repos role、宿主仓回退）；
- Spec 语言/模块要求提取与合并；
- 目标仓 env 注入 + linked_repos 合并；
- 能力校验：匹配 allow、缺失 block、fallback_issue、无目标仓零探测。
"""
from src.domains.runtime.engine import target_repo_dispatch as trd

HOST = "gitcode:feedback/repo"
TARGET = "gitcode:frontend/practicehub"


def _patch_scene(monkeypatch, opts):
    monkeypatch.setattr(
        "src.api.session_store.get_scene_advanced_options",
        lambda repo_key, scene_id: opts)


class TestResolveTargetRepo:
    def test_target_repo_string_with_branch(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": "frontend/practicehub:dev",
                                   "work_branch": "main"})
        t = trd.resolve_target_repo(HOST, "scene-1")
        assert t["repo_key"] == TARGET
        assert t["branch"] == "dev"
        assert t["source"] == "scene_target_repo"

    def test_target_repo_object(self, monkeypatch):
        _patch_scene(monkeypatch, {
            "target_repo": {"repo_key": "gitcode:frontend/practicehub",
                            "branch": "release"},
        })
        t = trd.resolve_target_repo(HOST, "scene-1")
        assert t["repo_key"] == TARGET
        assert t["branch"] == "release"

    def test_linked_repo_role_target(self, monkeypatch):
        _patch_scene(monkeypatch, {"linked_repos": [
            {"repo_key": "gitcode:other/x", "branch": "main"},
            {"repo_key": "gitcode:frontend/practicehub", "branch": "dev",
             "role": "target"},
        ]})
        t = trd.resolve_target_repo(HOST, "scene-1")
        assert t["repo_key"] == TARGET
        assert t["branch"] == "dev"
        assert t["source"] == "linked_repos"

    def test_fallback_host(self, monkeypatch):
        _patch_scene(monkeypatch, {"linked_repos": [
            {"repo_key": "gitcode:other/x", "branch": "main"}]})
        t = trd.resolve_target_repo(HOST, "scene-1")
        assert t["repo_key"] == HOST
        assert t["source"] == "host"


class TestExtractRequirements:
    def test_extract_paths_and_languages(self):
        spec = (
            "## Affected Modules\n"
            "| src/views/PracticeDetailView.vue | 修改 | 前端渲染 |\n"
            "| src/utils/markdown.ts | 新增 | markdown 渲染器 |\n"
            "语言栈：Vue / TypeScript\n"
            "中文描述「前端渲染」不参与路径判定\n")
        reqs = trd.extract_spec_requirements(spec)
        assert "vue" in reqs["languages"]
        assert "typescript" in reqs["languages"]
        assert "src/views/PracticeDetailView.vue" in reqs["modules"]
        assert "src/utils/markdown.ts" in reqs["modules"]

    def test_ignores_non_path_tokens(self):
        reqs = trd.extract_spec_requirements("## Affected Modules\nlinked_repos")
        assert reqs["modules"] == []

    def test_merge_scene_priority(self):
        merged = trd.merge_requirements(
            {"languages": ["js"], "modules": ["src/a.ts"]},
            {"languages": ["javascript", "python"], "modules": ["src/a.ts", "src/b.py"]})
        assert merged["languages"] == ["javascript", "python"]
        assert merged["modules"] == ["src/a.ts", "src/b.py"]


class TestInject:
    def test_augment_and_inject(self):
        linked = [{"repo_key": "gitcode:other/x", "branch": "main"}]
        target = {"repo_key": TARGET, "branch": "dev"}
        out = trd.augment_linked_repos_with_target(linked, target, HOST)
        assert any(x["repo_key"] == TARGET and x["role"] == "target" for x in out)
        env = {}
        trd.inject_target_repo_env(env, HOST, target)
        assert env["GRAPE_TARGET_REPO"] == TARGET
        assert env["GRAPE_TARGET_REPO_BRANCH"] == "dev"
        assert env["GRAPE_TARGET_REPO_FULL_NAME"] == "frontend/practicehub"

    def test_host_not_injected(self):
        env = {}
        trd.inject_target_repo_env(env, HOST, {"repo_key": HOST, "branch": ""})
        assert env == {}

    def test_augment_dedupe_existing(self):
        linked = [{"repo_key": TARGET, "branch": "main"}]
        out = trd.augment_linked_repos_with_target(
            linked, {"repo_key": TARGET, "branch": "dev"}, HOST)
        assert len(out) == 1
        assert out[0]["branch"] == "main"


class TestEvaluate:
    def test_no_target_skips_probe(self, monkeypatch):
        _patch_scene(monkeypatch, {})
        called = []
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "", probe=lambda *a: called.append(a) or True)
        assert gate["action"] == "allow"
        assert gate["reason"] == "no_target_repo"
        assert called == []

    def test_no_requirements_allows(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET})
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "", probe=lambda *a: False)
        assert gate["action"] == "allow"
        assert gate["reason"] == "no_requirements"

    def test_capability_ok(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET,
                                   "required_languages": ["vue"],
                                   "required_modules": ["src/views/PracticeDetailView.vue"]})
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "", probe=lambda *a: True)
        assert gate["action"] == "allow"
        assert gate["reason"] == "target_repo_capability_ok"
        assert gate["target_repo"] == TARGET

    def test_missing_language_blocks(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET,
                                   "required_languages": ["python"]})

        def _probe(repo_key, ref, path):
            return path in ("package.json",)

        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "", probe=_probe)
        assert gate["action"] == "block"
        assert gate["reason"] == "target_repo_capability_mismatch"
        assert gate["missing_languages"] == ["python"]

    def test_missing_module_blocks(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET,
                                   "required_modules": ["src/missing/file.ts"]})
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "", probe=lambda *a: False)
        assert gate["action"] == "block"
        assert gate["missing_modules"] == ["src/missing/file.ts"]

    def test_fallback_issue_config(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET,
                                   "required_languages": ["python"],
                                   "mismatch_action": "fallback_issue"})
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "", probe=lambda *a: False)
        assert gate["action"] == "fallback_issue"
        assert gate["reason"] == "target_repo_fallback_issue"