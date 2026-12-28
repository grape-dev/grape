import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest
from unittest.mock import patch

from src.domains.insight.observability.redact_issue_body import redact_issue_text



def test_r1_ip_with_port_redacted():
    s = "Connection refused to 192.168.1.10:38080, retry"
    out = redact_issue_text(s)
    assert "192.168.1.10" not in out
    assert "38080" not in out
    assert "<redacted>" in out


def test_r1_public_ip_redacted_too():
    s = "probe http://203.0.113.5:8080/health failed"
    out = redact_issue_text(s)
    assert "203.0.113.5" not in out
    assert "<redacted>" in out



def test_r2_unix_abs_path_redacted():
    s = "File not found: /root/configs/server-config.json"
    out = redact_issue_text(s)
    assert "/root/configs" not in out
    assert "<redacted>" in out


def test_r2_windows_abs_path_redacted():
    s = "Open failed: C:\\Users\\admin\\secrets\\key.pem"
    out = redact_issue_text(s)
    assert "C:\\Users" not in out
    assert "<redacted>" in out



def test_r3_password_kv_redacted():
    s = "login failed password=abc123 for admin"
    out = redact_issue_text(s)
    assert "abc123" not in out
    assert "password=" in out or "=***" in out or "<redacted>" in out


def test_r3_url_userpass_redacted():
    s = "clone https://u:pw@gitcode.com/owner/repo.git failed"
    out = redact_issue_text(s)
    assert "u:pw@" not in out
    assert "pw@" not in out


def test_r3_token_prefix_redacted():
    s = "bad token grape_AbC123xYz when calling api"
    out = redact_issue_text(s)
    assert "grape_AbC123xYz" not in out



def test_r4_idempotent():
    s = "conn 192.168.1.10:8080, path /root/x, pass=abc"
    once = redact_issue_text(s)
    twice = redact_issue_text(once)
    assert twice == once



def test_r5_plain_text_unchanged():
    s = "需求方案已完成，开始编码；commit message 为修复文案。"
    assert redact_issue_text(s) == s


def test_r5_length_truncation_kept():
    s = "x" * 3000
    out = redact_issue_text(s, max_len=2000)
    assert len(out) == 2000



def test_r6_build_issue_body_redacts_summary():
    from src.api.feedback_issue_converter import _build_issue_body
    row = {
        "id": 1, "repo_key": "gitcode:org/repo", "task_id": "t_x", "agent_type": "vod",
        "skill_name": "s", "skill_scope": "official", "event_seq": 9, "issue_number": "1",
        "description": "desc",
        "fail_summary": "FAIL conn 192.168.2.3:9999 err",
    }
    body = _build_issue_body(row)
    assert "192.168.2.3" not in body
    assert "9999" not in body
    assert "<redacted>" in body


def test_r6_build_issue_body_redacts_description():
    from src.api.feedback_issue_converter import _build_issue_body
    row = {
        "id": 2, "repo_key": "gitcode:org/repo", "task_id": "t_y", "agent_type": "coding",
        "skill_name": "s", "skill_scope": "official", "event_seq": 10, "issue_number": "2",
        "description": "该环境 /root/deploy/.env 读取失败",
        "fail_summary": "",
    }
    body = _build_issue_body(row)
    assert "/root/deploy" not in body
    assert "<redacted>" in body



def test_r7_submit_pre_redacts_fail_summary(monkeypatch):
    import sqlite3
    import threading
    from src.domains.mgmt.routes import feedback as fb_mod

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    lock = threading.RLock()
    with lock:
        conn.execute(
            """CREATE TABLE user_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id, username, category, title, description, page_url,
                repo_key, attachment_url, attachment_name, status,
                event_seq, task_id, issue_id, issue_number, agent_type,
                engine_info, fail_summary, source, skill_id, skill_name, skill_scope,
                feedback_kind, issue_url, client_channel, plugin_version, client_os,
                app_id, origin
            )""")
        conn.commit()
    monkeypatch.setattr(fb_mod, "db", conn)
    monkeypatch.setattr(fb_mod, "db_lock", lock)

    class _Ctx:
        def get(self, k, d=None):
            m = {
                "repo_key": "gitcode:org/repo",
                "event_seq": 11,
                "issue_id": None, "issue_number": "3",
                "agent_type": "vod",
                "task": {"task_id": "t_z"},
                "skill": {"skill_id": 1, "skill_name": "s", "skill_scope": "official"},
                "fail_summary": "conn 10.0.0.2:443 failed",
                "engine": None,
            }
            return m.get(k, d)

    class _User:
        auth_type = "jwt"
        def get(self, k, d=None):
            return {}.get(k, d)

    class _Body:
        event_seq = 11
        repo_key = ""
        category = "bug"
        title = "t"
        description = "d"
        page_url = ""
        attachment_url = ""
        attachment_name = ""
        feedback_kind = ""

    from src.domains.mgmt.routes.feedback import submit_feedback

    from unittest.mock import patch
    with patch.object(fb_mod, "_collect_feedback_context", return_value=_Ctx()):
        submit_feedback(_Body(), _User())

    with lock:
        row = conn.execute("SELECT fail_summary FROM user_feedback WHERE event_seq=11").fetchone()
    assert row is not None, "row should be inserted"
    stored = row[0]
    assert "10.0.0.2" not in stored
    assert "<redacted>" in stored



def test_r8_version_number_not_redacted():
    s = "pkg version 1.2.3; issue #42; rate 0.5"
    out = redact_issue_text(s)
    assert "1.2.3" in out
    assert "#42" in out


def test_r8_cjk_not_redacted():
    s = "需求：支持中文标题与描述；修复反馈闭环。"
    assert redact_issue_text(s) == s



def test_empty_input():
    assert redact_issue_text("") == ""
    assert redact_issue_text(None) == ""


def test_voice_sensitive_forms_redacted_and_idempotent():
    sample = (
        "mail alice@example.com tel 13800138000 id 11010519491231002X "
        "card 6222020200001234567 Bearer abcdef1234567890 "
        "ghp_AbCdEf1234567890 sk-1234567890abcdef glpat-abcdef123456 "
        "grape_abcdef123456 tk_abcdef123456 "
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U "
        "password=hunter2 clone https://u:pw@gitcode.com/o/r.git "
        "path /root/deploy/.env ip 203.0.113.100"
    )
    out = redact_issue_text(sample)
    for secret in (
        "alice@example.com", "13800138000", "11010519491231002X",
        "6222020200001234567", "abcdef1234567890", "AbCdEf1234567890",
        "1234567890abcdef", "abcdef123456", "eyJhbGciOiJIUzI1NiJ9",
        "dozjgNryP4J3jVmNHl0w5N", "hunter2", "u:pw@",
        "/root/deploy", "203.0.113.100",
    ):
        assert secret not in out, secret
    assert "[REDACTED]" in out
    assert redact_issue_text(out) == out


def test_existing_placeholders_preserved_and_no_max_len():
    once = redact_issue_text("[REDACTED] <redacted> keep")
    assert once == "[REDACTED] <redacted> keep"
    assert redact_issue_text(once) == once
    long_text = "x" * 3000
    assert len(redact_issue_text(long_text, None)) == 3000