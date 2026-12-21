"""Issue #5484：obs「completed-no-handoff」规则（指标 + 种子规则 + 事件生命周期）。

钉死三件事：

1. 指标口径 = 「完成时点缺交接」的任务数（按仓库，窗口 1 小时）：
   只数 ``status='completed'`` 且 errors 里有 ``HANDOFF_MISSING`` 标记的任务
   （标记由 handoff 自动补派链路在完成时点写入，开关关闭也写——缺交接是事实）；
   失败任务、无标记任务、窗口外的完成都不计；
2. 种子规则 ``completed_no_handoff`` 字段与需求一致（user 级 / gt 0 / 1h 窗口）；
3. **驾驶舱可见且能回落**：命中出 firing 的 obs_alert_events（repo 维度），
   完成滑出窗口后转 resolved。
"""
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)

os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.api.db_setup import init_database

init_database()

from src.domains.insight.observability import alerts as al
from src.domains.runtime import public as runtime_public
from src.kernel.session_manager import db, db_lock

RULE = "completed_no_handoff"
REPO = "gitcode:cno/repo"
MARKER = '{"error_code": "HANDOFF_MISSING", "status": "compensated"}'


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM obs_alert_events WHERE rule_name=?", (RULE,))
        db.commit()


def _set_rule(**fields):
    sets = ", ".join(f"{k}=?" for k in fields)
    with db_lock:
        c = db.cursor()
        c.execute(f"UPDATE obs_alert_rules SET {sets} WHERE name=?", (*fields.values(), RULE))
        db.commit()


def _insert(seq, *, status="completed", errors=MARKER, minutes_ago=0):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    tid = f"t_cno_{seq}"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE id=?", (tid,))
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "prompt, status, issue_id, started_at, completed_at, errors) "
            "VALUES (?, 'sess', 1, ?, 'coding', 'p', ?, '#1', ?, ?, ?)",
            (tid, REPO, status, ts, ts, errors))
        db.commit()
    return tid


def _events(**kw):
    sql = "SELECT * FROM obs_alert_events WHERE rule_name=?"
    params = [RULE]
    for k, v in kw.items():
        sql += f" AND {k}=?"
        params.append(v)
    with db_lock:
        c = db.cursor()
        c.execute(sql, tuple(params))
        cols = [d[0] for d in c.description]
        return [dict(zip(cols, r)) for r in c.fetchall()]


def _setup():
    _clean()
    al.seed_rules()
    _set_rule(for_sec=0, threshold=0, window_sec=3600, enabled=1)
    al._pending.clear()


def _teardown():
    al._pending.clear()
    _clean()


def _cutoff():
    return (datetime.now(timezone.utc) - timedelta(
        seconds=al.COMPLETED_NO_HANDOFF_WINDOW_SEC)).isoformat()


def _count(cutoff):
    """生产口径计数：存在期与统计窗口取同一截点（只统计窗口内命中）。"""
    return runtime_public.alerts_completed_no_handoff_split(cutoff, cutoff)


class TestMetric:
    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_completed_task_with_marker_is_counted(self):
        _insert(1)
        assert _count(_cutoff()) == [(REPO, 1)]
        assert al._repo_metrics()[REPO]["completed_no_handoff"] == 1.0

    def test_task_without_marker_is_not_counted(self):
        _insert(2, errors="")
        assert _count(_cutoff()) == []
        assert al._repo_metrics().get(REPO, {}).get("completed_no_handoff") == 0.0

    def test_failed_task_with_marker_is_not_counted(self):
        """只有「完成」才计入；失败任务缺交接不是本规则口径（另有失败率规则）。"""
        _insert(3, status="failed")
        assert _count(_cutoff()) == []

    def test_completion_outside_window_is_not_counted(self):
        _insert(4, minutes_ago=120)
        assert _count(_cutoff()) == []

    def test_counts_all_marker_statuses(self):
        """开关关闭（status=disabled）也算「完成时点缺交接」的事实。"""
        _insert(5, errors='{"error_code": "HANDOFF_MISSING", "status": "disabled"}')
        _insert(6, errors='{"error_code": "HANDOFF_MISSING", "status": "failed"}')
        assert _count(_cutoff()) == [(REPO, 2)]

    # ---- Issue #7026：口径 = 缺交接且未恢复（已自愈不计入） ----

    def test_recovered_task_is_not_counted(self):
        """缺交接 → 续跑轮成功交棒（带 HANDOFF_RECOVERED）→ 不再计入（指标 0）。"""
        _insert(7, errors=(
            '[{"error_code": "HANDOFF_MISSING", "attempt": 1},'
            ' {"error_code": "HANDOFF_RECOVERED", "from": "a2a_event", "attempt": 1}]'))
        assert _count(_cutoff()) == []

    def test_recovered_event_resolves(self):
        """已自愈任务主体 → 指标 0 → 事件走 resolved（噪声收口）。"""
        _insert(8, errors=(
            '[{"error_code": "HANDOFF_MISSING", "attempt": 1},'
            ' {"error_code": "HANDOFF_RECOVERED", "from": "a2a_event", "attempt": 1}]'))
        al.evaluate_rules()
        assert _events(status="firing") == []

    def test_true_broken_chain_still_counted(self):
        """真断链仍计入：续跑被跳过（RESUME_SKIPPED，无 RECOVERED）。"""
        _insert(9, errors=(
            '[{"error_code": "HANDOFF_MISSING", "attempt": 1},'
            ' {"error_code": "HANDOFF_RESUME_SKIPPED", "reason": "engine_no_resume"}]'))
        assert _count(_cutoff()) == [(REPO, 1)]

    def test_resume_failed_without_recovered_still_counted(self):
        """续跑轮仍未交棒（只有 MISSING，无 RECOVERED）→ 仍计入。"""
        _insert(10, errors='[{"error_code": "HANDOFF_MISSING", "attempt": 2}]')
        assert _count(_cutoff()) == [(REPO, 1)]

    def test_mixed_recovered_and_broken_counts_only_broken(self):
        _insert(17, errors=(
            '[{"error_code": "HANDOFF_MISSING", "attempt": 1},'
            ' {"error_code": "HANDOFF_RECOVERED", "from": "issue_waiting"}]'))
        _insert(18, errors='[{"error_code": "HANDOFF_MISSING", "attempt": 1}]')
        assert _count(_cutoff()) == [(REPO, 1)]


class TestSeedRule:
    def test_rule_definition_matches_spec(self):
        rule = next(r for r in al.SEED_RULES if r["name"] == RULE)
        assert rule["metric"] == "completed_no_handoff"
        assert rule["comparator"] == "gt"
        assert rule["threshold"] == 0
        assert rule["window_sec"] == al.COMPLETED_NO_HANDOFF_WINDOW_SEC == 3600
        assert rule["level"] == "user", "按仓库维度记账，驾驶舱/仓库视图可见"
        assert rule["severity"] == "warning"
        assert rule["seed_source"] == "GrapeCompletedNoHandoff"
        assert int(rule.get("enabled", 1)) == 1

    def test_seed_description_matches_implementation(self):
        """Issue #7026：描述不得声称「平台默认已自动补派下游」（主线无该实现），
        且写明兜底 = 原会话续跑一次、已自愈不计入。"""
        rule = next(r for r in al.SEED_RULES if r["name"] == RULE)
        desc = rule["description"]
        assert "自动补派下游" not in desc
        assert "续跑" in desc and "自愈" in desc

    def test_docs_metric_wording_matches_code_signatures(self):
        """文档口径与代码签名一致：HANDOFF_MISSING/HANDOFF_RECOVERED，无幻影签名。"""
        doc = os.path.join(ROOT, "docs", "weekly-13", "handoff-completion-check.md")
        text = open(doc, encoding="utf-8").read()
        assert "COMPLETED_NO_HANDOFF" not in text
        assert "HANDOFF_MISSING" in text and "HANDOFF_RECOVERED" in text
        assert runtime_public.HANDOFF_RECOVERED_SIGNATURE == "HANDOFF_RECOVERED"

    def test_seed_migrates_only_legacy_description(self):
        """Issue #7026：存量行按旧文案定向迁移；运维改过的描述不被覆盖。"""
        legacy = ("近 1 小时同仓库有任务自报完成但既没交下一棒、也没挂待审核/待澄清"
                  "（平台默认已自动补派下游；计数持续升高说明补派失败或无托管身份，需人工核查）")
        custom = "本仓库自定义描述"
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM obs_alert_rules WHERE name=?", (RULE,))
            c.execute(
                "INSERT INTO obs_alert_rules (name, kind, level, metric, comparator, threshold,"
                " window_sec, for_sec, severity, dim_filter, enabled, notify_channels,"
                " description, seed_source) VALUES (?,?,?,?,?,?,?,?,?,'',1,'',?,?)",
                (RULE, "metric", "user", RULE, "gt", 0, 3600, 0, "warning",
                 legacy, "GrapeCompletedNoHandoff"))
            db.commit()
        assert al.seed_rules() >= 1
        row = next(r for r in al.list_rules() if r["name"] == RULE)
        assert "自动补派下游" not in row["description"] and "续跑" in row["description"]
        assert al.seed_rules() == 0, "已迁移后不再重复计入"

        _set_rule(description=custom)
        al.seed_rules()
        row = next(r for r in al.list_rules() if r["name"] == RULE)
        assert row["description"] == custom

    def test_seed_is_idempotent(self):
        with db_lock:
            db.cursor().execute("DELETE FROM obs_alert_rules WHERE name=?", (RULE,))
            db.commit()
        assert al.seed_rules() >= 1
        assert al.seed_rules() == 0
        row = next(r for r in al.list_rules() if r["name"] == RULE)
        assert row["metric"] == "completed_no_handoff" and int(row["enabled"]) == 1


class TestLifecycle:
    def setup_method(self):
        _setup()

    def teardown_method(self):
        _teardown()

    def test_rule_fires_per_repo_event(self):
        _insert(11)
        al.evaluate_rules()
        firing = _events(status="firing")
        assert len(firing) == 1, firing
        ev = firing[0]
        assert ev["level"] == "user"
        assert ev["repo_key"] == REPO
        assert ev["dim_key"] == f"repo:{REPO}"
        assert float(ev["value"]) == 1.0
        assert ev["threshold"] == 0.0

    def test_rule_count_accumulates(self):
        _insert(12)
        _insert(13)
        al.evaluate_rules()
        firing = _events(status="firing")
        assert len(firing) == 1 and float(firing[0]["value"]) == 2.0

    def test_resolves_when_completion_leaves_window(self):
        tid = _insert(14)
        _insert(15, status="running", errors="")   # 仓库仍有活动 → 维度继续参与求值
        al.evaluate_rules()
        assert len(_events(status="firing")) == 1
        old = (datetime.now(timezone.utc) - timedelta(minutes=120)).isoformat()
        with db_lock:
            db.cursor().execute("UPDATE agent_tasks SET completed_at=? WHERE id=?", (old, tid))
            db.commit()
        al.evaluate_rules()
        assert _events(status="firing") == [], "完成滑出窗口后必须收口"
        assert len(_events(status="resolved")) == 1

    def test_resolves_after_completion_leaves_window_without_repo_activity(self):
        """P1 回归：仓库无后续活动时，存在期维度按 0 值求值 → 必须 resolved。

        真实场景是告警仓库完成任务后不再产生任何指标；旧实现只遍历本轮有指标的
        仓库，维度消失后事件永久 firing。存在期（2h）比统计窗口（1h）长，完成滑出
        窗口后仍参与求值，值 0 → resolved。
        """
        tid = _insert(16)
        al.evaluate_rules()
        assert len(_events(status="firing")) == 1
        old = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat()
        with db_lock:
            db.cursor().execute("UPDATE agent_tasks SET completed_at=? WHERE id=?", (old, tid))
            db.commit()
        al.evaluate_rules()
        assert _events(status="firing") == [], "存在期内滑出统计窗口必须收口"
        assert len(_events(status="resolved")) == 1
