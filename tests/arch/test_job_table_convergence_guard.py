"""唯一 job 队列/事件表收敛守卫（docs/design/global-workers.md §10.22）。

判据：
1. ``src/`` 运行代码不得再引用旧 job 表（probe_jobs / scan_jobs / probe_job_events /
   probe_claim_rate）；唯一豁免是两个收敛迁移模块（读旧表 backfill / 备份 DROP）。
2. 单一队列/事件表由 ``worker_core`` 建：worker_jobs（含 scan 计数/租约/legacy 来源列）、
   worker_job_events、provider_workers 能力三列与全部索引。
3. 14 个旧迁移模块文件已删除，注册表只剩 5 条收敛迁移（202612230004..008）；
   ``_SANDBOX_CONTROL_TABLES`` 不再建旧表；归属清单只登记收敛后的表。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
MANIFEST = ROOT / "configs" / "table_ownership.json"

LEGACY_TABLES = (
    "grape_t_sandbox_probe_jobs",
    "grape_t_sandbox_scan_jobs",
    "grape_t_sandbox_probe_job_events",
    "grape_t_sandbox_probe_claim_rate",
)
CONVERGENCE_MODULES = (
    "src/domains/mgmt/migrations/worker_core.py",
    "src/domains/mgmt/migrations/legacy_job_retirement.py",
)
LEGACY_RE = re.compile("|".join(re.escape(name) for name in LEGACY_TABLES))

OLD_MIGRATION_MODULES = (
    "admin_global_worker", "admin_job_reliability", "admin_probe_claim_credential",
    "admin_probe_columns", "admin_probe_jobs", "admin_provider_name",
    "admin_provider_validation", "admin_scan_jobs", "admin_template_source",
    "admin_template_uid", "admin_worker_binding_status", "admin_worker_integrity",
    "admin_worker_job_perf_indexes", "probe_claim_legacy",
    "admin_worker_job_convergence",
)
# dev 存量撞号基线（两组各 2 条，来自 dev 侧两条并行 PR 抢号；renumber 由
# weekly-10 注册表另案处理）。守卫口径：相对基线不得新增撞号，任何未登记版本
# 出现第 2 条即红；本分支收敛迁移 202612230004..008 必须各唯一。
KNOWN_BASELINE_COLLISIONS = {
    "202612210003": 2,
    "202612210004": 2,
}

NEW_MIGRATIONS = {
    "202612230004": "worker-core-unified-queue",
    "202612230005": "template-governance-columns-and-uid",
    "202612230006": "provider-config-name-and-validation",
    "202612230007": "binding-repair-status-unique-lease",
    "202612230008": "legacy-job-tables-retirement",
}


def _python_files():
    return [p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts]


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(ROOT).as_posix()


def test_no_runtime_code_references_legacy_job_tables():
    offenders = []
    for path in _python_files():
        rel = _rel(path)
        if rel in CONVERGENCE_MODULES:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if LEGACY_RE.search(line):
                offenders.append(f"{rel}:{lineno}: {line.strip()[:160]}")
    assert not offenders, (
        "运行代码仍在引用已收敛的旧 job 表（只允许收敛迁移读旧表做 backfill/备份 DROP）：\n"
        + "\n".join(offenders[:30]))


def test_single_queue_and_event_table_are_provisioned():
    from src.domains.mgmt.migrations import worker_core as core

    assert core.WORKER_JOBS == "grape_t_sandbox_worker_jobs"
    assert core.WORKER_EVENTS == "grape_t_sandbox_worker_job_events"
    assert core.PROVIDER_WORKERS == "grape_t_sandbox_provider_workers"
    assert core.WORKER_JOBS in core._WORKER_JOBS_DDL
    assert core.WORKER_EVENTS in core._WORKER_EVENTS_DDL
    assert {"scan_total", "scan_done", "scan_failed", "scan_added",
            "scan_disabled", "scan_updated", "locked_until",
            "source_table", "legacy_id", "claim_credential_id", "claim_legacy",
            "next_attempt_at", "dead_letter_at", "max_attempts"}.issubset(
        {name for name, _ddl in core.WORKER_JOB_COLUMNS})
    assert {"worker_version", "supported_job_types",
            "capabilities_updated_at"}.issubset(
        {name for name, _ddl in core.PROVIDER_WORKER_CAPABILITY_COLUMNS})
    names = {name for name, _table, _ddl in core.INDEXES}
    assert {"uq_worker_jobs_legacy", "idx_worker_jobs_claimed_at",
            "idx_worker_jobs_claim_cred", "idx_worker_job_events_created"}.issubset(names)


def test_old_migration_modules_are_gone_and_five_new_are_registered():
    from src.api import db_setup

    for name in OLD_MIGRATION_MODULES:
        spec = importlib.util.find_spec(f"src.domains.mgmt.migrations.{name}")
        assert spec is None, f"旧迁移模块仍存在：{name}"
    versions = {m.version: m.name for m in db_setup._MIGRATIONS}
    for version, name in NEW_MIGRATIONS.items():
        assert versions.get(version) == name, (version, versions.get(version))
    counts = {}
    for m in db_setup._MIGRATIONS:
        counts[m.version] = counts.get(m.version, 0) + 1
    for version, count in counts.items():
        cap = KNOWN_BASELINE_COLLISIONS.get(version, 1)
        assert count <= cap, (
            "迁移版本号撞号：%s 出现 %d 次（基线允许 %d）。新增迁移必须取未占用号"
            "（日期+序号顺延，先对 weekly-10 注册表核号）。" % (version, count, cap))
    for version in NEW_MIGRATIONS:
        assert counts.get(version) == 1, (
            "本次收敛迁移版本号必须唯一：%s x%d" % (version, counts.get(version)))


def test_legacy_tables_are_not_created_anywhere():
    from src.api import db_setup

    declared = {name for name, _ddl in db_setup._SANDBOX_CONTROL_TABLES}
    assert not (declared & set(LEGACY_TABLES)), (
        f"新库建表仍包含旧 job 表：{sorted(declared & set(LEGACY_TABLES))}")


def test_ownership_manifest_lists_only_converged_tables():
    tables = json.loads(MANIFEST.read_text(encoding="utf-8"))["tables"]
    assert tables.get("grape_t_sandbox_worker_jobs") == "mgmt"
    assert tables.get("grape_t_sandbox_worker_job_events") == "mgmt"
    assert tables.get("grape_t_sandbox_provider_workers") == "mgmt"
    assert tables.get("grape_t_system_llm_credentials") == "mgmt"
    remaining = sorted(set(LEGACY_TABLES) & set(tables))
    assert not remaining, f"归属清单仍登记已 DROP 的旧表：{remaining}"