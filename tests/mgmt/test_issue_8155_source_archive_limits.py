from __future__ import annotations

import io
import zipfile

import pytest

from src.domains.mgmt.plugin_market import source_consistency
from src.kernel import archive_limits


class _FakeResponse:
    def __init__(self, status_code=200, chunks=(), headers=None):
        self.status_code = status_code
        self.headers = dict(headers or {})
        self._chunks = list(chunks)
        self.yielded = 0
        self.closed = False
        self.is_redirect = status_code in (301, 302, 303, 307, 308)

    def iter_content(self, chunk_size=1):
        for chunk in self._chunks:
            self.yielded += 1
            yield chunk

    def close(self):
        self.closed = True


def _big_chunks(chunk_bytes=40, count=10):
    return [b"x" * chunk_bytes for _ in range(count)]


def test_gitcode_archive_download_aborts_over_limit_without_full_read(monkeypatch):
    calls = []
    resp = _FakeResponse(chunks=_big_chunks())
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_DOWNLOAD_BYTES", 100)
    import requests

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return resp

    monkeypatch.setattr(requests, "get", _fake_get)
    with pytest.raises(RuntimeError):
        source_consistency._download_gitcode_archive("o", "r", "main", "")
    assert resp.closed is True
    assert resp.yielded < 10
    assert calls[0][1].get("stream") is True
    assert calls[0][1].get("allow_redirects") is False


def test_github_archive_download_aborts_over_limit_without_full_read(monkeypatch):
    calls = []
    resp = _FakeResponse(chunks=_big_chunks())
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_DOWNLOAD_BYTES", 100)
    import requests

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return resp

    monkeypatch.setattr(requests, "get", _fake_get)
    with pytest.raises(RuntimeError):
        source_consistency._download_github_archive("o", "r", "main", "")
    assert resp.closed is True
    assert resp.yielded < 10
    assert calls[0][1].get("stream") is True
    assert calls[0][1].get("allow_redirects") is False


def test_gitcode_archive_download_rejects_redirect_to_untrusted_host(monkeypatch):
    calls = []
    import requests

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if len(calls) == 1:
            return _FakeResponse(
                status_code=302, headers={"Location": "https://evil.example.com/a.zip"})
        raise AssertionError(f"unexpected follow to {url}")

    monkeypatch.setattr(requests, "get", _fake_get)
    with pytest.raises(RuntimeError):
        source_consistency._download_gitcode_archive("o", "r", "main", "")
    assert len(calls) == 1


def test_gitcode_archive_download_rejects_non_https_redirect(monkeypatch):
    calls = []
    import requests

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if len(calls) == 1:
            return _FakeResponse(
                status_code=302, headers={"Location": "http://raw.gitcode.com/a.zip"})
        raise AssertionError(f"unexpected follow to {url}")

    monkeypatch.setattr(requests, "get", _fake_get)
    with pytest.raises(RuntimeError):
        source_consistency._download_gitcode_archive("o", "r", "main", "")
    assert len(calls) == 1


def test_gitcode_archive_download_rejects_too_many_redirects(monkeypatch):
    calls = []
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_REDIRECTS", 2)
    monkeypatch.setattr(source_consistency, "SOURCE_ARCHIVE_ALLOWED_REDIRECT_HOSTS",
                        {"gitcode.com"})
    import requests

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeResponse(
            status_code=302, headers={"Location": "https://gitcode.com/loop.zip"})

    monkeypatch.setattr(requests, "get", _fake_get)
    with pytest.raises(RuntimeError):
        source_consistency._download_gitcode_archive("o", "r", "main", "")
    assert len(calls) == 3


def test_gitcode_archive_download_follows_trusted_https_redirect(monkeypatch):
    calls = []
    monkeypatch.setattr(source_consistency, "SOURCE_ARCHIVE_ALLOWED_REDIRECT_HOSTS",
                        {"raw.gitcode.com", "gitcode.com"})
    import requests

    def _fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if len(calls) == 1:
            return _FakeResponse(
                status_code=302, headers={"Location": "https://gitcode.com/final.zip"})
        return _FakeResponse(status_code=200, chunks=[b"a" * 64, b"b" * 64])

    monkeypatch.setattr(requests, "get", _fake_get)
    out = source_consistency._download_gitcode_archive("o", "r", "main", "tok")
    assert out == b"a" * 64 + b"b" * 64
    assert len(calls) == 2
    assert calls[1][0] == "https://gitcode.com/final.zip"
    assert calls[0][1]["headers"]["Authorization"] == "Bearer tok"
    assert not any(k.lower() == "authorization" for k in calls[1][1]["headers"])


def test_download_rejects_invalid_limit_configuration(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_DOWNLOAD_BYTES", 0)
    import requests

    def _fail(*args, **kwargs):
        raise AssertionError("network must not be touched with invalid limit")

    monkeypatch.setattr(requests, "get", _fail)
    with pytest.raises(RuntimeError):
        source_consistency._download_gitcode_archive("o", "r", "main", "")


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


class _FakeEntryStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.chunks_consumed = 0

    def read(self, size=-1):
        if not self._chunks:
            return b""
        self.chunks_consumed += 1
        return self._chunks.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeZipFile:
    def __init__(self, stream):
        self._stream = stream

    def open(self, info, mode="r"):
        return self._stream

    def read(self, info):
        data = bytearray()
        while True:
            chunk = self._stream.read()
            if not chunk:
                break
            data.extend(chunk)
        return bytes(data)


def test_archive_tree_rejects_too_many_entries(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_MEMBERS", 2)
    archive = _zip_bytes([("repo/a.txt", b"a"), ("repo/b.txt", b"b"), ("repo/c.txt", b"c")])
    with pytest.raises(RuntimeError):
        source_consistency._archive_tree(archive)


def test_archive_tree_rejects_single_file_over_limit(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_EXTRACT_BYTES", 10)
    archive = _zip_bytes([("repo/a.txt", b"x" * 50)])
    with pytest.raises(RuntimeError):
        source_consistency._archive_tree(archive)


def test_archive_tree_rejects_total_bytes_over_limit(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_EXTRACT_BYTES", 40)
    archive = _zip_bytes([("repo/a.txt", b"a" * 30), ("repo/b.txt", b"b" * 30)])
    with pytest.raises(RuntimeError):
        source_consistency._archive_tree(archive)


def test_read_zip_entry_rejects_actual_stream_bytes_over_declared_header():
    stream = _FakeEntryStream(_big_chunks(chunk_bytes=40, count=10))
    info = zipfile.ZipInfo("repo/bomb.txt")
    info.file_size = 4
    with pytest.raises(RuntimeError):
        source_consistency._read_zip_entry(
            _FakeZipFile(stream), info, max_file_bytes=100,
            max_total_bytes=10000, total_read=0)
    assert stream.chunks_consumed < 10


def test_read_zip_entry_aborts_stream_before_consuming_all_chunks_on_total_limit():
    stream = _FakeEntryStream(_big_chunks(chunk_bytes=40, count=10))
    info = zipfile.ZipInfo("repo/bomb.txt")
    info.file_size = 0
    with pytest.raises(RuntimeError):
        source_consistency._read_zip_entry(
            _FakeZipFile(stream), info, max_file_bytes=1000,
            max_total_bytes=100, total_read=50)
    assert stream.chunks_consumed < 10


def test_archive_tree_allows_archive_within_limits(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_MEMBERS", 10)
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_EXTRACT_BYTES", 8192)
    archive = _zip_bytes([("repo/plugin.json", b"{}"), ("repo/README.md", b"hi")])
    out = source_consistency._archive_tree(archive)
    assert out == {"plugin.json": b"{}", "README.md": b"hi"}


def test_archive_tree_rejects_invalid_limit_configuration(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_MEMBERS", -1)
    archive = _zip_bytes([("repo/a.txt", b"a")])
    with pytest.raises(RuntimeError):
        source_consistency._archive_tree(archive)


def test_archive_within_ratified_limits_passes(monkeypatch):
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_DOWNLOAD_BYTES", 128)
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_EXTRACT_BYTES", 5)
    monkeypatch.setattr(archive_limits, "TARBALL_MAX_MEMBERS", 2)
    import requests

    resp = _FakeResponse(chunks=[b"a" * 64, b"b" * 64])
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: resp)
    out = source_consistency._download_gitcode_archive("o", "r", "main", "")
    assert out == b"a" * 64 + b"b" * 64

    archive = _zip_bytes([("repo/a.txt", b"ab"), ("repo/b.txt", b"cde")])
    assert source_consistency._archive_tree(archive) == {
        "a.txt": b"ab",
        "b.txt": b"cde",
    }
