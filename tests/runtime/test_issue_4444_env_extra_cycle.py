"""Issue #4444：token 轮换不得把 env_extra 信封降级为明文 / 周期增量修复与观测。

覆盖：
- 写入回归：#3770 收口在本基线已生效——轮换后列仍为 enc:v1 信封；加密失败不回写明文。
- 周期增量：`sweep_env_extra_plaintext_rows` 有界多批修复存量明文行，失败行保留原值；
  Gauge `grape_env_extra_plaintext_rows_remaining` 反映当前存量（收敛后为 0）。
- 并发安全（QA #4444 Required-1）：批处理回写带原值 CAS，token 轮换期间不覆盖新信封；
- 可定位（QA #4444 Required-2）：失败行 id 汇总（≤20）进 `[4444-sweep]` 日志；
- 调度：`_env_extra_reenencrypt_due` 按小时间隔判定（间隔常量单点定义在 scheduler）。
- 读侧告警：按行（task）去重、附 agent 归属、文案不含值、节流表有界且带聚合上限。
- 断言口径：sweep/Gauge 是全局计数，一律用调用前后快照 delta 对账，不写死绝对数。
"""
import json
import os
import sys
import uuid

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock
from src.domains.runtime.engine import service
from src.domains.runtime.engine import env_extra_security as sec
from src.domains.runtime.engine.env_extra_security import (
    ENVELOPE_PREFIX, decrypt_env_extra, encrypt_env_extra,
)

REPO = "gitcode:owner/test-4444-envextra"


class _Capture:
    def __init__(self):
        self.warnings = []

    def warning(self, msg, *a):
        self.warnings.append(msg % a if a else msg)

    def info(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass

    def debug(self, *a, **k):
        pass


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM devops_agent_session WHERE repo_key=?", (REPO,))
        c.execute("DELETE FROM session_api_tokens WHERE repo_key=?", (REPO,))
        db.commit()


def setup_function():
    _clean()
    sec.reset_plaintext_alert_throttle()


def teardown_function():
    _clean()
    sec.reset_plaintext_alert_throttle()


def _insert_plaintext_row(raw: str, agent_type: str = "coding") -> str:
    tid = f"t_4444{uuid.uuid4().hex[:8]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, repo_key, agent_type, "
            "skill, prompt, env_extra, status) VALUES (?,?,?,?,?,?,?,?,'completed')",
            (tid, f"ses-{tid}", 0, REPO, agent_type, "i4444skill", "p", raw))
        db.commit()
    return tid


def _raw_env_extra(task_id: str):
    with db_lock:
        row = db.cursor().execute(
            "SELECT env_extra FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    return row[0] if row else None


@pytest.fixture
def outcomes(monkeypatch):
    """替换计数转发，断言 outcome 序列（指标本体另有用例）。"""
    seen = []
    monkeypatch.setattr(sec, "_record_plaintext", lambda outcome: seen.append(outcome))
    return seen


def _gauge_value():
    from src.domains.insight import observability as obs
    return obs.registry.get_sample_value(obs.ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC)


def _acceptance_sql_count() -> int:
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE repo_key=? "
            "AND env_extra IS NOT NULL AND env_extra<>'' "
            "AND env_extra NOT LIKE 'enc:v1:%'", (REPO,)).fetchone()
    return int(row[0] or 0)


def _global_plaintext_count() -> int:
    """与 sweep 内部计数同口径的**全局**快照（不分 repo）。

    Minor #4444：sweep / ``_count_env_extra_plaintext_rows()`` 是全局口径，共享库里
    可能已有其它明文行；断言一律用「调用前后快照 delta」，不写死绝对数。
    """
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM agent_tasks WHERE env_extra IS NOT NULL "
            "AND env_extra<>'' AND env_extra NOT LIKE 'enc:v1:%'").fetchone()
    return int(row[0] or 0)


# ---------- 周期增量修复 ----------

def test_sweep_heals_plaintext_rows_and_zeroes_gauge(outcomes):
    ids = [_insert_plaintext_row(json.dumps({"SECRET_AK": f"legacy-{i}"})) for i in range(3)]
    sealed_raw = encrypt_env_extra({"A": "already"})
    sealed = _insert_plaintext_row(sealed_raw)
    empty = _insert_plaintext_row("")
    assert _acceptance_sql_count() == 3

    before = _global_plaintext_count()
    res = service.sweep_env_extra_plaintext_rows()
    after = _global_plaintext_count()

    assert before - after >= 3, "本单 3 行明文必须全部收敛"
    assert res["healed"] == before - after, "healed 与实际收敛行数对账"
    assert res["failed"] == 0 and res["skipped"] == 0
    assert res["remaining"] == after, "remaining 是全局快照，不是本单行数"
    assert _acceptance_sql_count() == 0
    assert _gauge_value() == after, "Gauge 反映全局存量"
    for tid in ids:
        raw = _raw_env_extra(tid)
        assert raw.startswith(ENVELOPE_PREFIX)
        assert decrypt_env_extra(raw)["SECRET_AK"].startswith("legacy-")
    assert _raw_env_extra(sealed) == sealed_raw, "已加密行不得被二次改写"
    assert _raw_env_extra(empty) == "", "空行不参与明文口径"


def test_sweep_keeps_failed_rows_and_reports_remaining(monkeypatch, outcomes):
    bad = json.dumps({"SECRET_AK": "boom-4444"})
    bad_id = _insert_plaintext_row(bad)
    good_id = _insert_plaintext_row(json.dumps({"SECRET_AK": "ok-4444"}))
    orig = sec.encrypt_env_extra

    def _flaky(env):
        if env.get("SECRET_AK") == "boom-4444":
            raise RuntimeError("kms down")
        return orig(env)

    monkeypatch.setattr(sec, "encrypt_env_extra", _flaky)

    before = _global_plaintext_count()
    res = service.sweep_env_extra_plaintext_rows()
    after = _global_plaintext_count()

    assert res["healed"] >= 1
    assert res["failed"] == 1
    assert after <= before - 1
    assert res["remaining"] == after
    assert _gauge_value() == after
    assert _acceptance_sql_count() == 1
    assert res["failed_ids"] == [bad_id], "失败行 id 必须随返回值上报（可定位）"
    assert _raw_env_extra(bad_id) == bad, "失败行必须保留原值（不丢凭据）"
    assert _raw_env_extra(good_id).startswith(ENVELOPE_PREFIX)
    assert "heal_failed" in outcomes


def test_sweep_logs_failed_row_ids_for_oncall(monkeypatch):
    """QA #4444 Required-2：告警指引值班查 `[4444-sweep]` 日志——日志必须带失败行 id。"""
    logs = _Capture()
    logs.info = lambda *a, **k: logs.warnings.append(a[0] % a[1:] if len(a) > 1 else a[0])
    monkeypatch.setattr(service, "log", logs)
    bad_id = _insert_plaintext_row(json.dumps({"SECRET_AK": "boom-4444-log"}))

    def _always_fail(env):
        raise RuntimeError("kms down")

    monkeypatch.setattr(sec, "encrypt_env_extra", _always_fail)

    service.sweep_env_extra_plaintext_rows()

    sweep_lines = [w for w in logs.warnings if "[4444-sweep]" in w]
    assert sweep_lines, "sweep 必须留 [4444-sweep] 日志"
    assert any(bad_id in line for line in sweep_lines), "失败行 id 必须出现在日志里"
    assert any("需人工介入" in line for line in sweep_lines), "失败日志需给出处置指引"
    assert len([w for w in logs.warnings if "需人工介入" in w]) == 1, "失败汇总只打一条"


def test_sweep_is_bounded_by_max_batches():
    for i in range(5):
        _insert_plaintext_row(json.dumps({"K": f"v{i}"}))

    before = _global_plaintext_count()
    res = service.sweep_env_extra_plaintext_rows(batch_size=2, max_batches=1)
    after = _global_plaintext_count()

    assert res["batches"] == 1, "单轮受 max_batches 约束"
    assert res["healed"] == 2
    assert after == before - 2
    assert res["remaining"] == after, "剩余行留待下一周期"


def test_sweep_no_plaintext_rows_keeps_gauge_zero():
    _insert_plaintext_row(encrypt_env_extra({"A": "1"}))
    before = _global_plaintext_count()
    res = service.sweep_env_extra_plaintext_rows()
    after = _global_plaintext_count()
    assert res["healed"] == before - after
    assert res["remaining"] == after
    assert _gauge_value() == after


def test_sweep_cas_does_not_overwrite_concurrent_rotation(monkeypatch, outcomes):
    """QA #4444 Required-1：sweep 读到旧明文后、回写前若 token 轮换写入新信封，

    回写必须因原值 CAS 未命中而放弃——否则 env 快照回退成已作废 token（#990 症状）。
    """
    tid = _insert_plaintext_row(json.dumps({"GRAPE_SESSION_TOKEN": "tk_old4444"}))
    rotated = encrypt_env_extra({"GRAPE_SESSION_TOKEN": "tk_new4444"})
    orig = sec.encrypt_env_extra

    def _rotate_then_seal(env):
        # 模拟并发轮换：sweep 已读到旧明文，此刻另一路径（sync_task_session_token）
        # 用新信封整行回写并提交。
        with db_lock:
            db.cursor().execute(
                "UPDATE agent_tasks SET env_extra=? WHERE id=?", (rotated, tid))
            db.commit()
        return orig(env)

    monkeypatch.setattr(sec, "encrypt_env_extra", _rotate_then_seal)

    res = service.sweep_env_extra_plaintext_rows()

    assert res["healed"] == 0, "CAS 未命中不得计 healed"
    assert res["skipped"] == 1, "rowcount=0 计 heal_skipped"
    assert "heal_skipped" in outcomes
    assert _raw_env_extra(tid) == rotated, "并发轮换写入的新信封不得被旧快照覆盖"
    assert decrypt_env_extra(_raw_env_extra(tid))["GRAPE_SESSION_TOKEN"] == "tk_new4444"


# ---------- 指标注册 ----------

def test_plaintext_rows_gauge_registered_and_settable():
    from src.domains.insight import observability as obs
    assert obs.ENV_EXTRA_PLAINTEXT_ROWS_GAUGE_METRIC == "grape_env_extra_plaintext_rows_remaining"
    obs.set_env_extra_plaintext_rows(7)
    assert _gauge_value() == 7
    obs.set_env_extra_plaintext_rows(-3)
    assert _gauge_value() == 0, "负值归 0"


# ---------- 调度到期判定 ----------

def test_reenencrypt_due_respects_hourly_interval():
    from src.domains.runtime.engine import scheduler
    # Minor #4444：间隔常量单点定义在 scheduler，service 不得再声明一份（死常量）
    assert not hasattr(service, "ENV_EXTRA_REENCRYPT_INTERVAL_SEC")
    interval = scheduler._ENV_EXTRA_REENCRYPT_INTERVAL_SEC
    assert interval == 3600
    scheduler._last_env_extra_reenencrypt_at = 0.0
    assert scheduler._env_extra_reenencrypt_due(1000.0) is True
    assert scheduler._env_extra_reenencrypt_due(1001.0) is False
    assert scheduler._env_extra_reenencrypt_due(1000.0 + interval) is True


# ---------- 读侧告警按行去重 + agent 归属 ----------

def test_alert_deduped_per_row_and_carries_agent(monkeypatch):
    logs = _Capture()
    monkeypatch.setattr(sec, "log", logs)
    monkeypatch.setenv("GRAPE_HOSTNAME", "ecs-grape-master-001")
    plain = json.dumps({"MY_API_KEY": "sek-4444-leak"})

    decrypt_env_extra(plain, task_id="t_row_a", agent_type="qa", plaintext_policy="report")
    decrypt_env_extra(plain, task_id="t_row_a", agent_type="qa", plaintext_policy="report")
    assert len(logs.warnings) == 1, "同一任务每小时最多 1 条"

    decrypt_env_extra(plain, task_id="t_row_b", agent_type="coding", plaintext_policy="report")
    assert len(logs.warnings) == 2, "不同任务各自可观测"

    text = logs.warnings[1]
    assert "agent=coding" in text
    assert "row=t_row_b" in text
    assert "sek-4444-leak" not in text, "告警不得输出凭据值"


def test_alert_throttle_table_bounded_and_prunes_expired():
    """Minor #4444：节流粒度细到行后，节流表必须有上界且淘汰窗口外 key。

    否则长跑进程的内存随（历史上出现过的）明文行 id 无界增长。
    """
    sec.reset_plaintext_alert_throttle()
    now = 10_000.0
    for i in range(sec.PLAINTEXT_ALERT_MAX_KEYS + 25):
        assert sec._plaintext_alert_allowed(f"h{i}", "agent_tasks", "t0", now=now)
    assert len(sec._plaintext_alert_at) == sec.PLAINTEXT_ALERT_MAX_KEYS, \
        f"节流表必须裁到上界 {sec.PLAINTEXT_ALERT_MAX_KEYS}"

    later = now + sec.PLAINTEXT_ALERT_INTERVAL_SEC + 1
    assert sec._plaintext_alert_allowed("h-new", "agent_tasks", "t0", now=later)
    assert len(sec._plaintext_alert_at) == 1, "窗口外的 key 必须在下一次插入时淘汰"


def test_alert_budget_caps_rows_per_host_per_window():
    """Minor #4444：行级节流把告警量放大到 N 条/小时，必须保留 (host, 行类型) 聚合上限。"""
    sec.reset_plaintext_alert_throttle()
    now = 20_000.0
    allowed = [i for i in range(30)
               if sec._plaintext_alert_allowed("hx", "agent_tasks", f"r{i}", now=now)]
    assert len(allowed) == sec.PLAINTEXT_ALERT_MAX_PER_HOST_KIND, "同一主机同类行告警封顶"
    # 下一窗口预算恢复
    assert sec._plaintext_alert_allowed(
        "hx", "agent_tasks", "r99",
        now=now + sec.PLAINTEXT_ALERT_INTERVAL_SEC) is True


# ---------- 写入/回写不变量（源码级守卫；行为级覆盖分别在 #3770 套件与本文件） ----------

def test_write_side_and_batch_reencrypt_use_safe_write_paths():
    """源码级回归：两条 env_extra 回写路径都必须 fail-safe。

    - `sync_task_session_token`：走加密入口，不得 `json.dumps(env)` 明文回写，
      加密失败 fail-closed（计数 write_refused，判定任务失败）；
    - `_reencrypt_env_extra_batch`（#4444 Required-1）：回写必须带原值 CAS
      `AND env_extra=?` 并按 rowcount 区分 healed / heal_skipped。
    行为级对账见 `tests/runtime/test_issue_3770_env_extra_plaintext.py` 与本文件
    `test_sweep_cas_does_not_overwrite_concurrent_rotation`。
    """
    import inspect
    src = inspect.getsource(service.sync_task_session_token)
    assert "_encrypt_env_extra_for_write(env)" in src
    assert "json.dumps(env" not in src
    assert "record_env_extra_write_refused" in src

    batch_src = inspect.getsource(service._reencrypt_env_extra_batch)
    assert "AND env_extra=?" in batch_src, "批处理回写必须带原值 CAS"
    assert "rowcount" in batch_src
    assert 'record_env_extra_plaintext("heal_skipped")' in batch_src