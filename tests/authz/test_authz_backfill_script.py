"""Backfill script runs through authz db translation layer on sqlite."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path


def _setup_db(path: Path):
    from src.domains.authz import db, service

    os.environ["GRAPE_AUTHZ_DB"] = str(path)
    os.environ.pop("GRAPE_AUTHZ_DSN", None)
    db.reset()
    db.init()
    service.seed_min()
    service.upsert_subject("grape:u1", "human")
    service.upsert_subject("key:42", "service")
    service.grant(subject_ref="grape:u1", bundle_code="repo-viewer",
                  scope_ref="org:acme", granted_by="system")
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE IF NOT EXISTS api_tokens("
                "id INTEGER PRIMARY KEY, user_id TEXT, name TEXT, revoked INTEGER DEFAULT 0)")
    raw.execute("INSERT OR REPLACE INTO api_tokens(id,user_id,name,revoked) VALUES(42,'u1','k',0)")
    raw.commit()
    raw.close()
    db.reset()


def test_backfill_script_uses_translation_layer(tmp_path):
    db_path = tmp_path / "authz.sqlite"
    _setup_db(db_path)
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["GRAPE_AUTHZ_DB"] = str(db_path)
    env.pop("GRAPE_AUTHZ_DSN", None)
    env["PYTHONPATH"] = str(root)
    script = [sys.executable, str(root / "scripts" / "authz_backfill_api_keys.py")]
    # rationale: 回填脚本 dry-run 子进程上限 60s。
    # rationale: 回填脚本 dry-run 子进程上限 60s。
    # rationale: 回填脚本 dry-run 子进程上限 60s。
    dry = subprocess.run(script, cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert dry.returncode == 0, dry.stderr
    assert "unbound_keys_to_backfill=1" in dry.stdout
    assert "applied=" not in dry.stdout
    # rationale: 回填脚本首次 --apply 子进程上限 60s。
    # rationale: 回填脚本首次 --apply 子进程上限 60s。
    # rationale: 回填脚本首次 --apply 子进程上限 60s。
    first = subprocess.run(script + ["--apply"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert first.returncode == 0, first.stderr
    assert "applied=1" in first.stdout

    raw = sqlite3.connect(db_path)
    raw.row_factory = sqlite3.Row
    sub = raw.execute("SELECT id FROM grape_t_auth_subject WHERE external_ref='key:42'").fetchone()
    row = raw.execute("SELECT 1 FROM grape_t_auth_binding WHERE subject_id=? AND status='active'",
                      (sub["id"],)).fetchone()
    assert row is not None
    raw.close()

    # rationale: 回填脚本二次幂等 --apply 子进程上限 60s。
    # rationale: 回填脚本二次幂等 --apply 子进程上限 60s。
    # rationale: 回填脚本二次幂等 --apply 子进程上限 60s。
    second = subprocess.run(script + ["--apply"], cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert second.returncode == 0, second.stderr
    assert "unbound_keys_to_backfill=0" in second.stdout
