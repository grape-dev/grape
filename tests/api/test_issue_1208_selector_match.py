import sqlite3

import pytest

from src.domains.runtime.engine.engine_select import _selector_match



class TestSelectorMatch:
    def test_empty_selector_always_true(self):
        assert _selector_match(None, set()) is True
        assert _selector_match({}, {"engine:opencode"}) is True
        assert _selector_match({"tags": []}, set()) is True

    def test_single_dimension_single_value_hit(self):
        sel = {"tags": ["scope:repo"]}
        assert _selector_match(sel, {"scope:repo", "engine:opencode"}) is True

    def test_single_dimension_single_value_miss(self):
        sel = {"tags": ["scope:repo"]}
        assert _selector_match(sel, {"scope:global"}) is False

    def test_intra_group_or(self):
        sel = {"tags": ["scope:repo", "scope:global"]}
        assert _selector_match(sel, {"scope:global"}) is True
        assert _selector_match(sel, {"scope:repo"}) is True
        assert _selector_match(sel, {"scope:user"}) is False

    def test_inter_group_and(self):
        sel = {"tags": ["scope:repo", "scene:default"]}
        assert _selector_match(sel, {"scope:repo", "scene:default", "engine:hermes"}) is True
        assert _selector_match(sel, {"scope:repo", "scene:cloud-native"}) is False
        assert _selector_match(sel, {"scope:user", "scene:default"}) is False

    def test_ungrouped_dimension_not_constrained(self):
        sel = {"tags": ["engine:opencode"]}
        assert _selector_match(sel, {"engine:opencode"}) is True
        assert _selector_match(sel, {"engine:opencode", "scope:user", "scene:iac"}) is True
        assert _selector_match(sel, set()) is False

    def test_unknown_prefix_groups_normally(self):
        sel = {"tags": ["label:gpu"]}
        assert _selector_match(sel, {"label:gpu"}) is True
        assert _selector_match(sel, {"scope:repo"}) is False

    def test_case_normalized(self):
        sel = {"tags": ["scope:repo"]}
        assert _selector_match(sel, {"Scope:Repo"}) is True

    def test_malformed_tags_tolerated(self):
        sel = {"tags": ["all"]}
        assert _selector_match(sel, {"all"}) is True
        assert _selector_match(sel, {"scope:repo"}) is False

    def test_selector_tags_not_list_tolerated(self):
        assert _selector_match({"tags": "scope:repo"}, {"scope:repo"}) is True



def _mk_conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "mig.db"))
    c.executescript("""
    CREATE TABLE agent_tasks (
        id TEXT PRIMARY KEY,
        pool_engine_ids TEXT DEFAULT '',
        pool_engine_uids TEXT DEFAULT '',
        status TEXT DEFAULT 'queued'
    );
    """)
    return c


class TestPoolSelectorMigration:
    def test_column_added_sqlite(self, tmp_path):
        from src.api.db_setup import _migration_1208_add_pool_selector
        c = _mk_conn(tmp_path)
        _migration_1208_add_pool_selector(conn=c)
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_tasks)").fetchall()]
        assert "pool_selector" in cols

    def test_idempotent_rerun(self, tmp_path):
        from src.api.db_setup import _migration_1208_add_pool_selector
        c = _mk_conn(tmp_path)
        _migration_1208_add_pool_selector(conn=c)
        _migration_1208_add_pool_selector(conn=c)
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_tasks)").fetchall()]
        assert cols.count("pool_selector") == 1

    def test_nullable_no_default(self, tmp_path):
        from src.api.db_setup import _migration_1208_add_pool_selector
        c = _mk_conn(tmp_path)
        _migration_1208_add_pool_selector(conn=c)
        col = [r for r in c.execute("PRAGMA table_info(agent_tasks)").fetchall() if r[1] == "pool_selector"][0]
        notnull, dflt = col[3], col[4]
        assert not notnull
        assert dflt is None

    def test_missing_table_tolerated(self, tmp_path):
        from src.api.db_setup import _migration_1208_add_pool_selector
        c = sqlite3.connect(str(tmp_path / "empty.db"))
        _migration_1208_add_pool_selector(conn=c)
