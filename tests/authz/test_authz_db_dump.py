"""authz 备份脚本 · SQLite 分支冒烟（MySQL 分支在 ECS 上再验）。"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "authz_db_dump.py"


def _seed(tmp_path, monkeypatch):
    path = tmp_path / "authz.sqlite"
    monkeypatch.setenv("GRAPE_AUTHZ_DB", str(path))
    from src.domains.authz import db

    db.reset()
    db.init()
    db.conn().execute(
        "INSERT INTO grape_t_auth_subject(id,kind,external_ref) VALUES(?,?,?)",
        ("s1", "human", "grape:9"),
    )
    db.conn().commit()
    db.reset()
    return path


def test_dump_dry_run(tmp_path, monkeypatch):
    path = _seed(tmp_path, monkeypatch)
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(path)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "DRY-RUN" in res.stdout
    assert "grape_t_auth_subject" in res.stdout


def test_dump_apply_writes_json(tmp_path, monkeypatch):
    path = _seed(tmp_path, monkeypatch)
    out = tmp_path / "dump.json"
    res = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(path), "--apply", "--out", str(out), "--limit", "0"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["dialect"] == "sqlite"
    assert payload["tables"]["grape_t_auth_subject"]["rows"][0]["external_ref"] == "grape:9"
    assert payload["tables"]["grape_t_auth_binding"]["schema"]