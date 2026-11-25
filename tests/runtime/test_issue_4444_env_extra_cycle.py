"""Issue #4444：token 轮换不得把 env_extra 信封降级为明文 / 周期增量修复与观测。

覆盖：
- 写入回归：#3770 收口在本基线已生效——轮换后列仍为 enc:v1 信封；加密失败不回写明文。
- 周期增量：`sweep_env_extra_plaintext_rows` 有界多批修复存量明文行，失败行保留原值；
  Gauge `grape_env_extra_plaintext_rows_remaining` 反映当前存量（收敛后为 0）。
- 调度：`_env_extra_reenencrypt_due` 按小时间隔判定。
- 读侧告警：按行（task）去重、附 agent 归属、文案不含值。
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


# ---------- 周期增量修复 ----------

def test_sweep_heals_plaintext_rows_and_zeroes_gauge(outcomes):
    ids = [_insert_plaintext_row(json.dumps({"SECRET_AK": f"legacy-{i}"})) for i in range(3)]
    sealed = _insert_plaintext_row(encrypt_env_extra({"A": "already"}))
    empty = _insert_plaintext_row("")
    assert _acceptance_sql_count() == 3

    res = service.sweep_env_extra_plaintext_rows()

    assert res["healed"] == 3
    assert res["failed"] == 0
    assert res["remaining"] == 0
    assert _acceptance_sql_count() == 0
    assert _gauge_value() == 0
    for tid in ids:
        raw = _raw_env_extra(tid)
        assert raw.startswith(ENVELOPE_PREFIX)
        assert decrypt_env_extra(raw)["SECRET_AK"].startswith("legacy-")
    assert _raw_env_extra(sealed) == encrypt_env_extra({"A": "already"}) or \
        _raw_env_extra(sealed).startswith(ENVELOPE_PREFIX)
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

    res = service.sweep_env_extra_plaintext_rows()

    assert res["healed"] == 1
    assert res["failed"] == 1
    assert res["remaining"] == 1
    assert _gauge_value() == 1
    assert _raw_env_extra(bad_id) == bad, "失败行必须保留原值（不丢凭据）"
    assert _raw_env_extra(good_id).startswith(ENVELOPE_PREFIX)
    assert "heal_failed" in outcomes


def test_sweep_is_bounded_by_max_batches():
    for i in range(5):
        _insert_plaintext_row(json.dumps({"K": f"v{i}"}))

    res = service.sweep_env_extra_plaintext_rows(batch_size=2, max_batches=1)

    assert res["batches"] == 1, "单轮受 max_batches 约束"
    assert res["healed"] == 2
    assert res["remaining"] == 3, "剩余行留待下一周期"


def test_sweep_no_plaintext_rows_keeps_gauge_zero():
    _insert_plaintext_row(encrypt_env_extra({"A": "1"}))
    res = service.sweep_env_extra_plaintext_rows()
    assert res["healed"] == 0 and res["remaining"] == 0
    assert _gauge_value() == 0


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
    scheduler._last_env_extra_reenencrypt_at = 0.0
    assert scheduler._env_extra_reenencrypt_due(1000.0) is True
    assert scheduler._env_extra_reenencrypt_due(1001.0) is False
    assert scheduler._env_extra_reenencrypt_due(1000.0 + 3600) is True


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


# ---------- 写入回归（#3770 收口在本基线生效） ----------

def test_write_side_uses_envelope_only():
    """源码级回归：sync_task_session_token 的回写必须走加密入口，不得 json.dumps 明文。"""
    import inspect
    src = inspect.getsource(service.sync_task_session_token)
    assert "_encrypt_env_extra_for_write(env)" in src
    assert "json.dumps(env" not in src
    # 加密失败必须 fail-closed：返回空串 + 计数 write_refused
    assert "record_env_extra_write_refused" in src