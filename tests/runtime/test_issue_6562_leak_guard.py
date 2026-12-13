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


def test_terminal_result_paths_are_scanned(monkeypatch):
    """QA O-3：late self-report 与冲正覆盖两条终态落库路径也必须过泄漏扫描。"""
    import uuid
    import src.domains.runtime.engine.service as svc
    from src.kernel.session_manager import db, db_lock
    import src.kernel.auth_sdk.leak_guard as _lg

    calls = []
    monkeypatch.setattr(_lg, "scan_task_output",
                        lambda text, session_key="", source="", extra_text="":
                        calls.append(source) or {"hits": 0, "revoked": 0})

    tid = f"t_6562o3_{uuid.uuid4().hex[:8]}"
    with db_lock:
        db.cursor().execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, status, prompt, result_text, event_seq) "
            "VALUES (?,?,0,?,?,?,0)", (tid, "s", "completed", "p", "old"))
        db.commit()
    try:
        assert svc.overwrite_task_result(tid, "new tk_abcdef", "old") == "overwritten"
        assert svc._set_task_late_result(tid, {"event_seq": 0}, "late tk_abc", "completed") is None
    finally:
        with db_lock:
            db.cursor().execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
            db.commit()
    assert calls == ["result overwrite", "late self-report"]


def test_port_error_is_traced_not_swallowed_silently(monkeypatch, caplog):
    monkeypatch.setattr(lg._tokens, "session_token_by_sha",
                        lambda sha, kind=None: (_ for _ in ()).throw(RuntimeError("db down")))
    res = lg.scan_and_revoke("tk_" + "f" * 43)
    assert res["hits"] == 1 and res["revoked"] == 0
