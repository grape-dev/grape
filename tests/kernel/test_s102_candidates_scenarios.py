import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.repo_key import repo_key_in_params


def test_uc2_single_candidate():
    with patch("src.kernel.repo_key.repo_key_candidates", return_value=["o/r", "gitcode:o/r"]):
        ph, args = repo_key_in_params("o/r")
    assert ph == "?,?" and args == ("o/r", "gitcode:o/r")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE rc (owner_id TEXT)")
    conn.execute("INSERT INTO rc VALUES ('gitcode:o/r')")
    assert conn.execute(f"SELECT COUNT(*) FROM rc WHERE owner_id IN ({ph})", args).fetchone()[0] == 1


def test_uc4_arity_survives_card_drift():
    calls = []
    real = __import__("src.kernel.repo_key", fromlist=["repo_key_candidates"]).repo_key_candidates
    with patch("src.kernel.repo_key.repo_key_candidates",
               side_effect=lambda r: (calls.append(r), real(r))[1]):
        ph, args = repo_key_in_params("o/r")
    assert len(calls) == 1, "原子产物必须单次求值（两次调用=漂移窗口）"
    assert ph.count("?") == len(args)


def test_uc3_alerts_repo_filter_live():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE obs_alert_events (id INTEGER PRIMARY KEY, rule_name TEXT, level TEXT, "
                 "severity TEXT, status TEXT, source TEXT, metric TEXT, value TEXT, threshold TEXT, "
                 "dim_key TEXT, repo_key TEXT, first_fired_at TEXT, last_seen_at TEXT, resolved_at TEXT, "
                 "silenced_until TEXT, notify_count INTEGER, last_notified_at TEXT, escalated_at TEXT, "
                 "notify_deferred INTEGER)")
    conn.execute("INSERT INTO obs_alert_events (repo_key, rule_name, status) "
                 "VALUES ('gitcode:o/r', 'r1', 'firing'), ('other:x', 'r2', 'firing')")
    from src.kernel.repo_key import repo_key_in_params, to_repo_key
    ph, args = repo_key_in_params(to_repo_key("o/r"))
    sql = ("SELECT id, rule_name FROM obs_alert_events WHERE 1=1 "
           f"AND repo_key IN ({ph}) AND status=?")
    rows = conn.execute(sql, list(args) + ["firing"]).fetchall()
    assert len(rows) == 1 and rows[0][1] == "r1"
