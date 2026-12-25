import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

_SRC = Path(__file__).resolve().parent.parent.parent / "src"


def _read(rel: str) -> str:
    return (_SRC / rel).read_text(encoding="utf-8")


def test_s100_engine_select_dynamic_placeholders():
    src = _read("domains/runtime/engine/engine_select.py")
    assert '"rc.owner_id=? OR rc.owner_id=? OR rc.owner_id=?"' not in src, \
        "owner_id OR 占位符必须由候选集派生"
    assert "repo_key_in_params(repo)" in src, \
        "占位符/参数必须走 repo_key_in_params 原子产物（同源构造，arity 由构造保证）"
    assert 'repo_key_candidates(repo)' not in src, \
        "engine_select 不得直接调用 repo_key_candidates（绕过原子产物=两次调用漂移风险）"


def test_s100_dashboard_no_fixed_in_clauses():
    src = _read("domains/insight/routes/dashboard.py")
    start = src.index("def get_dashboard")
    _nxt = src.find("\ndef ", start + 10)
    end = _nxt if _nxt != -1 else len(src)
    fn = src[start:end]
    assert "IN (?,?)" not in fn, "get_dashboard 不得残留硬编码 IN (?,?)"
    assert "_repo_keys[0]" not in fn and "_repo_keys[1]" not in fn, \
        "参数不得按位置解包（占位符数动态化后即错位）"
    n_in = len(re.findall(r"IN \(\" \+ _rk_placeholders", fn))
    n_ph = fn.count("_rk_placeholders")
    assert n_in >= 9, f"动态占位符接线站点数异常: {n_in}"
    assert n_ph == n_in + 1, f"_rk_placeholders 定义(1) + 接线({n_in}) 应与出现次数({n_ph})一致"


def test_s100_skills_strict_ge_two():
    src = _read("domains/mgmt/routes/skills.py")
    assert "len(rows) == 2" not in src, "歧义守卫必须 >= 2（≥3 平台同名仓不得绕过 strict）"
    assert "len(rows) >= 2" in src
    assert "同时存在于 gitcode 与 github" not in src, "报错文案必须动态列出命中平台"


def test_s100_engine_select_live_bindings():
    from src.kernel.repo_key import repo_key_candidates
    cands = tuple(repo_key_candidates("owner/repo"))
    assert len(cands) == 5
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE agent_runtimes (id INTEGER PRIMARY KEY, name TEXT, status TEXT, "
                 "healthy INTEGER, installed INTEGER, credential_id INTEGER, last_seen_at TEXT, "
                 "alias TEXT DEFAULT '', scene_tags TEXT DEFAULT '', org_id INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE runtime_credentials (id INTEGER PRIMARY KEY, scope TEXT, status TEXT, "
                 "owner_id TEXT, device_name TEXT DEFAULT '', owner_name TEXT DEFAULT '')")
    conn.execute("CREATE TABLE engine_capabilities (runtime_id INTEGER, tag TEXT, enabled INTEGER)")
    conn.execute("INSERT INTO runtime_credentials VALUES (1,'repo','active','owner/repo','','')")
    conn.execute("INSERT INTO agent_runtimes (id,name,status,healthy,installed,credential_id) "
                 "VALUES (1,'eng','active',1,1,1)")
    sql = ("SELECT r.id FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
           "WHERE r.credential_id>0 AND rc.scope='repo' AND rc.status='active' "
           "AND (" + " OR ".join(["rc.owner_id=?"] * len(cands)) + ") ORDER BY r.id")
    rows = conn.execute(sql, cands).fetchall()
    assert len(rows) == 1, "5 候选与动态占位符必须严格配对且命中 owner_id=裸键 的行"


def test_s100_dashboard_live_bindings():
    from src.kernel.repo_key import repo_key_candidates
    _rk = repo_key_candidates("o/r")
    ph = ",".join("?" * len(_rk))
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE events (seq INTEGER, event_type TEXT, agent_type TEXT, title TEXT, "
                 "summary TEXT, status TEXT, created_at TEXT, repo_key TEXT, issue_id TEXT, duration INTEGER)")
    conn.execute("INSERT INTO events (repo_key, seq, status, created_at, issue_id) "
                 "VALUES ('gitcode:o/r', 1, 'completed', '2026-11-05 00:00:00', '5')")
    rows = conn.execute("SELECT seq FROM events WHERE repo_key IN (" + ph + ") ORDER BY seq DESC LIMIT 5",
                        tuple(_rk)).fetchall()
    assert len(rows) == 1
    n = conn.execute("SELECT COUNT(*) FROM events WHERE repo_key IN (" + ph + ") AND created_at >= ?",
                     tuple(_rk) + ("2026-01-01 00:00:00",)).fetchone()[0]
    assert n == 1



def test_s101_in_params_arity_by_construction():
    from src.kernel.repo_key import repo_key_in_params, repo_key_candidates
    ph, args = repo_key_in_params("owner/repo")
    assert len(args) == 5
    assert ph == ",".join("?" * len(args))
    assert args == tuple(repo_key_candidates("owner/repo"))


def test_s101_in_params_empty_set_always_false():
    from src.kernel.repo_key import repo_key_in_params
    ph, args = repo_key_in_params("")
    assert (ph, args) == ("NULL", ())
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (repo_key TEXT)")
    conn.execute("INSERT INTO t VALUES (''), ('gitcode:o/r'), (NULL)")
    n = conn.execute(f"SELECT COUNT(*) FROM t WHERE repo_key IN ({ph})", args).fetchone()[0]
    assert n == 0, "IN (NULL) 必须恒不匹配（含空串行）"


def test_s101_in_params_live_hit():
    from src.kernel.repo_key import repo_key_in_params
    ph, args = repo_key_in_params("owner/repo")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rc (owner_id TEXT)")
    conn.execute("INSERT INTO rc VALUES ('owner/repo'), ('gitcode:owner/repo'), ('other')")
    rows = conn.execute(f"SELECT owner_id FROM rc WHERE owner_id IN ({ph})", args).fetchall()
    assert len(rows) == 2


def test_s101_grep_guard_handwritten_placeholder_family():
    import re as _re
    allowed = {"domains/insight/routes/dashboard.py", "api/issues_center.py"}
    bad = []
    for f in (_SRC / "src").rglob("*.py"):
        rel = str(f.relative_to(_SRC / "src"))
        if rel == "repo_key.py" or rel in allowed:
            continue
        t = f.read_text(encoding="utf-8", errors="replace")
        if '"?" * len(' in t and "repo_key_candidates" in t:
            bad.append(rel)
    assert not bad, f"以下文件手写占位符与 candidates 共存，必须改走 repo_key_in_params: {bad}"
