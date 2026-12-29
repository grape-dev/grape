import contextlib

from src.domains.runtime import public as runtime_public


class _FakeCursor:
    def __init__(self):
        self.sql = ""
        self.params = ()

    def execute(self, sql, params=()):
        self.sql = sql
        self.params = params

    def fetchall(self):
        return [
            ("all", 2, "issue_created", "issue", "t2", "s2", "running", "2026-12-29 00:00:00"),
            ("type", 2, "issue_created", "issue", "t2", "s2", "running", "2026-12-29 00:00:00"),
        ]


def test_dashboard_recent_events_any_avoids_star_after_alias(monkeypatch):
    fake = _FakeCursor()

    @contextlib.contextmanager
    def _cursor():
        yield fake

    monkeypatch.setattr(runtime_public, "_any_cursor", _cursor)
    out = runtime_public.dashboard_recent_events_any(
        ["gitcode:o/r"], ["issue"], per_type_limit=2, overall_limit=5)
    assert "'all' AS k, *" not in fake.sql
    assert "'type' AS k, *" not in fake.sql
    assert len(out["overall"]) == 1
    assert out["overall"][0][0] == 2
    assert len(out["by_type"]) == 1