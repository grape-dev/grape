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

    def _patch_spec(self, monkeypatch, spec):
        monkeypatch.setattr(
            "src.domains.runtime.engine.target_repo_dispatch.fetch_latest_spec_text",
            lambda repo_key, issue_number: spec)

    def _latest_coding_task_env(self):
        from src.kernel.session_manager import db, db_lock
        from src.domains.runtime.engine.env_extra_security import decrypt_env_extra
        with db_lock:
            row = db.cursor().execute(
                "SELECT id, env_extra FROM agent_tasks WHERE repo_key=? "
                "AND agent_type='coding' ORDER BY created_at DESC LIMIT 1",
                (REPO_KEY,)).fetchone()
        if not row:
            return {}
        return decrypt_env_extra(row[1], task_id=str(row[0]))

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
        # QA 复审：成功路径必须真正把目标仓注入任务 env（GRAPE_TARGET_REPO*）。
        env = self._latest_coding_task_env()
        assert env.get("GRAPE_TARGET_REPO") == TARGET, env
        assert env.get("GRAPE_TARGET_REPO_BRANCH") == "dev", env

    def test_unverified_spec_blocks_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {"target_repo": TARGET})
        self._patch_probe(monkeypatch, exists=True)
        # 真实 Spec 形态：Affected Modules 只有无法探测的描述性模块
        self._patch_spec(monkeypatch, (
            "## Affected Modules\n"
            "| 场景配置 | 修改 | 存储与装配 |\n"))

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "target_repo_requirements_unverified", data
        assert data["seq"] == 0
        assert self._events_for("coding") == []
        # QA 复审：message 不得被 reserved 过滤退化成 reason 码
        assert data.get("message") != data.get("skipped"), data
        assert "coding dispatch blocked" in data.get("message", ""), data

    def test_no_target_repo_keeps_existing_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {})
        self._patch_probe(monkeypatch, exists=False)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data
        assert len(self._events_for("coding")) == 1