"""Issue #3608：PR 评论 create 假成功与 list 无法回验。

覆盖验收（Spec Acceptance Criteria）：
1. create 上游响应无合法数字 note_id（仅 hex id）→ 非零失败，错误详情含判定原因
   与脱敏上游响应摘要，绝不返回假成功；
2. create 正常创建（note_id 数字 / id 数字 / id 纯数字串）→ 仍返回可用 id；
3. list 支持 page/per_page（>100 钳制 100）与 order，缺省按时间倒序回读最新一页，
   order=asc 保留旧行为（升序分页透传）；
4. 超过 20 条评论的 PR 可回读最新评论（create→list 回验链路）。

seam：HTTP 端点（TestClient）+ 上游 `repo_manager._req` 替换——只测对外可见行为，
不触碰内部实现细节。
"""
import json
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app

UID = 360800
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_3608"
HEX_ID = "ab" * 20          # 40 位十六进制：上游 "假成功" 响应形态
NOTE_ID = 4242
base = f"/api/git-repo/{OWNER}/{REPO}"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s3608",
        "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.kernel.outbound_ledger.record_outbound", lambda *a, **k: True)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _comments(total: int) -> list[dict]:
    """按时间升序构造 total 条上游评论（id 与时间同序，跨小时也稳定）。"""
    _base = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    return [{"id": 1000 + i, "note_id": 1000 + i,
             "created_at": (_base + timedelta(seconds=i)).isoformat(),
             "body": f"c{i + 1}", "comment_id": str(1000 + i)}
            for i in range(total)]


def _paged_upstream(items: list[dict], page: int, per_page: int) -> list[dict]:
    start = (max(1, page) - 1) * per_page
    return items[start:start + per_page]


def _query(url: str) -> dict:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))


# ---------------------------------------------------------------- create 真实性

def test_create_hex_only_id_is_not_success(monkeypatch, _client):
    """上游 2xx 但只有 hex id → 非零失败（杜绝假成功）。"""
    def _fake_req(method, url, token="", body=None):
        return {"id": HEX_ID, "body": (body or {}).get("body", "")}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "LGTM"})

    assert r.status_code >= 400
    detail = r.json()["detail"]
    assert detail["code"] == r.status_code
    assert detail["error_code"] == "comment_not_persisted"
    assert "note_id" in detail["message"]
    assert detail["reason"]
    assert HEX_ID in detail["upstream_response"]
    assert "id" not in r.json() or not str(r.json().get("id", "")).isdigit()


def test_create_hex_only_error_detail_redacts_secrets(monkeypatch, _client):
    """错误详情带上游响应摘要，但凭证字段必须脱敏。"""
    secret = "ghp_should_never_leak_3608"

    def _fake_req(method, url, token="", body=None):
        return {"id": HEX_ID, "access_token": secret, "headers": {"authorization": secret}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "x"})

    assert r.status_code >= 400
    assert secret not in json.dumps(r.json(), ensure_ascii=False)


def test_create_hex_only_error_detail_redacts_field_values_with_credentials(monkeypatch, _client):
    """字段值里内嵌的凭证也必须打码（不只按 key 名判断）。"""
    secret = "ghp_should_never_leak_3608"

    def _fake_req(method, url, token="", body=None):
        return {"id": HEX_ID, "message": f"token={secret}",
                "body": f"authorization: Bearer {secret}"}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "x"})

    assert r.status_code >= 400
    assert secret not in json.dumps(r.json(), ensure_ascii=False)


def test_create_numeric_note_id_still_succeeds(monkeypatch, _client):
    """note_id 数字形态 → 成功，数字 note_id 可用。"""
    def _fake_req(method, url, token="", body=None):
        return {"note_id": NOTE_ID, "id": HEX_ID, "body": (body or {}).get("body", "")}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "LGTM"})

    assert r.status_code == 200
    assert r.json()["note_id"] == NOTE_ID


@pytest.mark.parametrize("upstream_id", [NOTE_ID, str(NOTE_ID)])
def test_create_numeric_id_still_succeeds(monkeypatch, _client, upstream_id):
    """id 为数字/纯数字串（github 等方言）→ 成功。"""
    def _fake_req(method, url, token="", body=None):
        return {"id": upstream_id, "body": (body or {}).get("body", "")}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    r = _client.post(f"{base}/pulls/9/comments", json={"body": "LGTM"})

    assert r.status_code == 200
    assert str(r.json()["id"]) == str(NOTE_ID)


# ---------------------------------------------------------------- list 分页/排序

def _list_fake(monkeypatch, total: int = 25, record: list | None = None):
    items = _comments(total)

    def _fake_req(method, url, token="", body=None):
        if record is not None:
            record.append({"method": method, "url": url})
        if method == "GET" and "/pulls/" in url and url.split("?")[0].endswith("/comments"):
            q = _query(url)
            return _paged_upstream(items, int(q.get("page", 1)), int(q.get("per_page", 20)))
        return {"ok": True}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return items


def test_list_default_reads_newest_first(monkeypatch, _client):
    """>20 条的 PR：缺省回读最新一页（倒序），最后发的评论可见。"""
    _list_fake(monkeypatch, total=25)

    r = _client.get(f"{base}/pulls/9/comments")

    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    assert data[0]["body"] == "c25", "缺省必须回读最新评论"
    assert data[0]["id"] == 1024


def test_list_desc_pages_over_the_latest_window(monkeypatch, _client):
    """倒序下 page 语义稳定：page=2&per_page=10 取次新窗口。"""
    _list_fake(monkeypatch, total=25)

    r = _client.get(f"{base}/pulls/9/comments", params={"page": 2, "per_page": 10})

    assert r.status_code == 200
    bodies = [c["body"] for c in r.json()]
    assert bodies == ["c15", "c14", "c13", "c12", "c11", "c10", "c9", "c8", "c7", "c6"]


def test_list_order_asc_keeps_legacy_behavior(monkeypatch, _client):
    """order=asc 保留旧行为：升序分页透传。"""
    record: list[dict] = []
    _list_fake(monkeypatch, total=25, record=record)

    r = _client.get(f"{base}/pulls/9/comments",
                    params={"order": "asc", "page": 2, "per_page": 10})

    assert r.status_code == 200
    assert [c["body"] for c in r.json()][0] == "c11"
    q = _query(record[-1]["url"])
    assert q["page"] == "2" and q["per_page"] == "10"


def test_list_order_asc_without_window_keeps_zero_paging_params(monkeypatch, _client):
    """order=asc 且未给 page/per_page → 不额外发分页参数（保留上游缺省窗口）。"""
    record: list[dict] = []
    _list_fake(monkeypatch, total=25, record=record)

    r = _client.get(f"{base}/pulls/9/comments", params={"order": "asc"})

    assert r.status_code == 200
    q = _query(record[-1]["url"])
    assert "page" not in q and "per_page" not in q


def test_list_desc_beyond_fetch_cap_returns_the_newest_window(monkeypatch, _client):
    """>2000 条评论：倒序必须取最新窗口，而不是从 page=1 拉起的最旧窗口。"""
    _list_fake(monkeypatch, total=2500)

    r = _client.get(f"{base}/pulls/9/comments")

    assert r.status_code == 200
    data = r.json()
    assert len(data) == 20
    assert [c["body"] for c in data] == [f"c{i}" for i in range(2500, 2480, -1)]
    assert all(c["body"] != "c1" for c in data), "最旧评论不应出现在最新窗口"


def test_list_per_page_over_100_is_clamped(monkeypatch, _client):
    """per_page>100 → 钳制 100（不 422，防流水线中断）。"""
    record: list[dict] = []
    _list_fake(monkeypatch, total=150, record=record)

    r = _client.get(f"{base}/pulls/9/comments", params={"per_page": 500})

    assert r.status_code == 200
    assert len(r.json()) == 100, "钳制后一页应为 100 条"
    requested = [int(_query(c["url"]).get("per_page", 0))
                 for c in record if c["method"] == "GET"]
    assert requested and max(requested) == 100


def test_list_rejects_non_positive_page(monkeypatch, _client):
    _list_fake(monkeypatch, total=5)

    assert _client.get(f"{base}/pulls/9/comments", params={"page": 0}).status_code == 422
    assert _client.get(f"{base}/pulls/9/comments", params={"order": "sideways"}).status_code == 422


# ---------------------------------------------------------------- 端到端回验链路

def test_create_then_list_readback_chain(monkeypatch, _client):
    """create→list 回验：长评论 PR 上新建的评论可被 list 回读到。"""
    items = _comments(25)
    posts: list[dict] = []

    def _fake_req(method, url, token="", body=None):
        if method == "POST" and url.split("?")[0].endswith("/pulls/9/comments"):
            posts.append(body or {})
            new = {"id": 2000, "note_id": 2000,
                   "created_at": "2026-11-20T11:00:00+00:00",
                   "body": (body or {}).get("body", "")}
            items.append(new)
            return new
        if method == "GET" and url.split("?")[0].endswith("/comments"):
            q = _query(url)
            return _paged_upstream(items, int(q.get("page", 1)), int(q.get("per_page", 20)))
        return {"ok": True}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)

    created = _client.post(f"{base}/pulls/9/comments", json={"body": "[QA Agent] verdict"})
    assert created.status_code == 200
    note_id = created.json()["note_id"]

    listed = _client.get(f"{base}/pulls/9/comments")
    assert listed.status_code == 200
    assert listed.json()[0]["note_id"] == note_id
    assert "verdict" in listed.json()[0]["body"]