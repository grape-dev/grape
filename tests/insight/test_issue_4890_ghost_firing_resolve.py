"""Issue #4890：幽灵 firing 行为级回归。

钉死四条路径（Spec 见 Issue 评论 id=204761240）：
1. 有活动仓库时 `_repo_metrics()` 默认维度必须含 `task_timeout=0.0` / `task_model_config_alert=0.0`
   —— 本轮无命中 → val=0 走 resolved 分支，已 firing 事件下一轮收口（不再等 SQL 计数 >0）。
2. `val is None`（指标键真缺省，如 task_success_rate_mutation 样本不足弹键）→ 已开事件同口径 resolve。
3. 仓库整体静默（维度从 repo_m 消失）→ 已开事件同样 resolve。
4. `_repo_metrics()` 采集失败一轮（_repo_metrics_ok=False）→ 静默兜底禁用，不得误 resolved。
"""
import contextlib
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.insight.observability import alerts as al

REPO = "gitcode:org/ghost-4890"
SILENT_REPO = "gitcode:org/ghost-4890-silent"
TID = "t_4890_%s"


def _clean():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for sql in ("DELETE FROM obs_alert_events",
                    "DELETE FROM agent_tasks WHERE id LIKE 't_4890_%'"):
            with contextlib.suppress(Exception):
                c.execute(sql)
        db.commit()


def _task(tid, repo, status, *, result_text="", errors="",
          completed_min_ago=1, started_min_ago=None):
    from src.kernel.session_manager import db, db_lock
    now = datetime.now(timezone.utc)
    st = (now - timedelta(minutes=started_min_ago)).isoformat() if started_min_ago is not None else None
    ct = (now - timedelta(minutes=completed_min_ago)).isoformat() if completed_min_ago is not None else None
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, prompt, repo_key,"
                  " agent_type, status, created_at, started_at, completed_at, result_text, errors)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (TID % tid, "s-" + tid, 1, "p", repo, "coding", status,
                   (now - timedelta(hours=1)).isoformat(), st, ct, result_text, errors))
        db.commit()


def _events(**kw):
    from src.kernel.session_manager import db, db_lock
    sql = "SELECT * FROM obs_alert_events"
    conds, params = [], []
    for k, v in kw.items():
        conds.append(f"{k}=?")
        params.append(v)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _set_rule(name, **fields):
    from src.kernel.session_manager import db, db_lock
    sets = ", ".join(f"{k}=?" for k in fields)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE obs_alert_rules SET {sets} WHERE name=?", (*fields.values(), name))
        db.commit()
    al._short_cache_clear("rules")


def _insert_firing_event(rule_name, repo, *, value=1.0):
    """直接落一条历史遗留的 firing 事件（模拟幽灵 firing 现场），返回事件 id。"""
    from src.kernel.session_manager import db, db_lock
    rule = next(r for r in al.list_rules() if r["name"] == rule_name)
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status, source,"
            " metric, value, threshold, dim_key, repo_key, first_fired_at, last_seen_at)"
            " VALUES (?,?,?,?,'firing',?,?,?,?,?,?,?,?)",
            (int(rule["id"]), rule_name, "user", rule.get("severity") or "warning",
             al._event_source(rule), rule["metric"], value, float(rule["threshold"]),
             f"repo:{repo}", repo, now, now))
        db.commit()
        return c.lastrowid


def _insert_platform_firing_event(rule_name, *, dim_key="global"):
    from src.kernel.session_manager import db, db_lock
    rule = next(r for r in al.list_rules() if r["name"] == rule_name)
    now = datetime.now(timezone.utc).isoformat()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status, source,"
            " metric, value, threshold, dim_key, repo_key, first_fired_at, last_seen_at)"
            " VALUES (?,?,?,'critical','firing',?,?,?,1.0,?,'',?,?)",
            (int(rule["id"]), rule_name, "platform",
             al._event_source(rule), rule["metric"], float(rule["threshold"]),
             dim_key, now, now))
        db.commit()
        return c.lastrowid


def _only_enable(*names):
    for r in al.list_rules():
        if r["name"] in names:
            _set_rule(r["name"], enabled=1, for_sec=0, repeat_sec=0, notify_channels="",
                      aggregate_mode="none", aggregate_window_sec=0, notify_window_json="",
                      escalate_json="")
        else:
            _set_rule(r["name"], enabled=0)


@pytest.fixture(autouse=True)
def _setup():
    from src.kernel.session_manager import db, db_lock
    _clean()
    al.seed_rules()
    with db_lock:
        c = db.cursor()
        c.execute(
            "SELECT name, enabled, for_sec, repeat_sec, notify_channels, aggregate_mode, "
            "aggregate_window_sec, notify_window_json, escalate_json FROM obs_alert_rules")
        saved = c.fetchall()
    _only_enable()
    from src.domains.insight.observability.alert_policy import AGGREGATOR
    AGGREGATOR.clear()
    al._pending.clear()
    try:
        yield
    finally:
        for name, enabled, for_sec, repeat_sec, notify_channels, aggregate_mode, window_sec, window_json, escalate_json in saved:
            _set_rule(name, enabled=enabled, for_sec=for_sec, repeat_sec=repeat_sec,
                      notify_channels=notify_channels, aggregate_mode=aggregate_mode,
                      aggregate_window_sec=window_sec, notify_window_json=window_json,
                      escalate_json=escalate_json)
        _clean()


class TestDefaultDims:
    def test_active_repo_default_dims_include_new_keys(self):
        _task("run", REPO, "running", started_min_ago=40)
        m = al._repo_metrics()
        assert m.get(REPO, {}).get("task_timeout") == 0.0
        assert m.get(REPO, {}).get("task_model_config_alert") == 0.0

    def test_timeout_hit_accumulates_not_overwritten(self):
        _task("to", REPO, "failed",
              result_text="task timed out after 3600s (attempts: 2, retries: 1)")
        m = al._repo_metrics()
        assert m.get(REPO, {}).get("task_timeout") == 1.0


class TestKeyMissingResolves:
    """路径①：有活动仓库 + 键缺省 → 已 firing 事件下一轮 resolve。"""

    def test_timeout_event_resolves_when_no_hits(self):
        _only_enable("task_timeout")
        _task("to", REPO, "failed",
              result_text="task timed out after 3600s (attempts: 2, retries: 1)")
        r1 = al.evaluate_rules()
        assert r1["fired"] >= 1, r1
        assert len(_events(rule_name="task_timeout", status="firing", repo_key=REPO)) == 1

        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET result_text='', errors='' WHERE id=?",
                      (TID % "to",))
            db.commit()
        al.evaluate_rules()
        assert len(_events(rule_name="task_timeout", status="firing", repo_key=REPO)) == 0
        evs = _events(rule_name="task_timeout", status="resolved", repo_key=REPO)
        assert len(evs) == 1 and evs[0]["resolved_at"], evs

    def test_model_config_event_resolves_when_no_hits(self):
        """task_model_config_alert 走同一口径（不允许只修一条规则）。"""
        _only_enable("task_model_config_alert")
        _task("mc", REPO, "failed",
              errors='[{"sig": "MODEL_CONFIG_ALERT", "escalated": true}]')
        r1 = al.evaluate_rules()
        assert r1["fired"] >= 1, r1
        assert len(_events(rule_name="task_model_config_alert", status="firing",
                           repo_key=REPO)) == 1

        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE agent_tasks SET result_text='', errors='' WHERE id=?",
                      (TID % "mc",))
            db.commit()
        al.evaluate_rules()
        assert len(_events(rule_name="task_model_config_alert", status="firing",
                           repo_key=REPO)) == 0
        assert len(_events(rule_name="task_model_config_alert", status="resolved",
                           repo_key=REPO)) == 1

    def test_val_none_resolves_open_event(self):
        """路径②：val is None（键真缺省）→ 已开事件同口径收口。

        用 task_success_rate_mutation 样本不足弹键构造真实 val=None：
        仓库有终态活动（维度在集合里）但两窗口样本 < MUTATION_MIN_SAMPLES → 键被 pop。
        """
        _only_enable("task_success_rate_drop")
        _task("one", REPO, "completed")
        m = al._repo_metrics()
        assert REPO in m and "task_success_rate_mutation" not in m[REPO]

        _insert_firing_event("task_success_rate_drop", REPO, value=-0.5)
        al.evaluate_rules()
        assert len(_events(rule_name="task_success_rate_drop", status="firing")) == 0
        assert len(_events(rule_name="task_success_rate_drop", status="resolved")) == 1

    def test_platform_val_none_keeps_firing(self):
        """平台指标键缺失（采集失败/无数据）不得把已 firing 平台事件误收口。"""
        _only_enable("runtime_disk_pressure_warning")
        _insert_platform_firing_event("runtime_disk_pressure_warning")

        orig = al._platform_metrics
        al._platform_metrics = dict
        try:
            al.evaluate_rules()
        finally:
            al._platform_metrics = orig
        assert len(_events(rule_name="runtime_disk_pressure_warning", status="firing")) == 1
        assert len(_events(rule_name="runtime_disk_pressure_warning", status="resolved")) == 0

    def test_val_none_pending_semantics_kept(self):
        """pending 清理语义保持：缺省轮 pending 被清，恢复后首轮不得直接满足 for_sec。"""
        _only_enable("task_timeout")
        _task("run", REPO, "running", started_min_ago=40)
        al._pending[f"task_timeout|repo:{REPO}"] = (
            datetime.now(timezone.utc).timestamp() - 9999)
        al.evaluate_rules()
        assert f"task_timeout|repo:{REPO}" not in al._pending


class TestRepoSilenceResolves:
    """路径③：仓库整体静默（维度从 repo_m 消失）→ 已开事件 resolve。"""

    def test_silent_repo_open_event_resolves(self):
        _only_enable("task_timeout")
        _insert_firing_event("task_timeout", SILENT_REPO)
        al.evaluate_rules()
        evs = _events(rule_name="task_timeout", status="resolved", repo_key=SILENT_REPO)
        assert len(evs) == 1 and evs[0]["resolved_at"], evs
        assert len(_events(rule_name="task_timeout", status="firing", repo_key=SILENT_REPO)) == 0

    def test_collection_failure_round_keeps_firing(self):
        """采集失败一轮不得误 resolved（_repo_metrics_ok=False 禁用静默兜底）。"""
        _only_enable("task_timeout")
        _insert_firing_event("task_timeout", SILENT_REPO)

        def _boom(_bound):
            raise RuntimeError("simulated metrics outage (#4890)")

        orig = al._rt_alerts.alerts_task_inflight
        al._rt_alerts.alerts_task_inflight = _boom
        try:
            al.evaluate_rules()
            assert al._repo_metrics_ok is False
            assert len(_events(rule_name="task_timeout", status="firing",
                               repo_key=SILENT_REPO)) == 1, \
                "采集失败的一轮不得把开放事件误收口为 resolved"
        finally:
            al._rt_alerts.alerts_task_inflight = orig
        al.evaluate_rules()
        assert len(_events(rule_name="task_timeout", status="firing",
                           repo_key=SILENT_REPO)) == 0

    def test_partial_out_failure_does_not_resolve_present_repo(self):
        """部分 out 已写入后采集失败：未命中 else 分支不得收口。"""
        _only_enable("task_timeout")
        _task("run", REPO, "running", started_min_ago=40)
        _insert_firing_event("task_timeout", REPO)

        def _boom(_cutoff):
            raise RuntimeError("simulated terminal metrics failure (#4890)")

        orig = al._rt_alerts.alerts_task_terminal
        al._rt_alerts.alerts_task_terminal = _boom
        try:
            al.evaluate_rules()
            assert al._repo_metrics_ok is False
            assert len(_events(rule_name="task_timeout", status="firing",
                               repo_key=REPO)) == 1
        finally:
            al._rt_alerts.alerts_task_terminal = orig
        al.evaluate_rules()
        assert len(_events(rule_name="task_timeout", status="firing", repo_key=REPO)) == 0

    def test_inner_metric_failure_keeps_firing(self):
        """单项指标查询失败同样置 _repo_metrics_ok=False，不得收口已开事件。"""
        _only_enable("task_timeout")
        _task("run", REPO, "running", started_min_ago=40)
        _insert_firing_event("task_timeout", REPO)

        def _boom(_cutoff):
            raise RuntimeError("simulated sandbox metrics failure (#4890)")

        orig = al._rt_alerts.alerts_sandbox_setup_metrics
        al._rt_alerts.alerts_sandbox_setup_metrics = _boom
        try:
            al.evaluate_rules()
            assert al._repo_metrics_ok is False
            assert len(_events(rule_name="task_timeout", status="firing",
                               repo_key=REPO)) == 1
        finally:
            al._rt_alerts.alerts_sandbox_setup_metrics = orig

    def test_val_none_closeout_blocked_on_collection_failure(self):
        """val is None 路径同样受采集失败保护，不得误收口。"""
        _only_enable("task_success_rate_drop")
        _task("run", REPO, "running", started_min_ago=40)
        _insert_firing_event("task_success_rate_drop", REPO, value=-0.5)

        def _boom(_cutoff):
            raise RuntimeError("simulated terminal metrics failure (#4890)")

        orig = al._rt_alerts.alerts_task_terminal
        al._rt_alerts.alerts_task_terminal = _boom
        try:
            al.evaluate_rules()
            assert al._repo_metrics_ok is False
            assert len(_events(rule_name="task_success_rate_drop", status="firing",
                               repo_key=REPO)) == 1
        finally:
            al._rt_alerts.alerts_task_terminal = orig
