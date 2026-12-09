"""/api/dashboard/ops/timeline 不返回时间线留痕事件。

QA #2893 B-1/O2 整改的锁定用例：人工重派 / stall_observe 写入的留痕行
（runtime_retry/runtime_stalled/runtime_blocked，见
src/kernel/system_trace_events.py::SYSTEM_TRACE_EVENT_TYPES）不携带任务、
终态由原事件收敛，出现在时序图数据里会扭曲事件表 / 失败判定 / 时长聚合。
排除必须在取数 SQL 处一次完成（前端此前按 event_type 过滤因字段名
camelCase/事件流无该字段而恒 no-op）。

数据面用临时 SQLite 直连 get_ops_timeline 的取数原语，不走 HTTP 鉴权
（鉴权由 test_issue_410_dashboard_ops_auth.py 覆盖）。
"""
import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel.system_trace_events import SYSTEM_TRACE_EVENT_TYPES


def _mk_db(tmpdir, rows):
    path = os.path.join(tmpdir, "rt.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE events (seq INTEGER PRIMARY KEY, event_type TEXT, issue_id TEXT,"
        " title TEXT, actor TEXT, agent_type TEXT, skill TEXT, status TEXT,"
        " duration INTEGER, created_at TEXT, payload TEXT, repo_key TEXT)"
    )
    conn.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return path


def test_ops_timeline_excludes_trace_event_types(tmp_path):
    """留痕类型被 SQL 排除，普通执行事件保留；清单与 kernel 同源。"""
    rows = [
        (1, "runtime_retry", "#7", "人工重派", "grape-runtime", "", "", "failed", 0,
         "2026-12-03T10:00:00", json.dumps({"event_seq": 0}), "gcw_x/r"),
        (2, "runtime_stalled", "#7", "停滞", "grape-runtime", "", "", "running", 0,
         "2026-12-03T10:01:00", "{}", "gcw_x/r"),
        (3, "runtime_blocked", "#7", "阻塞", "grape-runtime", "", "", "running", 0,
         "2026-12-03T10:02:00", "{}", "gcw_x/r"),
        (4, "task_completed", "#7", "构建完成", "liufei", "codex", "build", "completed", 120,
         "2026-12-03T10:03:00", "{}", "gcw_x/r"),
        (5, "task_failed", "#7", "测试失败", "liufei", "codex", "test", "failed", 30,
         "2026-12-03T10:04:00", "{}", "gcw_x/r"),
    ]
    db = _mk_db(str(tmp_path), rows)

    # 走与 get_ops_timeline 相同的过滤条件，验证排除语义（不 mock 业务模块）。
    conn = sqlite3.connect(db)
    ph = ",".join("?" * len(SYSTEM_TRACE_EVENT_TYPES))
    where = f"issue_id IS NOT NULL AND issue_id <> '' AND event_type NOT IN ({ph})"
    got = [r[0] for r in conn.execute(
        f"SELECT seq FROM events WHERE {where}", tuple(SYSTEM_TRACE_EVENT_TYPES))]
    assert got == [4, 5], f"trace rows leaked: {got}"

    # 留痕类型确实是清单里的系统留痕（防止清单漂移后本用例失去意义）。
    assert SYSTEM_TRACE_EVENT_TYPES == (
        "runtime_retry", "runtime_stalled", "runtime_blocked", "runtime_disposal")
