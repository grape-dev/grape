"""claim 资格规格：单 spec 真值表 / 组合语义 / 新旧 SQL 同数据集零差异。

覆盖（对应行为不变重构的验收）：
1. ProviderEnabledSpec / PlatformValidationSpec（业务与 validate_cred 两侧）/
   WorkerCapabilitySpec / TemplateReadySpec 各自真值表；
2. ``claim_eligibility_spec`` 组合语义 = 旧内联公式（逐行对照）；
3. 冻结的旧 claim SQL 与新组合 SQL 在同一数据集上结果零差异（含 platform 过滤）；
4. ``claim_sandbox_probe_job`` 与旧逻辑同数据集一致：DevBox legacy ``''`` 不可
   派发、validate_cred 可领 pending/validating/``''``、Cube legacy ``''`` 可派发、
   provider enabled、能力白名单、limit、platform 过滤、同 Provider 互斥、过期
   租约回收、attempt 超限进 dead_letter。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import src.domains.mgmt.public as mg
from src.domains.mgmt.claim_eligibility import (
    FALSE_FRAGMENT,
    NO_CAPABILITY_REASON,
    NOOP_FRAGMENT,
    TEMPLATE_READY_REASON,
    VALIDATE_CRED_JOB,
    EligibilityContext,
    JobTypeSpec,
    PlatformValidationSpec,
    ProviderEnabledSpec,
    TemplateReadySpec,
    WorkerCapabilitySpec,
    claim_eligibility_spec,
    claim_eligibility_sql,
)

PREFIX = "ce-" + uuid.uuid4().hex[:8]
BASE_TS = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _new_id(kind: str) -> str:
    return f"{PREFIX}-{kind}-{uuid.uuid4().hex[:10]}"


def _ts(offset_seconds: int) -> str:
    return (BASE_TS + timedelta(seconds=offset_seconds)).isoformat()


# ---------------------------------------------------------------------------
# 1. 单 spec 真值表（直接在 SQLite 上执行生成的谓词，不做 Python 侧模拟）
# ---------------------------------------------------------------------------
_TRUTH_SCHEMA = """
CREATE TABLE p (id TEXT PRIMARY KEY, enabled INTEGER DEFAULT 1,
                platform TEXT DEFAULT '', validation_status TEXT DEFAULT '');
CREATE TABLE j (id TEXT PRIMARY KEY, provider_id TEXT, job_type TEXT,
                template_db_id TEXT DEFAULT '');
CREATE TABLE grape_t_sandbox_templates (
    id TEXT PRIMARY KEY, provider_id TEXT DEFAULT '',
    source_status TEXT DEFAULT '', review_status TEXT DEFAULT '',
    missing_since TEXT DEFAULT '');
"""


def _truth(fragment: str, params, *, provider: dict, job: dict,
           template: dict | None = None) -> bool:
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(_TRUTH_SCHEMA)
        con.execute("INSERT INTO p (id, enabled, platform, validation_status) "
                    "VALUES (?,?,?,?)",
                    (provider["id"], int(provider.get("enabled", 1) or 0),
                     provider.get("platform", ""), provider.get("validation_status", "")))
        con.execute("INSERT INTO j (id, provider_id, job_type, template_db_id) "
                    "VALUES (?,?,?,?)",
                    (job.get("id", "j1"), provider["id"],
                     job.get("job_type", "probe"), job.get("template_db_id", "")))
        if template is not None:
            con.execute("INSERT INTO grape_t_sandbox_templates "
                        "(id, provider_id, source_status, review_status, missing_since) "
                        "VALUES (?,?,?,?,?)",
                        (template["id"], template.get("provider_id", provider["id"]),
                         template.get("source_status", ""),
                         template.get("review_status", ""),
                         template.get("missing_since", "")))
        ctx = EligibilityContext()
        sql = (f"SELECT COUNT(*) FROM j {ctx.job_alias} JOIN p {ctx.provider_alias} "
               f"ON {ctx.provider_alias}.id={ctx.job_alias}.provider_id "
               f"WHERE {fragment}")
        row = con.execute(sql, tuple(params)).fetchone()
        return bool(row[0])
    finally:
        con.close()


@pytest.mark.parametrize("enabled,expected", [(1, True), (0, False)])
def test_provider_enabled_spec_truth_table(enabled, expected):
    spec = ProviderEnabledSpec()
    built = spec.sql(EligibilityContext())
    assert built.params == ()
    assert _truth(built.fragment, built.params,
                  provider={"id": "p1", "enabled": enabled},
                  job={"job_type": "probe"}) is expected


_BUSINESS_CASES = [
    # platform, validation_status, expected
    ("devbox", "valid", True),
    ("devbox", "", False),
    ("devbox", "pending", False),
    ("devbox", "validating", False),
    ("devbox", "invalid", False),
    ("cube", "valid", True),
    ("cube", "", True),
    ("cube", "pending", False),
    ("cube", "invalid", False),
    ("other", "", True),
]


@pytest.mark.parametrize("platform,status,expected", _BUSINESS_CASES)
def test_platform_validation_spec_business_truth_table(platform, status, expected):
    spec = PlatformValidationSpec(PlatformValidationSpec.BUSINESS)
    built = spec.sql(EligibilityContext())
    assert _truth(built.fragment, built.params,
                  provider={"id": "p1", "platform": platform,
                            "validation_status": status},
                  job={"job_type": "probe"}) is expected


_VALIDATE_CRED_CASES = [
    ("devbox", "pending", True),
    ("devbox", "validating", True),
    ("devbox", "", True),
    ("devbox", "valid", False),
    ("devbox", "invalid", False),
    ("cube", "pending", True),
    ("cube", "", False),
    ("cube", "valid", False),
]


@pytest.mark.parametrize("platform,status,expected", _VALIDATE_CRED_CASES)
def test_platform_validation_spec_validate_cred_truth_table(platform, status, expected):
    spec = PlatformValidationSpec(PlatformValidationSpec.VALIDATE_CRED)
    built = spec.sql(EligibilityContext())
    assert _truth(built.fragment, built.params,
                  provider={"id": "p1", "platform": platform,
                            "validation_status": status},
                  job={"job_type": VALIDATE_CRED_JOB}) is expected


def test_job_type_spec_uses_literal_not_param():
    ctx = EligibilityContext()
    eq = JobTypeSpec(VALIDATE_CRED_JOB)
    neq = JobTypeSpec(VALIDATE_CRED_JOB, negate=True)
    eq_built, neq_built = eq.sql(ctx), neq.sql(ctx)
    assert eq_built.fragment == "j.job_type='validate_cred'"
    assert neq_built.fragment == "j.job_type<>'validate_cred'"
    assert eq_built.params == () and neq_built.params == ()


@pytest.mark.parametrize("job_type,in_allowed", [
    ("probe", True), ("scan", True), ("health", True),
    ("validate_cred", False), ("kill_sandbox", False), ("check_template", False),
])
def test_worker_capability_spec_truth_table(job_type, in_allowed):
    spec = WorkerCapabilitySpec(["probe", "scan", "health"])
    built = spec.sql(EligibilityContext())
    assert built.applied is True
    assert built.params == ("probe", "scan", "health")
    assert _truth(built.fragment, built.params,
                  provider={"id": "p1", "validation_status": "valid"},
                  job={"job_type": job_type}) is in_allowed


def test_worker_capability_spec_empty_is_fail_closed():
    built = WorkerCapabilitySpec([]).sql(EligibilityContext())
    assert built.fragment == FALSE_FRAGMENT
    assert built.reason == NO_CAPABILITY_REASON
    assert _truth(built.fragment, built.params,
                  provider={"id": "p1", "validation_status": "valid"},
                  job={"job_type": "probe"}) is False


def test_template_ready_spec_is_noop_in_claim_with_reason():
    """模板 READY 属入队期约束：spec 参与组合，但 claim 阶段不筛任何模板行。"""
    built = TemplateReadySpec().sql(EligibilityContext())
    assert built.fragment == NOOP_FRAGMENT
    assert built.params == ()
    assert built.applied is False
    assert built.reason == TEMPLATE_READY_REASON
    # 即使 job 绑定的模板已终态退役，claim 谓词仍为真（行为不变）。
    retired = {"id": "tpl-retired", "source_status": "failed"}
    assert _truth(built.fragment, built.params,
                  provider={"id": "p1", "platform": "cube",
                            "validation_status": "valid"},
                  job={"job_type": "probe", "template_db_id": "tpl-retired"},
                  template=retired) is True


@pytest.mark.parametrize("template,expected", [
    ({"id": "t-ready", "source_status": "ready", "review_status": "published"}, False),
    ({"id": "t-failed", "source_status": "failed"}, True),
    ({"id": "t-missing", "source_status": "missing"}, True),
    ({"id": "t-disabled", "review_status": "disabled"}, True),
    ({"id": "t-offline", "review_status": "offline"}, True),
    ({"id": "t-missing-since", "missing_since": "2026-12-01T00:00:00+00:00"}, True),
    (None, False),  # 未登记模板 fail-open，不算 retired
])
def test_template_ready_spec_defines_retired_predicate_for_p2(template, expected):
    """模板终态退役谓词是真实语义（供入队/巡检 P2 复用），claim 只是不用它。"""
    spec = TemplateReadySpec()
    fragment, params = spec.job_template_retired_predicate()
    assert "grape_t_sandbox_templates" in fragment
    template_id = "tpl-x" if template is None else template["id"]
    got = _truth(fragment, params,
                 provider={"id": "p1", "platform": "cube",
                           "validation_status": "valid"},
                 job={"job_type": "probe", "template_db_id": template_id},
                 template=template)
    assert got is expected


# ---------------------------------------------------------------------------
# 2. 组合语义 = 旧内联公式
# ---------------------------------------------------------------------------
_MATRIX_PROVIDERS = [
    {"id": "pa", "platform": "devbox", "enabled": 1, "validation_status": "valid"},
    {"id": "pb", "platform": "devbox", "enabled": 1, "validation_status": ""},
    {"id": "pc", "platform": "devbox", "enabled": 1, "validation_status": "pending"},
    {"id": "pd", "platform": "devbox", "enabled": 1, "validation_status": "invalid"},
    {"id": "pe", "platform": "cube", "enabled": 1, "validation_status": ""},
    {"id": "pf", "platform": "cube", "enabled": 1, "validation_status": "pending"},
    {"id": "pg", "platform": "cube", "enabled": 0, "validation_status": "valid"},
    {"id": "ph", "platform": "devbox", "enabled": 0, "validation_status": ""},
]
_MATRIX_JOB_TYPES = ("probe", "scan", "validate_cred", "kill_sandbox")


def _legacy_formula(provider: dict, job_type: str, allowed) -> bool:
    """重构前内联 WHERE 的逐行等价实现（README/文档 §10.22.0 口径）。"""
    if job_type not in allowed:
        return False
    status = provider.get("validation_status", "")
    platform = provider.get("platform", "")
    if job_type == VALIDATE_CRED_JOB:
        return status in ("pending", "validating") or (status == "" and platform == "devbox")
    return (bool(provider.get("enabled")) and
            (status == "valid" or (status == "" and platform != "devbox")))


@pytest.mark.parametrize("allowed", [
    ("probe", "scan", "validate_cred"),
    ("probe",),
    ("validate_cred",),
    ("kill_sandbox",),
])
def test_claim_eligibility_composition_matches_legacy_formula(allowed):
    spec = claim_eligibility_spec(allowed)
    for provider in _MATRIX_PROVIDERS:
        for job_type in _MATRIX_JOB_TYPES:
            built = spec.sql(EligibilityContext())
            got = _truth(built.fragment, built.params, provider=provider,
                         job={"job_type": job_type})
            assert got is _legacy_formula(provider, job_type, allowed), (
                provider["id"], job_type, allowed)


def test_claim_eligibility_sql_exposes_all_specs_and_template_noop():
    built = claim_eligibility_sql(["probe", "validate_cred"])
    names = [entry["spec"] for entry in built["specs"]]
    for required in ("provider_enabled", "platform_validation",
                     "worker_capability", "template_ready"):
        assert required in names, names
    assert built["params"] == ["probe", "validate_cred"]
    assert "j.job_type IN (?,?)" in built["fragment"]
    assert "p.enabled=1" in built["fragment"]
    assert "validation_status" in built["fragment"]
    template_entry = next(e for e in built["specs"] if e["spec"] == "template_ready")
    assert template_entry["applied"] is False
    assert template_entry["reason"] == TEMPLATE_READY_REASON
    # 组合片段是真实谓词（不是空串/恒真外壳）：把它们拼进 SQL 能逐行求值。
    assert claim_eligibility_sql([])["fragment"].count(FALSE_FRAGMENT) == 1


# ---------------------------------------------------------------------------
# 3. 冻结的旧 claim SQL vs 新组合 SQL：同一数据集候选结果零差异
# ---------------------------------------------------------------------------
_DIFF_SCHEMA = """
CREATE TABLE grape_t_sandbox_provider_config (
    id TEXT PRIMARY KEY, platform TEXT DEFAULT '', enabled INTEGER DEFAULT 1,
    validation_status TEXT DEFAULT '');
CREATE TABLE grape_t_sandbox_worker_jobs (
    id TEXT PRIMARY KEY, provider_id TEXT, job_type TEXT DEFAULT 'probe',
    template_db_id TEXT DEFAULT '', status TEXT DEFAULT 'queued',
    created_at TEXT DEFAULT '',
    attempt INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 0,
    next_attempt_at TEXT DEFAULT '', lease_until TEXT DEFAULT '');
CREATE TABLE grape_t_sandbox_templates (
    id TEXT PRIMARY KEY, source_status TEXT DEFAULT '',
    review_status TEXT DEFAULT '', missing_since TEXT DEFAULT '');
"""

# 冻结：重构前 claim 候选 SELECT 的 WHERE（顺序/参数位置原样保留）。
_LEGACY_CANDIDATE_SQL = (
    "SELECT j.id, j.provider_id FROM grape_t_sandbox_worker_jobs j "
    "JOIN grape_t_sandbox_provider_config p ON p.id=j.provider_id "
    "WHERE j.provider_id IN ({ph}) AND j.status='queued' "
    "AND j.job_type IN ({type_ph}) "
    "AND ( "
    "  (j.job_type='validate_cred' "
    "   AND (COALESCE(p.validation_status,'') IN ('pending','validating') "
    "        OR (COALESCE(p.validation_status,'')='' "
    "            AND COALESCE(p.platform,'')='devbox'))) "
    "  OR (j.job_type<>'validate_cred' AND p.enabled=1 "
    "      AND (COALESCE(p.validation_status,'')='valid' "
    "           OR (COALESCE(p.validation_status,'')='' "
    "               AND COALESCE(p.platform,'')<>'devbox'))) "
    ") "
    "AND (j.next_attempt_at IS NULL OR j.next_attempt_at='' "
    "     OR j.next_attempt_at<=?) "
    "AND j.attempt < COALESCE(NULLIF(j.max_attempts,0), ?)"
    "{plat_sql}"
    " AND NOT EXISTS (SELECT 1 FROM grape_t_sandbox_worker_jobs r "
    "  WHERE r.provider_id=j.provider_id AND r.status='running' "
    "  AND r.lease_until > ?)"
    " ORDER BY j.created_at LIMIT 1"
)


def _diff_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.executescript(_DIFF_SCHEMA)
    for provider in _MATRIX_PROVIDERS:
        con.execute("INSERT INTO grape_t_sandbox_provider_config "
                    "(id, platform, enabled, validation_status) VALUES (?,?,?,?)",
                    (provider["id"], provider["platform"], provider["enabled"],
                     provider["validation_status"]))
    # 每个 provider 配一组 job：正常、退避未到、attempt 超限、running 未过期。
    ts = 0
    for provider in _MATRIX_PROVIDERS:
        for job_type in _MATRIX_JOB_TYPES:
            ts += 1
            jid = f"{provider['id']}-{job_type}"
            con.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                        "(id, provider_id, job_type, template_db_id, status, created_at, "
                        "attempt, max_attempts, next_attempt_at, lease_until) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (jid, provider["id"], job_type, "", "queued", _ts(ts), 0, 0, "", ""))
        ts += 1
        con.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                    "(id, provider_id, job_type, template_db_id, status, created_at, "
                    "attempt, max_attempts, next_attempt_at, lease_until) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"{provider['id']}-backoff", provider["id"], "probe", "", "queued",
                     _ts(ts), 0, 0, _ts(999999), ""))
        ts += 1
        con.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                    "(id, provider_id, job_type, template_db_id, status, created_at, "
                    "attempt, max_attempts, next_attempt_at, lease_until) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"{provider['id']}-exhausted", provider["id"], "probe", "", "queued",
                     _ts(ts), 9, 0, "", ""))
        ts += 1
        con.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                    "(id, provider_id, job_type, template_db_id, status, created_at, "
                    "attempt, max_attempts, next_attempt_at, lease_until) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"{provider['id']}-running", provider["id"], "probe", "tpl-retired",
                     "running", _ts(ts), 1, 0, "", _ts(999999)))
    # 已登记但终态退役的模板：旧 SQL 没有模板闸，新 SQL 也不得筛掉绑定它的 job。
    con.execute("INSERT INTO grape_t_sandbox_templates "
                "(id, source_status, review_status, missing_since) "
                "VALUES ('tpl-retired','failed','disabled','')")
    return con


def _legacy_candidate(con, ids, allowed, *, now, max_attempts, platforms=None):
    ph = ",".join("?" * len(ids))
    type_ph = ",".join("?" * len(allowed))
    plat_sql, plat_params = "", []
    if platforms:
        plat_sql = " AND p.platform IN (" + ",".join("?" * len(platforms)) + ")"
        plat_params = list(platforms)
    sql = _LEGACY_CANDIDATE_SQL.format(ph=ph, type_ph=type_ph, plat_sql=plat_sql)
    params = (tuple(ids) + tuple(allowed) + (now, max_attempts,
                                             *plat_params, now))
    return [tuple(r) for r in con.execute(sql, params).fetchall()]


def _new_candidate(con, ids, allowed, *, now, max_attempts, platforms=None):
    built = claim_eligibility_sql(allowed)
    ph = ",".join("?" * len(ids))
    plat_sql, plat_params = "", []
    if platforms:
        plat_sql = " AND p.platform IN (" + ",".join("?" * len(platforms)) + ")"
        plat_params = list(platforms)
    sql = (
        "SELECT j.id, j.provider_id FROM grape_t_sandbox_worker_jobs j "
        "JOIN grape_t_sandbox_provider_config p ON p.id=j.provider_id "
        f"WHERE j.provider_id IN ({ph}) AND j.status='queued' "
        f"AND {built['fragment']} "
        "AND (j.next_attempt_at IS NULL OR j.next_attempt_at='' "
        "     OR j.next_attempt_at<=?) "
        "AND j.attempt < COALESCE(NULLIF(j.max_attempts,0), ?)"
        f"{plat_sql}"
        " AND NOT EXISTS (SELECT 1 FROM grape_t_sandbox_worker_jobs r "
        "  WHERE r.provider_id=j.provider_id AND r.status='running' "
        "  AND r.lease_until > ?)"
        " ORDER BY j.created_at LIMIT 1"
    )
    params = (tuple(ids) + tuple(built["params"]) + (now, max_attempts,
                                                     *plat_params, now))
    return [tuple(r) for r in con.execute(sql, params).fetchall()]


@pytest.mark.parametrize("allowed,platforms", [
    (("probe", "scan", "validate_cred", "kill_sandbox"), None),
    (("probe", "scan", "validate_cred"), None),
    (("probe",), None),
    (("validate_cred",), None),
    (("probe", "scan", "validate_cred", "kill_sandbox"), ("cube",)),
    (("probe", "scan", "validate_cred", "kill_sandbox"), ("devbox",)),
    ((), None),
])
def test_claim_candidate_sql_matches_legacy_sql_on_same_dataset(allowed, platforms):
    con = _diff_db()
    try:
        ids = [p["id"] for p in _MATRIX_PROVIDERS]
        # 先复刻 claim 的前置两段 UPDATE（租约回收 / 超限 DLQ），再比候选 SELECT。
        now = datetime.now(timezone.utc).isoformat()
        ph = ",".join("?" * len(ids))
        con.execute("UPDATE grape_t_sandbox_worker_jobs SET status='queued', "
                    "lease_until='' WHERE provider_id IN (" + ph + ") AND status='running' "
                    "AND lease_until<>'' AND lease_until < ?", tuple(ids) + (now,))
        con.execute("UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter' "
                    "WHERE provider_id IN (" + ph + ") AND status='queued' "
                    "AND attempt >= COALESCE(NULLIF(max_attempts,0), ?)",
                    tuple(ids) + (5,))
        kwargs = {"now": now, "max_attempts": 5,
                  "platforms": list(platforms) if platforms else None}
        legacy = _legacy_candidate(con, ids, allowed, **kwargs)
        new = _new_candidate(con, ids, allowed, **kwargs)
        assert new == legacy, (allowed, platforms, legacy, new)
    finally:
        con.close()


# ---------------------------------------------------------------------------
# 4. claim_sandbox_probe_job 行为与旧逻辑同数据集一致
# ---------------------------------------------------------------------------
def _seed(providers, jobs, templates=()):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for provider in providers:
            c.execute(
                "INSERT INTO grape_t_sandbox_provider_config "
                "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
                "max_sandboxes, runtime_credential_id, validation_status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (provider["id"], provider.get("name", provider["id"]),
                 provider.get("platform", "cube"), "", "", "{}",
                 int(provider.get("enabled", 1)), 10, 0,
                 provider.get("validation_status", "valid")))
        for template in templates:
            c.execute(
                "INSERT INTO grape_t_sandbox_templates "
                "(id, name, provider_id, template_id, enabled, source_status, "
                "review_status, missing_since, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (template["id"], template["id"], template["provider_id"],
                 template["id"], int(template.get("enabled", 0)),
                 template.get("source_status", ""),
                 template.get("review_status", "published"),
                 template.get("missing_since", ""), _ts(0), _ts(0)))
        for job in jobs:
            c.execute(
                "INSERT INTO grape_t_sandbox_worker_jobs "
                "(id, provider_id, template_db_id, template_ref, status, created_by, "
                "created_at, updated_at, job_type, attempt, max_attempts, "
                "next_attempt_at, lease_until) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job["id"], job["provider_id"], job.get("template_db_id", ""), "",
                 job.get("status", "queued"), "ce-test", job.get("created_at", _ts(1)),
                 _ts(1), job["job_type"], int(job.get("attempt", 0)),
                 int(job.get("max_attempts", 0)), job.get("next_attempt_at", ""),
                 job.get("lease_until", "")))
        db.commit()


@pytest.fixture()
def seeded():
    """登记本次用例写入的 provider id，结束后清理 job/template/provider 行。"""
    ids: list[str] = []
    yield ids
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for pid in ids:
            c.execute("DELETE FROM grape_t_sandbox_worker_jobs WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        db.commit()


_REF_SCHEMA = """
CREATE TABLE grape_t_sandbox_provider_config (
    id TEXT PRIMARY KEY, platform TEXT DEFAULT '', enabled INTEGER DEFAULT 1,
    validation_status TEXT DEFAULT '');
CREATE TABLE grape_t_sandbox_worker_jobs (
    id TEXT PRIMARY KEY, provider_id TEXT, job_type TEXT DEFAULT 'probe',
    template_db_id TEXT DEFAULT '', status TEXT DEFAULT 'queued',
    created_at TEXT DEFAULT '',
    attempt INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 0,
    next_attempt_at TEXT DEFAULT '', lease_until TEXT DEFAULT '');
"""


def _reference_db(ids):
    """把真实测试库里的同一数据集复制进内存库，旧逻辑在副本上跑（不改真实状态）。"""
    from src.kernel.session_manager import db, db_lock

    con = sqlite3.connect(":memory:")
    con.executescript(_REF_SCHEMA)
    ph = ",".join("?" * len(ids))
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, platform, enabled, validation_status FROM "
                  "grape_t_sandbox_provider_config WHERE id IN (" + ph + ")",
                  tuple(ids))
        for row in c.fetchall():
            con.execute("INSERT INTO grape_t_sandbox_provider_config "
                        "(id, platform, enabled, validation_status) VALUES (?,?,?,?)",
                        (str(row[0]), row[1] or "", int(row[2] or 0), row[3] or ""))
        c.execute("SELECT id, provider_id, job_type, template_db_id, status, created_at, "
                  "attempt, max_attempts, next_attempt_at, lease_until FROM "
                  "grape_t_sandbox_worker_jobs WHERE provider_id IN (" + ph + ")",
                  tuple(ids))
        for row in c.fetchall():
            con.execute("INSERT INTO grape_t_sandbox_worker_jobs "
                        "(id, provider_id, job_type, template_db_id, status, created_at, "
                        "attempt, max_attempts, next_attempt_at, lease_until) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        tuple(row))
    return con


def _legacy_claim(ids, allowed, *, platforms=None, limit=1):
    """用冻结的旧 SQL 复刻 claim 候选序列（同前置 UPDATE + 同互斥/limit 语义）。"""
    con = _reference_db(ids)
    try:
        now = datetime.now(timezone.utc).isoformat()
        lease = (datetime.now(timezone.utc) + timedelta(seconds=600)).isoformat()
        ph = ",".join("?" * len(ids))
        type_ph = ",".join("?" * len(allowed))
        plat_sql, plat_params = "", []
        if platforms:
            plat_sql = " AND p.platform IN (" + ",".join("?" * len(platforms)) + ")"
            plat_params = list(platforms)
        sql = _LEGACY_CANDIDATE_SQL.format(ph=ph, type_ph=type_ph, plat_sql=plat_sql)
        picked: list[str] = []
        con.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='queued', lease_until='' "
            "WHERE provider_id IN (" + ph + ") AND status='running' "
            "AND lease_until<>'' AND lease_until < ?", tuple(ids) + (now,))
        con.execute(
            "UPDATE grape_t_sandbox_worker_jobs SET status='dead_letter' "
            "WHERE provider_id IN (" + ph + ") AND status='queued' "
            "AND attempt >= COALESCE(NULLIF(max_attempts,0), ?)", tuple(ids) + (5,))
        for _ in range(limit):
            params = (tuple(ids) + tuple(allowed) + (now, 5, *plat_params, now))
            row = con.execute(sql, params).fetchone()
            if not row:
                break
            job_id = str(row[0])
            con.execute("UPDATE grape_t_sandbox_worker_jobs SET status='running', "
                        "lease_until=? WHERE id=? AND status='queued'", (lease, job_id))
            picked.append(job_id)
        return picked
    finally:
        con.close()


def _claim(ids, allowed, *, platforms=None, limit=1):
    return mg.claim_sandbox_probe_job(
        ids, worker_name="ce-worker", worker_version="ce-pkg-1",
        credential_id=1,
        capabilities={"job_types": list(allowed)} if allowed is not None else None,
        limit=limit, platforms=platforms, lease_seconds=600)


@pytest.fixture(autouse=True)
def _no_legacy_backfill(monkeypatch):
    """隔离 P1-3 入队期自愈（由 tests/mgmt/test_devbox_deferred_validation.py 覆盖），只比 claim 资格。"""
    monkeypatch.setattr(mg, "_backfill_legacy_devbox_validation", lambda provider_ids: None)


def _provider(platform, status, *, enabled=1):
    return {"id": _new_id("p"), "platform": platform,
            "validation_status": status, "enabled": enabled}


def _job(provider, job_type, offset, **kwargs):
    return {"id": _new_id("j"), "provider_id": provider["id"],
            "job_type": job_type, "created_at": _ts(offset), **kwargs}


def test_devbox_legacy_empty_not_dispatchable_but_validate_cred_claimable(seeded):
    provider = _provider("devbox", "")
    seeded.append(provider["id"])
    business = _job(provider, "probe", 1)
    validate = _job(provider, "validate_cred", 2)
    _seed([provider], [business, validate])
    expected = _legacy_claim([provider["id"]], ["probe", "validate_cred"])
    jobs = _claim([provider["id"]], ["probe", "validate_cred"])
    assert [j["job_id"] for j in jobs] == expected == [validate["id"]]
    assert jobs[0]["job_type"] == VALIDATE_CRED_JOB


@pytest.mark.parametrize("status", ["pending", "validating", ""])
def test_validate_cred_claims_pending_validating_and_devbox_legacy(seeded, status):
    provider = _provider("devbox", status)
    seeded.append(provider["id"])
    business = _job(provider, "scan", 1)
    validate = _job(provider, "validate_cred", 2)
    _seed([provider], [business, validate])
    expected = _legacy_claim([provider["id"]], ["scan", "validate_cred"])
    jobs = _claim([provider["id"]], ["scan", "validate_cred"])
    assert [j["job_id"] for j in jobs] == expected == [validate["id"]]


def test_cube_legacy_empty_business_job_still_claimable(seeded):
    provider = _provider("cube", "")
    seeded.append(provider["id"])
    job = _job(provider, "probe", 1)
    _seed([provider], [job])
    expected = _legacy_claim([provider["id"]], ["probe"])
    jobs = _claim([provider["id"]], ["probe"])
    assert [j["job_id"] for j in jobs] == expected == [job["id"]]


def test_provider_disabled_blocks_business_job_but_not_validate_cred(seeded):
    provider = _provider("devbox", "pending", enabled=0)
    seeded.append(provider["id"])
    business = _job(provider, "probe", 1)
    validate = _job(provider, "validate_cred", 2)
    _seed([provider], [business, validate])
    expected = _legacy_claim([provider["id"]], ["probe", "validate_cred"])
    jobs = _claim([provider["id"]], ["probe", "validate_cred"])
    assert [j["job_id"] for j in jobs] == expected == [validate["id"]]


def test_capability_whitelist_filters_job_type(seeded):
    provider = _provider("devbox", "valid")
    seeded.append(provider["id"])
    probe = _job(provider, "probe", 1)
    scan = _job(provider, "scan", 2)
    validate = _job(provider, "validate_cred", 3)
    _seed([provider], [probe, scan, validate])
    expected = _legacy_claim([provider["id"]], ["scan", "validate_cred"])
    jobs = _claim([provider["id"]], ["scan", "validate_cred"])
    assert [j["job_id"] for j in jobs] == expected == [scan["id"]]


def test_limit_and_platform_filter_match_legacy(seeded):
    devbox = _provider("devbox", "valid")
    cube_a = _provider("cube", "valid")
    cube_b = _provider("cube", "")
    for provider in (devbox, cube_a, cube_b):
        seeded.append(provider["id"])
    jobs = [_job(devbox, "probe", 1), _job(cube_a, "probe", 2),
            _job(cube_b, "scan", 3)]
    _seed([devbox, cube_a, cube_b], jobs)
    ids = [p["id"] for p in (devbox, cube_a, cube_b)]
    expected = _legacy_claim(ids, ["probe", "scan"], platforms=["cube"], limit=2)
    got = _claim(ids, ["probe", "scan"], platforms=["cube"], limit=2)
    assert [j["job_id"] for j in got] == expected
    assert len(got) == 2


def test_same_provider_mutex_and_expired_lease_reclaim_match_legacy(seeded):
    provider = _provider("cube", "valid")
    seeded.append(provider["id"])
    running = _job(provider, "probe", 1, status="running", attempt=2,
                   lease_until="2026-12-01T00:00:01+00:00")
    queued = _job(provider, "scan", 2)
    _seed([provider], [running, queued])
    expected = _legacy_claim([provider["id"]], ["probe", "scan"])
    got = _claim([provider["id"]], ["probe", "scan"])
    assert [j["job_id"] for j in got] == expected == [running["id"]]
    assert int(got[0]["attempt"]) == 3, "领取时 attempt+1（旧语义不变）"
    # 同 Provider 已有未过期 running：第二次 claim 必须为空（串行不变量）。
    assert _claim([provider["id"]], ["probe", "scan"]) == []


def test_exhausted_attempt_goes_dead_letter_and_not_claimed(seeded):
    provider = _provider("cube", "valid")
    seeded.append(provider["id"])
    exhausted = _job(provider, "probe", 1, attempt=9, max_attempts=5)
    _seed([provider], [exhausted])
    expected = _legacy_claim([provider["id"]], ["probe"])
    got = _claim([provider["id"]], ["probe"])
    assert [j["job_id"] for j in got] == expected == []
    job = mg.get_sandbox_worker_job(exhausted["id"])
    assert job["status"] == "dead_letter"


def test_retired_template_binding_does_not_change_claim_result(seeded):
    """模板 READY 不在 claim 筛：终态退役模板绑定的 job 照旧可领（零行为差异）。"""
    provider = _provider("cube", "valid")
    seeded.append(provider["id"])
    template = {"id": _new_id("tpl"), "provider_id": provider["id"],
                "source_status": "failed", "review_status": "disabled"}
    job = _job(provider, "probe", 1, template_db_id=template["id"])
    _seed([provider], [job], templates=[template])
    expected = _legacy_claim([provider["id"]], ["probe"])
    got = _claim([provider["id"]], ["probe"])
    assert [j["job_id"] for j in got] == expected == [job["id"]]


def test_claim_query_uses_composed_spec_fragment(seeded, monkeypatch):
    """守护接线：claim 真的用组合片段（不是抽出来却没人调用的空壳）。"""
    import src.domains.mgmt.claim_eligibility as ce

    provider = _provider("cube", "valid")
    seeded.append(provider["id"])
    job = _job(provider, "probe", 1)
    _seed([provider], [job])

    calls: list[dict] = []
    original = ce.claim_eligibility_sql

    def spy(allowed_job_types, **kwargs):
        built = original(allowed_job_types, **kwargs)
        calls.append({"allowed": tuple(allowed_job_types), **built})
        return built

    monkeypatch.setattr(ce, "claim_eligibility_sql", spy)
    got = _claim([provider["id"]], ["probe"])
    assert [j["job_id"] for j in got] == [job["id"]]
    assert calls and calls[0]["allowed"] == ("probe",)
    assert "j.job_type IN (?)" in calls[0]["fragment"]
    assert NOOP_FRAGMENT in calls[0]["fragment"]