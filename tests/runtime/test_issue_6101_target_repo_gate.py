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

    def test_literal_newline_real_spec_blocks_dispatch(self, monkeypatch):
        # QA 复审（Issue #6101）：真实平台 Spec 评论正文为字面量 \n（0 真实换行），
        # 须归一后仍能识别描述性模块并 fail-closed，不得静默 allow。
        client = self._setup()
        self._patch_scene(monkeypatch, {"target_repo": TARGET})
        self._patch_probe(monkeypatch, exists=True)
        self._patch_spec(monkeypatch, (
            "## Affected Modules\\n"
            "| 模块 | 改动类型 | 说明 |\\n"
            "|------|---------|------|\\n"
            "| 场景配置 | 修改 | 存储与装配 |\\n"))

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["skipped"] == "target_repo_requirements_unverified", data
        assert data["seq"] == 0, data
        assert self._events_for("coding") == []

    def test_no_target_repo_keeps_existing_dispatch(self, monkeypatch):
        client = self._setup()
        self._patch_scene(monkeypatch, {})
        self._patch_probe(monkeypatch, exists=False)

        resp = client.post("/api/a2a", json=self._body())
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data.get("seq", 0) > 0, data
        assert len(self._events_for("coding")) == 1

    def _seed_and_block_via_enqueue(self, monkeypatch, evt_extra):
        """直接走 `_enqueue_pipeline_task`（events redispatch / 订阅的公共入队口）。

        QA 复审（Issue #6101）：非 /api/a2a 入口须在 `_enqueue_pipeline_task`
        兜底阻断并留痕，不能只测 `_coding_target_repo_gate` helper。
        """
        from src.domains.runtime.pipeline import event_pipeline as ep

        self._setup()
        self._patch_scene(monkeypatch, {"target_repo": TARGET,
                                        "required_languages": ["python"]})
        self._patch_probe(monkeypatch, exists=False)
        seq = self._seed_event(agent="coding", status="running", issue_id="#5",
                               scene_id=SCENE)
        evt = {"event_type": "a2a_event", "issue_id": "5", **evt_extra}
        result = ep._enqueue_pipeline_task(
            REPO_KEY, seq, "coding", "", "", evt, "", "", 0,
            issue_id="5", scene_id=SCENE)
        return seq, result

    def _fail_diag(self, seq):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            row = db.cursor().execute(
                "SELECT status, payload FROM events WHERE seq=?", (seq,)).fetchone()
        assert row, "事件未落库"
        payload = json.loads(row[1] or "{}")
        return row[0], payload.get("_fail_diag") or {}

    def test_enqueue_blocks_redispatch_with_trace(self, monkeypatch):
        seq, result = self._seed_and_block_via_enqueue(
            monkeypatch, {"_redispatch": True, "source": "events_redispatch"})
        # 阻断：不入队（返回空 task id）
        assert result == "", result
        # 留痕：event_skipped 记录目标仓能力不匹配原因
        skips = self._skips_for()
        assert any(r[0] == "target_repo_capability_mismatch" for r in skips), skips
        # 留痕：原事件置 failed 并写入 _fail_diag 诊断码
        status, diag = self._fail_diag(seq)
        assert status == "failed", status
        assert diag.get("code") == "target_repo_capability_mismatch", diag

    def test_enqueue_blocks_pr_subscription_with_trace(self, monkeypatch):
        seq, result = self._seed_and_block_via_enqueue(
            monkeypatch, {"_subscription": True, "source": "pr_subscription"})
        assert result == "", result
        skips = self._skips_for()
        assert any(r[0] == "target_repo_capability_mismatch" for r in skips), skips
        status, diag = self._fail_diag(seq)
        assert status == "failed", status
        assert diag.get("code") == "target_repo_capability_mismatch", diag
