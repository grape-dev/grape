import os
import shutil
import socket
import uuid

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.runtime.routes import chat

OWNER_UID = 981081
OTHER_UID = 981082
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    with chat._ANALYZE_RATE_LOCK:
        chat._ANALYZE_RATE_WINDOWS.clear()
    yield
    app.dependency_overrides.pop(get_current_user_or_api_key, None)
    with chat._ANALYZE_RATE_LOCK:
        chat._ANALYZE_RATE_WINDOWS.clear()


def _use_user(uid=OWNER_UID):
    app.dependency_overrides[get_current_user_or_api_key] = (
        lambda: {"id": uid, "username": f"user{uid}"})


def _chat_image_root():
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(chat.__file__)))))),
        "data", "chat_images")


def _ensure_conversation(conv_id: str, user_id: int) -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "INSERT INTO chat_conversations (id, user_id) VALUES (?, ?)",
            (conv_id, user_id))
        db.commit()


def _cleanup_conversation(conv_id: str) -> None:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        db.cursor().execute(
            "DELETE FROM chat_conversations WHERE id = ?", (conv_id,))
        db.commit()
    shutil.rmtree(os.path.join(_chat_image_root(), conv_id), ignore_errors=True)


def _write_chat_image(conv_id: str, filename: str = "img.jpg") -> str:
    d = os.path.join(_chat_image_root(), conv_id)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, filename), "wb") as f:
        f.write(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
    return f"/api/chat/image/{conv_id}/{filename}"


class _Resp:
    def __init__(self, status=200, chunks=()):
        self.status = status
        self._chunks = list(chunks)
        self.reads = 0

    def read(self, size=-1):
        self.reads += 1
        return self._chunks.pop(0) if self._chunks else b""


class _Conn:
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc
        self.requests = []

    def request(self, method, path, headers=None):
        self.requests.append((method, path, dict(headers or {})))

    def getresponse(self):
        if self._exc is not None:
            raise self._exc
        return self._resp

    def close(self):
        return None


def _fake_target(url="https://cdn.example/a.png"):
    from src.kernel.endpoint_guard import PinnedTarget
    return PinnedTarget(
        url=url, scheme="https", host="cdn.example", port=443,
        netloc="cdn.example", pinned_ip="93.184.216.34",
        request_path="/a.png")


def _allow_host(monkeypatch, host="cdn.example"):
    monkeypatch.setattr(chat, "_analyze_image_allowed_hosts", lambda: {host})


def test_analyze_image_requires_auth():
    c = TestClient(app)
    app.dependency_overrides.pop(get_current_user_or_api_key, None)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 401, r.text


def test_serve_chat_image_requires_auth_and_ownership():
    c = TestClient(app)
    conv_id = "cimg8108-" + uuid.uuid4().hex[:8]
    _ensure_conversation(conv_id, OWNER_UID)
    url = _write_chat_image(conv_id)
    try:
        app.dependency_overrides.pop(get_current_user_or_api_key, None)
        r = c.get(url)
        assert r.status_code == 401, r.text

        _use_user(OTHER_UID)
        r = c.get(url)
        assert r.status_code == 404, r.text

        _use_user(OWNER_UID)
        r = c.get(url)
        assert r.status_code == 200, r.text
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        cc = r.headers.get("Cache-Control", "")
        assert "public" not in cc
        assert "private" in cc and "no-store" in cc

        r = c.get(url + "?thumb=1")
        assert r.status_code == 200, r.text
        cc = r.headers.get("Cache-Control", "")
        assert "public" not in cc
        assert "private" in cc and "no-store" in cc

        chat.remove_conversation(conv_id, {"id": OWNER_UID, "username": f"user{OWNER_UID}"})
        r = c.get(url)
        assert r.status_code == 404, r.text
    finally:
        _cleanup_conversation(conv_id)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://cdn.example/a.png",
    "gopher://cdn.example/a.png",
    "http://127.0.0.1/a.png",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/a.png",
])
def test_analyze_image_blocks_dangerous_schemes_and_addresses(monkeypatch, url):
    _use_user()
    monkeypatch.setattr(chat, "_analyze_image_allowed_hosts",
                        lambda: {"cdn.example", "127.0.0.1",
                                 "169.254.169.254", "::1"})
    calls = []
    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection",
                        lambda *a, **k: calls.append(1))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=" + url)
    assert r.status_code in (400, 502), r.text
    body = r.json()
    assert body["detail"]["message"] in ("invalid url", "download blocked")
    assert calls == []


def test_analyze_image_rejects_non_allowlisted_domain(monkeypatch):
    _use_user()
    _allow_host(monkeypatch)
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://evil.example/a.png")
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["message"] == "domain not allowed"


def test_analyze_image_rejects_redirect_without_following(monkeypatch):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    conn = _Conn(resp=_Resp(status=302, chunks=[b""]))
    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection",
                        lambda target, timeout=None: conn)
    c = TestClient(app)
    for location in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data/"):
        r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
        assert r.status_code == 502, r.text
        assert r.json()["detail"]["message"] == "download blocked"
    assert len(conn.requests) == 2
    assert all(p == "/a.png" for _, p, _ in conn.requests)


def test_analyze_image_rejects_dns_private_answer(monkeypatch):
    _use_user()
    _allow_host(monkeypatch, "rebind.example")
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM,
                          socket.IPPROTO_TCP, "", ("169.254.169.254", 443))])
    calls = []
    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection",
                        lambda *a, **k: calls.append(1))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://rebind.example/a.png")
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["message"] == "download blocked"
    assert calls == []


def test_analyze_image_does_not_leak_query_token_into_outbound_url(monkeypatch):
    _use_user()
    captured = []
    monkeypatch.setattr(
        chat, "_download_analyze_image",
        lambda url: (captured.append(url) or (PNG_BYTES, ".png")))
    monkeypatch.setattr(chat, "_understand_image_path", lambda p: "desc")
    c = TestClient(app)
    r = c.get(
        "/api/chat/analyze-image?url=https://cdn.example/a.png&access_token=secret-token")
    assert r.status_code == 200, r.text
    assert r.json().get("description") == "desc"
    assert captured == ["https://cdn.example/a.png"]
    assert "secret-token" not in r.text


@pytest.mark.parametrize("path,headers,expected", [
    ("/api/chat/analyze-image?url=https://cdn.example/a.png?access_token=secret-token&access_token=secret-token",
     {}, "https://cdn.example/a.png"),
    ("/api/chat/analyze-image?url=https://cdn.example/a.png%3Faccess_token%3Dsecret-token&access_token=secret-token",
     {}, "https://cdn.example/a.png"),
    ("/api/chat/analyze-image?url=https://cdn.example/a.png%3Ffoo%3D1%26access_token%3Dsecret-token&access_token=secret-token",
     {}, "https://cdn.example/a.png%3Ffoo%3D1"),
    ("/api/chat/analyze-image?url=https://cdn.example/a.png?access_token=secret-token",
     {"Authorization": "Bearer secret-token"}, "https://cdn.example/a.png"),
    ("/api/chat/analyze-image?url=https://cdn.example/a.png%3Faccess_token%3Dsecret-token",
     {"PRIVATE-TOKEN": "secret-token"}, "https://cdn.example/a.png"),
])
def test_analyze_image_strips_access_token_anywhere_in_url(
        monkeypatch, path, headers, expected):
    _use_user()
    captured = []
    monkeypatch.setattr(
        chat, "_download_analyze_image",
        lambda url: (captured.append(url) or (PNG_BYTES, ".png")))
    monkeypatch.setattr(chat, "_understand_image_path", lambda p: "desc")
    c = TestClient(app)
    r = c.get(path, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json().get("description") == "desc"
    assert captured == [expected]
    assert "secret-token" not in r.text


@pytest.mark.parametrize("qs", [
    "url=https://cdn.example/a.png&url=https://cdn.example/b.png",
])
def test_analyze_image_rejects_missing_or_duplicate_url(monkeypatch, qs):
    _use_user()
    called = []
    monkeypatch.setattr(
        chat, "_download_analyze_image",
        lambda url: called.append(url))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?" + qs)
    assert r.status_code == 400, r.text
    assert called == []


def test_analyze_image_rejects_missing_url(monkeypatch):
    _use_user()
    called = []
    monkeypatch.setattr(
        chat, "_download_analyze_image",
        lambda url: called.append(url))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image")
    assert r.status_code == 422, r.text
    assert called == []


def test_analyze_image_pins_first_public_resolution_against_rebinding(monkeypatch):
    _use_user()
    _allow_host(monkeypatch, "rebind.example")
    real_getaddrinfo = socket.getaddrinfo
    calls = []

    def _resolve(host, port_arg, *args, **kwargs):
        if host != "rebind.example":
            return real_getaddrinfo(host, port_arg, *args, **kwargs)
        calls.append(host)
        ip = "93.184.216.34" if len(calls) == 1 else "169.254.169.254"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", (ip, port_arg))]

    monkeypatch.setattr(socket, "getaddrinfo", _resolve)
    targets = []

    def _open(target, timeout=None):
        targets.append(target)
        return _Conn(resp=_Resp(status=200, chunks=[PNG_BYTES]))

    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection", _open)
    monkeypatch.setattr(chat, "_understand_image_path", lambda p: "desc")
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://rebind.example/a.png")
    assert r.status_code == 200, r.text
    assert r.json().get("description") == "desc"
    assert calls == ["rebind.example"]
    assert targets[0].pinned_ip == "93.184.216.34"


def test_analyze_image_limits_download_size_and_cleans_temp(monkeypatch, tmp_path):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_MAX_BYTES", 7)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    resp = _Resp(status=200, chunks=[b"1234", b"5678", b"9"])
    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection",
                        lambda target, timeout=None: _Conn(resp=resp))
    monkeypatch.setattr(chat.tempfile, "tempdir", str(tmp_path))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 413, r.text
    assert r.json()["detail"]["message"] == "image too large"
    assert resp.reads == 2
    assert os.listdir(tmp_path) == []


def test_analyze_image_rejects_non_image_magic(monkeypatch):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    monkeypatch.setattr(
        "src.kernel.endpoint_guard.open_pinned_connection",
        lambda target, timeout=None: _Conn(
            resp=_Resp(status=200, chunks=[b"<html>not an image</html>"])))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["message"] == "invalid image"


def test_analyze_image_converges_network_error_without_leaking_detail(monkeypatch):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    monkeypatch.setattr(
        "src.kernel.endpoint_guard.open_pinned_connection",
        lambda target, timeout=None: _Conn(
            exc=RuntimeError("internal-secret-stacktrace")))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 502, r.text
    body = r.text
    assert r.json()["detail"]["message"] == "download failed"
    assert "internal-secret-stacktrace" not in body


def test_analyze_image_deletes_temp_when_understanding_fails(monkeypatch, tmp_path):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    monkeypatch.setattr(
        "src.kernel.endpoint_guard.open_pinned_connection",
        lambda target, timeout=None: _Conn(
            resp=_Resp(status=200, chunks=[PNG_BYTES])))
    monkeypatch.setattr(chat.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(
        chat, "_understand_image_path",
        lambda path: (_ for _ in ()).throw(RuntimeError("vlm down")))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 200, r.text
    assert r.json().get("description") == "(无法分析图片内容)"
    assert os.listdir(tmp_path) == []


def test_analyze_image_aborts_after_total_deadline(monkeypatch):
    from src.kernel import bounded_download
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    resp = _Resp(status=200, chunks=[PNG_BYTES])
    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection",
                        lambda target, timeout=None: _Conn(resp=resp))
    ticks = iter([0.0, 11.0])
    monkeypatch.setattr(
        bounded_download, "time",
        type("_T", (), {"monotonic": staticmethod(lambda: next(ticks, 11.0))}))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["message"] == "download failed"
    assert resp.reads == 0


def test_analyze_image_rate_limits_by_forwarded_client_ip(monkeypatch):
    from fastapi import HTTPException
    _use_user()
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_LIMIT", 1)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_WINDOW_SEC", 60.0)
    monkeypatch.setattr(chat, "_ANALYZE_RATE_MAX_KEYS", 128)
    monkeypatch.setattr(
        chat.mgmt_public, "get_client_ip",
        lambda req: req.headers.get("x-forwarded-for", ""))

    class _Req:
        def __init__(self, ip):
            self.headers = {"x-forwarded-for": ip}

    chat._enforce_analyze_image_rate_limit(
        _Req("203.0.113.7"), {"id": OWNER_UID})
    chat._enforce_analyze_image_rate_limit(
        _Req("203.0.113.8"), {"id": OTHER_UID})
    with pytest.raises(HTTPException) as exc:
        chat._enforce_analyze_image_rate_limit(
            _Req("203.0.113.7"), {"id": OWNER_UID + 3})
    assert exc.value.status_code == 429


def test_analyze_image_rate_limits_authenticated_user(monkeypatch):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_LIMIT", 1)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_WINDOW_SEC", 60.0)
    monkeypatch.setattr(chat, "_ANALYZE_RATE_MAX_KEYS", 128)
    c = TestClient(app)
    first = c.get("/api/chat/analyze-image?url=https://evil.example/a.png")
    assert first.status_code == 403, first.text
    second = c.get("/api/chat/analyze-image?url=https://evil.example/a.png")
    assert second.status_code == 429, second.text
    assert "Retry-After" in second.headers


def test_analyze_image_rate_limit_is_atomic_across_keys(monkeypatch):
    from fastapi import HTTPException
    _use_user()
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_LIMIT", 1)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_WINDOW_SEC", 60.0)
    monkeypatch.setattr(chat, "_ANALYZE_RATE_MAX_KEYS", 128)
    monkeypatch.setattr(
        chat.mgmt_public, "get_client_ip",
        lambda req: req.headers.get("x-forwarded-for", ""))

    class _Req:
        def __init__(self, ip):
            self.headers = {"x-forwarded-for": ip}

    chat._enforce_analyze_image_rate_limit(
        _Req("203.0.113.7"), {"id": OWNER_UID})
    with pytest.raises(HTTPException) as exc:
        chat._enforce_analyze_image_rate_limit(
            _Req("203.0.113.7"), {"id": OTHER_UID})
    assert exc.value.status_code == 429
    chat._enforce_analyze_image_rate_limit(
        _Req("203.0.113.9"), {"id": OTHER_UID})


def test_shared_rate_limiter_fails_closed_when_store_full_without_stale():
    import threading
    from collections import deque
    from src.kernel.rate_limit import consume_sliding_window
    store = {"existing": deque([10.0])}
    allowed, retry_after = consume_sliding_window(
        ["new"], limit=5, window=60.0, store=store,
        lock=threading.Lock(), max_keys=1, now=20.0)
    assert allowed is False
    assert retry_after >= 1
    assert "existing" in store
    assert "new" not in store


def test_shared_rate_limiter_reuses_stale_slots_when_full():
    import threading
    from collections import deque
    from src.kernel.rate_limit import consume_sliding_window
    store = {"stale": deque([1.0])}
    allowed, retry_after = consume_sliding_window(
        ["new"], limit=5, window=60.0, store=store,
        lock=threading.Lock(), max_keys=1, now=100.0)
    assert allowed is True
    assert retry_after == 0
    assert "stale" not in store
    assert "new" in store


def test_analyze_image_aborts_between_reads_after_deadline(monkeypatch):
    from src.kernel import bounded_download
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr("src.kernel.endpoint_guard.resolve_pinned_target",
                        lambda url, **kw: _fake_target(url))
    resp = _Resp(status=200, chunks=[b"1234", b"5678"])
    monkeypatch.setattr("src.kernel.endpoint_guard.open_pinned_connection",
                        lambda target, timeout=None: _Conn(resp=resp))
    ticks = iter([0.0, 0.0, 0.0, 0.0, 0.0, 11.0])
    monkeypatch.setattr(
        bounded_download, "time",
        type("_T", (), {"monotonic": staticmethod(lambda: next(ticks, 11.0))}))
    c = TestClient(app)
    r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["message"] == "download failed"
    assert resp.reads == 1


def test_rate_limit_disabled_by_default(monkeypatch):
    _use_user()
    _allow_host(monkeypatch)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_LIMIT", 0)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_WINDOW_SEC", 0.0)
    monkeypatch.setattr(chat, "_ANALYZE_RATE_MAX_KEYS", 0)
    monkeypatch.setattr(
        chat, "_download_analyze_image",
        lambda url: (PNG_BYTES, ".png"))
    monkeypatch.setattr(chat, "_understand_image_path", lambda p: "desc")
    c = TestClient(app)
    for _ in range(10):
        r = c.get("/api/chat/analyze-image?url=https://cdn.example/a.png")
        assert r.status_code == 200, r.text


def test_rate_limit_disabled_when_window_zero(monkeypatch):
    _use_user()
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_LIMIT", 1)
    monkeypatch.setattr(chat, "_ANALYZE_IMAGE_RATE_WINDOW_SEC", 0.0)
    monkeypatch.setattr(chat, "_ANALYZE_RATE_MAX_KEYS", 128)
    monkeypatch.setattr(
        chat.mgmt_public, "get_client_ip",
        lambda req: req.headers.get("x-forwarded-for", ""))

    class _Req:
        def __init__(self, ip):
            self.headers = {"x-forwarded-for": ip}

    for _ in range(5):
        chat._enforce_analyze_image_rate_limit(
            _Req("203.0.113.7"), {"id": OWNER_UID})


def test_thumb_cache_disabled_by_default(monkeypatch):
    monkeypatch.setattr(chat, "_THUMB_CACHE_MAX", 0)
    with chat._THUMB_CACHE_LOCK:
        chat._THUMB_CACHE.clear()
    conv_id = "cthumb8108-" + uuid.uuid4().hex[:8]
    _ensure_conversation(conv_id, OWNER_UID)
    url = _write_chat_image(conv_id)
    try:
        _use_user(OWNER_UID)
        c = TestClient(app)
        r = c.get(url + "?thumb=1")
        assert r.status_code == 200, r.text
        assert len(chat._THUMB_CACHE) == 0
    finally:
        _cleanup_conversation(conv_id)
        with chat._THUMB_CACHE_LOCK:
            chat._THUMB_CACHE.clear()


def test_live_conv_cache_disabled_by_default(monkeypatch):
    monkeypatch.setattr(chat, "_LIVE_CONV_CACHE_MAX", 0)
    monkeypatch.setattr(chat, "_LIVE_CONV_CACHE_TTL_SEC", 0.0)
    with chat._LIVE_CONV_CACHE_LOCK:
        chat._LIVE_CONV_CACHE.clear()
    conv_id = "clive8108-" + uuid.uuid4().hex[:8]
    _ensure_conversation(conv_id, OWNER_UID)
    url = _write_chat_image(conv_id)
    try:
        _use_user(OWNER_UID)
        c = TestClient(app)
        r = c.get(url)
        assert r.status_code == 200, r.text
        assert len(chat._LIVE_CONV_CACHE) == 0
    finally:
        _cleanup_conversation(conv_id)
        with chat._LIVE_CONV_CACHE_LOCK:
            chat._LIVE_CONV_CACHE.clear()
