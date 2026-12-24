# -*- coding: utf-8 -*-
"""Issue #7255：PR 审查任务 claim/启动前的 head 锚点二次校验。

覆盖验收标准：
- 排队期间 head 前移：启动前二次取号识别锚点过期，把锚点刷新到实时 head 并按新
  键登记，避免以旧 head 产出报告；
- 锚点过期且已有其它活跃/完成事件在审同一实时 head → 判 superseded 终止，不再
  重复审查（复用 #4385 的 _pr_review_dedupe_key 作第二道闸）；
- 锚点一致 / 无法取号时 fail-open 放行，不阻断正常派发。
"""
from unittest.mock import patch

import pytest

from src.api import git_repo_api
from src.domains.runtime.event_store import append_event
from src.domains.runtime.pipeline import event_pipeline as ep
from src.kernel.session_manager import db, db_lock

_REPO = "gitcode:XOcto/pr-anchor-7255"
_PR = 7255
_OLD = "a" * 40
_NEW = "b" * 40


def _clean():
    with db_lock:
        c = db.cursor()
        for t in ("events", "event_skipped", "grape_t_pr_review_dedupe_guard",
                  "grape_t_pr_review_dedupe_keys"):
            c.execute(f"DELETE FROM {t} WHERE repo_key=?", (_REPO,))
        db.commit()


def _evt(anchor=_OLD, target_branch="weekly-mys"):
    return {"_pr_sub_head_sha": anchor, "payload": {
        "object_attributes": {"iid": _PR, "last_commit": {"id": anchor},
                              "target_branch": target_branch}}}


def _seed_review(live_sha, skill="qa-cli", status="running", tb="weekly-mys"):
    key = ep._pr_review_dedupe_key(_REPO, _PR, live_sha, skill, tb)
    seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                       title="A2A: qa", source="a2a", summary="→ qa",
                       payload={"_pr_review_dedupe_keys": {skill: key},
                                "_pr_review_dedupe_claim_token": "tok"},
                       status=status)
    return seq, key


@pytest.fixture(autouse=True)
def _setup():
    try:
        from src.domains.runtime.migrations import ensure_pr_review_dedupe_keys_table
        ensure_pr_review_dedupe_keys_table()
    except Exception:
        pass
    _clean()
    yield
    _clean()


def _live(sha):
    return patch("src.domains.runtime.vcs.git_repo_support.resolve_live_pr_head_tip",
                 return_value={"sha": sha, "ref": "feat/x", "source": "branch"})


def _dispatch_evt(anchor=_OLD, tb="weekly-mys"):
    return {"_pr_sub_head_sha": anchor, "payload": {
        "object_attributes": {"iid": _PR, "last_commit": {"id": anchor},
                              "target_branch": tb}}}


def _queued(anchor=_OLD, claim_token="tok-7255", tb="weekly-mys"):
    """落一条带派发上下文的 queued a2a_event，供 `_claim_and_dispatch_queued` 全路径。"""
    payload = {
        "_a2a_queue": {
            "blocking_seqs": [],
            "dispatch": {"skill_name": "qa-cli", "evt": _dispatch_evt(anchor, tb)},
        },
        "_pr_review_dedupe_claim_token": claim_token,
    }
    qseq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                        title="A2A: qa", source="a2a", summary="→ qa",
                        payload=payload, status="queued")
    return qseq, payload, payload["_a2a_queue"]


class TestPRReviewAnchorRevalidate:

    def test_anchor_aligned_passes_through(self):
        with _live(_OLD):
            out = ep.revalidate_pr_review_anchor(_REPO, _evt(),
                                                 qa_skill="qa-cli")
        assert out["status"] == "aligned"

    def test_unresolved_anchor_fails_open(self):
        with patch("src.domains.runtime.vcs.git_repo_support.resolve_live_pr_head_tip",
                   return_value={"sha": "", "ref": "", "source": ""}):
            out = ep.revalidate_pr_review_anchor(_REPO, _evt(),
                                                 qa_skill="qa-cli")
        assert out["status"] == "anchor_unresolved"

    def test_missing_skill_skips(self):
        with _live(_NEW):
            out = ep.revalidate_pr_review_anchor(_REPO, _evt(),
                                                 qa_skill="")
        assert out["status"] == "skipped"

    def test_head_advanced_refreshes_anchor_and_registers_live_key(self):
        """排队期 head 前移：锚点刷新到 live head 并登记新键。"""
        evt = _evt(anchor=_OLD)
        seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                           title="A2A: qa", source="a2a", summary="→ qa",
                           payload={"object_attributes": {"iid": _PR,
                                                          "last_commit": {"id": _OLD}}},
                           status="running")
        with _live(_NEW):
            out = ep.revalidate_pr_review_anchor(_REPO, evt,
                                                 qa_skill="qa-cli", seq=seq)
        assert out["status"] == "refreshed"
        assert out["from"] == _OLD and out["to"] == _NEW
        assert evt["_pr_sub_head_sha"] == _NEW
        # 新键已登记到本事件 → 后续同 live head 的订阅事件会被判重
        rows = ep._query_pr_review_dedupe_rows(_REPO, out["key"], 600)
        assert any(int(r["seq"]) == seq for r in rows), rows

    def test_stale_anchor_superseded_when_live_head_already_reviewed(self):
        """锚点过期且 live head 已有活跃审查 → superseded 终止，不重复出报告。"""
        existing, key = _seed_review(_NEW, status="running")
        evt = _evt(anchor=_OLD)
        with _live(_NEW):
            out = ep.revalidate_pr_review_anchor(_REPO, evt,
                                                 qa_skill="qa-cli", seq=999999)
        assert out["status"] == "superseded"
        assert out["key"] == key
        assert int((out["hit"] or {}).get("seq")) == existing

    def test_queue_head_advance_does_not_duplicate_review(self):
        """revalidate 语义层：A 任务刷新锚点并登记新键后，同 PR 的另一旧锚点任务
        （排队期同样只看到旧 head）被判 superseded → 同一 live head 只审一次。"""
        a_seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                             title="A2A: qa", source="a2a", summary="→ qa",
                             payload={"object_attributes": {"iid": _PR,
                                                            "last_commit": {"id": _OLD}}},
                             status="running")
        with _live(_NEW):
            first = ep.revalidate_pr_review_anchor(_REPO, _evt(anchor=_OLD),
                                                   qa_skill="qa-cli",
                                                   seq=a_seq)
            assert first["status"] == "refreshed"
            second = ep.revalidate_pr_review_anchor(_REPO, _evt(anchor=_OLD),
                                                    qa_skill="qa-cli",
                                                    seq=a_seq + 1)
        assert second["status"] == "superseded"
        assert int((second["hit"] or {}).get("seq")) == a_seq

    def test_review_already_done_for_live_head_is_superseded(self):
        """live head 已产出报告（completed）→ 旧锚点任务同样判 superseded。"""
        existing, key = _seed_review(_NEW, status="completed")
        with _live(_NEW):
            out = ep.revalidate_pr_review_anchor(_REPO, _evt(anchor=_OLD),
                                                 qa_skill="qa-cli",
                                                 seq=existing + 1)
        assert out["status"] == "superseded"
        assert out["key"] == key
    def test_claim_path_superseded_cancels_without_dispatch(self):
        """全路径：claim 后锚点过期且 live head 已有活跃审查 → 置 superseded、留痕，
        返回 False（不计入 dispatched），不投递旧 head。"""
        _seed_review(_NEW, status="running")
        qseq, payload, qinfo = _queued(anchor=_OLD)
        calls = []

        def _dispatch(*a, **k):
            calls.append(1)
            return {"status": "dispatched", "seq": 1}

        with _live(_NEW), \
                patch("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", side_effect=_dispatch):
            out = ep._claim_and_dispatch_queued(qseq, _REPO, "qa", f"#pr_{_PR}",
                                                payload, qinfo, 0)
        assert out is False, "superseded 是终止而非派发，不得返回 True 计入 dispatched"
        assert calls == [], "superseded 任务不得投递旧 head"
        with db_lock:
            c = db.cursor()
            c.execute("SELECT status FROM events WHERE seq=?", (qseq,))
            assert c.fetchone()[0] == "superseded"
            c.execute("SELECT reason FROM event_skipped WHERE repo_key=? AND issue_id=?",
                      (_REPO, f"#pr_{_PR}"))
            reasons = [r[0] for r in c.fetchall()]
        assert ep.PR_REVIEW_ANCHOR_SUPERSEDED_REASON in reasons, reasons

    def test_claim_path_refreshed_dispatches_with_live_head_env(self):
        """全路径：锚点前移 → claim 后刷新锚点、登记 live 键，并按新 head 派发。"""
        qseq, payload, qinfo = _queued(anchor=_OLD)
        seen = {}

        def _dispatch(repo_key, seq, agent_type, evt, **kw):
            seen["evt"] = evt
            return {"status": "dispatched", "seq": 999}

        with _live(_NEW), \
                patch("src.domains.runtime.a2a_dispatch.run_a2a_dispatch", side_effect=_dispatch):
            out = ep._claim_and_dispatch_queued(qseq, _REPO, "qa", f"#pr_{_PR}",
                                                payload, qinfo, 0)
        assert out is True
        assert seen["evt"]["_pr_sub_head_sha"] == _NEW, "派发 env 仍带旧 head"
        key = seen["evt"]["payload"][ep.PR_REVIEW_DEDUPE_KEY_FIELD]["qa-cli"]
        assert _NEW in key
        rows = ep._query_pr_review_dedupe_rows(_REPO, key, 600)
        assert any(int(r["seq"]) == qseq for r in rows), rows

    def test_live_head_uses_branch_tip_not_lagging_provider_detail(self):
        """provider PR 详情滞后返回旧 head 时，二次取号按分支真实 tip 判定（Spec 2）。"""
        seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                           title="A2A: qa", source="a2a", summary="→ qa",
                           payload={"object_attributes": {"iid": _PR,
                                                          "last_commit": {"id": _OLD}}},
                           status="running")
        detail = {"head": {"ref": "feat/issue-7255", "sha": _OLD},
                  "base": {"ref": "weekly-mys"}}

        def _req(provider, method, url, token, body=None):
            if "/branches/" in url:
                return {"name": "feat/issue-7255", "commit": {"sha": _NEW}}
            if "/pulls/" in url:
                return dict(detail)
            return {}

        evt = _evt(anchor=_OLD)
        with patch.object(git_repo_api, "_vcs_req", _req), patch("src.domains.runtime.vcs.git_repo_support._vcs_req", _req), \
                patch("src.domains.mgmt.public.get_gitcode_token",
                      lambda repo_key="", user_id="": "tok"):
            out = ep.revalidate_pr_review_anchor(_REPO, evt,
                                                 qa_skill="qa-cli", seq=seq)
        assert out["status"] == "refreshed"
        assert out["to"] == _NEW
        # 刷新后的锚点另记权威字段，供派发期交付 head 覆盖滞后的 provider 详情
        assert evt[ep.PR_REVIEW_ANCHOR_SHA_FIELD] == _NEW


class TestRefreshedAnchorAuthorizesDeliveryHead:
    """刷新后的锚点必须成为交付 head 权威来源，覆盖滞后的 provider 详情。"""

    def _evt(self, anchor=_OLD, marker=_NEW):
        return {
            "_pr_sub_head_sha": anchor,
            ep.PR_REVIEW_ANCHOR_SHA_FIELD: marker,
            "issue_id": f"#pr_{_PR}",
            "payload": {
                "pr_number": str(_PR),
                "context": f"PR #{_PR} 复审",
                "target_base_sha": "c" * 40,
                "target_base_ref": "weekly-mys",
            },
        }

    def test_apply_uses_refreshed_anchor_over_lagging_provider(self):
        """provider 详情仍返回旧 head 时，交付 head 取刷新锚点，env 同步为新 head。"""
        import src.domains.runtime.engine.repogit as repogit
        from src.domains.runtime.a2a_dispatch import apply_a2a_sha_authority
        from src.domains.runtime.engine.a2a_sha_authority import (
            DELIVERY_SHA_SOURCE_ANCHOR)

        evt = self._evt()
        with patch.object(repogit, "resolve_pr_head_from_api",
                          return_value={"sha": _OLD, "ref": "feat/x"}):
            fields = apply_a2a_sha_authority(_REPO, 0, "qa", evt, evt["payload"])
        assert fields["delivery_sha"] == _NEW
        assert fields["delivery_sha_source"] == DELIVERY_SHA_SOURCE_ANCHOR
        assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA"] == _NEW
        assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == DELIVERY_SHA_SOURCE_ANCHOR

    def test_run_a2a_dispatch_full_path_uses_refreshed_anchor_env(self, monkeypatch):
        """经 run_a2a_dispatch 全路径：provider 详情滞后，任务 env 仍为新 head。"""
        import src.domains.runtime.engine.repogit as repogit
        import src.domains.runtime.a2a_dispatch as ad

        _patch_dispatch_except_sha_authority(monkeypatch)
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                            lambda *a, **k: {"sha": _OLD, "ref": "feat/x"})
        evt = self._evt()
        seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                           title="A2A: qa", source="a2a", summary="→ qa",
                           payload=evt["payload"], status="running")

        result = ad.run_a2a_dispatch(_REPO, seq, "qa", evt, issue_number="")
        assert result.get("status") == "ok", result
        assert evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA"] == _NEW, \
            "交付 env 仍停留在滞后的 provider head"
        assert evt["payload"]["delivery_sha"] == _NEW


def _patch_dispatch_except_sha_authority(monkeypatch):
    """替换 run_a2a_dispatch 的引擎/入队重活，保留真实 sha 权威对齐（Issue #7255）。"""
    import src.domains.runtime.a2a_dispatch as ad
    monkeypatch.setattr(ad, "_maybe_pre_dispatch_hold", lambda *a, **k: None)
    monkeypatch.setattr("src.domains.runtime.event_store.find_terminal_event_replay",
                        lambda *a, **k: {})
    monkeypatch.setattr("src.domains.runtime.event_store.is_event_reissue",
                        lambda *a, **k: False)
    monkeypatch.setattr("src.domains.runtime.pipeline.event_pipeline.is_plugin_mode",
                        lambda: False)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.resolve_directive_engine",
        lambda *a, **k: {"hit": False})
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._scene_pool_gate",
        lambda *a, **k: ("pool", {"pool_engine_ids": "", "pool_engine_source": "",
                                  "pool_explicit": 0}, None))
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.pick_engine",
        lambda *a, **k: 1)
    monkeypatch.setattr(
        "src.domains.runtime.engine.engine_select.engine_name",
        lambda *a, **k: "opencode")
    monkeypatch.setattr(
        "src.domains.runtime.engine.service.runtime_execution_kind",
        lambda *a, **k: "queue_remote")
    monkeypatch.setattr(
        "src.domains.runtime.pipeline.event_pipeline._enqueue_pipeline_task",
        lambda *a, **k: "t_fake_7255")
    monkeypatch.setattr("src.api.a2a_dispatch_idempotency.claim_source_dispatch",
                        lambda *a, **k: ("claimed", 0))


class TestAnchorEnvSurvivesEnqueueAndConcurrency:
    """AC3 端到端：刷新锚点经 `_enqueue_pipeline_task` 真实 env 注入后不得被滞后的
    provider 详情覆盖；并发 claim 落败分支判 superseded。"""

    def test_enqueue_keeps_revalidated_anchor_env_over_lagging_provider(
            self, monkeypatch, tmp_path):
        """不 mock `_enqueue_pipeline_task`：anchor 来源的 head 经 `_inject_issue_pr_env`
        仍保持新 head，滞后 provider 详情不把它拉回旧 head（QA 必修的回归闸）。"""
        import src.domains.runtime.a2a_dispatch as ad  # noqa: F401 - 确认真实模块可导入
        import src.api.session_store as ss
        import src.kernel.prompt_builder as pb
        from src.domains.runtime.engine import engine_select, instances as inst
        from src.domains.runtime.engine import repogit
        from src.domains.runtime.engine import service as svc

        seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                           title="A2A: qa", source="a2a", summary="→ qa",
                           payload={"pr_number": str(_PR)}, status="running")
        evt = {
            "type": "a2a_event",
            "issue_id": f"#pr_{_PR}",
            "_pr_sub_head_sha": _OLD,
            "payload": {"pr_number": str(_PR), "pull_request": {"number": _PR}},
            "_env_extra": {
                "GRAPE_REVIEW_HEAD_SHA": _NEW,
                "GRAPE_REVIEW_HEAD_SHA_SOURCE": "pr_review.anchor:revalidated",
                "GRAPE_REVIEW_HEAD_REF": "feat/issue-7255",
            },
        }
        captured = {}

        monkeypatch.setattr(ep, "_skip_dispatch_for_takeover", lambda *a, **k: False)
        monkeypatch.setattr(ep, "is_plugin_mode", lambda: True)
        monkeypatch.setattr(ep, "get_agent_workdir", lambda *a, **k: str(tmp_path))
        monkeypatch.setattr(ep, "resolve_actor_account", lambda *a, **k: "")
        monkeypatch.setattr(ep, "_inject_scene_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_inject_bot_agent_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_inject_work_branch_env", lambda *a, **k: None)
        monkeypatch.setattr(ep, "_resolve_pool_engine_source", lambda *a, **k: "auto")
        monkeypatch.setattr(
            ep, "_apply_qa_review_skill_routing",
            lambda repo_key, seq, agent_type, skill_name, skill_id, skill_path, evt:
                (skill_name, skill_id, skill_path))
        monkeypatch.setattr(inst, "runtime_instance_name", lambda *a, **k: "qa-test")
        monkeypatch.setattr(ss, "get_or_create_agent_session",
                            lambda *a, **k: {"id": "sess-7255"})
        monkeypatch.setattr(ss, "get_or_create_issue_session",
                            lambda *a, **k: {"id": "isess-7255"})
        monkeypatch.setattr(ss, "guard_issue_session_pointer", lambda *a, **k: "")
        monkeypatch.setattr("src.domains.runtime.event_store.update_event_config",
                            lambda *a, **k: None)
        monkeypatch.setattr(pb, "build_devops_agent_prompt", lambda *a, **k: "prompt-7255")
        monkeypatch.setattr(pb, "resolve_task_server_env",
                            lambda *a, **k: {"GRAPE_SERVER_URL": "http://biz.7255"})
        monkeypatch.setattr("src.api.event_archive.init_event_json", lambda *a, **k: None)
        monkeypatch.setattr(engine_select, "resolve_directive_engine",
                            lambda *a, **k: {"hit": False})
        monkeypatch.setattr(engine_select, "resolve_pool_explicit", lambda *a, **k: 0)
        # provider 详情滞后：pulls get 仍返回旧 head —— 修复前会把 env 拉回旧 head。
        monkeypatch.setattr(repogit, "resolve_pr_head_from_api",
                            lambda *a, **k: {"sha": _OLD, "ref": "feat/issue-7255"})

        def _enqueue(**kw):
            captured.update(kw)
            return "t_7255"

        monkeypatch.setattr(svc, "enqueue_task", _enqueue)

        tid = ep._enqueue_pipeline_task(
            _REPO, seq, "qa", "opencode", "", evt,
            skill_id=0, skill_path="", runtime_id=1, issue_id=f"#pr_{_PR}")
        assert tid == "t_7255", "入队未走到 enqueue_task，测试前提失效"
        env = captured["env_extra"]
        assert env["GRAPE_REVIEW_HEAD_SHA"] == _NEW, \
            "刷新锚点被滞后 provider 详情拉回旧 head（AC3 回退）"
        assert env["GRAPE_REVIEW_HEAD_SHA_SOURCE"] == "pr_review.anchor:revalidated"

    def test_concurrent_claim_loser_is_superseded(self):
        """守卫已被并发任务抢占（claimed=False）→ 判 superseded 终止，不重复派发。"""
        evt = _evt(anchor=_OLD)
        seq = append_event(_REPO, "a2a_event", issue_id=f"#pr_{_PR}", agent_type="qa",
                           title="A2A: qa", source="a2a", summary="→ qa",
                           payload={"object_attributes": {"iid": _PR,
                                                          "last_commit": {"id": _OLD}}},
                           status="running")
        with _live(_NEW), \
                patch("src.domains.runtime.event_store.claim_pr_review_dedupe_guard",
                      return_value={"claimed": False,
                                    "hit_created_at": "2026-12-17T08:00:00+00:00"}):
            out = ep.revalidate_pr_review_anchor(_REPO, evt, qa_skill="qa-cli", seq=seq)
        assert out["status"] == "superseded"
        assert (out["hit"] or {}).get("status") == "in_flight"
        assert ep.PR_REVIEW_ANCHOR_SHA_FIELD not in evt, \
            "抢占失败不得刷新锚点，避免与并发任务重复派发"
