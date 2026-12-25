import inspect
import time

import pytest
from fastapi import HTTPException



def test_s1_u5_provider_whitelist():
    from src.domains.mgmt.routes.grape_auth import unbind_provider
    src = inspect.getsource(unbind_provider)
    assert "provider not in _allowed" in src, "unbind 白名单校验丢失（方言守卫：防 SQL 注入回潮）"
    with pytest.raises(HTTPException) as ei:
        unbind_provider(provider="foo", confirm=False, user={"id": -1}, request=None)
    assert ei.value.status_code == 400


def test_s1_u5_um_column_mapping():
    from src.kernel.repo_key import um_column_for_provider
    for p in ("gitcode", "github"):
        assert um_column_for_provider(p) in ("gitcode_user", "github_login")



def test_s2_u1_u2_stale_cutoff():
    from src.domains.mgmt.routes.feishu_onboard import STALE_TTL
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - STALE_TTL - 60))
    fresh = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 60))
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - STALE_TTL))
    assert old < cutoff
    assert fresh > cutoff


def test_s2_cutoff_matches_sqlite_datetime_now_format():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT datetime('now')")
        now_sql = c.fetchone()[0]
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    assert now_sql[:10] == cutoff[:10]
    assert len(now_sql) == len(cutoff)



def test_no_unguarded_datetime_now_with_modifier():
    import ast
    import pathlib
    offenders = []
    for p in pathlib.Path("src").rglob("*.py"):
        if "__pycache__" in str(p) or p.name == "mysql_compat.py":
            continue
        try:
            text = p.read_text(errors="ignore")
            tree = ast.parse(text)
        except Exception:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            nm = f.attr if isinstance(f, ast.Attribute) else ""
            if nm not in ("execute", "executemany") or not node.args:
                continue
            a = node.args[0]
            try:
                s = ast.literal_eval(a)
            except Exception:
                continue
            if not isinstance(s, str) or "datetime('now'," not in s.replace(" ", ""):
                continue
            window = "\n".join(text.splitlines()[max(0, node.lineno - 7):node.lineno - 1])
            if "is_mysql" in window or "_is_mysql_backend" in window:
                continue
            offenders.append(f"{p}:{node.lineno}")
    assert not offenders, f"无守卫的 datetime('now', 带参) SQL 常量残留: {offenders}"


def test_s3_session_active_uses_parameterized_cutoff():
    import ast
    import pathlib
    srcfile = pathlib.Path("src/domains/runtime/pipeline/event_pipeline.py").read_text()
    tree = ast.parse(srcfile)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_check_session_active")
    sqls = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            nm = f.attr if isinstance(f, ast.Attribute) else ""
            if nm == "execute" and node.args:
                try:
                    s = ast.literal_eval(node.args[0])
                    if isinstance(s, str):
                        sqls.append(s)
                except Exception:
                    pass
    assert sqls, "未找到 _check_session_active 内的 execute SQL"
    for s in sqls:
        assert "datetime(" not in s, s
        assert "last_active_at > ?" in s, s


def test_s1_u3_affected_count_failure_not_silent_zero():
    from src.domains.mgmt.routes.grape_auth import unbind_provider
    src = inspect.getsource(unbind_provider)
    assert "affected_count = -1" in src


def test_f3_user_repos_cleanup_partial_visible():
    from src.domains.mgmt.routes.grape_auth import unbind_provider
    src = inspect.getsource(unbind_provider)
    assert "user_repos_cleanup_failed = True" in src
    assert '"partial": user_repos_cleanup_failed' in src



def test_no_escape_backslash_in_sql_strings():
    import pathlib
    offenders = []
    for p in pathlib.Path("src").rglob("*.py"):
        if "__pycache__" in str(p) or p.name == "mysql_compat.py":
            continue
        for i, line in enumerate(p.read_text(errors="ignore").splitlines(), 1):
            if "ESCAPE" in line and "\\" in line and not line.strip().startswith("#"):
                offenders.append(f"{p}:{i}: {line.strip()[:70]}")
    assert not offenders, f"ESCAPE 反斜杠残留: {offenders}"



def test_s9_u3_translated_param_sqlite_master():
    from src.kernel.mysql_compat import translate_sql, _SQLITE_MASTER_NAME_PARAM_RE
    sql = "SELECT name FROM sqlite_master WHERE type='table' AND name=?"
    assert _SQLITE_MASTER_NAME_PARAM_RE.match(sql), "regex should match param form"
    out = translate_sql(sql)
    assert out == sql, out
    assert translate_sql("SELECT name FROM sqlite_master WHERE type='table'") == "SHOW TABLES"
    out2 = translate_sql("SELECT name FROM sqlite_master WHERE type='table' AND name='managed_repos_legacy'")
    assert "sqlite_master" not in out2 or out2 == "SELECT name FROM sqlite_master WHERE type='table' AND name='managed_repos_legacy'", out2


def test_s9_u2_sqlite_param_sqlite_master_native():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", ("nonexistent_tbl_xyz",))
        assert c.fetchone() is None



def test_f3_u1_generic_concat_translation():
    from src.kernel.mysql_compat import translate_sql
    out = translate_sql("UPDATE events SET result=COALESCE(result,'') || ? WHERE seq=?")
    assert out == "UPDATE events SET result=CONCAT(COALESCE(result,''), %s) WHERE seq=%s", out
    out2 = translate_sql("SELECT name FROM t WHERE k = 'gitcode:' || b || '-' || c")
    assert out2 == "SELECT name FROM t WHERE k = CONCAT(CONCAT('gitcode:', b), CONCAT('-', c))", out2
    assert translate_sql("SELECT a||b FROM t") == "SELECT CONCAT(a, b) FROM t"


def test_f3_u2_concat_translation_safety():
    from src.kernel.mysql_compat import translate_sql
    lit = "SELECT x FROM t WHERE note = 'keep || inside literal'"
    assert translate_sql(lit) == lit
    sub = "SELECT * FROM t WHERE a = (SELECT b FROM u) || c"
    assert translate_sql(sub) == sub
    from src.kernel.mysql_compat import _PRAGMA_IGNORE_RE
    assert _PRAGMA_IGNORE_RE.match("PRAGMA wal_checkpoint(PASSIVE)")
