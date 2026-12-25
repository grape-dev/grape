import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from scripts.release_pack import _sql_escape_str


class TestSqlEscapeStr:
    def test_plain_value_unchanged(self):
        assert _sql_escape_str("plugin") == "plugin"

    def test_single_quote_escaped(self):
        assert _sql_escape_str("it's plugin") == "it\\'s plugin"

    def test_backslash_escaped(self):
        assert _sql_escape_str("a\\b") == "a\\\\b"

    def test_combined(self):
        assert _sql_escape_str("va'lue\\x'") == "va\\'lue\\\\x\\'"

    def test_non_str_coerced(self):
        assert _sql_escape_str(123) == "123"

    def test_meta_seed_line_well_formed(self):
        _mk = "execution_mode"
        _mv_escaped = _sql_escape_str("aut'o")
        line = f"INSERT INTO `meta` (`key`, `value`) VALUES ('{_mk}', '{_mv_escaped}');"
        assert line == "INSERT INTO `meta` (`key`, `value`) VALUES ('execution_mode', 'aut\\'o');"
        body = line.split("VALUES", 1)[1]
        unescaped = body.replace("\\'", "").replace("\\\\", "\\")
        assert unescaped.count("'") == 4
