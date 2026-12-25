# -*- coding: utf-8 -*-
"""Issue #4385：PR 订阅 fan-out 按 (repo, pr, head_sha, skill) 短窗去重测试。

覆盖任务分解 T5：
- 同一 head 重复 webhook 窗口内跳过（含跨 scene 并行订阅）
- 跨 skill 多 scene 单次派发后重复 webhook 全跳过
- 更换 head 正常派发（重审语义不回归）
- 窗口过期可重派（函数级）
- completed 报告复用 reason=reuse_pr_report + report_id（函数级）
- skip 记录含原因与命中 id（key/reason/existing_task_seq/report_id 固定字段）
- 无 head_sha 行为不变（legacy payload 回归）
- bot 1.5 预派发通道同样过闸
- 窗口配置 clamp（300–600 区间）
"""
import json
import uuid
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:XOcto/pr-dedupe-repo"
_BOT_TOKEN = "pr-dedupe-bot-token"


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("agent_tasks", "events", "issue_state", "issue", "devops_agent_session",
                  "devops_pipeline_scene", "managed_repos", "event_skipped", "event_active_guard",
                  "grape_t_pr_review_dedupe_guard", "grape_t_pr_review_dedupe_keys"):
            c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'gitcode:XOcto/pr-dedupe-repo%'")
        c.execute("DELETE FROM devops_agent_session WHERE id LIKE 'sess-pr-dedupe-%'")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE '%pr-dedupe-%'")
        c.execute("DELETE FROM runtime_credentials WHERE name LIKE 'pr-dedupe-%'")
        db.commit()


def _seed(scenes):
    """scenes: [(scene_id, qa_skill), ...] 全部订阅 work_branch=branch-4385"""
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
            "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
            "VALUES (?, 'XOcto', 'pr-dedupe-repo', 'XOcto/pr-dedupe-repo', 0, 'default', ?, 'wt-4385', 'grape_bot')",
            (_REPO, _BOT_TOKEN))
        for scene_id, qa_skill in scenes:
            nodes = [{"tag": "qa", "skill": qa_skill, "enabled": True}]
            c.execute(
                "INSERT OR REPLACE INTO devops_pipeline_scene "
                "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled, advanced_options) "
                "VALUES (?,?,?,?,1,?,?)",
                (scene_id, scene_id, _REPO, json.dumps(nodes), 1,
                 json.dumps({"work_branch": "branch-4385"})))
        c.execute(
            "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
            "VALUES (?,?,?, 'global', 'tester', 'active')",
            ("h4385" + uuid.uuid4().hex, "pr-dedupe-cred", "pr-dedupe-dev"))
        cid = c.lastrowid
        c.execute(
            "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
            "VALUES ('opencode','opencode',?, 'online', datetime('now'), 'global', '', 1, 1)", (cid,))
        rid = c.lastrowid
        c.execute(
            "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable, repo_gitcode_token) "
            "VALUES (?, ?, ?, ?, 'idle', 1, ?)",
            ("sess-pr-dedupe-qa", _REPO, "qa", rid, _BOT_TOKEN))
        db.commit()


def _run_hook(actor, head_sha="sha-aaa", action="open", oldrev=None):
    """GitLab MR hook 形态；head_sha 走 object_attributes.last_commit.id。"""
    import src.domains.runtime.pipeline.event_pipeline as ep
    attrs = {"action": action, "target_branch": "branch-4385", "iid": 88,
             "title": "pr-dedupe", "source_branch": "dev"}
    if oldrev:
        attrs["oldrev"] = oldrev
    if head_sha:
        attrs["last_commit"] = {"id": head_sha}
    raw = json.dumps({
        "object_attributes": attrs,
        "project": {"path_with_namespace": "XOcto/pr-dedupe-repo"},
        "user": {"username": actor},
        "commits": ([{"id": "c1", "message": "new"}] if oldrev else []),
    }).encode()
    with patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=None), \
         patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""), \
         patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
        ep.run_pipeline(raw, {"X-GitCode-Event": "Merge Request Hook"},
                        account="XOcto/pr-dedupe-repo")


def _events():
    """派发事件（排除 runtime_blocked 等系统留痕：无引擎环境会追加一条回执，
    与本测试的派发计数无关）。"""
    with db_lock:
        return db.cursor().execute(
            "SELECT seq, event_type, agent_type, scene_id FROM events "
            "WHERE repo_key=? AND event_type NOT IN "
            "('runtime_retry','runtime_stalled','runtime_blocked','runtime_disposal') "
            "ORDER BY seq", (_REPO,)).fetchall()


def _skips():
    with db_lock:
        return db.cursor().execute(
            "SELECT reason, detail, issue_id FROM event_skipped WHERE repo_key=? ORDER BY rowid",
            (_REPO,)).fetchall()


class TestPRReviewDedupePipeline:
    """全拟真：事件真实落库（只挡 pick_engine），断言窗口内只派发一次。"""

    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        yield
        _clean()

    def _mark_events_active(self, status="running"):
        """pick_engine 被 mock 为 None 时事件会标 failed；这里复位为活跃/终态，
        模拟审查任务在窗口内执行中（failed 允许重派是既有口径，不在本测试范围）。"""
        with db_lock:
            db.cursor().execute(
                "UPDATE events SET status=? WHERE repo_key=?", (status, _REPO))
            db.commit()

    def test_duplicate_webhook_same_head_skipped(self):
        """同一 head 重复 webhook：窗口内不再派发，skip 留痕含命中 seq。"""
        _seed([("scene-A", "qa-cli")])
        _run_hook("songspace", head_sha="sha-aaa")
        first = _events()
        assert len(first) == 1, f"首次应派发 1 条, 实际 {first}"
        self._mark_events_active()
        _run_hook("songspace", head_sha="sha-aaa")
        rows = _events()
        assert len(rows) == 1, f"重复 webhook 不应新增事件, 实际 {rows}"
        skips = _skips()
        dedupe_skips = [s for s in skips if s[0] == "duplicate_pr_head"]
        assert dedupe_skips, f"应有 duplicate_pr_head 留痕, 实际 {skips}"
        detail = dedupe_skips[-1][1]
        assert f"existing_task_seq={first[0][0]}" in detail
        assert "key=prrev:" in detail and "sha-aaa" in detail
        assert "#pr_88" == dedupe_skips[-1][2]

    def test_main_route_registers_dedupe_key_ledger(self):
        """主路由直插事件把去重键登记进账本（Issue #7083 F3）。

        闸门把 _pr_review_dedupe_keys 写进 payload，主路由却走裸 INSERT；登记
        必须与事件行同事务落账本，否则等值查询恒空、复用/条件窃取语义退化。
        """
        import src.domains.runtime.pipeline.event_pipeline as ep
        _seed([("scene-A", "qa-cli")])
        _run_hook("songspace", head_sha="sha-aaa")
        dispatched = _events()
        assert len(dispatched) == 1, dispatched
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa-cli", "branch-4385")
        with db_lock:
            rows = db.cursor().execute(
                "SELECT event_seq, created_at FROM grape_t_pr_review_dedupe_keys "
                "WHERE repo_key=? AND dedupe_key=?", (_REPO, key)).fetchall()
        assert [int(r[0]) for r in rows] == [dispatched[0][0]], (key, rows, dispatched)
        assert rows[0][1], "账本行必须有 UTC naive created_at"
        assert ep._query_pr_review_dedupe_rows(_REPO, key, 600), "等值查询应命中主路由登记"

    def test_multiscene_cross_skill_duplicate_all_skipped(self):
        """双场景不同 skill 首次各派发一次；重复 webhook 两条通道全跳过。"""
        _seed([("scene-A", "qa-cli"), ("scene-B", "pr-reviewer")])
        _run_hook("songspace", head_sha="sha-bbb")
        first = _events()
        assert len(first) == 2, f"双场景首次应 2 条, 实际 {first}"
        self._mark_events_active()
        _run_hook("songspace", head_sha="sha-bbb")
        rows = _events()
        assert len(rows) == 2, f"重复 webhook 不应新增事件, 实际 {rows}"
        dedupe_skips = [s for s in _skips() if s[0] == "duplicate_pr_head"]
        assert len(dedupe_skips) == 2, f"两个 skill 各应留痕 1 条, 实际 {dedupe_skips}"

    def test_changed_head_dispatches_new_review(self):
        """head_sha 变化 → 新键 → 正常触发一次新审查（重审语义不回归）。"""
        _seed([("scene-A", "qa-cli")])
        _run_hook("songspace", head_sha="sha-aaa")
        # 模拟首次审查完成：终态释放守卫（生产由终态钩子释放）
        with db_lock:
            db.cursor().execute(
                "DELETE FROM event_active_guard WHERE repo_key=?", (_REPO,))
            db.cursor().execute(
                "UPDATE events SET status='completed' WHERE repo_key=?", (_REPO,))
            db.commit()
        _run_hook("songspace", head_sha="sha-ccc")
        rows = _events()
        assert len(rows) == 2, f"新 head 应派发新审查, 实际 {rows}"
        assert any(r[2] == "qa" for r in rows)

    def test_no_head_sha_keeps_legacy_behavior(self):
        """无 head_sha（legacy payload）：闸门关闭，重复 webhook 仍按现状派发。"""
        _seed([("scene-A", "qa-cli")])
        _run_hook("songspace", head_sha="")
        with db_lock:
            # 同 scene 伪 issue_id 的既有 60s 去重会拦截第二次——清守卫并回溯
            # created_at 以隔离「无 head_sha 时新闸门不接管」这一变量。
            db.cursor().execute("DELETE FROM event_active_guard WHERE repo_key=?", (_REPO,))
            db.cursor().execute(
                "UPDATE events SET created_at=datetime('now','-1 hour') WHERE repo_key=?", (_REPO,))
            db.commit()
        _run_hook("songspace", head_sha="")
        rows = _events()
        dedupe_skips = [s for s in _skips() if s[0] in ("duplicate_pr_head", "reuse_pr_report")]
        assert not dedupe_skips, f"无 head_sha 不应触发新去重, 实际 {dedupe_skips}"
        assert len(rows) >= 1, "无 head_sha 不应阻断正常派发"

    def test_bot_early_dispatch_gated(self):
        """bot 1.5 预派发通道同样过闸：重复 webhook 不再产生 a2a_event。"""
        _seed([("scene-A", "qa-cli")])
        _run_hook("grape_bot", head_sha="sha-aaa")
        first = _events()
        assert len(first) == 1 and first[0][1] == "a2a_event", f"bot 应 1 条 a2a, 实际 {first}"
        self._mark_events_active()
        _run_hook("grape_bot", head_sha="sha-aaa")
        rows = _events()
        assert len(rows) == 1, f"重复 webhook bot 通道不应新增, 实际 {rows}"
        assert any(s[0] == "duplicate_pr_head" for s in _skips())


class TestPRReviewDedupeUnit:
    """函数级：窗口过期 / 报告复用 / head_sha 解析 / 窗口 clamp。"""

    @pytest.fixture(autouse=True)
    def _setup(self):
        _clean()
        _seed([("scene-A", "qa-cli")])
        yield
        _clean()

    def _seed_registered_event(self, key, status="pending", age_clause="datetime('now')",
                               skill="qa-cli", event_type="a2a_event", agent_type="qa",
                               claim_token=""):
        """age_clause 为 SQLite 时间表达式（内插，测试内控），如 datetime('now','-1 hour')。
        claim_token 随 payload 落库（生产由闸门登记），终态重试据此做条件窃取。"""
        _payload = {"_pr_review_dedupe_keys": {skill: key}}
        if claim_token:
            _payload["_pr_review_dedupe_claim_token"] = claim_token
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, source, agent_type, title, actor, "
                "summary, payload, status, result, scene_id, entity_type, created_at) "
                f"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,{age_clause})",
                (_REPO, "#pr_88_scene-A", event_type, "a2a", agent_type, "PR 订阅 QA: scene-A",
                 "grape_bot", "PR 订阅并行: scene=scene-A → qa",
                 json.dumps(_payload),
                 status, "", "scene-A", "pull_request"))
            seq = c.lastrowid
            # Issue #7083：生产由 append_event 同事务登记独立账本；直插事件需同步模拟。
            # 账本保留事件粒度（主键含 event_seq、键用 SHA-256），同键多事件各一行。
            from src.domains.runtime.event_store import _pr_review_dedupe_hash
            c.execute(
                "INSERT INTO grape_t_pr_review_dedupe_keys "
                "(repo_key, dedupe_hash, dedupe_key, event_seq, claim_token, created_at) "
                f"VALUES (?,?,?,?,?,{age_clause}) "
                "ON CONFLICT(repo_key, dedupe_hash, event_seq) DO UPDATE SET "
                "dedupe_key=excluded.dedupe_key, claim_token=excluded.claim_token, "
                "created_at=excluded.created_at",
                (_REPO, _pr_review_dedupe_hash(key), key, seq, claim_token))
            db.commit()
        return seq

    def _evt(self, head_sha="sha-aaa"):
        return {"payload": {"object_attributes": {"iid": 88, "last_commit": {"id": head_sha}}}}

    def test_window_expired_allows_redispatch(self):
        """窗口过期：同键登记事件已老于窗口 → 允许重派。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa-cli")
        self._seed_registered_event(key, age_clause="datetime('now','-1 hour')")
        evt = self._evt()
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert len(out) == 1, "窗口过期应放行"

    def test_window_active_blocks(self):
        """窗口内同键登记事件存在 → 拦截并留痕。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa-cli")
        seq = self._seed_registered_event(key)
        evt = self._evt()
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "窗口内应拦截"
        skips = _skips()
        assert skips and skips[-1][0] == "duplicate_pr_head"
        assert f"existing_task_seq={seq}" in skips[-1][1]

    def test_completed_reuses_report(self):
        """同键已完成 → reason=reuse_pr_report，report_id 优先取 agent_tasks.id。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa-cli")
        seq = self._seed_registered_event(key, status="completed")
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, prompt) "
                "VALUES ('t-4385-1', 'sess-pr-dedupe-qa', 1, ?, ?, 'p')", (seq, _REPO))
            db.commit()
        evt = self._evt()
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == []
        skips = _skips()
        assert skips[-1][0] == "reuse_pr_report"
        assert "report_id=t-4385-1" in skips[-1][1], skips[-1][1]
        assert f"existing_task_seq={seq}" in skips[-1][1]

    def test_failed_event_allows_retry(self):
        """failed 登记事件不算命中：允许立即重派（失败重试口径）。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa-cli")
        self._seed_registered_event(key, status="failed")
        out = ep._gate_pr_review_matches(_REPO, self._evt(), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert len(out) == 1, "failed 应允许重派"

    def test_head_sha_payload_shapes(self):
        """head_sha 兼容各 payload 形态 + 缺失返回空。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        assert ep.resolve_pr_head_sha(
            {"payload": {"pull_request": {"head": {"sha": "gh-sha"}}}}) == "gh-sha"
        assert ep.resolve_pr_head_sha(
            {"payload": {"merge_request": {"sha": "gl-sha"}}}) == "gl-sha"
        assert ep.resolve_pr_head_sha(
            {"payload": {"object_attributes": {"last_commit": {"sha": "lc-sha"}}}}) == "lc-sha"
        assert ep.resolve_pr_head_sha(
            {"payload": {"object_attributes": {"sha": "oa-sha"}}}) == "oa-sha"
        assert ep.resolve_pr_head_sha(
            {"payload": {"commits": [{"id": "c0"}, {"id": "c9"}]}}) == "c9"
        assert ep.resolve_pr_head_sha({"payload": {}}) == ""
        assert ep.resolve_pr_head_sha({}) == ""

    def test_window_config_clamp(self, monkeypatch):
        """PR_REVIEW_DEDUPE_WINDOW_SECONDS：默认 600，clamp 300–600，非法回退。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        monkeypatch.delenv("PR_REVIEW_DEDUPE_WINDOW_SECONDS", raising=False)
        assert ep._pr_review_dedupe_window_seconds() == 600
        monkeypatch.setenv("PR_REVIEW_DEDUPE_WINDOW_SECONDS", "100")
        assert ep._pr_review_dedupe_window_seconds() == 300
        monkeypatch.setenv("PR_REVIEW_DEDUPE_WINDOW_SECONDS", "900")
        assert ep._pr_review_dedupe_window_seconds() == 600
        monkeypatch.setenv("PR_REVIEW_DEDUPE_WINDOW_SECONDS", "450")
        assert ep._pr_review_dedupe_window_seconds() == 450
        monkeypatch.setenv("PR_REVIEW_DEDUPE_WINDOW_SECONDS", "abc")
        assert ep._pr_review_dedupe_window_seconds() == 600

    def test_key_terminator_avoids_skill_prefix_collision(self):
        """LIKE 引号闭合：key=`...|qa-cli` 不误命中 skill=`qa-cli-2` 的登记。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key_long = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa-cli-2")
        self._seed_registered_event(key_long)
        # 同 head 同 skill=qa-cli（是已登记 skill 的前缀）→ 不应命中
        out = ep._gate_pr_review_matches(_REPO, self._evt(), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert len(out) == 1, "skill 前缀不得误命中"

    def test_like_wildcards_escaped_no_false_hit(self):
        """skill 含 `_`/`%`：LIKE 通配符不得把不同键误判为命中（审查 §1）。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key_underscore = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa_cli")
        self._seed_registered_event(key_underscore, skill="qa_cli")
        # 未转义时 `_` 会匹配 `qa-cli` 的任意字符 → 误跳过正常审查
        out = ep._gate_pr_review_matches(_REPO, self._evt(), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert len(out) == 1, "`_` 不得作为 LIKE 通配符误命中"
        key_pct = ep._pr_review_dedupe_key(_REPO, 88, "sha-aaa", "qa%cli")
        self._seed_registered_event(key_pct, skill="qa%cli")
        out2 = ep._gate_pr_review_matches(_REPO, self._evt(), "pull_request_opened",
                                          [("scene-B", "qaXcli", [], "", [])])
        assert len(out2) == 1, "`%` 不得作为 LIKE 通配符误命中"

    def test_non_opened_updated_event_family_blocks(self):
        """闸门全 PR 事件族生效：note_hook_pr / pull_request_review 登记同样可扫描（审查 §3）。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key_note = ep._pr_review_dedupe_key(_REPO, 88, "sha-note", "qa-cli")
        seq_note = self._seed_registered_event(key_note, skill="qa-cli",
                                                event_type="note_hook_pr")
        evt = {"payload": {"pull_request": {"number": 88, "head": {"sha": "sha-note"}}}}
        out = ep._gate_pr_review_matches(_REPO, evt, "note_hook_pr",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "note_hook_pr 首派登记必须被闸门扫描命中"
        assert f"existing_task_seq={seq_note}" in _skips()[-1][1]

        key_rev = ep._pr_review_dedupe_key(_REPO, 88, "sha-rev", "qa-cli")
        seq_rev = self._seed_registered_event(key_rev, skill="qa-cli",
                                              event_type="pull_request_review")
        evt2 = {"payload": {"pull_request": {"number": 88, "head": {"sha": "sha-rev"}}}}
        out2 = ep._gate_pr_review_matches(_REPO, evt2, "pull_request_review",
                                          [("scene-A", "qa-cli", [], "", [])])
        assert out2 == [], "pull_request_review 首派登记必须被闸门扫描命中"
        assert f"existing_task_seq={seq_rev}" in _skips()[-1][1]

    def test_guard_atomic_claim_single_winner(self):
        """并发同键守卫：唯一约束原子抢占，多 token 仅一次 claimed（审查 §2）。"""
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-race", "qa-cli")
        results = [claim_pr_review_dedupe_guard(_REPO, key, 600, f"tok-{i}")
                   for i in range(5)]
        assert sum(1 for r in results if r.get("claimed")) == 1, results

    def test_concurrent_inflight_gate_second_skipped(self):
        """首个 webhook 已抢守卫但事件未落库时，第二个并发 webhook 被拦截留痕。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        evt1, evt2 = self._evt(), self._evt()
        out1 = ep._gate_pr_review_matches(_REPO, evt1, "pull_request_opened",
                                          [("scene-A", "qa-cli", [], "", [])])
        assert len(out1) == 1, "首个事件应抢到守卫"
        out2 = ep._gate_pr_review_matches(_REPO, evt2, "pull_request_opened",
                                          [("scene-A", "qa-cli", [], "", [])])
        assert out2 == [], "并发同键第二个事件应被拦截"
        detail = _skips()[-1][1]
        assert "reason=duplicate_pr_head" in detail and "status=in_flight" in detail
        # 同事件两通道复用 claim_token：自身登记重入不得被判重复
        out1b = ep._gate_pr_review_matches(_REPO, evt1, "pull_request_opened",
                                           [("scene-A", "qa-cli", [], "", [])])
        assert len(out1b) == 1, "同一事件的自身登记应放行（不重复留痕）"

    def test_failed_event_steals_stale_guard(self):
        """既有登记为 failed 终态：按登记事件记录的旧 token 条件窃取守卫，允许立即重派。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-fail", "qa-cli")
        self._seed_registered_event(key, status="failed", claim_token="old-token")
        old = claim_pr_review_dedupe_guard(_REPO, key, 600, "old-token")
        assert old.get("claimed")
        evt = self._evt("sha-fail")
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert len(out) == 1, "failed 登记应允许窃取守卫后重派"
        # 守卫已被本次重派抢占为新 token；claim_token 已随 payload 登记
        assert evt["payload"]["_pr_review_dedupe_claim_token"] == \
            evt["_pr_review_dedupe_claim_token"]

    def test_failed_registration_guard_reclaimed_skips(self):
        """QA 第三轮 Required：failed 登记 + 守卫已被**另一 token** 抢占（并发
        in-flight、事件尚未落库）→ 第二个闸门必须 skip，不得窃走守卫双派发。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-fail2", "qa-cli")
        # 既有 failed 登记（记录旧 token T1）
        self._seed_registered_event(key, status="failed", claim_token="T1")
        # W2 已抢到守卫（新 token T2），但其派发事件尚未落库
        w2 = claim_pr_review_dedupe_guard(_REPO, key, 600, "T2")
        assert w2.get("claimed")
        # W3 终态重试：账本只有 T1 登记 → 期望 T1 ≠ 当前守卫 T2 → 不得窃取
        evt = self._evt("sha-fail2")
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "守卫已被并发 in-flight 抢占时必须 skip，不得无条件窃取"
        detail = _skips()[-1][1]
        assert "reason=duplicate_pr_head" in detail and "status=in_flight" in detail, detail
        # 守卫仍归 W2（T2），未被 W3 窃走
        from src.domains.runtime.event_store import find_pr_review_dedupe_guard
        assert find_pr_review_dedupe_guard(_REPO, key).get("claim_token") == "T2"

    def test_failed_registration_without_token_fails_closed(self):
        """升级前落库的终态登记无 claim_token 记录：不窃取守卫（fail-closed，
        窗口后自愈），避免对旧事件退回「读当前守卫行」的无条件窃取。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-legacy", "qa-cli")
        self._seed_registered_event(key, status="failed")  # 无 token 字段
        claim_pr_review_dedupe_guard(_REPO, key, 600, "legacy-guard-token")
        out = ep._gate_pr_review_matches(_REPO, self._evt("sha-legacy"), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "无登记 token 的终态登记不得窃取守卫"
        assert "status=in_flight" in _skips()[-1][1]

    def test_orphan_guard_blocks_then_self_heals_after_window(self):
        """孤儿守卫（闸门抢到守卫后异常、事件未落库）：窗口内 fail-closed 拦截
        并留痕，窗口过后守卫过期自愈、允许重派（QA 第三轮判断项补测）。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.runtime.event_store import claim_pr_review_dedupe_guard
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-orphan", "qa-cli")
        # 模拟：闸门抢到守卫后主路由前异常 → 无账本登记，守卫成孤儿
        assert claim_pr_review_dedupe_guard(_REPO, key, 600, "orphan-token").get("claimed")
        out = ep._gate_pr_review_matches(_REPO, self._evt("sha-orphan"), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "孤儿守卫窗口内应拦截（并发同键口径）"
        assert "status=in_flight" in _skips()[-1][1]
        # 窗口过后：claim 前先删过期守卫 → 自愈允许重派
        with db_lock:
            db.cursor().execute(
                "UPDATE grape_t_pr_review_dedupe_guard SET created_at=datetime('now','-20 minutes') "
                "WHERE repo_key=? AND dedupe_key=?", (_REPO, key))
            db.commit()
        out2 = ep._gate_pr_review_matches(_REPO, self._evt("sha-orphan"), "pull_request_opened",
                                          [("scene-A", "qa-cli", [], "", [])])
        assert len(out2) == 1, "窗口过后孤儿守卫应自愈放行"

    def _evt_branch(self, head_sha="sha-aaa", target_branch="branch-4385"):
        """带目标分支的 PR 事件（#4185 retarget 场景）。"""
        return {"payload": {"object_attributes": {
            "iid": 88, "last_commit": {"id": head_sha},
            "target_branch": target_branch}}}

    def test_retarget_same_head_new_target_branch_dispatches(self):
        """R6-2：同 head_sha 改目标分支（#4185 retarget）→ 键含目标分支 → 不得被
        旧目标分支的窗口登记按 duplicate_pr_head 永久吞掉，必须重新派发。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        old_key = ep._pr_review_dedupe_key(
            _REPO, 88, "sha-aaa", "qa-cli", "branch-4385")
        self._seed_registered_event(old_key)
        evt = self._evt_branch("sha-aaa", "branch-4185")
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_updated",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert len(out) == 1, "retarget 必须按新目标分支重新派发，不得被旧键去重吞掉"
        assert not [s for s in _skips() if s[0] == "duplicate_pr_head"], \
            "新目标分支不应命中旧分支的 duplicate 留痕"

    def test_retarget_duplicate_same_new_branch_still_skipped(self):
        """R6-2：retarget 后同新目标分支的重复 webhook 仍按新键去重（不回归）。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        new_key = ep._pr_review_dedupe_key(
            _REPO, 88, "sha-aaa", "qa-cli", "branch-4185")
        seq = self._seed_registered_event(new_key)
        evt = self._evt_branch("sha-aaa", "branch-4185")
        out = ep._gate_pr_review_matches(_REPO, evt, "pull_request_updated",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "同一新目标分支的重复 webhook 仍须拦截"
        skips = _skips()
        assert skips and skips[-1][0] == "duplicate_pr_head"
        assert f"existing_task_seq={seq}" in skips[-1][1]

    def test_dedupe_keys_table_has_unique_index(self):
        """Issue #7083 守卫①：账本主键为 (repo_key, dedupe_hash, event_seq)，
        保留事件粒度且用定长哈希规避 MySQL TEXT 主键截断。"""
        with db_lock:
            c = db.cursor()
            unique_cols = []
            for idx in c.execute(
                    "PRAGMA index_list(grape_t_pr_review_dedupe_keys)").fetchall():
                if idx[2]:
                    unique_cols.append(
                        [r[2] for r in c.execute(f"PRAGMA index_info({idx[1]})").fetchall()])
        assert ["repo_key", "dedupe_hash", "event_seq"] in unique_cols, unique_cols

    def test_dedupe_query_has_no_payload_like_scan(self):
        """Issue #7083 守卫②：判重查询走独立表等值，无 payload LIKE / 逐行 JSON 解析。"""
        import inspect
        import src.domains.runtime.pipeline.event_pipeline as ep
        src = inspect.getsource(ep._query_pr_review_dedupe_rows)
        assert "LIKE" not in src.upper(), src
        assert "json.loads" not in src, src
        assert "grape_t_pr_review_dedupe_keys" in src, src

    def test_backfill_normalizes_events_created_at_to_utc(self):
        """Issue #7083：回填把 events 存储墙钟归一为账本表 UTC naive。

        MySQL 下 events.created_at 是 CST 墙钟；若原样搬运，UTC 查询 cutoff 会把
        窗口放大 ~8h。模拟 mysql 后端，校验 CST 墙钟被转回同一时刻的 UTC naive。
        """
        from src.domains.runtime.migrations import ensure_pr_review_dedupe_keys_table as m
        with patch("src.kernel.time_utils._db_backend", return_value="mysql"):
            out = m._utc_naive("2026-01-01 20:00:00")
        assert out == "2026-01-01 12:00:00", out

    def test_append_event_registers_key_per_event_and_query_returns_all(self):
        """Issue #7083：事件落库同事务登记账本；账本保留事件粒度，同键多事件各
        一行，查询返回全部（seq DESC），同一 (键, 事件) 重入幂等。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        from src.domains.runtime.event_store import append_event
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-write", "qa-cli")
        payload = {"_pr_review_dedupe_keys": {"qa-cli": key},
                   "_pr_review_dedupe_claim_token": "tok-write"}
        first = append_event(_REPO, "a2a_event", issue_id="#pr_88", agent_type="qa",
                             payload=dict(payload), status="failed")
        second = append_event(_REPO, "a2a_event", issue_id="#pr_88", agent_type="qa",
                              payload=dict(payload), status="pending")
        assert first > 0 and second > first
        rows = ep._query_pr_review_dedupe_rows(_REPO, key, 600)
        assert [r["seq"] for r in rows] == [second, first], rows
        assert [r["status"] for r in rows] == ["pending", "failed"], rows
        assert rows[0]["claim_token"] == "tok-write"
        with db_lock:
            n = db.cursor().execute(
                "SELECT COUNT(*) FROM grape_t_pr_review_dedupe_keys WHERE repo_key=? AND dedupe_key=?",
                (_REPO, key)).fetchone()[0]
        assert n == 2, "同键多事件必须各留一行（事件粒度）"

    def test_same_key_multi_events_any_active_blocks(self):
        """Issue #7083 QA 复审 Critical：同一 key 被多个事件登记时，任一事件活跃/
        已完成即阻断，不能被「最新一行是 failed」覆盖而重复派发。

        多场景 fan-out 事件继承共享 payload 的同一批键：较早 running 的 E1 与较新
        failed 的 E2 都登记 keyB。旧实现扫同键所有事件、任一 hit 即阻断；账本若只
        留最新一行（E2 failed）则漏判 → 重复派发。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-multi", "qa-cli")
        # E1：较早的活跃事件（skillA 主事件）
        e1 = self._seed_registered_event(key, status="running")
        # E2：较新的 failed 事件（skillB extra 补派）
        e2 = self._seed_registered_event(key, status="failed")
        assert e2 > e1
        out = ep._gate_pr_review_matches(_REPO, self._evt("sha-multi"), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == [], "较早 still-running 事件必须阻断重派（任一 hit 即阻断）"
        skips = _skips()
        assert skips and skips[-1][0] == "duplicate_pr_head"
        assert f"existing_task_seq={e1}" in skips[-1][1], skips[-1][1]

    def test_same_key_multi_events_latest_completed_reuses_latest_report(self):
        """同键多事件且最新为 completed：复用最新事件报告，不被较早 running 行遮挡。"""
        import src.domains.runtime.pipeline.event_pipeline as ep
        key = ep._pr_review_dedupe_key(_REPO, 88, "sha-multi2", "qa-cli")
        e1 = self._seed_registered_event(key, status="running")
        e2 = self._seed_registered_event(key, status="completed")
        assert e2 > e1
        with db_lock:
            db.cursor().execute(
                "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, repo_key, prompt) "
                "VALUES ('t-4385-multi', 'sess-pr-dedupe-qa', 1, ?, ?, 'p')", (e2, _REPO))
            db.commit()
        out = ep._gate_pr_review_matches(_REPO, self._evt("sha-multi2"), "pull_request_opened",
                                         [("scene-A", "qa-cli", [], "", [])])
        assert out == []
        skips = _skips()
        assert skips[-1][0] == "reuse_pr_report"
        assert f"existing_task_seq={e2}" in skips[-1][1], skips[-1][1]
        assert "report_id=t-4385-multi" in skips[-1][1], skips[-1][1]
