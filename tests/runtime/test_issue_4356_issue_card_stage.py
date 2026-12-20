"""Issue #4356（合并 #4354）：建档 INSERT 显式写 issue.stage，阻断新增脏行。

背景：``issue.stage`` 在存量库没有可继承的 DB 默认值（``TEXT DEFAULT 'vod'`` 只在**补列**
那一刻生效），凡列清单不含 ``stage`` 的建档 INSERT，落库即 NULL —— 列表出口随后每请求
归一 vod + 告警。本次按 Spec 补齐三条建档路径，并修掉机械盘点发现的同类兄弟路径

    issues_center._ensure_assignee_task_card   （assignee 通知合成卡）
    issues_center.ensure_issue_task            （webhook 建档）
    routes/tasks.ensure_issue_task             （同构建档副本）
    runtime.public.ensure_issue_card           （最小建档行，_sync_issue_fields(ensure_row=True) 会走到）

Seam：monkeypatch 模块依赖 + 真实 sqlite 落库断言（不比对 SQL 文本，避免「改了文案假绿」）。
"""
from __future__ import annotations

import contextlib
import re
import sqlite3

from src.domains.runtime import issues_center as ic


def _issue_db() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.executescript(
        "CREATE TABLE issue (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, assignee TEXT,"
        " repo_key TEXT, issue_number, title TEXT, task_description TEXT, conversation_id TEXT,"
        " status TEXT, is_subtask_mode INTEGER, parent_issue_number, parent_issue_id TEXT,"
        " org_id TEXT, created_by TEXT, stage TEXT, no_dispatch INTEGER);"
    )
    return c


class _Proxy:
    """把 db.cursor()/commit() 指到 in-memory sqlite（替代域连接代理）。"""

    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return self._conn.cursor()

    def commit(self):
        self._conn.commit()

    def __getattr__(self, item):
        return getattr(self._conn, item)


def _stage_and_status(c, task_id):
    return c.execute("SELECT status, stage FROM issue WHERE id=?", (task_id,)).fetchone()


def test_assignee_task_card_insert_writes_stage(monkeypatch):
    """``_ensure_assignee_task_card``（assignee 通知合成卡）落库 stage 非空。"""
    c = _issue_db()
    monkeypatch.setattr(ic, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(ic, "_rt_db", _Proxy(c))
    monkeypatch.setattr(ic, "_get_issue_subtask_mode", lambda *a, **kw: 0)
    monkeypatch.setattr(ic, "_get_issue_parent", lambda *a, **kw: 0)
    monkeypatch.setattr(ic, "_get_issue_parent_id", lambda *a, **kw: "")

    _card = ic._ensure_assignee_task_card("0", "alice", "gitcode:acme/demo", 0, "t", "d")

    _row = c.execute("SELECT assignee, stage FROM issue WHERE id=?", (_card,)).fetchone()
    assert _row[0] == "alice"
    # #4354 合并后：0 号 assignee 订阅卡属合成卡，显式写专用阶段 synthetic/pr
    #（真实卡缺省 vod；两处建档共用 _stage_for_new_card 单点判定）。
    assert _row[1] == "synthetic/pr", "合成卡建档 INSERT 必须显式写 stage"


def test_issue_center_webhook_insert_writes_stage(monkeypatch):
    """``ensure_issue_task``（webhook 建档）落库 stage 非空。"""
    c = _issue_db()
    monkeypatch.setattr(ic, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(ic, "_rt_db", _Proxy(c))
    monkeypatch.setattr(ic, "_get_issue_title", lambda *a, **kw: "")
    monkeypatch.setattr(ic, "_get_issue_subtask_mode", lambda *a, **kw: 0)
    monkeypatch.setattr(ic, "_get_issue_parent", lambda *a, **kw: 0)
    monkeypatch.setattr(ic, "_get_issue_parent_id", lambda *a, **kw: "")
    monkeypatch.setattr(ic, "_get_user_id_by_gitcode", lambda *a, **kw: 0)
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "get_org_id_by_repo_key", lambda *a, **kw: "")

    _tid = ic.ensure_issue_task("gitcode:acme/demo", 1101, assignee="alice",
                                event_type="issue_opened", sender="alice")

    assert _stage_and_status(c, _tid) == ("active", "vod")


def test_routes_tasks_insert_writes_stage(monkeypatch):
    """``routes/tasks.py`` 的同构建档 INSERT 落库 stage 非空（与 issues_center 同源缺陷）。"""
    from src.domains.runtime.routes import tasks as tasks_mod

    c = _issue_db()
    monkeypatch.setattr(tasks_mod, "db", c)
    monkeypatch.setattr(tasks_mod, "db_lock", contextlib.nullcontext())
    monkeypatch.setattr(tasks_mod, "_get_issue_title", lambda *a, **kw: "")
    monkeypatch.setattr(tasks_mod, "_get_issue_subtask_mode", lambda *a, **kw: 0)
    monkeypatch.setattr(tasks_mod, "_get_issue_parent", lambda *a, **kw: 0)
    monkeypatch.setattr(tasks_mod, "_get_issue_parent_id", lambda *a, **kw: "")
    monkeypatch.setattr(tasks_mod, "_get_user_id_by_gitcode", lambda *a, **kw: 0)
    monkeypatch.setattr(tasks_mod, "_get_gitcode_user_by_user_id", lambda *a, **kw: "")
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(mgmt_public, "repo_org_id_any", lambda *a, **kw: "")

    _tid = tasks_mod.ensure_issue_task("gitcode:acme/demo", 1102, assignee="alice",
                                       event_type="issue_opened", sender="alice")

    assert _stage_and_status(c, _tid) == ("active", "vod")


def test_ensure_issue_card_minimal_insert_writes_stage():
    """``runtime.public.ensure_issue_card`` 的最小建档行同样补 stage（同类兄弟路径）。

    该路径的插入走具名 SQL 注册表 + ``exec_any``（跨域连接由拓扑决定），单测直接断言
    注册串：列清单含 stage 且该列取占位符（由 ensure_issue_card 传参）。
    """
    from src.domains.runtime import public as rt_public

    _sql = rt_public._ANY_QUERIES["issue_card_ensure_insert_plain"]
    _cols = [c.strip() for c in re.search(r"INSERT INTO issue \(([^)]*)\)", _sql).group(1).split(",")]
    _vals = [v.strip() for v in re.search(r"VALUES \(([^)]*)\)", _sql).group(1).split(",")]
    assert "stage" in _cols, "最小建档 INSERT 必须写 stage 列"
    assert len(_cols) == len(_vals), "列清单与占位符数量必须一致"
    # #4354 合并后 stage 改由 ensure_issue_card 按合成/真实卡传参（synthetic/pr | vod），
    # 列值是占位符而非字面量；status 仍固定为 'active'。
    assert _vals[_cols.index("status")] == "'active'"
    assert _vals[_cols.index("stage")] == "?"