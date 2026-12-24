"""Portable placeholders for the sandbox-provider-report write path on single-DB SQLite."""
from __future__ import annotations

import contextlib
import sqlite3

from src.domains.mgmt import public as mgmt_public
from src.kernel import db_registry


def test_provider_report_helpers_execute_on_sqlite(monkeypatch):
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE grape_t_sandbox_provider_config ("
        " id TEXT PRIMARY KEY, platform TEXT, endpoint TEXT, api_key_enc TEXT,"
        " extra_config TEXT, enabled INTEGER, max_sandboxes INTEGER,"
        " updated_by TEXT, runtime_credential_id INTEGER);"
        " CREATE TABLE grape_t_sandbox_templates ("
        " id TEXT PRIMARY KEY, name TEXT, provider_id TEXT, template_id TEXT,"
        " alias TEXT, description TEXT, enabled INTEGER, review_status TEXT,"
        " source_status TEXT, template_uid TEXT, created_by TEXT,"
        " created_at TEXT, updated_at TEXT);")

    @contextlib.contextmanager
    def fake_cursor(domain):
        assert domain == "mgmt"
        cur = con.cursor()
        try:
            yield cur
        finally:
            con.commit()
            cur.close()

    monkeypatch.setattr(db_registry, "cursor", fake_cursor)
    try:
        assert mgmt_public.insert_sandbox_provider(
            "pid-1", "cubesandbox", "https://cube.example", "enc", "{}",
            1, 10, "tester", 7) == 1
        assert mgmt_public.sandbox_provider_endpoint("pid-1") == "https://cube.example"
        assert mgmt_public.update_sandbox_provider(
            "pid-1", "https://cube2.example", "enc2", "{}", "tester") == 1
        assert mgmt_public.sandbox_provider_endpoint("pid-1") == "https://cube2.example"
        assert mgmt_public.sandbox_template_id("pid-1", "tpl-1") == ""
        assert mgmt_public.insert_sandbox_template(
            "tpl-id-1", "tpl-1", "pid-1", "tpl-1", "", "", 1, "tester",
            "2026-01-01 00:00:00") == 1
        assert mgmt_public.sandbox_template_id("pid-1", "tpl-1") == "tpl-id-1"
    finally:
        con.close()
