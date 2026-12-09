"""Issue #5993 C 档：check-secrets.py 扩 SQL token/secret 明文（默认告警）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check-secrets.py"
spec = importlib.util.spec_from_file_location("check_secrets_sql", _SCRIPT)
gate = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(gate)


def test_insert_token_literal_is_detected():
    sql = "INSERT INTO cfg (name, api_secret) VALUES ('x', 'plaintextsecret');"
    hits = gate.scan_sql_secret_literals(sql)
    assert hits and "SQL token/secret" in hits[0][1]


def test_update_token_literal_is_detected():
    sql = "UPDATE cfg SET token = 'plaintext' WHERE id = 1;"
    assert gate.scan_sql_secret_literals(sql)


def test_parameter_placeholders_are_allowed():
    assert gate.scan_sql_secret_literals("UPDATE cfg SET token = %s WHERE id=1;") == []
    assert gate.scan_sql_secret_literals(
        "INSERT INTO cfg (token) VALUES (%s);") == []


def test_insert_placeholder_before_secret_literal_still_detected():
    sql = "INSERT INTO cfg (name, token) VALUES (%s, 'real-secret-value');"
    hits = gate.scan_sql_secret_literals(sql)
    assert hits and "SQL token/secret" in hits[0][1]


def test_insert_literal_after_secret_placeholder_is_not_flagged():
    sql = "INSERT INTO cfg (token, name) VALUES (%s, 'hello');"
    assert gate.scan_sql_secret_literals(sql) == []


def test_non_secret_columns_are_not_flagged():
    sql = "INSERT INTO cfg (name, note) VALUES ('plaintext', 'hello');"
    assert gate.scan_sql_secret_literals(sql) == []


def test_main_warns_by_default_and_enforces_on_flag(monkeypatch, tmp_path, capsys):
    target = tmp_path / "a.py"
    target.write_text("UPDATE cfg SET token = 'plaintext' WHERE id=1;\n", encoding="utf-8")
    monkeypatch.setattr(gate, "tracked_files", lambda: [str(target)])
    assert gate.main([]) == 0
    assert "WARN" in capsys.readouterr().out
    assert gate.main(["--enforce-sql-secrets"]) == 1
