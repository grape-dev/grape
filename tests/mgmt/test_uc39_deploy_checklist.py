import ast
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

_ROOT = Path(__file__).resolve().parent.parent.parent
_SCRIPT = _ROOT / "scripts" / "check_deploy_backfill.py"
_CHECKLIST = _ROOT / "docs" / "weekly-09" / "multi-platform-decouple" / "deploy-checklist-mysql-backfill.md"


def _run_script(db_url: str) -> tuple[int, str]:
    env = dict(os.environ)
    env["GRAPE_CHECK_DB_URL"] = db_url
    r = subprocess.run([sys.executable, str(_SCRIPT)], env=env,
                       capture_output=True, text=True, timeout=60,
                       cwd=str(_ROOT))
    return r.returncode, r.stdout + r.stderr


def _mk_db(tmp_path: Path, migrated: bool = True) -> str:
    db = tmp_path / "uc39.db"
    conn = sqlite3.connect(str(db))
    if migrated:
        conn.execute("CREATE TABLE grape_t_schema_migrations (version TEXT PRIMARY KEY, name TEXT, applied_at TEXT)")
        for v in ("202611070001", "202611070002", "202611070003"):
            conn.execute("INSERT INTO grape_t_schema_migrations VALUES (?,?,datetime('now'))", (v, v))
        conn.execute("CREATE TABLE user_credentials (id TEXT, user_id INT, provider TEXT, config_json TEXT, created_at TEXT, updated_at TEXT)")
        conn.execute("CREATE TABLE grape_t_repo_credentials (id TEXT, repo_key TEXT, cred_type TEXT, value TEXT)")
    conn.commit()
    conn.close()
    return f"sqlite:///{db}"



def test_uc39_1_migrated_db_pass(tmp_path):
    url = _mk_db(tmp_path)
    conn = sqlite3.connect(url.replace("sqlite:///", ""))
    os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")
    from src.domains.mgmt.auth.credential_crypto import encrypt as _enc
    conn.execute("INSERT INTO user_credentials VALUES (?,?,?,?,?,?)",
                 ("u1", 1, "gitee", _enc("uc39-probe-secret"), "t", "t"))
    conn.commit()
    conn.close()
    code, out = _run_script(url)
    assert code == 0, f"已迁移库应 PASS:\n{out}"
    assert "PASS" in out



def test_uc39_2_plaintext_both_shapes_fail(tmp_path):
    url = _mk_db(tmp_path)
    dbf = url.replace("sqlite:///", "")
    conn = sqlite3.connect(dbf)
    conn.execute("INSERT INTO user_credentials VALUES (?,?,?,?,?,?)",
                 ("u2", 1, "probe_json", '{"token": "x"}', "t", "t"))
    conn.execute("INSERT INTO user_credentials VALUES (?,?,?,?,?,?)",
                 ("u3", 1, "probe_bare", "ghp_" + "AbCdEf1234567890abcdefABCDEF1234", "t", "t"))
    conn.execute("INSERT INTO grape_t_repo_credentials VALUES (?,?,?,?)",
                 ("uc39-r1-uuid", "gitee:o/r", "bot", "gho_Xx...cdef"))
    conn.commit()
    conn.close()
    code, out = _run_script(url)
    assert code == 1
    assert "probe_json" in out and "probe_bare" in out, f"裸 token 未命中（v1 漏报形态回归）:\n{out}"
    assert "gitee:o/r" in out, "grape_t_repo_credentials 裸 token 未命中"
    assert out.count("明文/形态异常") == 2


def test_uc39_2_empty_id_fail(tmp_path):
    url = _mk_db(tmp_path)
    conn = sqlite3.connect(url.replace("sqlite:///", ""))
    conn.execute("INSERT INTO user_credentials VALUES (?,?,?,?,?,?)",
                 ("", 1, "probe_emptyid", "dev:test:QUJD:REVG", "t", "t"))
    conn.commit()
    conn.close()
    code, out = _run_script(url)
    assert code == 1
    assert "空 id 残留 1 行" in out
    assert "empty_id" in out


def test_uc39_3_missing_stamp_fail(tmp_path):
    url = _mk_db(tmp_path, migrated=False)
    code, out = _run_script(url)
    assert code == 1
    assert "missing_stamp" in out



def test_uc39_4_script_readonly_string_constant_guard():
    tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
    banned = ("INSERT", "UPDATE ", "DELETE ", "REPLACE INTO", "ALTER ", "DROP ")
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            up = node.value.upper()
            for kw in banned:
                if kw in up:
                    offenders.append((node.lineno, kw, node.value[:60]))
    assert not offenders, f"校验脚本含写语句字符串常量（只读承诺破坏）: {offenders}"


def test_uc39_4_exit2_vs_fail_distinction():
    src = _SCRIPT.read_text(encoding="utf-8")
    assert "GRAPE_CHECK_DB_URL 未设置" in src
    assert "迁移未跑或跑了一半" in src
    assert "sys.exit(0)" in src and "sys.exit(1)" in src and "sys.exit(2)" in src



def test_uc39_5_checklist_document_anchors():
    doc = _CHECKLIST.read_text(encoding="utf-8")
    for anchor in ("backfill_uuid", "backfill_encryption",
                   "backfill_repo_credentials_encrypt",
                   "backfill_repo_credentials_uuid"):
        assert anchor in doc, f"checklist 缺回填函数锚点: {anchor}"
    assert "backfill: N rows" in doc, "缺回填日志形态锚点"
    assert "第 0 项" in doc and "备份" in doc and "破坏性" in doc
    assert "连续 4 周" in doc
    assert "| W1 |" in doc and "| W4 |" in doc, "滚动观察表缺失"
    assert "观察期重新起算" in doc
    assert "辅助信号" in doc and "最危险状态" in doc
    assert "幂等续跑，不是幂等失败" in doc
    assert "唯一防线" in doc and "静默" in doc
