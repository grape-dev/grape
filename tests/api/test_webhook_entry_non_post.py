import os
import sys

_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(_ROOT, "data", "test_sessions.db"))
sys.path.insert(0, _ROOT)

import pytest
from fastapi.testclient import TestClient

from src.api.main import app

client = TestClient(app)

_NON_POST_METHODS = ("get", "put", "delete", "patch", "options")


@pytest.mark.atomic
def test_webhook_entry_rejects_non_post_methods():
    for method in _NON_POST_METHODS:
        resp = getattr(client, method)("/webhook/gitcode")
        assert resp.status_code == 405, (
            f"{method.upper()} /webhook/gitcode 应返回 405，实际 {resp.status_code}"
        )
        content_type = resp.headers.get("content-type", "")
        assert "text/html" not in content_type.lower(), (
            f"{method.upper()} 响应不得是 SPA HTML，实际 content-type={content_type}"
        )
        assert "<!DOCTYPE html" not in resp.text[:200].upper(), (
            f"{method.upper()} 响应 body 不得为 SPA HTML"
        )

    head_resp = client.head("/webhook/gitcode")
    assert head_resp.status_code == 405, (
        f"HEAD /webhook/gitcode 应返回 405，实际 {head_resp.status_code}"
    )

    post_resp = client.post("/webhook/gitcode", content=b"")
    assert post_resp.status_code == 400, (
        f"POST /webhook/gitcode 空 body 应保持原有 400，实际 {post_resp.status_code}"
    )
    assert "text/html" not in post_resp.headers.get("content-type", "").lower()
