import asyncio
import io
import json
import base64
import os
import shutil
import sys
import uuid

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.api.deps import (
    get_current_user,
    get_current_user_or_api_key,
    get_current_user_or_api_key_or_admin,
    require_no_session_token,
)
from src.api.main import app
from src.api.server_common import SafeUploadStaticFiles
from src.domains.runtime.storage.upload_guard import (
    apply_upload_security_headers,
    quarantine_local_dangerous_files,
    scan_upload_dangerous_files,
    validate_upload,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
ZIP = b"PK\x03\x04" + b"\x00" * 16
PDF = b"%PDF-1.4\n%%EOF\n"


@pytest.fixture(autouse=True)
def _overrides():
    user = {"id": 9908669, "username": "u8669", "auth_type": "jwt"}
    app.dependency_overrides[require_no_session_token] = lambda: user
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key] = lambda: user
    app.dependency_overrides[get_current_user_or_api_key_or_admin] = lambda: user
    yield
    app.dependency_overrides.clear()


def _client():
    return TestClient(app)


def test_validate_upload_triple_check():
    assert validate_upload("a.PNG", "image/png", PNG, {".png"}) == ".png"
    assert validate_upload(
        "book.xlsm", "application/vnd.ms-excel.sheet.macroEnabled.12",
        ZIP, {".xlsm"}) == ".xlsm"
    assert validate_upload(
        "book.xlsm", "APPLICATION/VND.MS-EXCEL.SHEET.MACROENABLED.12",
        ZIP, {".xlsm"}) == ".xlsm"
    for args in (
        ("a.svg", "image/svg+xml", b"<svg></svg>", {".png", ".svg"}),
        ("a.png", "", PNG, {".png"}),
        ("a.png", "application/octet-stream", PNG, {".png"}),
        ("a.png", "binary/octet-stream", PNG, {".png"}),
        ("a.png", "application/x-download", PNG, {".png"}),
        ("a.zip", "application/octet-stream", ZIP, {".zip"}),
        ("a.html", "text/html", b"<html></html>", {".png", ".html"}),
        ("a.xml", "application/xml", b"<?xml version='1.0'?>", {".png", ".xml"}),
        ("a.js", "application/javascript", b"alert(1)", {".png", ".js"}),
        ("a.png", "image/jpeg", PNG, {".png"}),
        ("a.png", "image/png", JPG, {".png"}),
        ("a.html.png", "image/png", b"<svg></svg>", {".png"}),
        ("evil.exe", "application/octet-stream", PNG, {".png"}),
        ("evil.svg.txt", "text/plain", b"<svg xmlns='x'></svg>", {".txt"}),
        ("bad.txt", "text/plain", b"\xff", {".txt"}),
        ("noext", "image/png", PNG, {".png"}),
        ("big.png", "image/png", PNG + b"\x00" * 100, {".png"}),
    ):
        with pytest.raises(HTTPException) as exc:
            validate_upload(args[0], args[1], args[2], args[3],
                            max_size=50 if args[0] == "big.png" else None)
        assert exc.value.status_code == 400


def test_feedback_and_scene_icon_reject_dangerous_and_mismatch():
    c = _client()
    r = c.post("/api/feedback/upload", files={"file": ("a.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    for name, data, ct in (
        ("a.svg", b"<svg></svg>", "image/svg+xml"),
        ("a.png", JPG, "image/png"),
        ("a.png", PNG, "image/jpeg"),
        ("a.html", b"<html></html>", "text/html"),
    ):
        r = c.post("/api/feedback/upload", files={"file": (name, data, ct)})
        assert r.status_code == 400, (name, r.text)
    r = c.post("/api/scenes/market/icon-upload",
               files={"file": ("icon.webp", b"RIFF1234WEBP" + b"\x00" * 8, "image/webp")})
    assert r.status_code == 200, r.text
    for name, data, ct in (
        ("icon.svg", b"<svg></svg>", "image/svg+xml"),
        ("icon.png", JPG, "image/png"),
    ):
        r = c.post("/api/scenes/market/icon-upload",
                   files={"file": (name, data, ct)})
        assert r.status_code == 400, (name, r.text)


def test_community_upload_validation():
    c = _client()
    r = c.post("/api/community/upload/image",
               files={"file": ("a.png", PNG, "image/png")})
    assert r.status_code == 200, r.text
    for name, data, ct in (
        ("a.svg", b"<svg></svg>", "image/svg+xml"),
        ("a.png", JPG, "image/png"),
        ("a.jpg", b"not-image", "image/jpeg"),
    ):
        r = c.post("/api/community/upload/image",
                   files={"file": (name, data, ct)})
        assert r.status_code == 400, (name, r.text)
    assert c.post("/api/community/upload/md",
                  files={"file": ("a.md", b"# spec", "text/markdown")}).status_code == 200
    assert c.post("/api/community/upload/md",
                  files={"file": ("a.html.md", b"<html><script>x</script></html>",
                                  "text/markdown")}).status_code == 400


def test_issue_pre_upload_rejects_dangerous_and_magic_mismatch(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.public.get_managed_repos",
                        lambda user_id, *a, **k: [{"repo_key": "gitcode:o/r"}])
    import src.domains.runtime.routes.tasks as tasks
    monkeypatch.setattr(tasks, "_attach_save",
                        lambda owner, repo, dir_name, filename, content: "http://srv/x")
    c = _client()
    assert c.post("/api/issues/attachments/pre-upload",
                  params={"repo_key": "gitcode:o/r"},
                  files={"file": ("spec.md", b"# spec", "text/markdown")}).status_code == 200
    for name, data, ct in (
        ("a.svg", b"<svg></svg>", "image/svg+xml"),
        ("a.html", b"<html></html>", "text/html"),
        ("a.xml", b"<?xml?>", "application/xml"),
        ("a.js", b"alert(1)", "application/javascript"),
        ("a.png", JPG, "image/png"),
        ("a.zip", b"plain", "application/zip"),
        ("a.exe", PNG, "application/octet-stream"),
    ):
        r = c.post("/api/issues/attachments/pre-upload",
                   params={"repo_key": "gitcode:o/r"},
                   files={"file": (name, data, ct)})
        assert r.status_code == 400, (name, r.text)


def test_plugin_and_skill_package_validation():
    c = _client()
    for path, payload in (
        ("/api/plugins/upload", {"scope": "user"}),
        ("/api/plugins/validate-consistency", {"scope": "user"}),
        ("/api/plugin-market/validate-package", {}),
        ("/api/skills/upload", {"scope": "user", "agent_type": "coding"}),
    ):
        r = c.post(path, data=payload,
                   files={"file": ("a.txt", b"hello", "text/plain")})
        assert r.status_code == 400, (path, r.text)
        r = c.post(path, data=payload,
                   files={"file": ("a.zip", b"not-zip", "application/zip")})
        assert r.status_code == 400, (path, r.text)
        r = c.post(path, data=payload,
                   files={"file": ("a.zip", ZIP, "text/plain")})
        assert r.status_code == 400, (path, r.text)


def test_safe_static_handler_headers_and_forced_download(tmp_path):
    (tmp_path / "preview.png").write_bytes(PNG)
    (tmp_path / "legacy.svg").write_bytes(b"<svg></svg>")
    (tmp_path / "legacy.html").write_bytes(b"<html></html>")
    (tmp_path / "doc.pdf").write_bytes(PDF)
    (tmp_path / "archive.zip").write_bytes(ZIP)
    (tmp_path / "notes.txt").write_bytes(b"hello")
    test_app = FastAPI()
    test_app.mount("/files", SafeUploadStaticFiles(directory=str(tmp_path)))
    c = TestClient(test_app)
    for name, content_type in (
        ("preview.png", "image/png"),
        ("legacy.svg", "application/octet-stream"),
        ("legacy.html", "application/octet-stream"),
        ("doc.pdf", "application/octet-stream"),
        ("archive.zip", "application/octet-stream"),
        ("notes.txt", "application/octet-stream"),
    ):
        r = c.get(f"/files/{name}")
        assert r.status_code == 200, (name, r.text)
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
        assert r.headers["content-type"].split(";")[0] == content_type, (name, r.headers)
        if name == "preview.png":
            assert "content-disposition" not in r.headers
        else:
            assert r.headers["content-disposition"].startswith("attachment;")


def test_scan_and_quarantine_dangerous_files(tmp_path):
    d = tmp_path / "feedback"
    d.mkdir()
    (d / "old.svg").write_bytes(b"<svg/>")
    (d / "keep.png").write_bytes(PNG)
    found = scan_upload_dangerous_files({"feedback": str(d)}, include_obs=False)
    assert [os.path.basename(x["path"]) for x in found] == ["old.svg"]
    moved = quarantine_local_dangerous_files({"feedback": str(d)}, apply=True,
                                             quarantine_root=str(tmp_path / "q"))
    assert len(moved) == 1 and not (d / "old.svg").exists()
    assert os.path.isfile(moved[0]["quarantined_to"])
    assert scan_upload_dangerous_files({"feedback": str(d)}, include_obs=False) == []


class _FakeObs:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def list_objects_with_meta(self, prefix, cursor="", limit=1000,
                               raise_on_error=False):
        items = [{"key": k, "size": len(v)}
                 for k, v in self.objects.items() if k.startswith(prefix)]
        return items, None

    def read_bytes(self, key):
        return self.objects.get(key)

    def save_bytes(self, key, data):
        self.objects[key] = data
        return key

    def delete_object(self, key):
        self.objects.pop(key, None)
        return True


def test_obs_scan_and_quarantine_and_scan_errors(monkeypatch):
    import src.domains.runtime.storage.upload_guard as ug
    monkeypatch.setattr("src.kernel.config.OBS_PREFIX", "", raising=False)
    fake = _FakeObs({"feedback/old.svg": b"<svg/>", "feedback/keep.png": PNG})
    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: fake)
    errors = []
    found = ug.scan_upload_dangerous_files({}, include_obs=True, errors=errors)
    assert [(x["backend"], x["path"]) for x in found] == [
        ("obs", "feedback/old.svg")]
    assert errors == []
    moved = ug.quarantine_obs_dangerous_files(apply=True,
                                              quarantine_root="q",
                                              errors=errors)
    assert len(moved) == 1 and moved[0]["quarantined_to"] == "q/feedback/old.svg"
    assert "feedback/old.svg" not in fake.objects
    assert "q/feedback/old.svg" in fake.objects
    assert "feedback/keep.png" in fake.objects
    assert errors == []

    class _BadObs:
        def list_objects_with_meta(self, *a, **k):
            raise RuntimeError("obs down")

    monkeypatch.setattr("src.domains.runtime.storage.get_storage", lambda: _BadObs())
    errs = []
    assert ug.scan_upload_dangerous_files({}, include_obs=True, errors=errs) == []
    assert errs and errs[0]["backend"] == "obs" and "obs down" in errs[0]["error"]


def test_obs_storage_list_failure_surfaces_in_scan(monkeypatch):
    import src.domains.runtime.storage.upload_guard as ug
    import src.domains.runtime.storage.obs as obs_mod

    class _FailResp:
        status = 500
        errorCode = "InternalError"
        errorMessage = "obs down"
        reason = "obs down"
        requestId = "rid-list"

    class _FailClient:
        def listObjects(self, *a, **k):
            return _FailResp()

    class _RaiseClient:
        def listObjects(self, *a, **k):
            raise ConnectionError("obs unreachable")

    for client in (_FailClient(), _RaiseClient()):
        storage = object.__new__(obs_mod.ObsStorage)
        storage.client = client
        storage.bucket = "bucket"
        storage.prefix = ""
        monkeypatch.setattr(
            "src.domains.runtime.storage.get_storage", lambda s=storage: s)
        errors = []
        assert ug.scan_upload_dangerous_files(
            {}, include_obs=True, errors=errors) == []
        assert errors and errors[0]["backend"] == "obs"
        assert errors[0]["location"] == "feedback"


def test_cli_returns_nonzero_on_scan_errors(monkeypatch):
    import src.domains.runtime.storage.upload_guard as ug
    monkeypatch.setattr("src.kernel.config.OBS_PREFIX", "", raising=False)
    monkeypatch.setattr("src.domains.runtime.storage.get_storage",
                        lambda: (_ for _ in ()).throw(RuntimeError("obs down")))
    assert ug.main(["--json"]) == 1


def test_real_static_mounts_enforce_headers_and_block_bypass():
    c = _client()
    mounts = {}
    for r in app.routes:
        name = getattr(r, "name", None)
        if name in ("uploads_static", "community_uploads", "issue_attachments"):
            mounts[name] = getattr(r, "app", None).all_directories[0]
    assert set(mounts) == {"uploads_static", "community_uploads", "issue_attachments"}
    created = []
    try:
        uploads = os.path.join(mounts["uploads_static"], "feedback")
        os.makedirs(uploads, exist_ok=True)
        tag = uuid.uuid4().hex
        html_name = f"legacy-{tag}.html"
        html_path = os.path.join(uploads, html_name)
        with open(html_path, "wb") as f:
            f.write(b"<html><script>alert(1)</script></html>")
        created.append(html_path)
        r = c.get(f"/static/uploads/feedback/{html_name}")
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
        assert r.headers["content-type"].split(";")[0] == "application/octet-stream"
        assert r.headers["content-disposition"].startswith("attachment;")
        for bad in (
            f"/static//uploads/feedback/{html_name}",
            f"/static/%2Fuploads/feedback/{html_name}",
            f"/static/./uploads/feedback/{html_name}",
            f"/static/uploads/%2e%2e/uploads/feedback/{html_name}",
        ):
            rb = c.get(bad)
            if rb.status_code != 404:
                assert rb.headers.get("x-content-type-options") == "nosniff", bad
                assert rb.headers.get("content-disposition", "").startswith("attachment;"), bad
                assert rb.headers.get("content-type", "").split(";")[0] == "application/octet-stream", bad

        for filename, data, content_type, attachment in (
            (f"preview-{tag}.png", PNG, "image/png", False),
            (f"doc-{tag}.pdf", PDF, "application/octet-stream", True),
            (f"archive-{tag}.zip", ZIP, "application/octet-stream", True),
            (f"notes-{tag}.txt", b"hello", "application/octet-stream", True),
        ):
            path = os.path.join(uploads, filename)
            with open(path, "wb") as f:
                f.write(data)
            created.append(path)
            r = c.get(f"/static/uploads/feedback/{filename}")
            assert r.status_code == 200, (filename, r.text)
            assert r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
            assert r.headers["content-type"].split(";")[0] == content_type
            assert ("content-disposition" in r.headers) is attachment

        comm = mounts["community_uploads"]
        os.makedirs(comm, exist_ok=True)
        comm_png = os.path.join(comm, f"img-{tag}.png")
        comm_svg = os.path.join(comm, f"legacy-{tag}.svg")
        with open(comm_png, "wb") as f:
            f.write(PNG)
        with open(comm_svg, "wb") as f:
            f.write(b"<svg></svg>")
        created.extend([comm_png, comm_svg])
        r = c.get(f"/static/community_uploads/img-{tag}.png")
        assert r.status_code == 200 and r.headers["content-type"].split(";")[0] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff"
        r = c.get(f"/static/community_uploads/legacy-{tag}.svg")
        assert r.status_code == 200
        assert r.headers["content-type"].split(";")[0] == "application/octet-stream"
        assert r.headers["content-disposition"].startswith("attachment;")

        issue_dir = os.path.join(mounts["issue_attachments"], "8669")
        os.makedirs(issue_dir, exist_ok=True)
        issue_png = os.path.join(issue_dir, f"img-{tag}.png")
        issue_svg = os.path.join(issue_dir, f"legacy-{tag}.svg")
        with open(issue_png, "wb") as f:
            f.write(PNG)
        with open(issue_svg, "wb") as f:
            f.write(b"<svg></svg>")
        created.extend([issue_png, issue_svg])
        r = c.get(f"/static/issue_attachments/8669/img-{tag}.png")
        assert r.status_code == 200 and r.headers["content-type"].split(";")[0] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff"
        r = c.get(f"/static/issue_attachments/8669/legacy-{tag}.svg")
        assert r.status_code == 200
        assert r.headers["content-type"].split(";")[0] == "application/octet-stream"
        assert r.headers["content-disposition"].startswith("attachment;")
    finally:
        for path in created:
            try:
                os.unlink(path)
            except OSError:
                pass
        for d in (os.path.join(mounts.get("uploads_static", ""), "feedback"),
                  mounts.get("community_uploads", ""),
                  os.path.join(mounts.get("issue_attachments", ""), "8669")):
            try:
                os.rmdir(d)
            except OSError:
                pass


def test_chat_bitmap_preview_headers(monkeypatch):
    from src.domains.runtime.routes.chat import _save_chat_images
    monkeypatch.setattr(
        "src.domains.runtime.routes.chat._require_live_conversation_cached",
        lambda *a, **kw: None,
    )
    conv = "c8669-" + uuid.uuid4().hex[:8]
    payload = json.dumps(["data:image/png;base64," +
                          base64.b64encode(PNG).decode()])
    urls = _save_chat_images(payload, conv)
    assert len(urls) == 1
    try:
        r = _client().get(urls[0])
        assert r.status_code == 200, r.text
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
        assert r.headers["content-type"].split(";")[0].startswith("image/")
        assert "content-disposition" not in r.headers
    finally:
        shutil.rmtree(os.path.join("data", "chat_images", conv),
                      ignore_errors=True)


def test_chat_file_save_rejects_bad_magic():
    from src.domains.runtime.routes import chat_files
    payload = json.dumps([{
        "name": "bad.xlsx",
        "data": base64.b64encode(b"not-a-zip").decode(),
    }])
    saved = chat_files._save_chat_files(payload, "c8669-" + os.urandom(4).hex())
    assert saved[0]["error"]["code"] == "invalid_file_content"
