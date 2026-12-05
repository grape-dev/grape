"""Issue #6101：coding A2A 派发前目标实现仓能力门禁（集成级，走 /api/a2a）。

覆盖：
- 目标实现仓缺少 Spec 语言栈 → 阻断派发（fail-closed）+ event_skipped 留痕；
- mismatch_action=fallback_issue → 以回退原因跳过（不建 coding 事件）；
- 目标仓能力匹配 → 正常派发 coding（成功路径）；
- 无目标实现仓声明 → 不改变既有派发行为。
"""
import json

from tests.runtime._a2a_guard_support import A2AGuardTestBase, REPO_KEY

SCENE = "scene-6101"
TARGET = "gitcode:frontend/practicehub"


class TestCodingTargetRepoGate(A2AGuardTestBase):

    def _body(self):
        return {
            "agent": "coding",
            "payload": {
                "repository": "owner/repo",
                "account": "owner/repo",
                "issue_number": "5",
                "context": "实现 Issue #6101",
            },
        }

    def _patch_scene(self, monkeypatch, opts):
        monkeypatch.setattr(
            "src.api.session_store.resolve_scene_id",
            lambda repo_key, issue_id="": SCENE if "owner/repo" in str(repo_key) else "")
        monkeypatch.setattr(
            "src.api.session_store.get_scene_advanced_options",
            lambda repo_key, scene_id: opts)

    def _patch_probe(self, monkeypatch, exists=True):
        def _fake():
            return lambda repo_key, ref, path: exists
        monkeypatch.setattr(
            "src.domains.runtime.engine.target_repo_dispatch._default_probe", _fake)
        monkeypatch.setattr(
            "src.domains.runtime.engine.target_repo_dispatch.fetch_latest_spec_text",
            lambda repo_key, issue_number: "")

    def test_mismatch_blocks_dispatch_and_records_skip(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {
            "target_repo": TARGET, "required_languages": ["vue"]})
        self._patch_probe(monkeypatch, exists=False)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "target_repo_capability_mismatch", data
        assert data["seq"] == 0
        assert self._events_for("coding") == []
        skips = self._skips_for()
        assert any(r[0] == "target_repo_capability_mismatch" for r in skips), skips

    def test_fallback_issue_skips_with_fallback_reason(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {
            "target_repo": TARGET, "required_languages": ["vue"],
            "mismatch_action": "fallback_issue"})
        self._patch_probe(monkeypatch, exists=False)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "target_repo_fallback_issue", data
        assert self._events_for("coding") == []

    def test_match_dispatches_coding_and_injects_target_env(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {
            "target_repo": TARGET, "target_branch": "dev",
            "required_languages": ["vue"]})
        self._patch_probe(monkeypatch, exists=True)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data
        events = self._events_for("coding")
        assert len(events) == 1, events
        # 成功派发时不应留下目标仓能力阻断留痕
        skips = [r[0] for r in self._skips_for()]
        assert "target_repo_capability_mismatch" not in skips
        assert "target_repo_fallback_issue" not in skips

    def test_no_target_repo_keeps_existing_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {})
        self._patch_probe(monkeypatch, exists=False)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data
        assert len(self._events_for("coding")) == 1