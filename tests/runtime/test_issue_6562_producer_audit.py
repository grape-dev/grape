"""Issue #6562：env 可见性生产者 + 泄漏吊销审计（两条闭环的用例）。

对应评审意见：
- K4「门禁无生产者」：executor 把最近一次契约结论落盘，注册上报读它；
- K3「吊销不写审计」：leak_guard 命中并删除后必须写审计事件。
"""
from __future__ import annotations

import json
import os

import pytest


def test_persist_and_load_env_visibility(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _persist_env_visibility
    from src.domains.runtime.engine.client import load_env_visibility

    # 未落盘前读不到
    assert load_env_visibility() is None

    _persist_env_visibility(
        {"channel": "GRAPE_AUTH_FILE", "channel_ok": True, "ready": True, "verdict": "ok"},
        backend_name="dsh")

    data = load_env_visibility()
    assert data and data["verdict"] == "ok"
    assert data["backend"] == "dsh"
    assert data["channel"] == "GRAPE_AUTH_FILE"
    # 文件内容不含任何令牌明文
    raw = (tmp_path / "env_visibility" / "latest.json").read_text(encoding="utf-8")
    assert "tk_" not in raw


def test_latest_fallback_does_not_cross_backends(tmp_path, monkeypatch):
    """latest.json 是「最近一次任何 backend」的结论，不能挂到另一个引擎的 runtime 上。"""
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    d = tmp_path / "env_visibility"
    d.mkdir(parents=True)
    (d / "latest.json").write_text(
        json.dumps({"backend": "aishell-dsh", "verdict": "fail"}), encoding="utf-8")
    from src.domains.runtime.engine.client import load_env_visibility
    assert load_env_visibility("dsh") is None
    assert (load_env_visibility("aishell-dsh") or {}).get("verdict") == "fail"
    # 老产物没有 backend 字段 → 兼容口径，仍可回落
    (d / "latest.json").write_text(json.dumps({"verdict": "ok"}), encoding="utf-8")
    assert (load_env_visibility("dsh") or {}).get("verdict") == "ok"


def test_register_attaches_env_visibility(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    d = tmp_path / "env_visibility"
    d.mkdir(parents=True)
    (d / "latest.json").write_text(
        json.dumps({"verdict": "fail", "channel": "GRAPE_AUTH_FILE", "channel_ok": False}),
        encoding="utf-8")

    from src.domains.runtime.engine.client import load_env_visibility
    runtimes = [{"name": "dsh", "env_visibility": {"verdict": "ok"}}, {"name": "hermes"}]
    ev = load_env_visibility()
    for r in runtimes:
        if isinstance(r, dict):
            r.setdefault("env_visibility", ev)

    assert runtimes[0]["env_visibility"]["verdict"] == "ok"   # 已有值不覆盖
    assert runtimes[1]["env_visibility"]["verdict"] == "fail"


def test_no_credential_task_is_unknown_not_fail(tmp_path, monkeypatch):
    """Critical 回归：无凭据任务（chat/无会话）不得把 fail 落盘。"""
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _check_auth_env_contract
    from src.domains.runtime.engine.client import load_env_visibility

    st = _check_auth_env_contract({}, file_channel=False, label="t", backend_name="dsh")
    assert st["verdict"] == "unknown"
    assert load_env_visibility("dsh")["verdict"] == "unknown"


def test_file_channel_fail_needs_streak(tmp_path, monkeypatch):
    """单次失败降级 unknown；同 backend 连续 3 次才上报 fail（避免整机隔离 24h）。"""
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _check_auth_env_contract

    # 凭据已签发（父 env 有 token）但文件没落成 → 才是 fail 证据
    env = {"GRAPE_SESSION_TOKEN": "tk_issued"}
    v = [_check_auth_env_contract(env, file_channel=True, label="t",
                                  backend_name="dsh")["verdict"] for _ in range(3)]
    assert v[0] == "unknown" and v[1] == "unknown" and v[2] == "fail"


def test_file_channel_without_credential_is_unknown(tmp_path, monkeypatch):
    """无凭据任务即便走 file 通道也不得累积 fail（否则 3 个无凭据任务隔离整机 24h）。"""
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _check_auth_env_contract
    from src.domains.runtime.engine.client import load_env_visibility

    for _ in range(5):
        assert _check_auth_env_contract({}, file_channel=True, backend_name="dsh")["verdict"] == "unknown"
    assert load_env_visibility("dsh")["verdict"] == "unknown"


def test_unknown_verdict_does_not_warn(tmp_path, monkeypatch, caplog):
    """无凭据任务是常态（chat/静态分析），unknown 只记 debug，不许刷 WARNING。"""
    import logging
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _check_auth_env_contract

    with caplog.at_level(logging.WARNING):
        _check_auth_env_contract({}, file_channel=True, backend_name="dsh")
    assert not [r for r in caplog.records if "auth env contract not ok" in r.getMessage()]


def test_scan_task_output_uses_shared_entry(monkeypatch):
    """终态产出扫描入口：命中即吊销并计数（complete / self-complete 共用）。"""
    from src.kernel.auth_sdk import leak_guard
    from src.kernel.ports import tokens as ports_tokens

    token = "tk_" + "b" * 40
    hits: list[str] = []
    monkeypatch.setattr(ports_tokens, "session_token_by_sha",
                        lambda sha, kind="session": (1, "k1"), raising=False)
    monkeypatch.setattr(ports_tokens, "session_token_delete_by_sha",
                        lambda sha: hits.append(sha) or 1, raising=False)
    monkeypatch.setattr(ports_tokens, "session_token_audit_append",
                        lambda *a, **kw: None, raising=False)

    out = leak_guard.scan_task_output("结论：" + token, session_key="k1", source="task completion")

    assert out["hits"] == 1 and out["revoked"] == 1 and hits


def test_backends_do_not_clobber_each_other(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPE_WORKER_CONFIG_DIR", str(tmp_path))
    from src.domains.runtime.agents.executor import _check_auth_env_contract
    from src.domains.runtime.engine.client import load_env_visibility

    env_ok = {"GRAPE_SESSION_TOKEN": "tk_x", "GRAPE_AUTH_READY": "1"}
    _check_auth_env_contract(env_ok, file_channel=False, backend_name="opencode")
    _check_auth_env_contract({}, file_channel=True, backend_name="aishell-dsh")

    assert load_env_visibility("opencode")["verdict"] == "ok"
    assert load_env_visibility("aishell-dsh")["verdict"] != "ok"


def test_leak_revoke_writes_audit(monkeypatch):
    from src.kernel.auth_sdk import leak_guard
    from src.kernel.ports import tokens as ports_tokens

    token = "tk_" + "a" * 40
    audited: list[tuple] = []
    monkeypatch.setattr(ports_tokens, "session_token_by_sha",
                        lambda sha, kind="session": (1, "sess-key"), raising=False)
    monkeypatch.setattr(ports_tokens, "session_token_delete_by_sha",
                        lambda sha: 1, raising=False)
    monkeypatch.setattr(ports_tokens, "session_token_audit_append",
                        lambda ev, key, **kw: audited.append((ev, key, kw)), raising=False)

    res = leak_guard.scan_and_revoke(f"output: {token}", session_key="sess-key")

    assert res["revoked"] == 1
    assert len(audited) == 1
    ev, key, kw = audited[0]
    assert ev == "leak" and key == "sess-key"
    assert kw.get("token_sha_prefix") and token not in json.dumps(kw)
    assert "tk_***" not in kw.get("detail", "")  # detail 已脱敏成 sha 前缀，不含明文
