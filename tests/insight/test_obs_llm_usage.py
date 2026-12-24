import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import llm_usage as lu
from src.domains.runtime.engine import usage_collect as uc



def _raw_rows(where: str, params=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(f"SELECT task_id, run_id, run_kind, dedup_key, repo_key, user_id, scene_id,"
                  f" agent_type, engine_id, input_tokens FROM obs_llm_usage WHERE {where}"
                  f" ORDER BY id", tuple(params))
        return c.fetchall()


def _cleanup_run(run_id: str):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM obs_llm_usage WHERE run_id=?", (run_id,))
        db.commit()


def test_task_rows_keep_legacy_dedup_key():
    tid = "t_test_runkey"
    _make_task(tid)
    rec = [{"model": "glm-5.3", "input": 11, "output": 2, "turn": 0}]
    assert lu.record_usage(tid, rec, source="hermes") == 1
    seq = lu.stable_seq("hermes", "glm-5.3", 0)
    row = _raw_rows("task_id=?", (tid,))[0]
    assert row[3] == f"{tid}:{seq}", row
    assert row[1] == tid and row[2] == "task"
    assert row[4] == "gitcode:org/repo" and row[5] == 42
    _cleanup(tid)


def test_master_side_run_recorded_with_own_kind():
    run_id = "chat:conv123:msg456"
    lu.record_usage("", [{"model": "glm-5.3", "input": 999, "output": 88, "turn": 0,
                          "cost_usd": 0.5, "cost_status": "ok"}],
                    source="hermes", run_kind="chat", run_id=run_id,
                    attr={"repo_key": "gitcode:org/repo", "scene_id": "scene-x",
                          "agent_type": "chat", "engine_id": 4, "user_id": 42})
    seq = lu.stable_seq("hermes", "glm-5.3", 0)
    row = _raw_rows("run_id=?", (run_id,))[0]
    assert row[0] == "", row
    assert row[1] == run_id and row[2] == "chat"
    assert row[3] == f"chat:{run_id}:{seq}", row
    assert row[4] == "gitcode:org/repo" and row[5] == 42 and row[6] == "scene-x"
    assert row[7] == "chat" and row[8] == 4
    assert row[9] == 999
    lu.record_usage("", [{"model": "glm-5.3", "input": 999, "output": 88, "turn": 0}],
                    source="hermes", run_kind="chat", run_id=run_id,
                    attr={"agent_type": "chat", "user_id": 42})
    assert len(_raw_rows("run_id=?", (run_id,))) == 1
    assert lu.task_usage("") == []
    got = lu.run_usage("chat", run_id)
    assert len(got) == 1 and got[0]["input_tokens"] == 999
    kinds = {r["run_kind"]: r for r in lu.usage_by_kind()}
    assert kinds["chat"]["rows_cnt"] >= 1 and kinds["chat"]["input_tokens"] >= 999
    _cleanup_run(run_id)


def test_master_side_run_requires_run_id():
    assert lu.record_usage("", [{"model": "glm", "input": 5}], run_kind="chat", run_id="") == 0
    assert lu.record_usage("", [{"model": "glm", "input": 5}], run_kind="task") == 0



def test_master_run_writes_chat_rows(monkeypatch):
    from src.domains.insight.observability import master_usage as mu
    recs = [{"provider": "custom", "model": "glm-5.3", "input": 321, "output": 12,
             "cache_read": 7, "cache_write": 0, "reasoning": 0,
             "cost_usd": 0.01, "cost_status": "ok"},
            {"provider": "custom", "model": "glm-5.3", "input": 40, "output": 3,
             "_source_suffix": "title_generation"}]

    class _Fake:
        engine = "hermes"
        def __init__(self, *a, **k): pass
        def start(self): pass
        def feed(self, *a, **k): pass
        def finish(self, session_id=""):
            return list(recs)

    monkeypatch.setattr("src.domains.runtime.engine.usage_collect.UsageCollector", _Fake)
    run_id = "chat:convZZ:msg1"
    mr = mu.MasterRun("chat", run_id, engine="hermes", cwd="/tmp/x",
                      attr={"repo_key": "gitcode:org/repo", "scene_id": "convZZ",
                            "agent_type": "chat", "user_id": 7, "engine_id": 259})
    mr.start()
    mr.feed("text", "hi")
    assert mr.finish() == 2
    assert mr.finish() == 0
    rows = _raw_rows("run_id=?", (run_id,))
    assert len(rows) == 2, rows
    assert {r[0] for r in rows} == {""}
    assert {r[2] for r in rows} == {"chat"}
    assert {r[4] for r in rows} == {"gitcode:org/repo"} and {r[5] for r in rows} == {7}
    assert {r[8] for r in rows} == {259}, f"engine_id 应落 259（哪台引擎跑的），实际 {[r[8] for r in rows]}"
    srcs = {r[10] for r in rows} if False else None
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT source, input_tokens FROM obs_llm_usage WHERE run_id=?", (run_id,))
        got = dict(c.fetchall())
    assert got.get("hermes") == 321 and got.get("hermes:title_generation") == 40, got
    _cleanup_run(run_id)



class _FakeCollector:
    engine = "hermes"
    def __init__(self, *a, **k): pass
    def start(self): pass
    def feed(self, *a, **k): pass
    def finish(self, session_id=""): return [{"model": "glm-5.3", "input": 77, "output": 5}]


def test_for_task_uses_task_kind_and_auto_attribution(monkeypatch):
    from src.domains.insight.observability import master_usage as mu
    tid = "t_test_fortask"
    _cleanup(tid)
    _make_task(tid, repo_key="gitcode:org/repo")
    monkeypatch.setattr("src.domains.runtime.engine.usage_collect.UsageCollector", _FakeCollector)
    m = mu.for_task(tid, "hermes", cwd="/tmp/ws", engine_id=999)
    assert m.run_kind == "task" and m.run_id == tid, (m.run_kind, m.run_id)
    m.start()
    assert m.finish() == 1
    rows = _raw_rows("task_id=?", (tid,))
    assert len(rows) == 1, rows
    seq = lu.stable_seq("hermes", "glm-5.3", 0)
    assert rows[0][3] == f"{tid}:{seq}", rows[0][3]
    assert rows[0][1] == tid and rows[0][2] == "task"
    assert rows[0][4] == "gitcode:org/repo" and rows[0][5] == 42
    assert rows[0][8] == 7, f"engine_id 应以 agent_tasks.runtime_id 为准，实际 {rows[0][8]}"
    _cleanup(tid)


def test_for_task_fills_engine_id_when_task_row_lacks_it(monkeypatch):
    from src.domains.insight.observability import master_usage as mu
    from src.kernel.session_manager import db, db_lock
    tid = "t_test_fortask_noeng"
    _cleanup(tid)
    _make_task(tid, repo_key="gitcode:org/repo")
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE agent_tasks SET runtime_id=0 WHERE id=?", (tid,))
        db.commit()
    monkeypatch.setattr("src.domains.runtime.engine.usage_collect.UsageCollector", _FakeCollector)
    m = mu.for_task(tid, "hermes", cwd="/tmp/ws", engine_id=259)
    m.start(); assert m.finish() == 1
    rows = _raw_rows("task_id=?", (tid,))
    assert rows[0][8] == 259, f"应补上调用方给的引擎 id，实际 {rows[0][8]}"
    _cleanup(tid)


def test_for_task_falls_back_for_seq_only_runs(monkeypatch):
    from src.domains.insight.observability import master_usage as mu
    monkeypatch.setattr("src.domains.runtime.engine.usage_collect.UsageCollector", _FakeCollector)
    m = mu.for_task("", "hermes", cwd="/tmp", seq="d_9", repo_key="gitcode:org/x",
                    agent_type="coding", user_id=0, engine_id=88)
    assert m.run_kind == "devops" and m.run_id == "devops:d_9", (m.run_kind, m.run_id)
    m.start()
    assert m.finish() == 1
    rows = _raw_rows("run_id=?", ("devops:d_9",))
    assert len(rows) == 1 and rows[0][0] == "" and rows[0][2] == "devops", rows
    assert rows[0][4] == "gitcode:org/x" and rows[0][7] == "coding"
    assert rows[0][8] == 88, f"兜底路径的 engine_id 应来自 attr，实际 {rows[0][8]}"
    _cleanup_run("devops:d_9")


def test_master_run_without_subject_is_noop(monkeypatch):
    from src.domains.insight.observability import master_usage as mu
    mr = mu.MasterRun("chat", "", engine="hermes")
    mr.start()
    assert mr.finish() == 0
    assert mu.new_run_id("chat").startswith("chat:")



def test_token_aliases_normalized():
    got = lu.normalize_tokens({"prompt_tokens": 100, "completion_tokens": 20,
                               "cache_read_input_tokens": 5, "reasoning_output_tokens": 3})
    assert got == {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 5,
                   "cache_write_tokens": 0, "reasoning_tokens": 3}
    got2 = lu.normalize_tokens({"input": 7, "output": 2, "reasoning": 1})
    assert got2["input_tokens"] == 7 and got2["output_tokens"] == 2 and got2["reasoning_tokens"] == 1


def test_token_normalize_ignores_garbage():
    got = lu.normalize_tokens({"input_tokens": "abc", "output_tokens": None, "prompt_tokens": -5})
    assert got["input_tokens"] == 0 and got["output_tokens"] == 0


def test_model_normalization_only_kills_noise():
    assert lu.normalize_model("Anthropic/Claude-Sonnet-4.5") == "claude-sonnet-4.5"
    assert lu.normalize_model("  GLM-5.3  ") == "glm-5.3"
    assert lu.normalize_model("deepseek_v4_flash") == "deepseek-v4-flash"
    assert lu.normalize_model("claude-sonnet-4.5") != lu.normalize_model("claude-sonnet-4-5")


def test_stable_seq_deterministic_and_fits_int():
    a = lu.stable_seq("hermes", "glm-5.3", 1)
    assert a == lu.stable_seq("hermes", "glm-5.3", 1)
    assert a != lu.stable_seq("hermes", "glm-5.3", 2)
    assert a != lu.stable_seq("opencode", "glm-5.3", 1)
    assert 0 <= a <= 0x7FFFFFFF, "必须落在 MySQL 有符号 INT 范围内"



def _make_task(task_id: str, usage_json: str = "{}", repo_key: str = "gitcode:org/repo"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt,"
            " repo_key, agent_type, user_id, status, usage_json) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, "sess-" + task_id, 7, "p", repo_key, "coding", 42, "completed", usage_json))
        db.commit()


def _rows(task_id: str):
    return lu.task_usage(task_id)


def _cleanup(task_id: str):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM obs_llm_usage WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM agent_tasks WHERE id=?", (task_id,))
        db.commit()


def test_record_usage_is_idempotent_on_retry():
    tid = "t_test_idem"
    _make_task(tid)
    rec = [{"model": "claude-sonnet-4.5", "input": 1000, "output": 200, "turn": 1}]
    assert lu.record_usage(tid, rec, source="codex") == 1
    assert lu.record_usage(tid, list(rec), source="codex") == 1
    rows = _rows(tid)
    assert len(rows) == 1
    assert rows[0]["input_tokens"] == 1000 and rows[0]["output_tokens"] == 200
    _cleanup(tid)


def test_record_usage_appends_multiple_models_and_turns():
    tid = "t_test_append"
    _make_task(tid)
    lu.record_usage(tid, [{"model": "m-a", "input": 10, "turn": 1}], source="opencode")
    lu.record_usage(tid, [{"model": "m-a", "input": 20, "turn": 2},
                          {"model": "m-b", "input": 30, "turn": 1}], source="opencode")
    rows = _rows(tid)
    assert len(rows) == 3
    assert sum(r["input_tokens"] for r in rows) == 60
    _cleanup(tid)


def test_record_usage_skips_all_zero_records():
    tid = "t_test_zero"
    _make_task(tid)
    assert lu.record_usage(tid, [{"model": "m", "input": 0, "output": 0}], source="hermes") == 0
    assert _rows(tid) == []
    _cleanup(tid)


def test_record_usage_empty_model_normalized_to_unknown():
    tid = "t_test_empty_model"
    _make_task(tid)
    recs = [{"model": "", "input": 10, "output": 2, "turn": 0}]
    assert lu.record_usage(tid, recs, source="aishell") == 1
    rows = _rows(tid)
    assert len(rows) == 1
    assert rows[0]["model_key"] == "unknown" and rows[0]["model_raw"] == ""
    assert lu.record_usage(tid, recs, source="aishell") == 1
    assert len(_rows(tid)) == 1
    _cleanup(tid)


def test_record_usage_missing_model_key_same_record_distinct_turns():
    tid = "t_test_empty_model_turns"
    _make_task(tid)
    recs = [{"model": "", "input": 10, "turn": 1}, {"model": "", "input": 30, "turn": 2}]
    assert lu.record_usage(tid, recs, source="aishell") == 2
    rows = _rows(tid)
    assert len(rows) == 2
    assert sum(r["input_tokens"] for r in rows) == 40
    assert {r["model_key"] for r in rows} == {"unknown"}
    _cleanup(tid)


def testmodel_unknown_sentinel_single_source():
    assert lu.MODEL_UNKNOWN == "unknown"
    assert lu.effective_model("", "") == lu.MODEL_UNKNOWN
    from src.domains.insight.public import model_unknown as public_unknown
    assert public_unknown() == lu.MODEL_UNKNOWN
    from src.domains.runtime.engine.usage_collect import model_unknown
    assert model_unknown() == lu.MODEL_UNKNOWN
    from src.domains.runtime.engine.agent import _usage_payload
    assert _usage_payload({"input": 1})["model"] == lu.MODEL_UNKNOWN


def test_attribution_comes_from_task_not_from_caller():
    tid = "t_test_attr"
    _make_task(tid, repo_key="gitcode:org/real-repo")
    lu.record_usage(tid, [{"model": "m", "input": 5, "repo_key": "gitcode:evil/other",
                           "user_id": 999, "engine_id": 12345}], source="report")
    rows = _rows(tid)
    assert len(rows) == 1
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT repo_key, user_id, engine_id, agent_type FROM obs_llm_usage WHERE task_id=?",
                  (tid,))
        repo_key, user_id, engine_id, agent_type = c.fetchone()
    assert repo_key == "gitcode:org/real-repo", "归属必须来自 agent_tasks"
    assert user_id == 42 and engine_id == 7 and agent_type == "coding"
    _cleanup(tid)


def test_usage_endpoint_never_touches_usage_json():
    from src.domains.runtime.routes.runtime import UsageBody, runtime_task_usage
    tid = "t_test_endpoint"
    pointer = json.dumps({"session_id": "acp_123", "work_dir": "/w", "engine": "hwcloud-x"})
    _make_task(tid, usage_json=pointer)

    runtime_task_usage(tid, UsageBody(provider="anthropic", model="Anthropic/Claude-Sonnet-4.5",
                                      input=1200, output=340, cache_read=8000, cache_write=100,
                                      reasoning=42, turn=1, source="hwcloud"), credential_id=1)

    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT usage_json FROM agent_tasks WHERE id=?", (tid,))
        after = c.fetchone()[0]
    assert after == pointer, "usage_json 是会话续接指针，绝不能被用量上报覆盖"

    rows = _rows(tid)
    assert len(rows) == 1
    assert rows[0]["input_tokens"] == 1200 and rows[0]["cache_read_tokens"] == 8000
    assert rows[0]["model_key"] == "claude-sonnet-4.5"
    _cleanup(tid)



def _tmp_sqlite(rows_sql, path):
    conn = sqlite3.connect(path)
    for sql in rows_sql:
        conn.execute(sql)
    conn.commit()
    conn.close()


def test_opencode_adapter_aggregates_session_and_respects_watermark(tmp_path, monkeypatch):
    db_path = str(tmp_path / "opencode.db")
    _tmp_sqlite([
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)",
    ], db_path)

    def _msg(sid, ts, model, i, o, r=0, cr=0):
        return ("INSERT INTO message VALUES (?,?,?,?)",
                (f"m{ts}", sid, ts, json.dumps({
                    "modelID": model, "providerID": "p",
                    "tokens": {"input": i, "output": o, "reasoning": r,
                               "cache": {"read": cr, "write": 0}}})))

    conn = sqlite3.connect(db_path)
    for args in [_msg("ses_new", 100, "glm-5.3", 1000, 50),
                 _msg("ses_new", 200, "glm-5.3", 500, 25, r=5, cr=700),
                 _msg("ses_old", 50, "glm-5.3", 99999, 9999)]:
        conn.execute(args[0], args[1])
    conn.commit()
    conn.close()

    monkeypatch.setattr(uc, "_opencode_db_path", lambda: db_path)

    col = uc.UsageCollector("opencode", session_id="ses_new", opencode_db=db_path)
    col._baseline = {"opencode": 100}
    got = col.finish()
    assert len(got) == 1
    assert got[0]["input"] == 500 and got[0]["output"] == 25
    assert got[0]["reasoning"] == 5 and got[0]["cache_read"] == 700

    col2 = uc.UsageCollector("opencode", session_id="ses_new", opencode_db=db_path)
    got2 = col2.finish()
    assert sum(g["input"] for g in got2) == 1500


def test_opencode_v2_adapter_reads_session_message_and_model_id(tmp_path):
    db_path = str(tmp_path / "opencode.db")
    _tmp_sqlite([
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)",
        "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER,"
        " time_created INTEGER, time_updated INTEGER, data TEXT)",
    ], db_path)

    def _sm(mid, sid, typ, ts, data):
        return ("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                (mid, sid, typ, ts, ts, ts, json.dumps(data)))

    v2 = {"model": {"id": "glm-5.3", "providerID": "zhipu"},
          "tokens": {"input": 500, "output": 25, "reasoning": 5,
                     "cache": {"read": 700, "write": 0}}, "cost": 0.02}
    conn = sqlite3.connect(db_path)
    for args in [
        _sm("s_v2", "ses_new", "assistant", 150, v2),
        _sm("s_user", "ses_new", "user", 160, {"tokens": {"input": 999}}),
        _sm("s_old", "ses_new", "assistant", 50, v2),
    ]:
        conn.execute(args[0], args[1])
    conn.execute("INSERT INTO message VALUES (?,?,?,?)",
                 ("s_v2", "ses_new", 150, json.dumps(
                     {"modelID": "glm-5.3", "providerID": "zhipu",
                      "tokens": {"input": 5000, "output": 250}})))
    conn.commit()
    conn.close()

    col = uc.UsageCollector("opencode", session_id="ses_new", opencode_db=db_path)
    col.start()
    assert col._baseline == {"opencode": 160}

    col._baseline = {"opencode": 100}
    got = col.finish()
    assert len(got) == 1
    assert got[0]["model"] == "glm-5.3" and got[0]["provider"] == "zhipu"
    assert got[0]["input"] == 500 and got[0]["output"] == 25
    assert got[0]["reasoning"] == 5 and got[0]["cache_read"] == 700
    assert got[0]["cost_usd"] == 0.02


def test_opencode_v2_adapter_counts_compaction_usage(tmp_path):
    db_path = str(tmp_path / "opencode.db")
    _tmp_sqlite([
        "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER,"
        " time_created INTEGER, time_updated INTEGER, data TEXT)",
    ], db_path)

    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                 ("s_asst", "ses_new", "assistant", 1, 150, 150, json.dumps(
                     {"model": {"id": "glm-5.3", "providerID": "zhipu"},
                      "tokens": {"input": 500, "output": 25}, "cost": 0.02})))
    conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                 ("s_compact", "ses_new", "compaction", 2, 160, 160, json.dumps(
                     {"tokens": {"input": 900, "output": 40}, "cost": 0.5})))
    conn.commit()
    conn.close()

    col = uc.UsageCollector("opencode", session_id="ses_new", opencode_db=db_path)
    col._baseline = {"opencode": 100}
    got = {(g["model"] or "unknown"): g for g in col.finish()}
    assert got["glm-5.3"]["input"] == 500 and got["glm-5.3"]["cost_usd"] == 0.02
    assert got["unknown"]["input"] == 900 and got["unknown"]["output"] == 40
    assert got["unknown"]["cost_usd"] == 0.5


def test_opencode_adapter_skips_usage_when_watermark_unavailable(tmp_path):
    db_path = str(tmp_path / "opencode.db")
    _tmp_sqlite(["CREATE TABLE message (id TEXT, session_id TEXT, data TEXT)"], db_path)

    col = uc.UsageCollector("opencode", session_id="ses_new", opencode_db=db_path)
    col.start()
    assert col._baseline == {"opencode": -1}
    assert col.finish() == []

def test_opencode_model_id_falls_back_to_model_field(tmp_path, monkeypatch):
    db_path = str(tmp_path / "opencode.db")
    _tmp_sqlite([
        "CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)",
    ], db_path)
    rows = [
        {"model": {"id": "glm-5.3"}, "providerID": "p",
         "tokens": {"input": 10, "output": 2}},
        {"model": "deepseek-v4", "providerID": "p",
         "tokens": {"input": 20, "output": 4}},
        {"providerID": "p", "tokens": {"input": 1, "output": 1}},
    ]
    conn = sqlite3.connect(db_path)
    for i, obj in enumerate(rows):
        conn.execute("INSERT INTO message VALUES (?,?,?,?)",
                     (f"m{i}", "ses_fb", i + 1, json.dumps(obj)))
    conn.commit()
    conn.close()
    monkeypatch.setattr(uc, "_opencode_db_path", lambda: db_path)
    col = uc.UsageCollector("opencode", session_id="ses_fb", opencode_db=db_path)
    got = {r["model"]: r for r in col.finish()}
    assert got["glm-5.3"]["input"] == 10
    assert got["deepseek-v4"]["input"] == 20
    assert got["unknown"]["input"] == 1


def test_hermes_adapter_takes_delta_not_sum(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state.db")
    _tmp_sqlite([
        "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
        ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','', 1000, 200, 5000, 0, 30)"),
        ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','title_generation', 60, 20, 0, 0, 10)"),
    ], db_path)

    monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))
    col = uc.UsageCollector("hermes", cwd="/whatever")
    col._baseline = {"hermes": {
        "s1|glm-5.3|": {"input": 900, "output": 150, "cache_read": 5000,
                        "cache_write": 0, "reasoning": 30},
        "s1|glm-5.3|title_generation": {"input": 60, "output": 20, "cache_read": 0,
                                        "cache_write": 0, "reasoning": 10},
    }}
    got = col.finish()
    main = [g for g in got if not g.get("_source_suffix")]
    aux = [g for g in got if g.get("_source_suffix")]
    assert len(main) == 1 and main[0]["input"] == 100 and main[0]["output"] == 50
    assert main[0]["cache_read"] == 0 and main[0]["reasoning"] == 0
    assert not aux, "辅助任务本次无新增 → 不该产生行"
    col2 = uc.UsageCollector("hermes", cwd="/whatever")
    col2._baseline = {"hermes": col2._hermes_rows()}
    assert col2.finish() == []


def test_hwcloud_adapter_reads_only_appended_lines(tmp_path, monkeypatch):
    cwd = "/tmp/fake-hw-cloud-cwd"
    iso = tmp_path / uc._cwd_hash(cwd)
    (iso / "logs").mkdir(parents=True)
    log = iso / "logs" / "hwcloud.log"
    log.write_text(json.dumps({"msg": "agent end", "model": "old",
                               "prompt_tokens": 111, "completion_tokens": 11}) + "\n")
    monkeypatch.setattr(uc, "_hwcloud_iso_home", lambda c: str(iso))

    col = uc.UsageCollector("hwcloud", cwd=cwd)
    col.start()
    with log.open("a") as f:
        f.write(json.dumps({"msg": "agent end", "model": "deepseek-v4",
                            "prompt_tokens": 700, "completion_tokens": 40}) + "\n")
        f.write(json.dumps({"msg": "agent end", "model": "deepseek-v4",
                            "prompt_tokens": 300, "completion_tokens": 20}) + "\n")
        f.write(json.dumps({"msg": "tool start"}) + "\n")
    got = col.finish()
    assert len(got) == 1, "同模型多次 run 应聚合为一条"
    assert got[0]["input"] == 1000 and got[0]["output"] == 60, "旧行(111)不得混入"
    assert got[0]["turn"] == 2


def test_hwcloud_adapter_falls_back_when_log_rotated(tmp_path, monkeypatch):
    cwd = "/tmp/fake-hw-rotated"
    iso = tmp_path / uc._cwd_hash(cwd)
    (iso / "logs").mkdir(parents=True)
    log = iso / "logs" / "hwcloud.log"
    log.write_text("x" * 500 + "\n")
    monkeypatch.setattr(uc, "_hwcloud_iso_home", lambda c: str(iso))
    col = uc.UsageCollector("hwcloud", cwd=cwd)
    col.start()
    log.write_text(json.dumps({"msg": "agent end", "model": "m",
                               "prompt_tokens": 10, "completion_tokens": 2}) + "\n")
    got = col.finish()
    assert len(got) == 1 and got[0]["input"] == 10


def test_hwcloud_adapter_missing_model_normalized_to_unknown(tmp_path, monkeypatch):
    cwd = "/tmp/fake-hw-no-model"
    iso = tmp_path / uc._cwd_hash(cwd)
    (iso / "logs").mkdir(parents=True)
    log = iso / "logs" / "hwcloud.log"
    log.write_text("x" * 100 + "\n")
    monkeypatch.setattr(uc, "_hwcloud_iso_home", lambda c: str(iso))
    col = uc.UsageCollector("hwcloud", cwd=cwd)
    col.start()
    with log.open("a") as f:
        f.write(json.dumps({"msg": "agent end", "prompt_tokens": 40,
                            "completion_tokens": 4}) + "\n")
        f.write(json.dumps({"msg": "agent end", "prompt_tokens": 60,
                            "completion_tokens": 6}) + "\n")
    got = col.finish()
    assert len(got) == 1, "缺模型的两行归到同一 unknown 键聚合"
    assert got[0]["model"] == "unknown"
    assert got[0]["input"] == 100 and got[0]["turn"] == 2


def test_codex_usage_fed_from_event_stream():
    col = uc.UsageCollector("codex", cwd="/tmp/x")
    col.feed("step_start", "Step 1")
    col.feed("step_finish", {"tokens": 130, "usage": {"input": 100, "output": 20, "reasoning": 10}})
    col.feed("text", "hi")
    col.feed("step_finish", {"tokens": 15, "usage": {"input": 10, "output": 5}})
    got = col.finish()
    assert len(got) == 2
    assert [g["turn"] for g in got] == [1, 2]
    assert got[0]["input"] == 100 and got[1]["output"] == 5


def test_collector_never_raises_on_broken_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path / "nonexistent"))
    col = uc.UsageCollector("hermes", cwd="/x")
    col.start()
    assert col.finish() == []



def test_hermes_usage_event_direct_report_wins(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state.db")
    _tmp_sqlite([
        "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
        ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','', 500, 50, 0, 0, 0)"),
    ], db_path)
    monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))

    col = uc.UsageCollector("hermes", cwd="/whatever")
    col.feed("text", "hi")
    col.feed("usage", {"model": "glm-5.3", "provider": "", "input": 120,
                       "output": 30, "cache_read": 0, "cache_write": 0, "reasoning": 5})
    got = col.finish()
    assert len(got) == 1, "直报优先，state.db 的 500/50 不得混入"
    assert got[0]["input"] == 120 and got[0]["output"] == 30 and got[0]["reasoning"] == 5
    assert got[0]["turn"] == 1


def test_hermes_missing_usage_table_falls_back_to_sessions(tmp_path, monkeypatch, caplog):
    db_path = str(tmp_path / "state.db")
    _tmp_sqlite([
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT,"
        " input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,"
        " cache_read_tokens INTEGER DEFAULT 0, cache_write_tokens INTEGER DEFAULT 0,"
        " reasoning_tokens INTEGER DEFAULT 0)",
        ("INSERT INTO sessions VALUES ('s1','glm-5.3', 1000, 200, 5000, 0, 30)"),
    ], db_path)
    monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))
    monkeypatch.setattr(uc, "_hermes_missing_table_notified", False)

    col = uc.UsageCollector("hermes", cwd="/whatever")
    col._baseline = {"hermes": {"s1|glm-5.3|": {"input": 900, "output": 150,
                                                 "cache_read": 5000, "cache_write": 0,
                                                 "reasoning": 30}}}
    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.engine.usage_collect"):
        got = col.finish()
    assert len(got) == 1
    assert got[0]["input"] == 100 and got[0]["output"] == 50
    assert got[0]["model"] == "glm-5.3"
    assert any("session_model_usage" in r.message for r in caplog.records), "缺表必须降级告警"
    caplog.clear()
    col2 = uc.UsageCollector("hermes", cwd="/whatever")
    col2._baseline = {"hermes": {}}
    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.engine.usage_collect"):
        col2.finish()
    assert not any("session_model_usage" in r.message for r in caplog.records)


def test_hermes_finish_is_idempotent_no_errno2(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state.db")
    _tmp_sqlite([
        "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
        ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','', 100, 20, 0, 0, 0)"),
    ], db_path)
    monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))

    col = uc.UsageCollector("hermes", cwd="/whatever")
    col._baseline = {"hermes": {"s1|glm-5.3|": {"input": 100, "output": 20,
                                                 "cache_read": 0, "cache_write": 0,
                                                 "reasoning": 0}}}
    assert col.finish() == []
    assert col.finish() == []


def test_second_finish_still_collects_usage_issue4151(tmp_path, monkeypatch, caplog):
    db_path = str(tmp_path / "state.db")
    _tmp_sqlite([
        "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_write_tokens INTEGER, reasoning_tokens INTEGER)",
        ("INSERT INTO session_model_usage VALUES ('s1','glm-5.3','', 100, 20, 0, 0, 0)"),
    ], db_path)
    monkeypatch.setattr(uc, "_hermes_iso_home", lambda cwd: str(tmp_path))

    col = uc.UsageCollector("hermes", cwd="/whatever")
    col._baseline = {"hermes": {}}

    first = col.finish()
    assert len(first) == 1 and first[0]["input"] == 100, first
    assert col._tmpdir is None, "finish() 后 _tmpdir 未复位，二次 finish 会拷贝到已删目录"

    with caplog.at_level(logging.WARNING, logger="src.domains.runtime.engine.usage_collect"):
        second = col.finish()
    assert len(second) == 1 and second[0]["input"] == 100, f"二次 finish 用量为空: {second}"
    assert second[0]["output"] == 20 and second[0]["model"] == "glm-5.3"
    assert not any("copy/open sqlite failed" in r.message for r in caplog.records), \
        "二次 finish 仍在拷贝到已删除目录"


def test_workdir_rebuilds_when_directory_removed_externally():
    col = uc.UsageCollector("codex", cwd="/x")
    first_dir = col._workdir()
    assert os.path.isdir(first_dir)
    shutil.rmtree(first_dir, ignore_errors=True)
    assert not os.path.isdir(first_dir)

    rebuilt = col._workdir()
    assert os.path.isdir(rebuilt)
    assert rebuilt != first_dir, "应重建新目录，而不是交回已删除的旧路径"

    col._cleanup()
    assert col._tmpdir is None
    rebuilt2 = col._workdir()
    assert os.path.isdir(rebuilt2)
    col._cleanup()


def test_hermes_prompt_usage_extraction():
    from src.domains.runtime.agents.hermes_acp import _extract_prompt_usage
    rec = _extract_prompt_usage({"stopReason": "end_turn",
                                 "usage": {"model": "glm-5.3", "input_tokens": 100,
                                           "output_tokens": 20, "cache_read_tokens": 7,
                                           "cache_write_tokens": 1, "reasoning_tokens": 3}})
    assert rec == {"model": "glm-5.3", "provider": "", "input": 100, "output": 20,
                   "cache_read": 7, "cache_write": 1, "reasoning": 3}
    rec2 = _extract_prompt_usage({"model": "deepseek-v4",
                                  "usage": {"prompt_tokens": 50, "completion_tokens": 5}})
    assert rec2["input"] == 50 and rec2["output"] == 5 and rec2["model"] == "deepseek-v4"
    assert _extract_prompt_usage({"stopReason": "end_turn"}) is None
    assert _extract_prompt_usage({"usage": {"input_tokens": 0, "output_tokens": 0}}) is None
    assert _extract_prompt_usage(None) is None
    assert _extract_prompt_usage({"usage": "garbage"}) is None


def test_hermes_fed_usage_zero_record_not_fed():
    col = uc.UsageCollector("hermes", cwd="/x")
    col.feed("usage", {"model": "m", "input": 0, "output": 0})
    assert col.finish() == []



def test_usage_payload_mapping():
    from src.domains.runtime.engine.agent import _usage_payload
    p = _usage_payload({"model": "glm-5.3", "provider": "custom", "input": 10,
                        "output": 2, "cache_read": 3, "cache_write": 1,
                        "reasoning": 4, "turn": 2}, "opencode")
    assert p == {"provider": "custom", "model": "glm-5.3", "input": 10, "output": 2,
                 "cache_read": 3, "cache_write": 1, "reasoning": 4, "turn": 2,
                 "cost_usd": None, "cost_status": "", "source": "opencode"}
    aux = _usage_payload({"model": "glm-5.3", "input": 1, "_source_suffix": "title_generation"},
                         "hermes")
    assert aux["source"] == "hermes:title_generation"
    assert _usage_payload({"input": 1}, "")["source"] == ""
