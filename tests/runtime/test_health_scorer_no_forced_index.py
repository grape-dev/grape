from src.domains.runtime.engine import health_scorer


def test_query_snapshot_page_sql_has_no_force_index(monkeypatch):
    captured = {}

    class _Cur:
        def execute(self, sql, params):
            captured["sql"] = sql

        def fetchall(self):
            return []

    class _Db:
        def cursor(self):
            return _Cur()

    monkeypatch.setattr(health_scorer, "_db", lambda: _Db())
    health_scorer._query_snapshot_page(
        ["status", "completed_at", "exit_code"], 1,
        "2026-12-23T00:00:00", "completed", None, False)
    sql = captured["sql"]
    assert "FORCE INDEX" not in sql
    assert "WHERE status=? AND runtime_id=? AND created_at >= ?" in sql
    assert "ORDER BY completed_at DESC, id DESC LIMIT ?" in sql
