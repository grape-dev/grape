"""Issue #5468: PR 订阅派发注入纯数字 PR_NUMBER / ISSUE_NUMBER。

验收：
1. 无关联 Issue → `PR_NUMBER` 为纯数字，`ISSUE_NUMBER` 显式置空并标注
   `ISSUE_NUMBER_MISSING=1`（区分「无关联」与「变量缺失」）。
2. 带关联 Issue → `ISSUE_NUMBER` 注入真实编号；伪 issue_id 不承载真实编号，
   关联号由 `_pr_sub_linked_issue` 承载并随订阅事件 payload 持久化。
3. `_pr_sub_pr_number` 缺失时，PR 号由伪 issue_id（`pr_<N>_<scene>`）兜底解析，
   保证旧派发仍能直接用 `PR_NUMBER`。
"""
from unittest.mock import patch

from src.domains.runtime.pipeline.event_pipeline import (
    _dispatch_pr_subscription_extra,
    _inject_issue_pr_env,
    _pr_number_from_pr_sub_issue_id,
    _pr_sub_linked_issue_num,
)

_TEST_REPO = "gitcode:owner/repo"


def _pr_sub_evt(pr_num=257, scene="default", linked=None, with_pr_field=True):
    evt = {
        "type": "pull_request_opened",
        "issue_id": f"#pr_{pr_num}_{scene}" if pr_num else "",
        "payload": {"object_attributes": {"iid": pr_num}},
    }
    if with_pr_field:
        evt["_pr_sub_pr_number"] = pr_num
    if linked is not None:
        evt["_pr_sub_linked_issue"] = linked
    return evt


class TestInjectPrSubNumbers:
    def test_unlinked_pr_sub_pr_number_numeric_and_issue_explicit_empty(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(), _TEST_REPO)
        assert env.get("PR_NUMBER") == "257"
        assert env["PR_NUMBER"].isdigit()
        assert env.get("ISSUE_NUMBER") == ""
        assert env.get("ISSUE_NUMBER_MISSING") == "1"
        assert "GRAPE_ISSUE_ID" not in env

    def test_linked_issue_injected_even_with_pseudo_issue_id(self):
        env = {}
        _inject_issue_pr_env(env, _pr_sub_evt(linked="#66"), _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "66"
        assert "ISSUE_NUMBER_MISSING" not in env
        assert env.get("PR_NUMBER") == "257"

    def test_linked_issue_from_persisted_payload(self):
        evt = _pr_sub_evt()
        evt["payload"]["_pr_sub_linked_issue"] = "88"
        env = {}
        _inject_issue_pr_env(env, evt, _TEST_REPO)
        assert env.get("ISSUE_NUMBER") == "88"
        assert "ISSUE_NUMBER_MISSING" not in env

    def test_pr_number_falls_back_to_pseudo_issue_id(self):
        """旧派发未带 _pr_sub_pr_number / 顶层 pr_number，仅伪 issue_id 时可反解 PR 号。"""
        evt = {
            "type": "pull_request_opened",
            "issue_id": "#pr_512_scene-x",
            "payload": {},
        }
        env = {}
        _inject_issue_pr_env(env, evt, _TEST_REPO)
        assert env.get("PR_NUMBER") == "512"
        assert env.get("ISSUE_NUMBER") == ""
        assert env.get("ISSUE_NUMBER_MISSING") == "1"

    def test_non_pr_sub_event_unchanged(self):
        """普通事件无 issue_id 时不写 ISSUE_NUMBER_MISSING（不回归）。"""
        env = {}
        _inject_issue_pr_env(env, {"type": "push", "payload": {}}, _TEST_REPO)
        assert "ISSUE_NUMBER" not in env
        assert "ISSUE_NUMBER_MISSING" not in env


class TestPrSubHelperParsing:
    def test_pseudo_issue_id_parse(self):
        assert _pr_number_from_pr_sub_issue_id("#pr_257_default") == "257"
        assert _pr_number_from_pr_sub_issue_id("pr_42") == "42"
        assert _pr_number_from_pr_sub_issue_id("#pr_0_scene") == ""
        assert _pr_number_from_pr_sub_issue_id("#pr_abc_scene") == ""

    def test_linked_issue_only_native_ident(self):
        assert _pr_sub_linked_issue_num({"issue_id": "#66"}, {}) == ""
        assert _pr_sub_linked_issue_num({"_pr_sub_linked_issue": "66"}, {}) == "66"
        assert _pr_sub_linked_issue_num({}, {"_pr_sub_linked_issue": "#88"}) == "88"
        assert _pr_sub_linked_issue_num({}, {"_pr_sub_linked_issue": "pr_257_x"}) == ""


class TestExtraDispatchPersistsLinkedIssue:
    def test_linked_issue_written_into_subscription_payload(self):
        evt = {
            "type": "pull_request_opened",
            "actor": "human_user",
            "issue_id": "#pr_257_scene-a",
            "payload": {"object_attributes": {"iid": 257},
                        "pull_request": {"number": 257}},
            "_pr_sub_linked_issue": "66",
        }
        captured = {}

        def _fake_append_event(**kwargs):
            captured.update(kwargs)
            return 1

        with patch("src.domains.runtime.event_store.append_event", side_effect=_fake_append_event), \
             patch("src.domains.runtime.pipeline.event_pipeline._a2a_actor_for",
                   return_value="human_user"), \
             patch("src.domains.runtime.engine.engine_select.pick_engine",
                   return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline._fail_event"):
            _dispatch_pr_subscription_extra(
                _TEST_REPO, evt, "pull_request_opened",
                ("scene-a", "qa-cli", [], "", ""))

        assert captured.get("issue_id") == "#pr_257_scene-a"
        payload = captured.get("payload") or {}
        assert payload.get("_pr_sub_linked_issue") == "66"
        assert str(payload.get("pr_number")) == "257"

class TestRunPipelinePropagatesLinkedIssue:
    """run_pipeline → PR 订阅 extra 事件 payload 持久化真实关联 Issue（重派可恢复）。"""

    _REPO = "gitcode:XOcto/issue-5468"
    _BOT = "bot-5468"
    _ISSUE = 426

    def _clean(self):
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            for t in ("agent_tasks", "events", "issue_state", "issue",
                      "devops_agent_session", "devops_pipeline_scene",
                      "managed_repos", "event_skipped", "event_active_guard"):
                c.execute(f"DELETE FROM {t} WHERE repo_key LIKE 'gitcode:XOcto/issue-5468%'")
            c.execute("DELETE FROM devops_agent_session WHERE id LIKE 'sess-5468-%'")
            db.commit()

    def _seed(self):
        import json
        import uuid
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name, "
                "webhook_id, dev_scene, bot_gitcode_token, gitcode_webhook_token, bot_username) "
                "VALUES (?, 'XOcto', 'issue-5468', 'XOcto/issue-5468', 0, 'default', ?, 'wt-5468', 'grape_bot')",
                (self._REPO, self._BOT))
            for scene_id, skill in (("scene-5468-a", "qa-cli"), ("scene-5468-b", "pr-reviewer")):
                nodes = [{"tag": "qa", "skill": skill, "enabled": True}]
                c.execute(
                    "INSERT OR REPLACE INTO devops_pipeline_scene "
                    "(scene_id, name, repo_key, nodes_json, is_active, pr_subscription_enabled, advanced_options) "
                    "VALUES (?,?,?,?,1,1,?)",
                    (scene_id, scene_id, self._REPO, json.dumps(nodes),
                     json.dumps({"work_branch": "branch-5468"})))
            c.execute(
                "INSERT OR REPLACE INTO issue_state (repo_key, issue_id, stage, owner_agent, scene_id) "
                "VALUES (?, ?, 'qa', 'qa', 'scene-5468-a')",
                (self._REPO, f"#{self._ISSUE}"))
            c.execute(
                "INSERT INTO runtime_credentials (token_hash, name, device_name, scope, owner_name, status) "
                "VALUES (?,?,?, 'global', 'tester', 'active')",
                ("h5468" + uuid.uuid4().hex, "5468-cred", "5468-dev"))
            cid = c.lastrowid
            c.execute(
                "INSERT INTO agent_runtimes (name, display_name, credential_id, status, last_seen_at, scope, owner_id, installed, healthy) "
                "VALUES ('opencode-5468','opencode-5468',?, 'online', datetime('now'), 'global', '', 1, 1)",
                (cid,))
            c.execute(
                "INSERT INTO devops_agent_session (id, repo_key, agent_type, runtime_id, status, enable, repo_gitcode_token) "
                "VALUES (?, ?, 'qa', ?, 'idle', 1, ?)",
                ("sess-5468-qa", self._REPO, c.lastrowid, self._BOT))
            db.commit()

    def test_extra_event_payload_carries_linked_issue(self):
        import json
        from unittest.mock import patch as _patch
        from src.kernel.session_manager import db, db_lock

        self._clean()
        self._seed()
        try:
            raw = json.dumps({
                "object_attributes": {
                    "action": "open", "target_branch": "branch-5468", "iid": 777,
                    "title": f"fix for #{self._ISSUE}", "source_branch": "dev",
                },
                "project": {"path_with_namespace": "XOcto/issue-5468"},
                "user": {"username": "human_user"},
            }).encode()
            import src.domains.runtime.pipeline.event_pipeline as ep
            with _patch("src.domains.runtime.engine.engine_select.pick_engine", return_value=None), \
                 _patch("src.domains.mgmt.user.db.get_agent_bot_token", return_value=""), \
                 _patch("src.domains.mgmt.user.db.get_all_bot_usernames", return_value=["grape_bot"]):
                ep.run_pipeline(raw, {"X-GitCode-Event": "Merge Request Hook"},
                               account="XOcto/issue-5468")
            with db_lock:
                rows = db.cursor().execute(
                    "SELECT payload FROM events WHERE repo_key=? AND event_type='a2a_event' "
                    "ORDER BY seq", (self._REPO,)).fetchall()
            payloads = [json.loads(r[0]) for r in rows if r[0]]
            assert payloads, "应派发 PR 订阅 extra 事件"
            for payload in payloads:
                assert payload.get("_pr_sub_linked_issue") == str(self._ISSUE), payload
                assert str(payload.get("pr_number")) == "777"
        finally:
            self._clean()


class TestEarlyIssueResolution:
    """Issue #5468 A/B：run_pipeline 早期 issue_id 解析走 PR 专用口径。

    - A：Note Hook 的 object_attributes.iid 是评论 id，不得当 Issue 号；
    - B：分支为强信号；标题与 issues 列表指向不同 Issue 时冲突 fail-closed；
    - C：API-only 关联 Issue 带 token 可解析。
    """

    _REPO = "gitcode:owner/repo"

    def _note_payload(self, **obj_extra):
        obj = {"iid": 88001, "noteable_type": "MergeRequest", "noteable_iid": 777}
        obj.update(obj_extra)
        return {"object_attributes": obj, "project": {"path_with_namespace": "owner/repo"}}

    def test_note_hook_iid_not_treated_as_issue(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _resolve_pre_issue_id, resolve_issue_id, resolve_pr_issue_id)

        payload = self._note_payload()
        assert resolve_issue_id(payload) == "#88001"  # 旧缺陷路径：评论 id
        assert resolve_pr_issue_id(payload) == ""
        assert _resolve_pre_issue_id("note_hook_pr", payload, self._REPO) == ""

    def test_note_hook_api_fallback_uses_noteable_iid(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_pre_issue_id

        seen = {}

        class _Client:
            def get_pr(self, number):
                seen["pr"] = number
                return {"title": f"fix #{5468}", "head": {"ref": "dev"}, "issues": []}

        with patch("src.domains.runtime.vcs.api_client.create_client",
                   side_effect=lambda *a, **k: _Client()):
            got = _resolve_pre_issue_id("note_hook_pr", self._note_payload(), self._REPO,
                                        api_token="tok")
        assert str(seen["pr"]) == "777"  # 用 noteable_iid，不是评论 id 88001
        assert got == "#5468"

    def test_branch_signal_beats_issues_background_ref(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _resolve_pre_issue_id, resolve_issue_id)

        payload = {
            "object_attributes": {"iid": 2930, "source_branch": "feat/issue-5468"},
            "issues": [{"number": 6000}],
            "project": {"path_with_namespace": "owner/repo"},
        }
        assert resolve_issue_id(payload) == ""  # Issue #6944：issues 列表不作证据
        assert _resolve_pre_issue_id("pull_request_opened", payload, self._REPO) == "#5468"

    def test_title_and_issues_conflict_fails_closed(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_pre_issue_id

        payload = {
            "object_attributes": {"iid": 2930, "source_branch": "dev", "title": "fixes #5468"},
            "issues": [{"number": 6000}],
            "project": {"path_with_namespace": "owner/repo"},
        }
        assert _resolve_pre_issue_id("pull_request_opened", payload, self._REPO) == ""

    def test_api_only_linked_issue_requires_token(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_pre_issue_id

        payload = {
            "object_attributes": {"iid": 2930, "source_branch": "dev", "title": "no ref"},
            "project": {"path_with_namespace": "owner/repo"},
        }

        class _Client:
            def get_pr(self, number):
                return {"title": "fix #5468", "head": {"ref": "dev"}, "issues": []}

        assert _resolve_pre_issue_id("pull_request_opened", payload, self._REPO) == ""
        with patch("src.domains.runtime.vcs.api_client.create_client",
                   side_effect=lambda *a, **k: _Client()):
            assert _resolve_pre_issue_id("pull_request_opened", payload, self._REPO,
                                         api_token="tok") == "#5468"

    def test_non_pr_event_keeps_resolve_issue_id(self):
        from src.domains.runtime.pipeline.event_pipeline import _resolve_pre_issue_id

        payload = {"object_attributes": {"iid": 55, "noteable_iid": 66}}
        assert _resolve_pre_issue_id("issue_comment", payload, self._REPO) == "#55"


class TestExtraDispatchResolvesLinkedIssue:
    def test_extra_resolves_from_branch_when_field_absent(self):
        evt = {
            "type": "pull_request_opened",
            "actor": "human_user",
            "issue_id": "#pr_257_scene-a",
            "payload": {
                "object_attributes": {"iid": 257, "source_branch": "feat/issue-5468"},
                "pull_request": {"number": 257},
            },
        }
        captured = {}

        def _fake_append_event(**kwargs):
            captured.update(kwargs)
            return 1

        with patch("src.domains.runtime.event_store.append_event", side_effect=_fake_append_event), \
             patch("src.domains.runtime.pipeline.event_pipeline._a2a_actor_for",
                   return_value="human_user"), \
             patch("src.domains.runtime.engine.engine_select.pick_engine",
                   return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline._fail_event"):
            _dispatch_pr_subscription_extra(
                _TEST_REPO, evt, "pull_request_opened",
                ("scene-a", "qa-cli", [], "", ""))

        payload = captured.get("payload") or {}
        assert payload.get("_pr_sub_linked_issue") == "5468"
        assert str(payload.get("pr_number")) == "257"


class TestPrEntityPayloadResolvesAsPrEvenForA2A:
    """Issue #5468 复审：重派经 _load_event 重建后 event_type=a2a_event（无 type 键），
    仍须按 payload 的 PR/MR 实体结构走 PR 专用解析（Required 1）。"""

    _REPO = "gitcode:owner/repo"

    def test_note_hook_payload_on_a2a_uses_noteable_issue(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _resolve_pre_issue_id, resolve_issue_id)

        payload = {
            "object_attributes": {"iid": 88001, "noteable_type": "MergeRequest",
                                  "noteable_iid": 777},
            "merge_request": {"iid": 777, "title": "fix: #5468 sub env"},
            "issues": [{"number": 6000}],
            "project": {"path_with_namespace": "owner/repo"},
        }
        # Issue #6944：issues 列表不作证据；Issue #7145：标题 #5468 与 issues #6000
        # 冲突 → PR 事件不落 Issue 身份。两条都不能把评论 id 当 Issue。
        assert resolve_issue_id(payload) == ""
        assert _resolve_pre_issue_id("a2a_event", payload, self._REPO) == ""

    def test_background_issues_payload_on_a2a_uses_pr_resolution(self):
        from src.domains.runtime.pipeline.event_pipeline import (
            _resolve_pre_issue_id, resolve_issue_id)

        payload = {
            "object_attributes": {"iid": 777, "source_branch": "feat/issue-5468"},
            "issues": [{"number": 6000}],
            "project": {"path_with_namespace": "owner/repo"},
        }
        assert resolve_issue_id(payload) == ""
        assert _resolve_pre_issue_id("a2a_event", payload, self._REPO) == "#5468"

    def test_extract_pr_number_ignores_polluted_note_pr_number(self):
        from src.domains.runtime.pipeline.event_pipeline import _extract_pr_number

        payload = {
            "pr_number": "88001",  # 历史 ensure_pr_review_meta 用评论 id 污染
            "object_attributes": {"iid": 88001, "noteable_type": "MergeRequest",
                                  "noteable_iid": 777},
        }
        assert _extract_pr_number({}, payload, "a2a_event") == ("777", "payload")


class TestEnsurePrReviewMetaNoteHook:
    def test_note_hook_uses_noteable_iid_and_overrides_polluted_pr_number(self):
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            ensure_pr_review_meta)

        payload = {
            "pr_number": "88001",  # 被评论 id 污染的旧值
            "object_attributes": {"iid": 88001, "noteable_type": "MergeRequest",
                                  "noteable_iid": 777,
                                  "last_commit": {"id": "a" * 40}},
        }
        out = ensure_pr_review_meta(payload)
        assert str(out["pr_number"]) == "777"
        assert out["_review_head_sha"] == "a" * 40

    def test_non_note_event_still_keeps_existing_pr_number(self):
        from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
            ensure_pr_review_meta)

        out = ensure_pr_review_meta({"pr_number": "999", "pull_request": {"number": 257}})
        assert str(out["pr_number"]) == "999"


class TestRedispatchLoadEventShape:
    """Issue #5468 复审：_dispatch_pr_subscription_redispatch 消费 _load_event 形态
    （只有 event_type=a2a_event、payload 为 JSON 字符串、无 type 键）也必须拿到
    真实关联 Issue 与 PR 号（Optional E / Required 1+2）。"""

    _REPO = "gitcode:owner/repo"
    _SCENE = "scene-5468"
    _NODES = '[{"tag": "qa", "skill": "qa-cli", "enabled": true}]'

    def _load_shape_evt(self, payload):
        import json
        return {
            "seq": 77,
            "repo_key": self._REPO,
            "issue_id": "#pr_777_scene-5468",
            "agent_type": "qa",
            "event_type": "a2a_event",  # _load_event 只有这个键，没有 type
            "title": "A2A (订阅): QA",
            "result": "",
            "status": "failed",
            "payload": json.dumps(payload),
            "source": "gitcode",
            "actor": "human_user",
            "scene_id": self._SCENE,
            "account": "human_user",
        }

    def _run_redispatch(self, payload):
        from unittest.mock import patch as _patch
        from src.domains.runtime.pipeline.event_pipeline import (
            _dispatch_pr_subscription_redispatch)

        evt = self._load_shape_evt(payload)
        captured = {}

        def _fake_enqueue(repo_key, seq, agent_type, backend, skill_name, ev,
                          skill_id, skill_path, runtime_id, issue_id="", **kwargs):
            captured.update({"evt": ev, "issue_id": issue_id, "runtime_id": runtime_id})

        with _patch("src.domains.mgmt.public.scene_active_nodes_any",
                    return_value=(1, self._NODES)), \
             _patch("src.domains.runtime.engine.engine_select._repo_user_id",
                    return_value=0), \
             _patch("src.domains.runtime.engine.engine_select.pick_engine",
                    return_value=1), \
             _patch("src.domains.runtime.engine.engine_select.engine_name",
                    return_value="opencode"), \
             _patch("src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
                    return_value=("pool", {"pool_engine_ids": "", "pool_engine_source": ""}, None)), \
             _patch("src.domains.runtime.pipeline.event_pipeline.resolve_scene_node_skill_id",
                    return_value=""), \
             _patch("src.domains.runtime.pipeline.event_pipeline._repo_token_for_linked_issue",
                    return_value="tok"), \
             _patch("src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
                    side_effect=_fake_enqueue), \
             _patch("src.domains.runtime.event_store.update_event_status", return_value=None):
            ok = _dispatch_pr_subscription_redispatch(evt, 77, self._SCENE)
        return ok, captured

    def test_note_hook_redispatch_uses_noteable_iid_and_linked_issue(self):
        payload = {
            "pr_number": "88001",  # 旧事件顶层被评论 id 污染
            "object_attributes": {"iid": 88001, "noteable_type": "MergeRequest",
                                  "noteable_iid": 777},
            "merge_request": {"iid": 777, "title": "fix: #5468 sub env"},
            "issues": [{"number": 6000}],
            "project": {"path_with_namespace": "owner/repo"},
        }
        ok, captured = self._run_redispatch(payload)
        assert ok is True
        evt = captured["evt"]
        assert str(evt.get("_pr_sub_pr_number")) == "777"  # 不是评论 id 88001
        assert str(evt.get("_pr_sub_linked_issue") or "") == ""  # 标题与 issues 冲突 → 不落 Issue 身份
        assert captured["issue_id"] == "#pr_777_scene-5468"

    def test_background_issues_redispatch_uses_pr_resolution(self):
        payload = {
            "object_attributes": {"iid": 777, "source_branch": "feat/issue-5468"},
            "issues": [{"number": 6000}],
            "project": {"path_with_namespace": "owner/repo"},
        }
        ok, captured = self._run_redispatch(payload)
        assert ok is True
        evt = captured["evt"]
        assert str(evt.get("_pr_sub_pr_number")) == "777"
        assert str(evt.get("_pr_sub_linked_issue")) == "5468"
