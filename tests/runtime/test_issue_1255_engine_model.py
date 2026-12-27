import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import llm_usage as lu


def _make_task(task_id: str, runtime_id: int = 7):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, user_id, status, usage_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-" + task_id, runtime_id, "p", "gitcode:org/repo", "coding", 42,
             "completed", "{}"))
        db.commit()


def _cleanup(task_id: str):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM obs_llm_usage WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 'rt-1255-%'")
        db.commit()


def _make_runtime(runtime_id: int, name: str, model_name: str = ""):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (runtime_id,))
        c.execute(
            "INSERT INTO agent_runtimes (id, credential_id, name, model_name) VALUES (?,?,?,?)",
            (runtime_id, 0, name, model_name))
        db.commit()


def test_usage_priority_and_top3_models():
    tid = "t_1255_multi"
    _make_task(tid)
    lu.record_usage(tid, [
        {"model": "glm-5.3", "input": 100, "output": 50, "turn": 0},
        {"model": "glm-5.3", "input": 10, "output": 5, "turn": 1},
        {"model": "deepseek-v4", "input": 60, "output": 30, "turn": 2},
        {"model": "qwen3-max", "input": 5, "output": 3, "turn": 3},
    ])
    s = lu.task_model_summary(tid)
    assert s["source"] == "usage"
    assert s["model"] == "glm-5.3"
    assert [m["model"] for m in s["models"]] == ["glm-5.3", "deepseek-v4", "qwen3-max"]
    assert s["models"][0]["tokens"] == 165
    assert s["models"][0]["input"] == 110
    assert s["models"][0]["output"] == 55
    assert s["models"][1]["input"] == 60 and s["models"][1]["output"] == 30
    _cleanup(tid)


def test_tie_broken_by_model_key_asc():
    tid = "t_1255_tie"
    _make_task(tid)
    lu.record_usage(tid, [
        {"model": "zeta-model", "input": 50, "output": 50, "turn": 0},
        {"model": "alpha-model", "input": 60, "output": 40, "turn": 1},
    ])
    s1 = lu.task_model_summary(tid)
    s2 = lu.task_model_summary(tid)
    assert s1["model"] == "alpha-model" == s2["model"]
    _cleanup(tid)


def test_model_key_empty_or_unknown_falls_back_to_raw():
    tid = "t_1255_raw"
    _make_task(tid)
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, run_id, run_kind,"
            " provider_raw, model_raw, model_key, input_tokens, output_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid + ":1", tid, 1, 0, "hermes", tid, "task", "p", "raw-model-x", "unknown", 10, 5))
        c.execute(
            "INSERT INTO obs_llm_usage (dedup_key, task_id, seq, turn, source, run_id, run_kind,"
            " provider_raw, model_raw, model_key, input_tokens, output_tokens)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid + ":2", tid, 2, 1, "hermes", tid, "task", "p", "", "", 7, 3))
        db.commit()
    s = lu.task_model_summary(tid)
    assert s["source"] == "usage"
    assert s["model"] == "raw-model-x"
    _cleanup(tid)


def test_no_usage_falls_back_to_config_model():
    tid = "t_1255_cfg"
    _make_task(tid, runtime_id=1255001)
    _make_runtime(1255001, "rt-1255-config", model_name="claude-sonnet-4-5")
    s = lu.task_model_summary(tid, runtime_id=1255001)
    assert s == {"model": "claude-sonnet-4-5", "source": "config", "models": [],
                 "usage_present": False}
    _cleanup(tid)


def test_missing_model_name_column_degrades_gracefully():
    tid = "t_1255_nocol"
    _make_task(tid, runtime_id=1255002)
    _make_runtime(1255002, "rt-1255-nocol", model_name="claude-sonnet-4-5")
    from src.domains.runtime import public as runtime_public
    orig = runtime_public.runtime_model_name_any
    try:
        runtime_public.runtime_model_name_any = lambda rid: ""
        s = lu.task_model_summary(tid, runtime_id=1255002)
    finally:
        runtime_public.runtime_model_name_any = orig
    assert s["model"] == "" and s["source"] == "unknown" and s["models"] == []
    _cleanup(tid)


def test_both_empty_returns_unknown():
    tid = "t_1255_none"
    _make_task(tid, runtime_id=1255003)
    _make_runtime(1255003, "rt-1255-empty", model_name="")
    s = lu.task_model_summary(tid, runtime_id=1255003)
    assert s["model"] == "" and s["source"] == "unknown" and s["models"] == []
    _cleanup(tid)


def test_summary_never_leaks_credentials():
    tid = "t_1255_sec"
    _make_task(tid)
    lu.record_usage(tid, [{"model": "glm-5.3", "input": 1, "output": 1, "turn": 0}])
    s = lu.task_model_summary(tid)
    assert set(s.keys()) == {"model", "source", "models", "usage_present"}
    assert all(set(m.keys()) == {"model", "tokens", "input", "output"} for m in s["models"])
    blob = repr(s)
    assert "base_url" not in blob and "api_key" not in blob
    _cleanup(tid)
