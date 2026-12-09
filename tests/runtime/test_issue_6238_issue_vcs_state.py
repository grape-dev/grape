"""Issue #6238：需求卡片透出平台原生 Issue 状态（open/closed）且读取失败降级未知态。

覆盖三层：
- 状态词归一（opened/reopened → open，closed 原样，空值 → ""）；
- VCS 状态索引：批量拉取复用分页口径、进程内 TTL 缓存、失败 fail-open；
- 卡片批量挂载：命中写入 ``issue_vcs_state``，索引不可用时字段留空不报错（N+1 防护）。
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest

REPO = "gitcode:own/repo6238"


def test_normalize_issue_vcs_state():
    import src.domains.runtime.routes.issues as ri

    assert ri._normalize_issue_vcs_state("opened") == "open"
    assert ri._normalize_issue_vcs_state("OPENED") == "open"
    assert ri._normalize_issue_vcs_state("reopened") == "open"
    assert ri._normalize_issue_vcs_state("closed") == "closed"
    assert ri._normalize_issue_vcs_state(" Closed ") == "closed"
    assert ri._normalize_issue_vcs_state(None) == ""
    assert ri._normalize_issue_vcs_state("") == ""


def test_attach_vcs_states_fills_cards(monkeypatch):
    import src.api.issue_vcs_index as idx
    import src.domains.runtime.routes.issues as ri

    idx.clear_cache()
    monkeypatch.setattr(idx, "vcs_issue_states",
                        lambda rk: {1: "opened", 2: "closed"})
    items = [
        {"repo_key": REPO, "issue_number": 1},
        {"repo_key": REPO, "issue_number": 2},
        {"repo_key": REPO, "issue_number": 3},
    ]
    ri._attach_issue_vcs_states(items)
    assert items[0]["issue_vcs_state"] == "open"
    assert items[1]["issue_vcs_state"] == "closed"
    assert items[2]["issue_vcs_state"] == ""


def test_attach_vcs_states_fail_open(monkeypatch):
    """VCS 状态索引不可用 → 卡片字段留空（前端降级未知态），不抛错阻断列表。"""
    import src.api.issue_vcs_index as idx
    import src.domains.runtime.routes.issues as ri

    idx.clear_cache()

    def boom(rk):
        raise RuntimeError("vcs down")

    monkeypatch.setattr(idx, "vcs_issue_states", boom)
    items = [{"repo_key": REPO, "issue_number": 1}]
    ri._attach_issue_vcs_states(items)
    assert items[0]["issue_vcs_state"] == ""


def test_vcs_issue_states_batch_fetch_and_cache(monkeypatch):
    import src.api.issue_vcs_index as idx
    import src.domains.mgmt.user.db as user_db

    idx.clear_cache()
    calls = []

    def fake_items(provider, owner, repo, token):
        calls.append((provider, owner, repo, token))
        # `_iter_issue_items_via_port` 已排除 PR 条目，这里只模拟其产出契约。
        yield {"number": 1, "state": "opened"}
        yield {"number": 2, "state": "closed"}

    monkeypatch.setattr(idx, "_iter_issue_items_via_port", fake_items)
    monkeypatch.setattr(user_db, "get_repo_token_for", lambda rk: "tok")

    assert idx.vcs_issue_states(REPO) == {1: "opened", 2: "closed"}
    assert len(calls) == 1
    # 第二次命中 TTL 缓存，不再触发 VCS 拉取。
    assert idx.vcs_issue_states(REPO) == {1: "opened", 2: "closed"}
    assert len(calls) == 1


def test_vcs_issue_states_paging_failure_is_unknown(monkeypatch):
    import src.api.issue_vcs_index as idx
    import src.domains.mgmt.user.db as user_db

    idx.clear_cache()

    def bad_items(provider, owner, repo, token):
        raise idx._IndexPagingFailed("non-list")
        yield  # pragma: no cover

    monkeypatch.setattr(idx, "_iter_issue_items_via_port", bad_items)
    monkeypatch.setattr(user_db, "get_repo_token_for", lambda rk: "tok")

    assert idx.vcs_issue_states(REPO) is None