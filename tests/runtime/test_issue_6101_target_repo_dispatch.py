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


class TestNormalizeRepoQA:
    def test_strip_inline_branch_provider_prefixed(self):
        assert trd._normalize_repo("gitcode:owner/repo:branch") == "gitcode:owner/repo"

    def test_strip_inline_branch_bare(self):
        assert trd._normalize_repo("owner/repo:dev") == "gitcode:owner/repo"

    def test_provider_only_repo_not_mangled(self):
        assert trd._normalize_repo("gitcode:owner/repo") == "gitcode:owner/repo"

    def test_slash_branch_provider_prefixed(self):
        # QA 复审（Issue #6101）：分支名含 / 时仍须剥离，不得整串当 repo_key。
        assert trd._normalize_repo(
            "gitcode:owner/repo:feat/issue-6101") == "gitcode:owner/repo"

    def test_slash_branch_bare(self):
        assert trd._normalize_repo("owner/repo:release/1.0") == "gitcode:owner/repo"

    def test_split_branch_keeps_slash_branch(self):
        assert trd._split_branch("gitcode:owner/repo:feat/issue-6101") == (
            "gitcode:owner/repo", "feat/issue-6101")
        assert trd._split_branch("owner/repo:release/1.0") == (
            "owner/repo", "release/1.0")
        assert trd._split_branch("gitcode:owner/repo") == ("gitcode:owner/repo", "")

    def test_linked_repo_inline_slash_branch_not_lost(self, monkeypatch):
        _patch_scene(monkeypatch, {"linked_repos": [
            {"repo_key": "gitcode:frontend/practicehub:feat/practice",
             "role": "target"},
        ]})
        t = trd.resolve_target_repo(HOST, "scene-1")
        assert t["repo_key"] == TARGET
        assert t["branch"] == "feat/practice"
        assert t["source"] == "linked_repos"


class TestExtractRequirementsQA:
    def test_url_not_treated_as_module(self):
        spec = ("## Affected Modules\n"
                "参考 https://github.com/org/repo/blob/main/src/foo.py 的实现\n")
        reqs = trd.extract_spec_requirements(spec)
        assert reqs["modules"] == []
        assert "github.com/org/repo/blob/main/src/foo.py" not in reqs["modules"]

    def test_body_filename_not_treated_as_module(self):
        spec = "分析 target_repo_dispatch.py 的实现细节\n"
        reqs = trd.extract_spec_requirements(spec)
        assert "target_repo_dispatch.py" not in reqs["modules"]

    def test_tech_stack_section_bullets(self):
        spec = "## Tech Stack\n- Vue 3\n- TypeScript\n"
        reqs = trd.extract_spec_requirements(spec)
        assert "vue" in reqs["languages"]
        assert "typescript" in reqs["languages"]

    def test_chinese_affected_modules_map_web_language(self):
        spec = ("## Affected Modules\n"
                "| 模块 | 改动类型 | 说明 |\n"
                "|------|---------|------|\n"
                "| 前端渲染 | 修改 | 页面渲染 |\n"
                "| Markdown 渲染器 | 新增 | 渲染 |\n"
                "| CSS | 修改 | 样式 |\n"
                "| 测试 | 新增 | 单测 |\n")
        reqs = trd.extract_spec_requirements(spec)
        assert "web" in reqs["languages"]
        assert reqs["modules"] == []
        assert reqs["descriptive_modules"]

    def test_literal_backslash_n_spec_normalized(self):
        # QA 复审（Issue #6101）：平台 Spec 评论正文实测为字面量 \n，须先归一
        # 为真实换行再解析，否则整段当一行提取为空、静默 allow。
        spec = ("## Affected Modules\\n"
                "| 模块 | 改动类型 | 说明 |\\n"
                "|------|---------|------|\\n"
                "| 前端渲染 | 修改 | 页面渲染 |\\n")
        assert spec.count("\n") == 0
        assert spec.count("\\n") > 0
        reqs = trd.extract_spec_requirements(spec)
        assert "web" in reqs["languages"], reqs
        assert reqs["descriptive_modules"], reqs


class TestRequirementsUnverified:
    def test_descriptive_only_blocks_unverified(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET})
        spec = ("## Affected Modules\n"
                "| 场景配置 | 修改 | 存储与装配 |\n")
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", spec, probe=lambda *a: True)
        assert gate["action"] == "block"
        assert gate["reason"] == "target_repo_requirements_unverified"
        assert gate["unverified_modules"]

    def test_unverified_fallback_issue(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET,
                                   "mismatch_action": "fallback_issue"})
        spec = ("## Affected Modules\n"
                "| 场景配置 | 修改 | 存储与装配 |\n")
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", spec, probe=lambda *a: True)
        assert gate["action"] == "fallback_issue"
        assert gate["reason"] == "target_repo_fallback_issue"

    def test_chinese_frontend_modules_probe_target(self, monkeypatch):
        _patch_scene(monkeypatch, {"target_repo": TARGET})
        spec = ("## Affected Modules\n"
                "| 前端渲染 | 修改 | 页面 |\n"
                "| CSS | 修改 | 样式 |\n")

        def _probe(repo_key, ref, path):
            return path in ("package.json",)

        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", spec, probe=_probe)
        assert gate["action"] == "allow"
        assert gate["reason"] == "target_repo_capability_ok"

    def test_nonempty_spec_no_extractable_blocks_unverified(self, monkeypatch):
        # QA 复审（Issue #6101）：目标仓已声明 + spec 文本非空但提不出任何
        # requirement/descriptive → 必须 requirements_unverified，不得静默 allow。
        _patch_scene(monkeypatch, {"target_repo": TARGET})
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "## Affected Modules\n\n", probe=lambda *a: True)
        assert gate["action"] == "block"
        assert gate["reason"] == "target_repo_requirements_unverified"

    def test_literal_newline_spec_blocks_unverified(self, monkeypatch):
        # 真实平台形态：整段为字面量 \n，无法提取说明 → 阻断而非静默放行。
        _patch_scene(monkeypatch, {"target_repo": TARGET})
        gate = trd.evaluate_coding_target_dispatch(
            HOST, "5", "scene-1", "## Affected Modules\\n", probe=lambda *a: True)
        assert gate["action"] == "block"
        assert gate["reason"] == "target_repo_requirements_unverified"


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

class TestPipelineRedispatchGate:
    """Issue #6101 QA：门禁兜底覆盖非 /api/a2a 入口（events redispatch）。"""

    def test_gate_returns_block_for_declared_target(self, monkeypatch):
        from src.domains.runtime.pipeline import event_pipeline as ep
        _patch_scene(monkeypatch, {"target_repo": TARGET,
                                   "required_languages": ["python"]})
        monkeypatch.setattr(
            "src.domains.runtime.engine.target_repo_dispatch.fetch_latest_spec_text",
            lambda repo_key, issue_number: "")
        monkeypatch.setattr(
            "src.domains.runtime.engine.target_repo_dispatch._default_probe",
            lambda: (lambda repo_key, ref, path: False))
        gate = ep._coding_target_repo_gate(HOST, "5", "scene-1")
        assert gate is not None
        assert gate["action"] == "block"
        assert gate["reason"] == "target_repo_capability_mismatch"

    def test_gate_returns_none_without_target(self, monkeypatch):
        from src.domains.runtime.pipeline import event_pipeline as ep
        _patch_scene(monkeypatch, {})
        assert ep._coding_target_repo_gate(HOST, "5", "scene-1") is None
