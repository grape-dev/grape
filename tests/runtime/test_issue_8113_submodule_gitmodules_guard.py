import os
import socket
import subprocess

import pytest

from src.domains.runtime.engine import repogit
from src.domains.runtime.engine import submodule_guard

PUBLIC_URL = "https://93.184.216.34/sub.git"


def _write_gitmodules(base, entries):
    lines = []
    for name, fields in entries:
        lines.append(f'[submodule "{name}"]')
        for key, value in fields.items():
            lines.append(f"\t{key} = {value}")
    path = os.path.join(base, ".gitmodules")
    os.makedirs(base, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _wt(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    return wt


def _guard_update_calls(monkeypatch, wt, on_update=None):
    original = repogit._run_git
    updates = []

    def _wrapped(args, **kwargs):
        if "update" in args:
            updates.append((list(args), kwargs))
            if on_update is not None:
                on_update(args)
            return subprocess.CompletedProcess(["git"] + list(args), 0, "", "")
        return original(args, **kwargs)

    monkeypatch.setattr(repogit, "_run_git", _wrapped)
    out = repogit.apply_workspace_submodule_strategy(str(wt), strategy="init")
    return out, updates


@pytest.mark.parametrize("url,fragment", [
    ("file:///tmp/sub.git", "file"),
    ("ext::sh -c id", "ext"),
    ("../relative/sub.git", "scheme"),
    ("http://93.184.216.34/sub.git", "http"),
])
def test_rejects_disallowed_submodule_url_schemes(tmp_path, monkeypatch, url, fragment):
    wt = _wt(tmp_path)
    _write_gitmodules(str(wt), [("a", {"path": "libs/a", "url": url})])
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is False
    assert out["reason"].startswith("gitmodules_rejected:")
    assert fragment in out["reason"]
    assert updates == []


@pytest.mark.parametrize("host", ["192.0.2.1", "127.0.0.1", "169.254.169.254", "localhost"])
def test_rejects_non_public_submodule_host(tmp_path, monkeypatch, host):
    wt = _wt(tmp_path)
    _write_gitmodules(str(wt), [
        ("a", {"path": "libs/a", "url": f"https://{host}/sub.git"}),
    ])
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is False
    assert "gitmodules_rejected:" in out["reason"]
    assert updates == []


@pytest.mark.parametrize("path,fragment", [
    ("../escape", "unsafe path"),
    ("/abs/path", "absolute"),
    ("libs/../../escape", "unsafe path"),
    ("libs/.git/hooks", "unsafe path"),
])
def test_rejects_unsafe_submodule_path(tmp_path, monkeypatch, path, fragment):
    wt = _wt(tmp_path)
    _write_gitmodules(str(wt), [("a", {"path": path, "url": PUBLIC_URL})])
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is False
    assert fragment in out["reason"]
    assert updates == []


def test_rejects_symlink_submodule_path(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(wt / "link"))
    _write_gitmodules(str(wt), [
        ("a", {"path": "link/sub", "url": PUBLIC_URL}),
    ])
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is False
    assert "symlink" in out["reason"]
    assert updates == []


def test_rejects_remote_delivered_nested_gitmodules(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    root_real = os.path.realpath(str(wt))
    _write_gitmodules(root_real, [
        ("a", {"path": "libs/a", "url": PUBLIC_URL}),
    ])

    def _deliver(args):
        if args[1] == root_real:
            _write_gitmodules(os.path.join(root_real, "libs", "a"), [
                ("b", {"path": "deep/b",
                       "url": "https://169.254.169.254/deep.git"}),
            ])

    out, updates = _guard_update_calls(monkeypatch, wt, on_update=_deliver)
    assert out["ok"] is False
    assert out["reason"].startswith("gitmodules_rejected:")
    assert "169.254.169.254" in out["reason"]
    assert len(updates) == 1
    assert updates[0][0][1] == root_real
    assert all("--recursive" not in args for args, _ in updates)


def test_updates_nested_submodules_layer_by_layer(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    root_real = os.path.realpath(str(wt))
    _write_gitmodules(root_real, [
        ("a", {"path": "libs/a", "url": PUBLIC_URL}),
    ])
    child = os.path.join(root_real, "libs", "a")

    def _deliver(args):
        if args[1] == root_real:
            _write_gitmodules(child, [
                ("b", {"path": "deep/b", "url": PUBLIC_URL}),
            ])

    out, updates = _guard_update_calls(monkeypatch, wt, on_update=_deliver)
    assert out["ok"] is True
    assert [args[1] for args, _ in updates] == [root_real, child]
    assert all("--recursive" not in args for args, _ in updates)
    assert all(kwargs.get("harden") is True for _, kwargs in updates)


def test_rejects_gitmodules_nesting_beyond_depth_limit(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    root_real = os.path.realpath(str(wt))
    _write_gitmodules(root_real, [
        ("d1", {"path": "d1", "url": PUBLIC_URL}),
    ])

    def _deliver(args):
        rel = os.path.relpath(args[1], root_real)
        depth = 0 if rel == "." else len(rel.split(os.sep))
        if depth > submodule_guard._SUBMODULE_MAX_DEPTH:
            return
        nxt = depth + 1
        _write_gitmodules(os.path.join(args[1], f"d{nxt}"), [
            (f"d{nxt + 1}", {"path": f"d{nxt + 1}", "url": PUBLIC_URL}),
        ])

    out, updates = _guard_update_calls(monkeypatch, wt, on_update=_deliver)
    assert out["ok"] is False
    assert "nesting too deep" in out["reason"]
    assert len(updates) == submodule_guard._SUBMODULE_MAX_DEPTH + 1


def test_rejects_host_resolving_to_private_address(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    _write_gitmodules(str(wt), [
        ("a", {"path": "libs/a", "url": "https://sub.example.com/sub.git"}),
    ])

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.7", port))]

    monkeypatch.setattr(submodule_guard.socket, "getaddrinfo", _fake_getaddrinfo)
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is False
    assert "non-public" in out["reason"]
    assert updates == []


@pytest.mark.parametrize("url,fragment", [
    ("https://93.184.216.34:99999/sub.git?token=supersecret", "invalid port"),
    ("https://user:pass@93.184.216.34/sub.git?token=supersecret", "userinfo"),
])
def test_rejection_reason_omits_url_credentials(tmp_path, monkeypatch, url, fragment):
    wt = _wt(tmp_path)
    _write_gitmodules(str(wt), [("a", {"path": "libs/a", "url": url})])
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is False
    assert fragment in out["reason"]
    assert "supersecret" not in out["reason"]
    assert "user:pass" not in out["reason"]
    assert updates == []


def test_valid_gitmodules_runs_hardened_update(tmp_path, monkeypatch):
    wt = _wt(tmp_path)
    _write_gitmodules(str(wt), [
        ("a", {"path": "libs/a", "url": PUBLIC_URL}),
    ])
    out, updates = _guard_update_calls(monkeypatch, wt)
    assert out["ok"] is True
    assert len(updates) == 1
    assert updates[0][1].get("harden") is True


def _capture_run_git(monkeypatch):
    captured = {}

    class _R:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, env=None, **kw):
        captured["cmd"] = cmd
        captured["env"] = env
        return _R()

    monkeypatch.setattr(repogit.subprocess, "run", _fake_run)
    monkeypatch.setattr(
        repogit, "clone_url_for",
        lambda repo_key: "https://gitcode.com/owner/repo.git")
    return captured


def test_harden_scopes_credential_and_blocks_dangerous_git_config(monkeypatch):
    seen = _capture_run_git(monkeypatch)
    r = repogit._run_git(["fetch"], token="secret-token", repo_key="gitcode:owner/repo",
                         harden=True)
    assert r.returncode == 0
    env = seen["env"]
    count = int(env["GIT_CONFIG_COUNT"])
    pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
             for i in range(count)}
    scoped_key = "http.https://gitcode.com/.extraHeader"
    assert scoped_key in pairs
    assert pairs[scoped_key].startswith("Authorization: Basic ")
    assert not any(k.lower() == "http.extraheader" for k in pairs)
    assert pairs["protocol.allow"] == "never"
    assert pairs["protocol.https.allow"] == "always"
    assert pairs["protocol.file.allow"] == "never"
    assert pairs["protocol.ext.allow"] == "never"
    assert pairs["core.hooksPath"] == os.devnull
    assert pairs["core.fsmonitor"] == "false"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull


def test_harden_fails_closed_when_credential_scope_unknown(monkeypatch):
    called = []

    def _fake_run(*args, **kwargs):
        called.append(args)
        raise AssertionError("subprocess must not run without a credential scope")

    monkeypatch.setattr(repogit.subprocess, "run", _fake_run)
    r = repogit._run_git(["fetch"], token="secret-token", harden=True)
    assert r is None
    assert called == []
