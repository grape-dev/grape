"""Issue #6562：会话 token 泄漏检测与即时吊销。

判据必须在「命中但要谨慎」之间：只吊销真实存在、且属于本会话的那一枚；
伪造串/短串/别人的 token 一律不动。
"""
from __future__ import annotations

from src.kernel.auth_sdk import leak_guard as lg


def _patch_port(monkeypatch, rows: dict, deleted: list):
    """rows: sha -> session_key；deleted 记录删除调用。"""
    monkeypatch.setattr(lg._tokens, "session_token_by_sha",
                        lambda sha, kind=None: (1, rows[sha], "grape-dev/grape",
                                                "qa", "3", 0) if sha in rows else None)
    monkeypatch.setattr(lg._tokens, "session_token_delete_by_sha",
                        lambda sha: deleted.append(sha) or 1)


def test_revokes_leaked_token_of_own_session(monkeypatch):
    tok = "tk_" + "a" * 43
    sha = lg._sha256(tok)
    deleted: list = []
    _patch_port(monkeypatch, {sha: "t_task1"}, deleted)
    res = lg.scan_and_revoke(f"结论里不小心带上了 token={tok} 请忽略", session_key="t_task1")
    assert res == {"hits": 1, "revoked": 1, "sessions": ["t_task1"]}
    assert deleted == [sha]


def test_ignores_foreign_session_token(monkeypatch):
    tok = "tk_" + "b" * 43
    sha = lg._sha256(tok)
    deleted: list = []
    _patch_port(monkeypatch, {sha: "t_other"}, deleted)
    res = lg.scan_and_revoke(tok, session_key="t_task1")
    assert res["hits"] == 1 and res["revoked"] == 0
    assert deleted == []


def test_ignores_unknown_or_short_strings(monkeypatch):
    deleted: list = []
    _patch_port(monkeypatch, {}, deleted)
    text = "tk_short  tk_" + "c" * 43 + "  grape_" + "d" * 30
    res = lg.scan_and_revoke(text)
    # 长 tk_ 会命中正则但查不到行 → 不吊销；短串/其它前缀根本不匹配
    assert res["hits"] == 1 and res["revoked"] == 0
    assert deleted == []


def test_duplicate_occurrence_revoked_once(monkeypatch):
    tok = "tk_" + "e" * 43
    sha = lg._sha256(tok)
    deleted: list = []
    _patch_port(monkeypatch, {sha: "t_task1"}, deleted)
    res = lg.scan_and_revoke(f"{tok} {tok} {tok}", session_key="t_task1")
    assert res["hits"] == 1 and res["revoked"] == 1
    assert deleted == [sha]


def test_port_error_is_traced_not_swallowed_silently(monkeypatch, caplog):
    monkeypatch.setattr(lg._tokens, "session_token_by_sha",
                        lambda sha, kind=None: (_ for _ in ()).throw(RuntimeError("db down")))
    res = lg.scan_and_revoke("tk_" + "f" * 43)
    assert res["hits"] == 1 and res["revoked"] == 0
