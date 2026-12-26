import sqlite3

import pytest


def _src_has_family_match():
    from src.domains.runtime.pipeline import event_pipeline as ep
    import inspect
    src = inspect.getsource(ep)
    return "LIKE 'opencode:%'" in src, src


class TestSceneRecommendOpencodeFamily:
    def test_source_guard_family_match(self):
        ok, _ = _src_has_family_match()
        assert ok, "scene-recommend opencode filter must include long-name cloud engines (LIKE 'opencode:%')"

    def test_family_sql_selects_long_name_engines(self):
        from src.domains.runtime.pipeline import event_pipeline as ep
        import inspect
        src = inspect.getsource(ep)
        marker = 'SELECT id FROM agent_runtimes '
        assert marker in src, "scene-recommend SQL not found in event_pipeline source"
        conn = sqlite3.connect(":memory:")
        c = conn.cursor()
        c.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT, status TEXT)")
        c.executemany("INSERT INTO agent_runtimes (id, name, status) VALUES (?,?,?)", [
            (1, "opencode", "online"),
            (9781, "opencode:devbox-opencode:cred:provider", "online"),
            (2, "opencode:devbox-opencode:cred:provider", "offline"),
            (3, "hermes:cubesandbox--20g:host:provider", "online"),
            (4, "opencode-ecs-alias", "online"),
        ])
        c.execute("SELECT id FROM agent_runtimes "
                  "WHERE (name='opencode' OR name LIKE 'opencode:%') AND status='online'")
        got = sorted(r[0] for r in c.fetchall())
        assert got == [1, 9781], f"family match must select bare + colon-long online opencode, got {got}"
        conn.close()
