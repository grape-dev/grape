"""Issue #5970：atomcode 执行环境的 repeated_step 误判回归。

病根链：atomcode 上游 `tool.started` 的 `name` 是 90 字符截断标签、`arguments` 缺省
→ `atomcode.py` 映射出 `{"type":"tool_use","tool":<截断标签>,"input":"{}"}` →
`_tool_input_fingerprint` 退化为 `sha1(tool)`（与命令内容无关，`"{}"` 归一后仍是 `"{}"`）
→ 31 条同前缀的正常 `terminal` 调用被判「连续同指纹」→ scheduler 判
`NO_PROGRESS(repeated_step)` 并 `NO_PROGRESS_REQUEUE` 重派（event #168758 /
task `t_12534a3ffcac` 实证，多耗约 10 分钟）。

覆盖点：
- 31 条截断标签 + `input_json="{}"` 的 tool_use → `repeated_tool_steps` 不命中；
- sweep 级：同构任务（running、已过阈值）不得被写 `NO_PROGRESS_REQUEUE`；
- 对照：真实「同 tool + 同非空入参」连续 8 步仍命中 `repeated_step`（判据未被削弱）；
- 诊断可读性：跳过的空入参步数落 `repeat_skipped`。
"""
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

log = logging.getLogger(__name__)

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import scheduler
from src.domains.runtime.engine import task_activity as ta

RK = "gitcode:issue5970/repeated-step"
SEQ_BASE = 94601
RT = 37570
# atomcode 上游给出的 name 形态：命令前缀 + 截断省略号，恰好 90 字符。
ATOM_LABEL = "terminal: cd /tmp/ci-builder/grape-workspace/repo-checkouts/issues/5970/coding/.skills/..."


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("RUNTIME_NO_PROGRESS_TIMEOUT", "RUNTIME_NO_PROGRESS_RETRIES",
              "RUNTIME_NO_PROGRESS_ENABLED", "RUNTIME_NO_PROGRESS_REPEAT_STEPS",
              "RUNTIME_NO_PROGRESS_REPEAT_WINDOW",
              "GRAPE_TASK_TIMEOUT_CONFIG", "TERMINAL_EXEC_REVERSE_GRACE_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    _clean()
    yield
    _clean()


def _clean():
    with db_lock:
        c = db.cursor()
        for sql, args in (
            ("DELETE FROM task_messages WHERE task_id LIKE 't_i5970_%'", ()),
            ("DELETE FROM agent_tasks WHERE id LIKE 't_i5970_%'", ()),
            ("DELETE FROM autopilot_executions WHERE id >= ? AND id < ?",
             (SEQ_BASE, SEQ_BASE + 50)),
            ("DELETE FROM events WHERE seq >= ? AND seq < ?", (SEQ_BASE, SEQ_BASE + 50)),
            ("DELETE FROM agent_runtimes WHERE id=?", (RT,)),
        ):
            try:
                c.execute(sql, args)
            except Exception as exc:  # teardown 容错：清理失败不得掩盖用例结论
                log.debug("cleanup failed for %s: %s", sql, exc)
        db.commit()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _seed_runtime(busy=1):
    with db_lock:
        c = db.cursor()
        cols = [r[1] for r in c.execute("PRAGMA table_info(agent_runtimes)").fetchall()]
        for col, ddl in (("busy_slots", "INTEGER DEFAULT 0"),
                         ("max_concurrent", "INTEGER DEFAULT 4"),
                         ("worker_version", "TEXT DEFAULT ''")):
            if col not in cols:
                c.execute(f"ALTER TABLE agent_runtimes ADD COLUMN {col} {ddl}")
        c.execute("DELETE FROM agent_runtimes WHERE id=?", (RT,))
        c.execute(
            "INSERT INTO agent_runtimes (id, name, credential_id, status, healthy, installed, "
            "busy_slots, max_concurrent, last_seen_at, worker_version) "
            "VALUES (?,?,?,?,1,1,?,?,?,'')",
            (RT, f"rt-{RT}", 0, "online", busy, 4, _iso_ago(0)))
        db.commit()


def _seed_task(tid, seq, started_secs_ago=1200, status="running"):
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "event_type, status, prompt, cwd, skill_files, env_extra, event_seq, skill, "
            "started_at, errors) VALUES (?,?,?,?, 'coding', ?, ?, 'x', '', '{}', '{}', ?, ?, ?, NULL)",
            (tid, "sess-" + tid, RT, RK, "autopilot_event", status, seq, "coding",
             _iso_ago(started_secs_ago)))
        c.execute("DELETE FROM events WHERE seq=?", (seq,))
        c.execute(
            "INSERT INTO events (seq, repo_key, event_type, agent_type, status, summary, result) "
            "VALUES (?,?,?,'coding','running','A2A: → coding','')",
            (seq, RK, "autopilot_event"))
        db.commit()


def _seed_messages(tid, specs):
    """specs: [(type, tool, input_json, secs_ago), ...] —— seq 按列表顺序从 1 递增。"""
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM task_messages WHERE task_id=?", (tid,))
        for i, (typ, tool, inp, ago) in enumerate(specs, start=1):
            c.execute(
                "INSERT INTO task_messages (task_id, seq, type, tool, input_json, content, created_at) "
                "VALUES (?,?,?,?,?,'x',?)",
                (tid, i, typ, tool, inp, _iso_ago(ago)))
        db.commit()


def _atomcode_spec(n=31, ago=5):
    """atomcode 事件形态：90 字符截断标签 + arguments 缺省 → input_json="{}"。"""
    return [("tool_use", ATOM_LABEL, "{}", ago) for _ in range(n)]


def _real_repeat_spec(n=8, ago=5):
    return [("tool_use", "bash",
             '{"command": "cd /tmp/qa && grep -n repeated_step src/a.py"}', ago)
            for _ in range(n)]


def _task_errors(tid):
    with db_lock:
        row = db.cursor().execute(
            "SELECT status, errors FROM agent_tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        return None, None
    try:
        return row[0], json.loads(row[1] or "[]")
    except Exception:
        return row[0], []


def _codes(errors):
    return [e.get("error_code") for e in (errors or []) if isinstance(e, dict)]


def _repeated(tid, min_repeats=8, window=960):
    with db_lock:
        return ta.repeated_tool_steps(db.cursor(), tid, window, min_repeats,
                                      now_epoch=time.time())


# ── 判据层：atomcode 形态不命中 ────────────────────────────────

class TestAtomcodeFingerprint:
    def test_31_truncated_terminal_steps_not_repeated(self):
        assert len(ATOM_LABEL) == 90          # 上游截断标签长度不变式
        tid = "t_i5970_atom_31"
        _seed_messages(tid, _atomcode_spec(31))
        assert _repeated(tid) is None

    def test_empty_input_steps_never_collapse(self):
        """入参恒空的 31 步（标签无论是否同前缀）不互相合并成同一指纹。"""
        tid = "t_i5970_atom_prefix"
        label = "terminal: cd /tmp/ci-builder/grape-workspace/repo-checkouts/pr_2919_qa/..."
        specs = [("tool_use", label, "{}", 3) for _ in range(31)]
        specs.extend([("tool_use", label, '{"command": "ls"}', 2)])
        _seed_messages(tid, specs)
        # 尾部只有 1 条非空入参 → 计数 1，远低于阈值
        assert _repeated(tid) is None

    def test_same_truncated_label_different_inputs_not_collapsed(self):
        """同一截断标签但非空入参不同：指纹必须不同，不得合并成同一步。"""
        tid = "t_i5970_atom_diff_input"
        label = "terminal: cd /tmp/ci-builder/grape-workspace/repo-checkouts/pr_2919_qa/..."
        specs = [("tool_use", label, json.dumps({"command": f"cmd-{i}"}), 3)
                 for i in range(31)]
        _seed_messages(tid, specs)
        assert _repeated(tid) is None

    def test_real_identical_steps_still_hit(self):
        tid = "t_i5970_real_hit"
        _seed_messages(tid, _real_repeat_spec(8))
        got = _repeated(tid)
        assert got is not None
        assert got["repeats"] == 8 and got["skipped"] == 0
        assert got["fingerprint"]


# ── 巡检层：不误杀 / 真空转仍命中 ──────────────────────────────

class TestSweepAtomcode:
    def test_no_requeue_for_atomcode_terminal_storm(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "600")
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
        tid, seq = "t_i5970_sweep_atom", SEQ_BASE + 1
        _seed_runtime(busy=1)
        _seed_task(tid, seq, started_secs_ago=1200)
        _seed_messages(tid, _atomcode_spec(31))

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 0

        status, errors = _task_errors(tid)
        assert status == "running"                       # 未被误杀重派
        assert "NO_PROGRESS_REQUEUE" not in _codes(errors)
        assert "NO_PROGRESS_FAILED" not in _codes(errors)

    def test_requeue_still_happens_for_real_repetition(self, monkeypatch):
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "600")
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
        tid, seq = "t_i5970_sweep_real", SEQ_BASE + 2
        _seed_runtime(busy=1)
        _seed_task(tid, seq, started_secs_ago=1200)
        _seed_messages(tid, _real_repeat_spec(8))

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 1

        status, errors = _task_errors(tid)
        assert status == "queued"
        diag = [e for e in errors
                if isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_REQUEUE"][0]
        assert diag["reason"] == "repeated_step"
        assert diag["repeats"] == 8
        assert diag["repeat_skipped"] == 0

    def test_requeue_diagnostic_records_skipped_empty_steps(self, monkeypatch):
        """空入参步被跳过时，诊断要能事后核对跳了多少步（判据本身不变）。"""
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_TIMEOUT", "600")
        monkeypatch.setenv("RUNTIME_NO_PROGRESS_RETRIES", "1")
        tid, seq = "t_i5970_sweep_skip", SEQ_BASE + 3
        _seed_runtime(busy=1)
        _seed_task(tid, seq, started_secs_ago=1200)
        specs = _real_repeat_spec(8, ago=20)
        specs.extend([("tool_use", ATOM_LABEL, "{}", 5),      # 最新一步：空入参（跳过）
                      ("tool_use", ATOM_LABEL, "null", 4)])
        _seed_messages(tid, specs)

        assert scheduler._sweep_no_progress_tasks(now_epoch=time.time()) == 1

        _, errors = _task_errors(tid)
        diag = [e for e in errors
                if isinstance(e, dict) and e.get("error_code") == "NO_PROGRESS_REQUEUE"][0]
        assert diag["reason"] == "repeated_step"
        assert diag["repeats"] == 8
        assert diag["repeat_skipped"] == 2
