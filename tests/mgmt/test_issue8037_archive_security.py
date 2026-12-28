"""Issue #8037：模板归档解压安全回归（Tar Slip / tar bomb / 重定向凭据剥离）。"""
import io
import logging
import tarfile

import pytest

from src.domains.mgmt.user import repo_manager as rm
from src.kernel.endpoint_guard import EndpointGuardError


class _FakeResponse:
    def __init__(self, status_code=200, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size=8192):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


def _tar_gz(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, data in entries:
            if info.isreg():
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)
    return buf.getvalue()


def _file(name, data=b""):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def _special(name, tar_type, linkname=""):
    info = tarfile.TarInfo(name)
    info.type = tar_type
    info.linkname = linkname
    if tar_type == tarfile.CHRTYPE:
        info.devmajor = 1
        info.devminor = 3
    return info, b""


def _install_download(monkeypatch, responses, calls, git_calls=None):
    def fake_get(url, **kwargs):
        calls.append((url, dict(kwargs.get("headers") or {}), kwargs.get("allow_redirects")))
        return responses.pop(0) if len(responses) > 1 else responses[0]

    monkeypatch.setattr(rm._requests, "get", fake_get)
    monkeypatch.setattr(
        rm, "_run_git",
        lambda *a, **k: (git_calls.append(a[0]) if git_calls is not None else None) or "")


_UNSAFE_ENTRIES = [
    ("traversal", _file("repo-main/../evil.txt", b"boom")),
    ("absolute", _file("/etc/evil.txt", b"boom")),
    ("symlink", _special("repo-main/link", tarfile.SYMTYPE, "/etc/passwd")),
    ("hardlink", _special("repo-main/hard", tarfile.LNKTYPE, "repo-main/a.txt")),
    ("device", _special("repo-main/null", tarfile.CHRTYPE)),
    ("fifo", _special("repo-main/fifo", tarfile.FIFOTYPE)),
]


@pytest.mark.parametrize(
    "entry", [entry for _, entry in _UNSAFE_ENTRIES],
    ids=[name for name, _ in _UNSAFE_ENTRIES])
def test_unsafe_tar_entries_rejected(monkeypatch, tmp_path, entry):
    calls = []
    _install_download(monkeypatch, [_FakeResponse(200, _tar_gz([entry]))], calls)
    workdir = tmp_path / "repo"
    with pytest.raises(RuntimeError):
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(workdir), str(tmp_path), headers={"PRIVATE-TOKEN": "secret"})
    assert not (tmp_path / "evil.txt").exists()
    assert not workdir.exists()


def test_normal_tarball_extracts_regular_files(monkeypatch, tmp_path, caplog):
    calls, git_calls = [], []
    body = _tar_gz([
        _special("repo-main/", tarfile.DIRTYPE),
        _file("repo-main/a.txt", b"hello"),
    ])
    _install_download(monkeypatch, [_FakeResponse(200, body)], calls, git_calls)
    workdir = tmp_path / "repo"
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(workdir), str(tmp_path), headers={"PRIVATE-TOKEN": "secret"})
    assert (workdir / "a.txt").read_text() == "hello"
    assert git_calls == [["init"]]
    assert calls[0][2] is False
    log_text = caplog.text
    assert "vcs tarball GET" in log_text
    assert "/repos/o/r/tarball" in log_text
    assert "status=200" in log_text
    assert "secret" not in log_text


def test_tar_member_limit_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "_MAX_TAR_MEMBERS", 2)
    calls = []
    body = _tar_gz([
        _file("repo-main/a.txt", b"a"),
        _file("repo-main/b.txt", b"b"),
        _file("repo-main/c.txt", b"c"),
    ])
    _install_download(monkeypatch, [_FakeResponse(200, body)], calls)
    workdir = tmp_path / "repo"
    with pytest.raises(RuntimeError) as ei:
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(workdir), str(tmp_path), headers={"PRIVATE-TOKEN": "secret"})
    assert "条目数" in str(ei.value)
    assert not workdir.exists()


def test_tar_extract_size_limit_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "_MAX_TAR_EXTRACT_BYTES", 4)
    calls = []
    body = _tar_gz([_file("repo-main/a.txt", b"hello")])
    _install_download(monkeypatch, [_FakeResponse(200, body)], calls)
    workdir = tmp_path / "repo"
    with pytest.raises(RuntimeError) as ei:
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(workdir), str(tmp_path), headers={"PRIVATE-TOKEN": "secret"})
    assert "总大小" in str(ei.value)
    assert not workdir.exists()


def test_download_size_limit_cleans_partial_file(monkeypatch, tmp_path):
    monkeypatch.setattr(rm, "_MAX_TARBALL_BYTES", 4)
    calls = []
    _install_download(monkeypatch, [_FakeResponse(200, b"0123456789")], calls)
    with pytest.raises(RuntimeError) as ei:
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(tmp_path / "repo"), str(tmp_path), headers={"PRIVATE-TOKEN": "secret"})
    assert "下载大小上限" in str(ei.value)
    assert not (tmp_path / "source.tar.gz").exists()


def test_cross_host_redirect_strips_credentials(monkeypatch, tmp_path, caplog):
    calls = []
    body = _tar_gz([_file("repo-main/a.txt", b"ok")])
    responses = [
        _FakeResponse(302, headers={"Location": "https://93.184.216.34/archive.tar.gz"}),
        _FakeResponse(200, body),
    ]
    _install_download(monkeypatch, responses, calls)
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(tmp_path / "repo"), str(tmp_path),
            headers={"PRIVATE-TOKEN": "secret-tok", "Authorization": "Bearer abc", "X-Trace": "1"})
    assert len(calls) == 2
    assert calls[0][1].get("PRIVATE-TOKEN") == "secret-tok"
    assert not any(
        k.lower() in ("private-token", "authorization") for k in calls[1][1])
    assert calls[1][1].get("X-Trace") == "1"
    assert (tmp_path / "repo" / "a.txt").read_text() == "ok"
    log_text = caplog.text
    assert "status=302" in log_text
    assert "status=200" in log_text
    assert "reason=redirect cross_host=yes stripped_credentials=yes" in log_text
    assert "secret-tok" not in log_text
    assert "Bearer abc" not in log_text


def test_same_host_redirect_keeps_credentials(monkeypatch, tmp_path, caplog):
    calls = []
    body = _tar_gz([_file("repo-main/a.txt", b"ok")])
    responses = [
        _FakeResponse(302, headers={"Location": "/archive.tar.gz"}),
        _FakeResponse(200, body),
    ]
    _install_download(monkeypatch, responses, calls)
    with caplog.at_level(logging.INFO, logger="devops-bot"):
        rm._download_and_extract_tarball(
            "https://93.184.216.34/repos/o/r/tarball",
            str(tmp_path / "repo"), str(tmp_path),
            headers={"PRIVATE-TOKEN": "secret-tok"})
    assert calls[1][1].get("PRIVATE-TOKEN") == "secret-tok"
    log_text = caplog.text
    assert "redirects=1" in log_text
    assert "reason=redirect cross_host=no stripped_credentials=no" in log_text
    assert "/archive.tar.gz" in log_text
    assert "secret-tok" not in log_text


def test_initial_private_source_rejected(monkeypatch, tmp_path, caplog):
    calls = []
    _install_download(monkeypatch, [_FakeResponse(200, b"")], calls)
    with caplog.at_level(logging.WARNING, logger="devops-bot"), pytest.raises(EndpointGuardError):
        rm._download_and_extract_tarball(
            "http://127.0.0.1/evil.tar.gz",
            str(tmp_path / "repo"), str(tmp_path),
            headers={"PRIVATE-TOKEN": "secret-tok"})
    assert calls == []
    log_text = caplog.text
    assert "vcs tarball GET" in log_text
    assert "/evil.tar.gz" in log_text
    assert "status=0" in log_text
    assert "reason=source_blocked" in log_text
    assert "secret-tok" not in log_text


@pytest.mark.parametrize("location", [
    "http://127.0.0.1/evil.tar.gz",
    "http://198.51.100.5/evil.tar.gz",
    "http://localhost/evil.tar.gz",
])
def test_redirect_to_private_address_rejected(monkeypatch, tmp_path, location, caplog):
    calls = []
    responses = [_FakeResponse(302, headers={"Location": location})]
    _install_download(monkeypatch, responses, calls)
    with caplog.at_level(logging.WARNING, logger="devops-bot"), pytest.raises(EndpointGuardError):
        rm._download_and_extract_tarball(
            "https://api.github.com/repos/o/r/tarball",
            str(tmp_path / "repo"), str(tmp_path),
            headers={"PRIVATE-TOKEN": "secret-tok"})
    assert len(calls) == 1
    assert not (tmp_path / "repo").exists()
    assert not (tmp_path / "source.tar.gz").exists()
    log_text = caplog.text
    assert "vcs tarball GET" in log_text
    assert "/repos/o/r/tarball" in log_text
    assert "status=302" in log_text
    assert "reason=redirect_blocked" in log_text
    assert "secret-tok" not in log_text