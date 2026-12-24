"""Issue #4092：`issues detail` 聚合出参顶层补 state/labels（与 git-repo issues get 同口径）。

Tests seam（公开接口）：直接调用 `src.domains.runtime.routes.issues.get_issue_detail`
（= GET /api/issues/{owner}/{repo}/{number} 的实现出口；CLI `grape issues detail`），
本地聚合表与 VCS 通道全 mock —— 零外网、零 DB。

行为约定：
- 顶层 `state` / `labels` 取自 git-repo issues get 同一数据源（上游原值，不做二次归一），
  消费方单次调用即可复核状态与标签，不必再补 1-2 次 `git-repo issues get`。
- 两条出口都带：本地聚合命中路径 + 本地未命中转 VCS 兜底路径。
- VCS 不可用/无 token 时降级为空值（`state=""`、`labels=[]`），字段恒在场，详情不失败。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

REPO = "gitcode:own/repo4092"
_STATE_LABELS = {"provider": "gitcode",
                 "issue": {"id": 991, "number": 4092, "title": "t",
                           "state": "opened",
                           "labels": [{"name": "bug"}, {"name": "P1"}]}}


def _patch_aggregate(monkeypatch, ri, number: str = "4092"):
    """本地聚合命中路径的固定装置（与 test_issue_648 同口径）。"""
    import src.domains.runtime.pipeline_status as ps

    monkeypatch.setattr(ri, "_repo_keys_of", lambda o, r: [REPO])
    monkeypatch.setattr(ri, "_enforce_session_repo_scope", lambda u, ks: None)
    # Issue #5413：detail 新增仓库托管前置校验；本文件聚焦 state/labels 出口，托管判定固定为真。
    monkeypatch.setattr(ri, "_repo_is_hosted", lambda o, r: True)
    monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {number: {"stage": "coding"}})
    monkeypatch.setattr(ri, "_task_status_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {number: []})
    monkeypatch.setattr(ri, "_issue_title_map", lambda ks, numbers=None: {})
    monkeypatch.setattr(ri, "_pipeline_from_archive", lambda ks, n: None)
    monkeypatch.setattr(ri, "_pipeline_from_events",
                        lambda rk, n, evs: {"issue": {}, "summary": "",
                                            "status": "unknown", "segments": []})
    monkeypatch.setattr(ps, "load_issue_business_status", lambda ks, n: ("", ""))
    monkeypatch.setattr(ps, "load_segment_task_refs", lambda ks, seqs: {})
    monkeypatch.setattr(ps, "enrich_pipeline_business_status", lambda *a, **k: None)
    monkeypatch.setattr(ps, "_pipeline_segment_seqs", lambda p: [])


class TestDetailStateLabels4092:
    def test_aggregate_path_exposes_state_and_labels(self, monkeypatch):
        """本地聚合命中 → 顶层含 state/labels（与 git-repo issues get 同口径原值）。"""
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_vcs_issue_lookup",
                            lambda o, r, n, u: dict(_STATE_LABELS))
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["state"] == "opened"
        assert out["labels"] == [{"name": "bug"}, {"name": "P1"}]
        # 既有出口字段不受影响
        assert out["stage"] == "coding" and out["number"] == 4092

    def test_aggregate_path_exposes_priority_and_issue_type(self, monkeypatch):
        """Issue #7088：detail 顶层透出 VCS 回读的 priority/issue_type。"""
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda o, r, n, u: {
            "provider": "gitcode",
            "issue": {"id": 991, "number": 4092, "state": "opened", "labels": [],
                      "priority": 3, "issue_type": "Task-任务"},
        })
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["priority"] == 3
        assert out["issue_type"] == "Task-任务"

    def test_vcs_fallback_path_exposes_labels_too(self, monkeypatch):
        """本地未命中 → VCS 兜底出口同样带 labels（此前只有 state）。"""
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {})
        monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda o, r, n, u: dict(_STATE_LABELS))
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["source"] == "vcs"
        assert out["state"] == "opened"
        assert [l["name"] for l in out["labels"]] == ["bug", "P1"]

    def test_upstream_unavailable_degrades_to_empty_but_keeps_keys(self, monkeypatch):
        """VCS 不可用（无 token / 上游失败）→ state=""、labels=[]，详情不失败、字段恒在场。"""
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_vcs_issue_lookup", lambda o, r, n, u: None)
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["state"] == ""
        assert out["labels"] == []

    def test_vcs_fallback_state_none_normalizes_to_empty(self, monkeypatch):
        """VCS 兜底出口 state=None/labels=None → 归一成 ""/[]（两条出口同一实现）。"""
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        monkeypatch.setattr(ri, "_issue_stage_map", lambda ks, numbers=None, **kw: {})
        monkeypatch.setattr(ri, "_group_events_by_issue", lambda ks, numbers=None: {})
        monkeypatch.setattr(ri, "_vcs_issue_lookup",
                            lambda o, r, n, u: {"provider": "gitcode",
                                                "issue": {"id": 1, "state": None, "labels": None}})
        out = ri.get_issue_detail("own", "repo4092", "4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert out["source"] == "vcs"
        assert out["state"] == ""
        assert out["labels"] == []

    def test_hash_prefix_number_is_normalized_before_lookup(self, monkeypatch):
        """`--number "#4092"`（路由声明 # 前缀容忍）→ 传给 VCS 的是归一后的 4092。

        回归 QA 复审第 3 项：此前把未归一的 number 直传，上游 `/issues/#4092` 404 →
        state=""、labels=[] 静默空值。
        """
        import src.domains.runtime.routes.issues as ri
        _patch_aggregate(monkeypatch, ri)
        seen: list[str] = []

        def fake_lookup(o, r, n, u):
            seen.append(n)
            return dict(_STATE_LABELS)

        monkeypatch.setattr(ri, "_vcs_issue_lookup", fake_lookup)
        out = ri.get_issue_detail("own", "repo4092", "#4092",
                                  user={"id": 1, "auth_type": "jwt"})
        assert seen == ["4092"]
        assert out["state"] == "opened"
        assert [l["name"] for l in out["labels"]] == ["bug", "P1"]